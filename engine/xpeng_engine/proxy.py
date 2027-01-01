"""Relay mode: serve xpengmate from an upstream Tesla-compatible provider.

xpengtoolkit 0.6.16 can act as TeslaMate's API provider itself (see its
docs/TESLAMATE.md). That is the preferred Home Assistant source: it serves
Tesla's shapes directly, from the integration's live MQTT state, with the
integration's own auth and renewal - so the engine has nothing to translate and
xpengmate keeps one stable endpoint to point at.

This module is a transparent relay: the HTTP reads and the streaming websocket
are forwarded to the upstream provider with the upstream token, while xpengmate
still authenticates locally with its own TOKEN. The token endpoint is answered
locally because TeslaMate's sign-in only needs a 200 with an access token; it
never uses that token for HTTP.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any

try:
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    aiohttp = None
    web = None

from .teslamate_mapping import normalise_charge_state

_LOGGER = logging.getLogger(__name__)

TOKEN_EXPIRES_IN_SECONDS = 3600


def checked_fix(drive):
    """Route evidence only: seconds from the fix, milliseconds from the transport.

    Do not assign a cached earlier fix to a new measurement or a new trip.
    Older providers without a source clock remain usable for non-location data.
    """
    lat,lon=drive.get("latitude"),drive.get("longitude")
    fixed,transport=drive.get("gps_as_of"),drive.get("timestamp")
    if (type(fixed) is not int or type(transport) is not int or fixed<=0
            or transport > int(time.time() * 1000) or fixed>transport//1000 or drive.get("gps_fix") is False
            or any(type(x) not in (int,float) or not math.isfinite(x) for x in (lat,lon))
            or not (-90<=lat<=90 and -180<=lon<=180)):
        return None,None,None
    return lat,lon,fixed


def stream_without_unproved_fields(value,columns):
    unavailable = {"est_lat", "est_lng", "range", "rated_range", "ideal_range"}
    parts = value.split(",")
    if len(parts) != len(columns) + 1:
        return None
    for i, column in enumerate(columns, 1):
        cell = parts[i]
        if column == "shift_state" and cell not in {"", "P", "D", "N", "R"}:
            return None
        if cell and column in {"est_lat", "est_lng"}:
            try:
                coord = float(cell)
            except ValueError:
                return None
            limit = 90 if column == "est_lat" else 180
            if not math.isfinite(coord) or abs(coord) > limit:
                return None
        if column in unavailable:
            parts[i] = ""
    return ",".join(parts) if any(parts[1:]) else None


def _retry_headers(response):
    if response.status == 429:
        value = response.headers.get("Retry-After", "").strip()
        if value.isascii() and value.isdecimal() and len(value) <= 7 and int(value) <= 4294967:
            return {"Retry-After": value}
    return {}


class ProviderProxy:
    """A Tesla-compatible façade over another Tesla-compatible provider."""

    def __init__(
        self,
        *,
        upstream_url: str,
        upstream_token: str,
        local_token: str,
        port: int,
        bind: str = "0.0.0.0",
        auth_path: str = "/oauth2/v3",
        timeout: float = 15.0,
        outside_temp: Any = None,
        asleep_after_seconds: float = 900.0,
        sleep_status: Any = None,
    ) -> None:
        self.upstream_url = upstream_url.rstrip("/")
        self._upstream_token = upstream_token
        self._local_token = local_token
        self._port = port
        self._bind = bind
        self._auth_path = auth_path
        self._timeout = timeout
        #: Optional OutsideTemperature reader: when set, its value replaces the
        #: upstream provider's climate_state.outside_temp on every read.
        self._outside_temp = outside_temp
        self._runner: Any = None
        self._site: Any = None
        self._session: "aiohttp.ClientSession | None" = None
        self._started_at = 0.0
        self.requests = 0
        self.frames = 0
        self._last_fix = {}
        self._last_error: str | None = None
        self._last_outside_temp: float | None = None
        #: Telemetry staleness as reported by the upstream provider; used to
        #: turn a parked car into "asleep" much sooner than its two-hour default.
        self._asleep_after = max(60.0, float(asleep_after_seconds))
        #: Optional SleepStatus reader: the integration's polling status is a
        #: more reliable awake/asleep signal than telemetry age.
        self._sleep_status = sleep_status
        self._upstream_data_age: float | None = None
        self._data_at: float | None = None
        self._last_frame_ms = 0.0
        self._frame_at: float | None = None
        self._upstream_state: str | None = None
        self._reported_state: str | None = None
        self._state_task: asyncio.Task[None] | None = None

    # -- lifecycle --------------------------------------------

    async def async_start(self) -> None:
        if web is None:
            raise RuntimeError("aiohttp is not available")
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._timeout)
        )
        app = web.Application()
        app.router.add_get("/healthz", self._handle_health)
        app.router.add_post(f"{self._auth_path}/token", self._handle_token)
        app.router.add_get("/api/1/products", self._forward_products)
        app.router.add_get("/api/1/vehicles/{vehicle_id}", self._forward_vehicle)
        app.router.add_get(
            "/api/1/vehicles/{vehicle_id}/vehicle_data", self._forward_vehicle_data
        )
        app.router.add_get("/streaming/", self._handle_stream)
        app.router.add_get("/streaming", self._handle_stream)
        self._state_task = asyncio.create_task(self._state_loop(), name="relay-state")
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._bind, self._port)
        await self._site.start()
        self._started_at = time.time()
        _LOGGER.info(
            "Provider relay listening on %s:%s -> %s",
            self._bind,
            self._port,
            self.upstream_url,
        )

    async def async_stop(self) -> None:
        if self._state_task is not None:
            self._state_task.cancel()
            try:
                await self._state_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._state_task = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    # -- auth ------------------------------------------------

    def _authorized(self, request: "web.Request") -> bool:
        token = self._local_token
        if not token:
            return True
        if request.path in ("/healthz", "/streaming", "/streaming/"):
            return True
        header = request.headers.get("Authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "bearer" and value.strip() == token:
            return True
        return request.query.get("token") == token

    def _subscribe_token_ok(self, token: Any) -> bool:
        if not self._local_token:
            return True
        return isinstance(token, str) and token.strip() == self._local_token

    # -- health ----------------------------------------------

    async def _handle_health(self, request: "web.Request") -> "web.Response":
        upstream: dict[str, Any] = {"url": self.upstream_url, "ok": False}
        started = time.monotonic()
        try:
            assert self._session is not None
            async with self._session.get(f"{self.upstream_url}/healthz") as response:
                upstream["status"] = response.status
                upstream["ok"] = response.status == 200
                try:
                    upstream["body"] = await response.json()
                    body = upstream["body"]
                    if not isinstance(body,dict) or body.get("ok") is False or body.get("error"):
                        upstream["ok"] = False
                except Exception:  # noqa: BLE001
                    upstream["ok"] = False
                    upstream["body"] = "invalid health response"
        except Exception as exc:  # noqa: BLE001
            upstream["error"] = str(exc)
        upstream["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
        return web.json_response(
            {
                "ok": upstream["ok"],
                "provider": "xpengmate-relay",
                "source": "provider",
                "upstream": upstream,
                "outside_temp": {
                    "entity": getattr(self._outside_temp, "entity_id", None),
                    "observed_at": getattr(self._outside_temp,"observed_at",None),
                    "kind": "configured HA weather, not a guaranteed vehicle measurement",
                    "celsius": getattr(self._outside_temp, "celsius", None),
                    "error": getattr(self._outside_temp, "last_error", None),
                },
                "uptime_seconds": round(time.time() - self._started_at, 1),
                "requests": self.requests,
                "stream_frames": self.frames,
                "last_error": self._last_error,
                "reported_state": self.reported_state(),
                "polling_status": getattr(self._sleep_status, "raw_status", None),
                "polling_asleep": getattr(self._sleep_status, "is_asleep", None),
                "data_age_seconds": self.data_age,
                "asleep_after_seconds": self._asleep_after,
            }
        )

    async def _handle_token(self, request: "web.Request") -> "web.Response":
        token = self._local_token or "relay"
        return web.json_response(
            {
                "access_token": token,
                "token_type": "Bearer",
                "expires_in": TOKEN_EXPIRES_IN_SECONDS,
                "refresh_token": token,
                "created_at": int(time.time()),
                "scope": "openid email offline_access",
            }
        )

    # -- passthrough -----------------------------------------

    async def _state_loop(self) -> None:
        """Track the upstream provider's telemetry age for the asleep decision."""
        while True:
            try:
                if self._sleep_status is not None and getattr(self._sleep_status, "enabled", False):
                    await self._sleep_status.async_get_status()
                assert self._session is not None
                async with self._session.get(f"{self.upstream_url}/healthz") as response:
                    if response.status == 200:
                        payload = await response.json()
                        body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
                        self._note_health(body)
                reported = self.reported_state()
                if reported != self._reported_state:
                    _LOGGER.info(
                        "reporting car state %s (upstream %s, data age %.0fs, threshold %.0fs)",
                        reported,
                        self._upstream_state,
                        self._upstream_data_age if self._upstream_data_age is not None else -1,
                        self._asleep_after,
                    )
                    self._reported_state = reported
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - status must not kill the relay
                self._last_error = str(exc)
                _LOGGER.debug("relay state poll failed: %s", exc)
            await asyncio.sleep(20)

    @property
    def data_age(self):
        return None if self._data_at is None else max(0., time.monotonic() - self._data_at)

    def _note_health(self, body):
        if not isinstance(body, dict) or body.get("ok") is False:
            return
        age, state = body.get("data_age_seconds"), body.get("state")
        if type(age) not in (float,int) or not math.isfinite(age) or age < 0:
            return
        if age != self._upstream_data_age:
            self._upstream_data_age = age
            # A cached provider response can arrive after a newer stream item.
            self._data_at = max(time.monotonic()-age, self._data_at or -math.inf)
        self._upstream_state = state if state in ("online","driving","charging","asleep","offline") else None

    def _note_frame(self, timestamp):
        try:
            stamp = float(timestamp)
        except (ValueError, TypeError):
            return
        age = time.time() - stamp / 1000.
        if not math.isfinite(stamp) or stamp <= self._last_frame_ms or not 0 <= age <= self._asleep_after:
            return
        self._last_frame_ms = stamp
        self._frame_at = time.monotonic()-age
        self._data_at = max(self._frame_at, self._data_at or -math.inf)

    def reported_state(self) -> str | None:
        """Silence is an observation about this relay, not a power state."""
        evidence = getattr(self._sleep_status, "confirmed", None)
        if evidence is not None:
            asleep, when = evidence
            if self._frame_at is None or when > self._frame_at:
                return "asleep" if asleep else "online"
        if self._frame_at is not None and time.monotonic()-self._frame_at <= self._asleep_after:
            return "online"
        if self.data_age is not None and self.data_age <= self._asleep_after:
            if self._upstream_state in ("online","driving","charging"):
                return "online"
            if self._upstream_state in ("offline","asleep"):
                return self._upstream_state
        return None

    async def _forward_json_with_state(
        self, path: str, query: str = ""
    ) -> "web.Response":
        """Forward a JSON read, replacing each vehicle's ``state`` with ours."""
        self.requests += 1
        url = f"{self.upstream_url}{path}"
        if query:
            url = f"{url}?{query}"
        headers = {"Authorization": f"Bearer {self._upstream_token}"}
        try:
            assert self._session is not None
            async with self._session.get(url, headers=headers) as response:
                body = await response.read()
                if response.status != 200:
                    return web.Response(
                        status=response.status,
                        body=body,
                        headers=_retry_headers(response),
                        content_type=response.content_type,
                    )
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            _LOGGER.warning("upstream %s failed: %s", path, exc)
            return web.json_response(
                {"error": "upstream_unavailable", "error_description": str(exc)},
                status=502,
            )
        try:
            payload = json.loads(body)
            state = self.reported_state()
            if isinstance(payload.get("response"), list):
                for vehicle in payload["response"]:
                    if isinstance(vehicle, dict) and state:
                        vehicle["state"] = state
            elif isinstance(payload.get("response"), dict) and state:
                payload["response"]["state"] = state
            elif isinstance(payload, dict) and state:
                payload["state"] = state
            body = json.dumps(payload).encode()
        except Exception:  # noqa: BLE001
            pass
        return web.Response(status=200, body=body, content_type="application/json")

    async def _forward(self, path: str, query: str = "") -> "web.Response":
        self.requests += 1
        url = f"{self.upstream_url}{path}"
        if query:
            url = f"{url}?{query}"
        headers = {"Authorization": f"Bearer {self._upstream_token}"}
        try:
            assert self._session is not None
            async with self._session.get(url, headers=headers) as response:
                body = await response.read()
                return web.Response(
                    status=response.status,
                    body=body,
                    headers=_retry_headers(response),
                    content_type=response.content_type,
                )
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            _LOGGER.warning("upstream %s failed: %s", path, exc)
            return web.json_response(
                {"error": "upstream_unavailable", "error_description": str(exc)},
                status=502,
            )

    async def _forward_products(self, request: "web.Request") -> "web.Response":
        if not self._authorized(request):
            return self._unauthorized()
        return await self._forward_json_with_state(
            "/api/1/products", request.query_string
        )

    async def _forward_vehicle(self, request: "web.Request") -> "web.Response":
        if not self._authorized(request):
            return self._unauthorized()
        vehicle_id = request.match_info["vehicle_id"]
        return await self._forward_json_with_state(
            f"/api/1/vehicles/{vehicle_id}", request.query_string
        )

    async def _forward_vehicle_data(self, request: "web.Request") -> "web.Response":
        if not self._authorized(request):
            return self._unauthorized()
        # Forward even when the last status was asleep: this read may be the
        # first evidence of wake. A genuine upstream 408 is passed through.
        vehicle_id = request.match_info["vehicle_id"]
        path = f"/api/1/vehicles/{vehicle_id}/vehicle_data"
        self.requests += 1
        url = f"{self.upstream_url}{path}"
        if request.query_string:
            url = f"{url}?{request.query_string}"
        headers = {"Authorization": f"Bearer {self._upstream_token}"}
        try:
            assert self._session is not None
            async with self._session.get(url, headers=headers) as response:
                body = await response.read()
                if response.status != 200:
                    return web.Response(
                        status=response.status,
                        body=body,
                        headers=_retry_headers(response),
                        content_type=response.content_type,
                    )
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            _LOGGER.warning("upstream %s failed: %s", path, exc)
            return web.json_response(
                {"error": "upstream_unavailable", "error_description": str(exc)},
                status=502,
            )
        try:
            body = await self._enrich_vehicle_data(body, vehicle_id)
        except (ValueError, TypeError, OverflowError):
            return web.json_response({"error": "invalid_vehicle_data"}, status=502)
        return web.Response(status=200, body=body, content_type="application/json")

    async def _enrich_vehicle_data(self, body: bytes, vehicle_id: str | None = None) -> bytes:
        """Reshape the upstream vehicle_data before TeslaMate sees it.

        * ``charge_state``'s integer fields are rounded: TeslaMate casts them to
          ``:integer`` and Ecto rejects a float with "is invalid", which threw
          away every sample of a live charge while the provider sent fractional
          values (6.9 kW, 233.6 V) - the charge then finished with 0.00 kWh.
        * ``climate_state.outside_temp`` is replaced by the Home Assistant
          sensor when one is configured, so positions and drive averages use it.
        * ``vehicle_state.car_version`` loses the provider's ``XOS`` prefix:
          TeslaMate records a software update whenever the version string
          changes, and "XOS 5.9.5.8909" vs "5.9.5.8909" produced two fake
          updates for one firmware.
        """
        value = None
        if self._outside_temp is not None:
            try:
                value = await self._outside_temp.async_get()
            except Exception:  # noqa: BLE001
                value = None
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("vehicle_data must be an object")
        vehicle = payload["response"] if isinstance(payload.get("response"), dict) else payload
        for block, measurement in (("drive_state","speed"),("charge_state","battery_level"),
                                   ("vehicle_state","odometer")):
            record = vehicle.get(block)
            if isinstance(record,dict) and record.get(measurement) is not None:
                self._note_frame(record.get("timestamp"))
        changed = False
        drive = vehicle.get("drive_state")
        if isinstance(drive,dict):
            stamp = drive.get("timestamp")
            if type(stamp) is int and stamp > int(time.time() * 1000):
                raise ValueError("vehicle measurement timestamp is in the future")
            lat,lon,fixed=checked_fix(drive)
            if fixed is not None and vehicle_id is not None:
                last = self._last_fix.get(vehicle_id)
                if last and (fixed < last[0] or (fixed == last[0] and (lat, lon) != last[1:])):
                    lat, lon, fixed = None, None, None
                else:
                    self._last_fix[vehicle_id] = (fixed, lat, lon)
            drive.update(latitude=lat, longitude=lon, native_latitude=lat,
                         native_longitude=lon, gps_as_of=fixed)
            changed=True
        charge = vehicle.get("charge_state")
        if isinstance(charge, dict):
            normalise_charge_state(charge)
            # The XPeng relay exposes the same prediction under several Tesla aliases.
            for field in ("battery_range", "ideal_battery_range", "charge_miles_added_ideal", "charge_miles_added_rated"):
                charge[field] = None
            estimate = charge.get("est_battery_range")
            if type(estimate) not in (float, int) or not math.isfinite(estimate) or estimate < 0:
                charge["est_battery_range"] = None
            changed = True
        if value is not None:
            climate = vehicle.get("climate_state")
            if isinstance(climate, dict):
                climate["outside_temp"] = value
                self._last_outside_temp = value
                changed = True
        state = vehicle.get("vehicle_state")
        if isinstance(state, dict):
            version = state.get("car_version")
            if isinstance(version, str):
                normalised = version.strip()
                if normalised.upper().startswith("XOS"):
                    normalised = normalised[3:].strip()
                if normalised != version:
                    state["car_version"] = normalised
                    changed = True
        return json.dumps(payload).encode() if changed else body

    def _unauthorized(self) -> "web.Response":
        return web.json_response(
            {"error": "invalid_token", "error_description": "Provider token missing or wrong"},
            status=401,
        )

    # -- streaming -------------------------------------------

    async def _handle_stream(self, request: "web.Request") -> "web.Response":
        ws_client = web.WebSocketResponse(heartbeat=25)
        await ws_client.prepare(request)
        ws_base = self.upstream_url.replace("https://", "wss://").replace(
            "http://", "ws://"
        )
        try:
            assert self._session is not None
            async with self._session.ws_connect(
                f"{ws_base}/streaming/", heartbeat=25
            ) as ws_upstream:
                subscriptions = {}
                tasks = [
                    asyncio.create_task(self._pump_client(ws_client, ws_upstream, subscriptions)),
                    asyncio.create_task(self._pump_upstream(ws_upstream, ws_client, subscriptions)),
                ]
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            _LOGGER.warning("streaming relay failed: %s", exc)
            try:
                await ws_client.close(
                    message=b"upstream streaming unavailable", code=1011
                )
            except Exception:  # noqa: BLE001
                pass
        return ws_client

    async def _pump_client(self, ws_client: Any, ws_upstream: Any, subscriptions) -> None:
        async for message in ws_client:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                payload = json.loads(message.data)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("msg_type") == "data:subscribe_oauth":
                if not self._subscribe_token_ok(payload.get("token")):
                    await ws_client.send_json(
                        {
                            "msg_type": "data:error",
                            "tag": payload.get("tag"),
                            "error_type": "client_error",
                            "value": "Can't validate token",
                        }
                    )
                    continue
                columns = payload.get("value")
                if not isinstance(columns,str):
                    continue
                subscriptions[str(payload.get("tag"))]=columns.split(",")
                payload["token"] = self._upstream_token
                await ws_upstream.send_json(payload)
                continue
            if isinstance(payload, dict) and payload.get("msg_type") == "data:unsubscribe":
                subscriptions.pop(str(payload.get("tag")), None)
            await ws_upstream.send_str(message.data)

    async def _pump_upstream(self, ws_upstream: Any, ws_client: Any, subscriptions) -> None:
        last_by_tag = {}
        async for message in ws_upstream:
            if message.type == aiohttp.WSMsgType.TEXT:
                self.frames += 1
                try:
                    payload=json.loads(message.data)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload,dict):
                    continue
                if payload.get("msg_type")=="data:update":
                    cols=subscriptions.get(str(payload.get("tag")))
                    original=payload.get("value")
                    if cols is None or not isinstance(original,str):
                        continue
                    tag = str(payload.get("tag"))
                    try:
                        stamp = int(payload["value"].split(",", 1)[0])
                    except ValueError:
                        continue
                    if not last_by_tag.get(tag, 0) < stamp <= int(time.time() * 1000):
                        continue
                    value=stream_without_unproved_fields(payload["value"],cols)
                    if value is None:
                        continue
                    last_by_tag[tag] = stamp
                    if value.partition(",")[2].strip(", "):
                        self._note_frame(stamp)
                    payload["value"]=value
                    await ws_client.send_json(payload)
                else:
                    await ws_client.send_str(message.data)
            elif message.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
            ):
                break
