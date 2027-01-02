"""Fill battery state onto imported positions from an XPENG data export.

EVConduit's GPS logger records where the car was, not how full the battery was.
XPENG's own GDPR export is the mirror image: it has 1 Hz SoC, odometer and range
for every second of a 30-day window, but no coordinates at all. Joining the two
by timestamp gives TeslaMate positions that carry both - which is what the
Battery Health, Charge Level and efficiency dashboards read.

The join is exact-second, with a 5 s tolerance for clock skew, and nothing is
interpolated across a gap: a position with no export sample within tolerance is
left with its battery fields NULL, exactly as it was imported.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from export_parser import MAX_STEP_SECONDS, _ordered, _stage

_LOGGER = logging.getLogger("xpengmate.export")

#: Sentinel values documented in the export field reference. They arrive on the
#: whole row at once, so every consumer must filter them, not clamp them.
SOC_SENTINEL = 255
RANGE_SENTINEL = 1600.0
ODOMETER_MAX = 2_000_000.0

#: How far a position may be from the export sample it borrows.
TOLERANCE_SECONDS = 5


def _clean(sample: dict) -> tuple[int | None, float | None, float | None]:
    soc = sample.get("soc")
    if soc is not None and (soc < 0 or soc > 100):
        soc = None
    odometer = sample.get("odometer")
    if odometer is not None and (odometer < 0 or odometer > ODOMETER_MAX):
        odometer = None
    range_km = sample.get("range")
    if range_km is not None and (range_km <= 0 or range_km > RANGE_SENTINEL):
        range_km = None
    return (
        int(round(soc)) if soc is not None else None,
        odometer,
        round(range_km, 2) if range_km is not None else None,
    )


def resolve_zip(path: str) -> str:
    """Accept a zip file or a directory holding export zips (newest wins).

    The export filenames change with every download, so pointing an env var at
    the directory is what keeps a scheduled sync from needing an edit each time.
    """
    candidate = Path(path)
    if candidate.is_file():
        return str(candidate)
    if candidate.is_dir():
        from export_inbox import committed_files
        zips = sorted(
            committed_files(candidate), key=lambda item: item.stat().st_mtime, reverse=True
        )
        if zips:
            return str(zips[0])
    raise FileNotFoundError(f"no export zip at {path}")


def _nearest(db, timestamp, low, high, vin):
    best = [None, None, None]
    distance = [float("inf")] * 3
    left = right = None
    for sec, row in _ordered(db, bounds=(low, high)):
        if row.get("vin") != vin:
            continue
        tick = round(sec * 1_000_000)
        if tick <= timestamp:
            left = tick
        if tick >= timestamp and right is None:
            right = tick
        delta = abs(tick - timestamp)
        for index, (field, value) in enumerate(zip(("soc","odometer","range"), _clean(row))):
            if delta == 0 and field in row.get("_conflicts", ()):
                best[index], distance[index] = None, 0
                continue
            if value is None:
                continue
            if delta < distance[index]:
                best[index], distance[index] = value, delta
            elif delta == distance[index] and value != best[index]:
                best[index] = None
    # Do not extrapolate beyond observations or across a recording gap.
    if left is None or right is None or right - left > MAX_STEP_SECONDS * 1_000_000:
        return (None, None, None)
    return tuple(best)


def enrich(store: Any, paths: str | list[str], *, verified_vin=None, staged_index=None) -> int:
    """Only fill missing position fields; a sparse route cannot repair a drive summary."""
    files = [resolve_zip(paths)] if isinstance(paths, str) else paths
    matched = 0
    # Reuse staging only for the already validated frozen group.
    if staged_index is not None and verified_vin is None:
        raise ValueError("unverified staged index")
    if verified_vin is None:
        from export_parser import validate_destinations
        validate_destinations(store.conn,files,store.vin)
        verified_vin=store.vin.upper()
    elif verified_vin != store.vin.upper():
        raise ValueError("destination vehicle mismatch")
    with (nullcontext(staged_index) if staged_index is not None else _stage(files,verified_vin=verified_vin)) as db:
        first, last = db.execute("SELECT min(t),max(t) FROM samples").fetchone()
        if first is None:
            return 0
        with store.conn.cursor(name="export_positions") as points, store.conn.cursor() as writer:
            points.execute("""
                SELECT p.id,(extract(epoch FROM p.date)*1000000)::bigint,
                    (extract(epoch FROM d.start_date)*1000000)::bigint,
                    (extract(epoch FROM d.end_date)*1000000)::bigint,
                    p.battery_level,p.odometer,p.est_battery_range_km
                FROM positions p LEFT JOIN drives d ON d.id=p.drive_id AND d.car_id=p.car_id
                WHERE p.car_id=%s
                  AND p.date BETWEEN (to_timestamp(%s) AT TIME ZONE 'UTC')
                                 AND (to_timestamp(%s) AT TIME ZONE 'UTC')
                  AND (p.battery_level IS NULL OR p.odometer IS NULL OR p.est_battery_range_km IS NULL)
                ORDER BY p.date,p.id""", (store.car_id,first / 1e6,last / 1e6))
            for ident, tick, start, end, *old in points:
                window = TOLERANCE_SECONDS * 1_000_000
                values = _nearest(db, tick, max(tick-window, start if start is not None else first),
                                  min(tick+window, end if end is not None else last), store.vin.upper())
                if not any(val is not None and prev is None for val,prev in zip(values,old)):
                    continue
                writer.execute("""
                    UPDATE positions SET battery_level=coalesce(battery_level,%s),
                        odometer=coalesce(odometer,%s), est_battery_range_km=coalesce(est_battery_range_km,%s)
                    WHERE id=%s AND car_id=%s AND odometer IS NOT DISTINCT FROM %s""", (*values, ident, store.car_id, old[1]))
                matched += writer.rowcount
                if writer.rowcount and old[1] is None and values[1] is not None:
                    writer.execute("""INSERT INTO xpengmate_import(kind,source_key,target_id)
                        VALUES ('export-derived-odometer',%s,%s) ON CONFLICT(kind,source_key) DO NOTHING""",
                        (f"{store.vin.upper()}:{ident}",ident))
    store.checkpoint()
    return matched
