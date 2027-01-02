"""The history service: configuration, a sync button, and data freshness.

The importer used to be a one-shot container you ran by hand. The XpengMate
settings page needs to configure the EVConduit source, trigger a sync, and see
how old the data is, so the importer now sits behind a small local HTTP API. It
runs only on the compose network, behind a bearer token, and never exposes the
EVConduit credentials it stores (mode 0600).

Two sources, deliberately different in what they can reach:

* ``supabase`` - EVConduit's own database through PostgREST with a service-role
  key. Complete history, including the GPS logger's positions.
* ``api`` - EVConduit's public user API with an xpengcardata API key. No
  pagination exists on that API, so it sees the newest ~200 trips and charges
  and their per-trip GPS tracks - enough for a recent window, not a backfill.
"""

from __future__ import annotations

from capacity import capacity

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
from export_inbox import (MAX_BATCH_BYTES, MAX_FILE_BYTES, MAX_FILES, ZIP_READ_ERRORS, NameConflict, batches,
                          claim_batch, clean_stages, committed_files, failed_batches, mark_failed, mark_done, verified_files,
                          publish, stage_batch, validate_zip)
from history_vehicle import vehicle_id

try:
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    aiohttp = None
    web = None

_LOGGER = logging.getLogger("xpengmate.history.server")

CONFIG_PATH = os.environ.get("HISTORY_CONFIG", "/data/config/history.json")
LAST_RUN_PATH = os.environ.get("HISTORY_LAST_RUN", "/data/last_run.json")
LOG_PATH = os.environ.get("HISTORY_LOG", "/data/sync.log")
EXPORT_LOG = os.environ.get("HISTORY_EXPORT_LOG", "/data/exports.log")
EXPORT_LAST_RUN = os.environ.get("HISTORY_EXPORT_LAST_RUN", "/data/export_last_run.json")
EXPORT_UPLOAD_DIR = os.environ.get("HISTORY_EXPORT_DIR", "/data/exports/uploaded")
DATABASE_URL = os.environ.get("XPENGMATE_DATABASE_URL", "")
TOKEN = os.environ.get("XPENGMATE_HISTORY_TOKEN", "")

_TRUE = {"1", "true", "yes", "on"}


async def _finish_thread(callback, *args):
    # Do not tear down staged file resources while a validator/publisher is still using them.
    job = asyncio.create_task(asyncio.to_thread(callback,*args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await job
        raise


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def stage_result(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            result = json.load(handle)
    except FileNotFoundError:
        return {"state": "never_run"}
    except (OSError, ValueError):
        result = None
    if isinstance(result, dict) and "ok" in result and result["ok"] is None and result.get("started_at"):
        return {**result, "state": "incomplete"}
    if not isinstance(result, dict) or not result or type(result.get("ok")) is not bool:
        return {"state": "unreadable", "ok": False}
    return result


def write_json(path: str, payload: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def config_public(config: dict[str, Any]) -> dict[str, Any]:
    """Config as the UI may see it: secrets reduced to a boolean."""
    public = {
        key: value
        for key, value in config.items()
        if key not in ("service_key", "api_key")
    }
    public["service_key_set"] = bool(config.get("service_key"))
    public["api_key_set"] = bool(config.get("api_key"))
    public["configured"] = bool(
        (config.get("mode") == "supabase" and config.get("supabase_url") and config.get("service_key"))
        or (config.get("mode") == "api" and config.get("api_url") and config.get("api_key"))
    )
    return public


# -- freshness -------------------------------------------------


def database_freshness(vin: str) -> dict[str, Any]:
    """Newest and oldest row per table, and the row counts, for one car."""
    if not DATABASE_URL:
        return {"error": "database URL is not configured"}
    result: dict[str, Any] = {"tables": {}, "counts": {}}
    queries = {
        "drives": "select count(*), min(start_date), max(start_date) from drives d join cars c on c.id = d.car_id where c.id = %s",
        "charges": "select count(*), min(start_date), max(start_date) from charging_processes cp join cars c on c.id = cp.car_id where c.id = %s",
        "positions": "select count(*), min(date), max(date) from positions p join cars c on c.id = p.car_id where c.id = %s",
        "states": "select count(*), min(start_date), max(start_date) from states s join cars c on c.id = s.car_id where c.id = %s",
        "charge_samples": "select count(*), min(c2.date), max(c2.date) from charges c2 join charging_processes cp on cp.id = c2.charging_process_id join cars c on c.id = cp.car_id where c.id = %s",
    }
    try:
        with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
            with connection.cursor() as cursor:
                target = vehicle_id(cursor,vin)
                for table, sql in queries.items():
                    cursor.execute(sql, (target,))
                    count, oldest, newest = cursor.fetchone()
                    result["counts"][table] = int(count or 0)
                    result["tables"][table] = {
                        "oldest": oldest.isoformat() if oldest else None,
                        "newest": newest.isoformat() if newest else None,
                        "age_hours": round(
                            (datetime.now(timezone.utc).replace(tzinfo=None) - newest).total_seconds()
                            / 3600,
                            1,
                        )
                        if newest
                        else None,
                    }
                cursor.execute(
                    """SELECT count(*) FROM xpengmate_import i JOIN (
                        SELECT 'drive' AS kind,id FROM drives WHERE car_id=%(id)s
                        UNION ALL SELECT 'state',id FROM states WHERE car_id=%(id)s
                        UNION ALL SELECT 'position',id FROM positions WHERE car_id=%(id)s
                        UNION ALL SELECT 'charging_process',id FROM charging_processes WHERE car_id=%(id)s
                    ) t ON t.kind=i.kind AND t.id=i.target_id""", {"id":target}
                )
                result["tracked_rows"] = int(cursor.fetchone()[0] or 0)
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
    return result


async def source_freshness(session: "aiohttp.ClientSession", config: dict[str, Any], vin: str) -> dict[str, Any]:
    """A newest event is authoritative only at the end of a complete collection."""
    vin = (vin or "").strip().upper()
    mode = config.get("mode") or "unconfigured"
    count = 0
    newest = None
    try:
        if not vin or not all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in vin):
            raise ValueError("unverified destination")
        if mode == "supabase":
            url = config["supabase_url"].rstrip("/") + "/rest/v1/xpeng_trips"
            headers = {"apikey": config["service_key"], "Authorization": "Bearer " + config["service_key"]}
            params = {"select": "started_at", "vin": f"ilike.{vin}", "order": "started_at.desc", "limit": "1"}
        elif mode == "api":
            base = config["api_url"].rstrip("/")
            url = (base if base.endswith("/api/v1/xpeng") else base + "/api/v1/xpeng") + "/trips"
            headers = {"Authorization": "Bearer " + config["api_key"], "User-Agent": "XpengMate/4.6"}
            params = {"limit": "1000", "vin": vin}
        else:
            return {"mode": mode, "complete": False, "error": "source unconfigured"}
        cursors = set()
        expected_total = None
        trip_keys = set()
        while True:
            async with session.get(url, headers=headers, params=params, timeout=20) as response:
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
                body = await response.json()
            rows = body if mode == "supabase" else body["data"]
            if not isinstance(rows,list) or isinstance(body,dict) and body.get("error"):
                raise ValueError("invalid source response")
            for row in rows:
                value = datetime.fromisoformat(row["started_at"].replace("Z","+00:00"))
                if value.tzinfo is None:
                    raise ValueError("source timestamp has no timezone")
                if mode == "api":
                    key = ("id",row["id"]) if row.get("id") is not None else ("start",value)
                    if key in trip_keys:
                        raise ValueError("repeated trip")
                    trip_keys.add(key)
                if newest is None or value > newest:
                    newest = value
            count += len(rows)
            if mode == "supabase": break
            pagination = body["pagination"]
            more = pagination["has_more"]
            if type(more) is not bool: raise ValueError("invalid cursor state")
            total = pagination.get("total")
            if expected_total is not None and total != expected_total:
                raise ValueError("pagination total changed")
            if total is not None:
                if type(total) is not int or count > total or more and count >= total:
                    raise ValueError("invalid pagination total")
                expected_total = total
            if not more:
                if pagination.get("next_cursor") not in (None,""):
                    raise ValueError("unexpected continuation")
                if expected_total is not None and expected_total != count:
                    raise ValueError("incomplete count")
                break
            cursor = pagination.get("next_cursor")
            if not rows or not isinstance(cursor,str) or not cursor or cursor in cursors:
                raise ValueError("incomplete pagination")
            cursors.add(cursor)
            params = dict(params,cursor=cursor)
        result = {"mode": mode, "complete": True, "newest_event": newest.astimezone(timezone.utc).isoformat() if newest else None}
        if mode == "api": result["visible_trips"] = count
        return result
    except Exception as exc:
        # Upstream bodies or request exceptions may contain sensitive details.
        return {"mode": mode, "complete": False, "error": f"source check failed ({type(exc).__name__})"}


def _lag_days(newest: str | None) -> float | None:
    if not newest:
        return None
    try:
        text = newest[:-1] + "+00:00" if newest.endswith("Z") else newest
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - parsed).total_seconds() / 86400, 2)


class HistoryService:
    def __init__(self) -> None:
        self._task: asyncio.Task[Any] | None = None
        self._export_task: asyncio.Task[Any] | None = None
        self._config = read_json(CONFIG_PATH)
        self._session: "aiohttp.ClientSession | None" = None

    @property
    def configured(self) -> bool:
        return config_public(self._config)["configured"]

    # -- lifecycle --------------------------------------------

    async def start(self) -> None:
        self._session = aiohttp.ClientSession()
        root = Path(EXPORT_UPLOAD_DIR)
        await asyncio.to_thread(clean_stages, root)
        if self._config.get("vin") and batches(root):
            self._schedule_exports()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        if self._export_task is not None:
            self._export_task.cancel()
        if self._session is not None:
            await self._session.close()

    # -- handlers ---------------------------------------------

    async def handle_status(self, request: "web.Request") -> "web.Response":
        vin = str(self._config.get("vin") or "")
        last_run = stage_result(LAST_RUN_PATH)
        payload: dict[str, Any] = {
            "ok": True,
            "configured": self.configured,
            "config": config_public(self._config),
            "running": self._task is not None and not self._task.done(),
            "last_run": last_run,
        }
        payload["database"] = await asyncio.to_thread(database_freshness, vin)
        if self._session is not None and self.configured:
            payload["source"] = await source_freshness(self._session, self._config, vin)
            newest_db = (
                payload["database"].get("tables", {}).get("drives", {}).get("newest")
            )
            payload["lag_days"] = {
                "database_vs_now": _lag_days(newest_db),
                "source_vs_now": _lag_days((payload.get("source") or {}).get("newest_event")),
            }
        stages = [last_run, stage_result(EXPORT_LAST_RUN)]
        payload["ok"] = bool(self.configured and not payload["database"].get("error")
                             and (payload.get("source") or {}).get("complete")
                             and all(stage.get("state") == "never_run" or stage.get("ok") is True for stage in stages))
        payload["optional_weather"] = last_run.get("optional_weather", "not_checked")
        payload["failed_batches"] = failed_batches(Path(EXPORT_UPLOAD_DIR))
        payload["ok"] = payload["ok"] and not payload["failed_batches"]
        if last_run.get("started_at"):
            payload["last_run"]["started_at"] = last_run["started_at"]
        return web.json_response(payload)

    async def handle_get_config(self, request: "web.Request") -> "web.Response":
        return web.json_response(config_public(self._config))

    async def handle_put_config(self, request: "web.Request") -> "web.Response":
        try:
            update = await request.json()
        except ValueError:
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(update, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        mode = update.get("mode")
        if mode not in (None, "supabase", "api"):
            return web.json_response({"error": "mode must be supabase or api"}, status=400)
        allowed = {
            "mode",
            "supabase_url",
            "service_key",
            "api_url",
            "api_key",
            "vin",
            "export_zip",
            "usable_battery_kwh",
            "car_name",
        }
        unknown = set(update) - allowed
        if unknown:
            return web.json_response(
                {"error": f"unknown settings: {', '.join(sorted(unknown))}"}, status=400
            )
        try:
            if "usable_battery_kwh" in update: capacity(update["usable_battery_kwh"])
        except ValueError as exc: return web.json_response({"error":str(exc)},status=400)
        for key, value in update.items():
            if value in (None, ""):
                continue
            self._config[key] = value
        write_json(CONFIG_PATH, self._config)
        _LOGGER.info("history configuration updated: %s", sorted(update))
        return web.json_response({"ok": True, "config": config_public(self._config)})

    async def handle_sync(self, request: "web.Request") -> "web.Response":
        if not self.configured:
            return web.json_response(
                {"error": "history source is not configured"}, status=409
            )
        if self._task is not None and not self._task.done():
            return web.json_response({"error": "a sync is already running"}, status=409)
        self._task = asyncio.create_task(self._run_import())
        return web.json_response({"ok": True, "started": True})

    # -- export zips ------------------------------------------

    async def handle_exports_status(self, request: "web.Request") -> "web.Response":
        imports: list[dict[str, Any]] = []
        error = None
        if DATABASE_URL:
            try:
                imports = await asyncio.to_thread(self._list_imports, request.query.get("sha256"))
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
        payload: dict[str, Any] = {
            "ok": True,
            "running": self._export_task is not None and not self._export_task.done(),
            "last_run": stage_result(EXPORT_LAST_RUN),
            "imports": imports,
            "failed_batches": failed_batches(Path(EXPORT_UPLOAD_DIR)),
        }
        payload["ok"] = not (error or payload["failed_batches"])
        if error:
            payload.update(ok=False,error="receipt lookup unavailable")
        return web.json_response(payload)

    def _list_imports(self, sha=None) -> list[dict[str, Any]]:
        from export_receipts import lookup_receipt, receipt_state
        vin=str(self._config.get("vin") or "").strip().upper()
        with psycopg.connect(DATABASE_URL,autocommit=True) as conn:
            if sha is not None:
                return [dict(sha256=sha,**lookup_receipt(conn,vin,sha))]
            if not conn.execute("SELECT to_regclass('xpengmate_export_imports')").fetchone()[0]:
                return []
            rows=conn.execute("""SELECT filename,sha256,timer_start,timer_end,samples,drives,charges,
                                  tyre_hours,imported_at,vin,to_jsonb(r)->'verification'
                                  FROM xpengmate_export_imports r WHERE upper(vin)=%s
                                  ORDER BY imported_at DESC LIMIT 100""",(vin,)).fetchall()
            return [dict(filename=name,sha256=digest,timer_start=lo,timer_end=hi,samples=n,
                         drives=d,charges=c,tyre_hours=t,imported_at=when.isoformat(),
                         **receipt_state(vin,recorded_vin,proof))
                    for name,digest,lo,hi,n,d,c,t,when,recorded_vin,proof in rows]

    async def handle_export_upload(self, request: "web.Request") -> "web.Response":
        if not self._config.get("vin"):
            return web.json_response(
                {"error": "set the VIN in the history source first"}, status=409
            )
        root = Path(EXPORT_UPLOAD_DIR)
        files, entries = [], []
        total = 0
        try:
            with stage_batch(root) as stage:
                reader = await request.multipart()
                while part := await reader.next():
                    name = part.filename
                    if not name:
                        raise ValueError("expected a named ZIP file part")
                    if (not name.lower().endswith(".zip") or len(name.encode()) > 250
                            or "/" in name or chr(92) in name or "%" in name or name.startswith(".")
                            or any(ord(c)<32 for c in name) or name in files or len(files)>=MAX_FILES):
                        raise ValueError("invalid or duplicate ZIP filename or too many files")
                    files.append(name)
                    digest = hashlib.sha256()
                    size = 0
                    with (stage/name).open("xb") as handle:
                        while chunk := await part.read_chunk(1024*1024):
                            size += len(chunk)
                            total += len(chunk)
                            if size > MAX_FILE_BYTES or total > MAX_BATCH_BYTES:
                                raise ValueError("ZIP upload exceeds the size limit")
                            handle.write(chunk)
                            digest.update(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                    await _finish_thread(validate_zip,stage/name)
                    entries.append({"name":name,"sha256":digest.hexdigest(),"size":size})
                if not files:
                    raise ValueError("no ZIP files")
                await _finish_thread(self._validate_upload_vehicle, [stage/name for name in files])
                batch = await _finish_thread(publish,root,stage,entries)
        except psycopg.Error:
            return web.json_response({"error":"could not verify destination vehicle"},status=503)
        except NameConflict as exc:
            return web.json_response({"error":str(exc)},status=409)
        except (ValueError, OSError, RuntimeError, AssertionError, *ZIP_READ_ERRORS):
            return web.json_response({"error":"invalid or incomplete ZIP batch"},status=400)
        self._schedule_exports()
        return web.json_response({"ok":True,"started":bool(batch),"files":files})

    def _validate_upload_vehicle(self, paths):
        from export_parser import validate_identity
        vin = str(self._config["vin"])
        known = [vin]
        if DATABASE_URL:
            with psycopg.connect(DATABASE_URL) as conn:
                known += [r[0] for r in conn.execute("SELECT vin FROM cars WHERE vin IS NOT NULL")]
        for path in paths:
            validate_identity(str(path),vin,known)

    def _schedule_exports(self):
        if self._export_task is None or self._export_task.done():
            self._export_task = asyncio.create_task(self._drain_exports())

    async def _drain_exports(self):
        attempted = set()
        while True:
            pending = [b for b in batches(Path(EXPORT_UPLOAD_DIR)) if b not in attempted]
            if not pending:
                break
            for batch in pending:
                attempted.add(batch)
                with claim_batch(batch) as claimed:
                    if not claimed:
                        continue
                    try:
                        paths = await asyncio.to_thread(lambda: [str(p) for p in verified_files(batch)])
                    except (OSError,ValueError,KeyError,TypeError):
                        mark_failed(batch)
                        write_json(EXPORT_LAST_RUN,{"started_at":_now(),"ok":False,"error":"published batch contents changed"})
                        continue
                    if not paths or await self._run_export_import(paths):
                        mark_done(batch)
                    else:
                        mark_failed(batch)

    async def _run_export_import(self, paths: list[str]) -> bool:
        from export_import import import_exports
        started=_now()
        write_json(EXPORT_LAST_RUN,{"started_at":started,"ok":None})
        root=Path(EXPORT_UPLOAD_DIR)
        cfg=dict(self._config)
        def run():
            return import_exports(DATABASE_URL,str(cfg.get("vin") or ""),capacity(cfg.get("usable_battery_kwh")),
                                  paths,retained=list(committed_files(root)))
        try:
            summary=await _finish_thread(run)
        except Exception:
            summary={"ok":False,"state":"failed","retry":True}
        write_json(EXPORT_LAST_RUN,{"started_at":started,"finished_at":_now(),"ok":summary["ok"],"summary":summary})
        return summary["ok"]

    async def _run_import(self):
        from history_sync import sync
        started=_now()
        write_json(LAST_RUN_PATH,{"started_at":started,"ok":None})
        outcome=await _finish_thread(sync,DATABASE_URL,dict(self._config),EXPORT_UPLOAD_DIR)
        write_json(LAST_RUN_PATH,{"started_at":started,"finished_at":_now(),**outcome})
        if outcome["ok"]:
            self._schedule_exports()  # release file claims only after checking committed receipt(s)

def _tail(path: str, limit: int) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return ""
    return data[-limit:]


async def async_main() -> int:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    service = HistoryService()
    await service.start()
    app = web.Application(client_max_size=512 * 1024 * 1024)
    app.router.add_get("/status", service.handle_status)
    app.router.add_get("/exports", service.handle_exports_status)
    app.router.add_post("/exports", service.handle_export_upload)
    app.router.add_get("/config", service.handle_get_config)
    app.router.add_put("/config", service.handle_put_config)
    app.router.add_post("/sync", service.handle_sync)

    @web.middleware
    async def auth(request: web.Request, handler: Any) -> Any:
        if TOKEN:
            header = request.headers.get("Authorization", "")
            scheme, _, value = header.partition(" ")
            if not (scheme.lower() == "bearer" and value.strip() == TOKEN):
                return web.json_response({"error": "invalid_token"}, status=401)
        return await handler(request)

    app.middlewares.append(auth)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.environ.get("HISTORY_PORT", "8100"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    _LOGGER.info("history service listening on %s", port)
    await asyncio.Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
