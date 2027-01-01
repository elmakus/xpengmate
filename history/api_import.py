"""Import an account's full XPENG history from EVConduit's data API.

Uses the versioned, cursor-paged surface at ``/api/v1/xpeng`` (see EVConduit's
``docs/xpeng-data-api.md``): trips, charging sessions, GPS positions, hourly
tyre pressures, charge curves and online/asleep state spans. Every collection is
paged to the end, so this is a real backfill by API key and no database access or
manual export download is required.

Rows are written through the same ``Store`` as the Supabase importer, so the
TeslaMate rows are identical in shape and the natural-key bookkeeping is shared.
"""

from __future__ import annotations

from capacity import capacity

import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any

from history_writer import writer
from import_history import Store, apply_snapshot, configured_vin, naive_utc, validated_rows, validate_session_curves
from xpeng_api import ApiError, XpengDataApi, build_curve

_LOGGER = logging.getLogger("xpengmate.history.api")


def state_intervals(spans: list[dict[str, Any]]) -> list[tuple[datetime, datetime, str]]:
    intervals: list[tuple[datetime, datetime, str]] = []
    for span in spans:
        start = naive_utc(span.get("started_at"))
        end = naive_utc(span.get("ended_at"))
        state = str(span.get("state") or "").strip().lower()
        if start is None or end is None or end <= start:
            continue
        if state not in ("online", "asleep", "offline"):
            continue
        intervals.append((start, end, state))
    return intervals


def attach_curves(sessions, curves):
    by_id = {}
    for session in sessions:
        ident = session.get("id")
        if ident is not None:
            key = (str(session.get("vin")).upper(), str(ident))
            if key in by_id:
                raise ValueError("duplicate charge session identity")
            by_id[key] = session
    for curve in curves:
        key = (str(curve.get("vin")).upper(), str(curve.get("id")))
        session = by_id.get(key)
        if session is None or curve.get("id") is None:
            raise ValueError("charge curve has no matching session")
        for field in ("started_at", "ended_at"):
            if curve.get(field) is not None and naive_utc(curve[field]) != naive_utc(session.get(field)):
                raise ValueError("charge curve clock disagrees with its session")
        raw = build_curve(curve)
        if raw is not None:
            if session.get("curve") is not None and session["curve"] != raw:
                raise ValueError("conflicting charge curves for the same session")
            session["curve"] = raw


def run(*, conn=None, env=None) -> int:
    env = os.environ if env is None else env
    dsn = env.get("XPENGMATE_DATABASE_URL", "")
    if not dsn:
        return 2
    vin = configured_vin(env.get("XPENG_VIN", ""))
    with writer(dsn,conn) as locked:
        return _run(locked,env,vin)


def _run(locked, env, vin) -> int:
    dsn = env.get("XPENGMATE_DATABASE_URL", "")
    base_url = env.get("EVCONDUIT_API_URL", "")
    api_key = env.get("EVCONDUIT_API_KEY", "")
    if not dsn or not vin or not base_url or not api_key:
        print(
            "XPENGMATE_DATABASE_URL, XPENG_VIN, EVCONDUIT_API_URL and "
            "EVCONDUIT_API_KEY are required",
            file=sys.stderr,
        )
        return 2

    client = XpengDataApi(base_url, api_key)
    try:
        trips = validated_rows(client.trips(vin=vin), vin, "trips")
        sessions = validated_rows(client.charging_sessions(vin=vin), vin, "sessions")
        positions = validated_rows(client.positions(vin=vin), vin, "positions")
        tyres = validated_rows(client.tyre_pressures(vin=vin), vin, "tyres")
        curves = validated_rows(client.charge_curves(vin=vin), vin, "curves")
        spans = validated_rows(client.state_spans(vin=vin), vin, "spans")
        session_ids = {str(s["id"]) for s in sessions if s.get("id") is not None}
        if any(str(c["id"]) not in session_ids for c in curves):
            raise ValueError("orphan charge curve")
    except (ApiError, ValueError) as exc:
        _LOGGER.error("EVConduit data API failed: %s", exc)
        return 1
    _LOGGER.info(
        "EVConduit data API: %d trips, %d charges, %d positions, %d tyre hours, "
        "%d curves, %d state spans (%d requests)",
        len(trips),
        len(sessions),
        len(positions),
        len(tyres),
        len(curves),
        len(spans),
        client.requests,
    )

    try:
        attach_curves(sessions, curves)
        validate_session_curves(sessions)
    except ValueError as exc:
        _LOGGER.error("Invalid EVConduit charge curve: %s", exc)
        return 1

    store = Store(dsn, vin, capacity(env.get("XPENG_USABLE_BATTERY_KWH")),conn=locked)
    try:
        apply_snapshot(store, "api", trips, sessions, positions, tyres, state_intervals(spans))
    finally:
        store.close()
    _LOGGER.info("EVConduit data API import complete")
    return 0


def main() -> int:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
