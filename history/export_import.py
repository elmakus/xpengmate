"""Import XPENG data-export zips into the xpengmate database.

The zips are rolling 30-day windows, so importing several of them describes the
same drives and charges more than once. This command:

1. parses one chronologically ordered stream across all selected exports, so
   duplicated intervals are integrated only once;
2. inserts only what is genuinely new: a record that overlaps an existing drive
   or charging session from any source (live logger, EVConduit, a previous
   export) is skipped, because those sources carry richer data - GPS in
   particular - and re-inserting would duplicate history;
3. attaches the export's SoC/odometer/range to existing GPS positions and the
   hourly tyre pressures to the nearest position;
4. records each imported file by content hash, so re-uploading the same file is
   a no-op and the settings page can list what has been imported.

Deliberately absent: positions. The export has no coordinates, and inventing
them is worse than leaving the maps empty.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from decimal import Decimal

import psycopg

import export_enrich
from export_parser import Charge, ExportData, MergedExport, Drive, parse_for_import, validate_destinations
from import_history import Store, naive_utc

_LOGGER = logging.getLogger("xpengmate.export_import")

from export_parser import MAX_STEP_SECONDS, DRIVE_SPEED_FLOOR_KMH, CHARGE_POWER_FLOOR_KW
POSITION_LINK_TOLERANCE_HOURS = 6
MIN_STATE_SECONDS = 60


SCHEMA = """
CREATE TABLE IF NOT EXISTS xpengmate_export_imports (
    filename     text        PRIMARY KEY,
    sha256       text        NOT NULL UNIQUE,
    vin          text        NOT NULL DEFAULT '',
    filesize     bigint,
    timer_start  bigint,
    timer_end    bigint,
    samples      integer,
    drives       integer,
    charges      integer,
    tyre_hours   integer,
    imported_at  timestamptz NOT NULL DEFAULT now()
)
"""


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def _fuller_proof(event, samples, drive, anchors, old):
    """Require every independent live reading to agree with continuous raw measurements."""
    if (len(anchors)<2 or any(v is None for _,v in anchors) or
            anchors[0][0]>=anchors[-1][0] or any(x is None for x in old)):
        return None
    if drive and (all(Decimal(str(value))%1==0 for _,value in anchors)
                  or abs(Decimal(str(old[1]))-Decimal(str(old[0]))-Decimal(str(old[2])))>Decimal("0.001")):
        return None
    anchor_values={}
    for d,value in anchors:
        timestamp=d.replace(tzinfo=dt.timezone.utc).timestamp()
        value=Decimal(str(value))
        if anchor_values.setdefault(timestamp,value)!=value:
            return None
    if (anchor_values[min(anchor_values)],anchor_values[max(anchor_values)]) != tuple(Decimal(str(v)) for v in old[:2]):
        return None
    traveled=Decimal(0)
    matched=set()
    previous=first=last=before=after=None
    seen_start=seen_end=False
    trigger, measured = ("speed","odometer") if drive else ("charge_power","soc")
    floor = DRIVE_SPEED_FLOOR_KMH if drive else CHARGE_POWER_FLOOR_KW
    for t,row in samples(event.start-MAX_STEP_SECONDS,event.end+MAX_STEP_SECONDS):
        if trigger in row.get("_conflicts",()) or measured in row.get("_conflicts",()):
            return None
        power=row.get(trigger)
        if power is None:
            continue
        if not 0<=power<(255 if drive else 650):
            return None
        if t<event.start:
            before=(t,power<=floor)
            continue
        if t>event.end:
            after=(t,power<=floor)
            break
        value=row.get(measured)
        if power<=floor or value is None or not (0<=value<=(2_000_000 if drive else 100)):
            return None
        value=Decimal(str(value))
        if (previous is not None and not 0<t-previous<=MAX_STEP_SECONDS) or (last is not None and value<last):
            return None
        if first is None and t != event.start:
            return None
        if drive and previous is not None:
            traveled += Decimal(str(power))*Decimal(str(t-previous))/3600
            # A whole-km display can quantize its two endpoints by up to one km;
            # it cannot explain cumulative movement inconsistent with observed speed.
            if abs((value-first)-traveled)>1:
                return None
        previous=t
        if t==event.start:
            first=value; seen_start=True
        if t==event.end:
            seen_end=True
        last=value
        if t in anchor_values:
            if value!=anchor_values[t]:
                return None
            matched.add(t)
    if (not before or not before[1] or not after or not after[1] or not seen_start or not seen_end
            or matched!=anchor_values.keys() or last<=first):
        return None
    return first,last


class Importer:
    def __init__(self, dsn: str, vin: str, usable_kwh: float) -> None:
        self.store = Store(dsn, vin, usable_kwh)
        self.conn = self.store.conn
        self.imports: list[dict[str, Any]] = []
        self.added_drives = 0
        self.skipped_drives = 0
        self.held_overlaps = {}
        self.merged_drives = 0
        self.merged_charges = 0
        self._last_drive_id = 0
        self._last_charge_id = 0
        self.added_charges = 0
        self.skipped_charges = 0
        self.added_states = 0
        self.skipped_states = 0
        self.tyre_updates = 0
        self.enriched = 0

    # -- schema / bookkeeping ---------------------------------

    def prepare(self) -> None:
        self.store.prepare()
        with self.conn.cursor() as cur:
            cur.execute(SCHEMA)
        self.conn.commit()

    def seen(self, sha256: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM xpengmate_export_imports WHERE sha256 = %s", (sha256,)
            )
            return cur.fetchone() is not None

    def record_file(self, data: ExportData, sha256: str, size: int) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO xpengmate_export_imports
                    (filename, sha256, vin, filesize, timer_start, timer_end,
                     samples, drives, charges, tyre_hours)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (filename) DO UPDATE SET
                    sha256 = EXCLUDED.sha256,
                    vin = EXCLUDED.vin,
                    filesize = EXCLUDED.filesize,
                    timer_start = EXCLUDED.timer_start,
                    timer_end = EXCLUDED.timer_end,
                    samples = EXCLUDED.samples,
                    drives = EXCLUDED.drives,
                    charges = EXCLUDED.charges,
                    tyre_hours = EXCLUDED.tyre_hours,
                    imported_at = now()
                """,
                (
                    Path(data.path).name,
                    sha256,
                    data.vin or self.store.vin,
                    size,
                    data.timer_start,
                    data.timer_end,
                    data.samples,
                    len(data.drives),
                    len(data.charges),
                    len(data.tyres),
                ),
            )
        self.conn.commit()
        self.imports.append(
            {
                "filename": Path(data.path).name,
                "vin": data.vin,
                "timer_start": data.timer_start,
                "timer_end": data.timer_end,
                "samples": data.samples,
                "drives": len(data.drives),
                "charges": len(data.charges),
                "tyre_hours": len(data.tyres),
            }
        )

    # -- existing coverage ------------------------------------

    def existing_windows(self, table: str, start_column: str = "start_date") -> list[tuple[int, int, int]]:
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id,
                       extract(epoch FROM {start_column})::bigint,
                       COALESCE(extract(epoch FROM end_date)::bigint, extract(epoch FROM {start_column})::bigint)
                FROM {table}
                WHERE car_id = %s
                """,
                (self.store.car_id,),
            )
            return [(int(row[0]), int(row[1]), int(row[2])) for row in cur.fetchall()]

    def tracked_export_ids(self, kind: str) -> dict[int, str]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT target_id, source_key FROM xpengmate_import WHERE kind = %s",
                (kind,),
            )
            return {int(row[0]): row[1] for row in cur.fetchall() if row[0] is not None}

    # -- drives -----------------------------------------------

    def import_drives(self, drives, samples):
        for event in drives:
            self._reconcile(event, samples, drive=True)

    def _overlap_rows(self, drive, start, end, *, lock=False):
        # Only these two internal table names/field sets are permitted.
        table = "drives" if drive else "charging_processes"
        fields = "start_km,end_km,distance" if drive else "start_battery_level,end_battery_level"
        return self.conn.execute(f"""
            SELECT id,start_date,end_date,{fields} FROM {table}
            WHERE car_id=%s AND start_date < %s AND
              (end_date IS NULL OR end_date > %s OR (start_date=end_date AND start_date >= %s))
            ORDER BY start_date,id
            """ + (" FOR UPDATE" if lock else ""), (self.store.car_id,end,start,start)).fetchall()

    def _anchors(self, drive, id, start, end, *, lock=False):
        if drive:
            # Enrichment cannot turn an archive reading into independent live evidence.
            # Older receipts did not distinguish original from imputed odometers.
            query = """SELECT date,odometer FROM positions p WHERE drive_id=%s AND car_id=%s
                       AND odometer IS NOT NULL AND date BETWEEN %s AND %s
                       AND NOT EXISTS (SELECT 1 FROM xpengmate_import m WHERE m.target_id=p.id
                           AND m.kind IN ('export-derived-odometer','position'))
                       AND NOT EXISTS (SELECT 1 FROM xpengmate_export_imports r
                           WHERE upper(r.vin) IN ('',%s)
                           AND extract(epoch FROM p.date) BETWEEN r.timer_start AND r.timer_end
                           AND to_jsonb(r)->'verification'->>'odometer_provenance' IS DISTINCT FROM 'tracked')"""
            args = (id, self.store.car_id, start, end, self.store.vin.upper())
        else:
            query = ("SELECT date,battery_level FROM charges WHERE charging_process_id=%s "
                     "AND battery_level IS NOT NULL AND charger_power>0 AND date BETWEEN %s AND %s")
            args = (id, start, end)
        return self.conn.execute(query+" ORDER BY date,id"+(" FOR SHARE" if lock else ""),args).fetchall()

    def _reconcile(self, event, samples, *, drive):
        start,end = (dt.datetime.fromtimestamp(t,dt.timezone.utc).replace(tzinfo=None) for t in (event.start,event.end))
        if end<=start:
            raise ValueError("empty export motion/charging interval")
        rows = self._overlap_rows(drive,start,end)
        candidate = rows[0] if len(rows)==1 else None
        proof = anchors = None
        if candidate:
            id,lo,hi,*old=candidate
            if hi and start<=lo<hi<=end and (start<lo or hi<end):
                anchors=self._anchors(drive,id,lo,hi)
                proof=_fuller_proof(event,samples,drive,anchors,old)
        # Re-read after locking. Native writers do not take our importer advisory
        # lock. The car row also serializes FK inserts during this short update.
        self.conn.execute("SELECT id FROM cars WHERE id=%s FOR UPDATE",(self.store.car_id,))
        locked=self._overlap_rows(drive,start,end,lock=True)
        if not locked and not rows:
            return self._insert_drive(event) if drive else self._insert_charge(event)
        if (proof and locked==rows and anchors==self._anchors(drive,id,lo,hi,lock=True)):
            if drive:
                a,b=proof
                self.conn.execute("""UPDATE drives SET start_date=%s,end_date=%s,start_km=%s,end_km=%s,
                    distance=%s,duration_min=%s WHERE id=%s AND car_id=%s""",
                    (start,end,a,b,b-a,round(event.duration_seconds/60),id,self.store.car_id))
                self.merged_drives+=1
            else:
                # Billed energy, price (including zero), addresses and links are untouched.
                self.conn.execute("""UPDATE charging_processes SET start_date=%s,end_date=%s,
                    duration_min=%s,start_battery_level=%s,end_battery_level=%s WHERE id=%s AND car_id=%s""",
                    (start,end,round(event.duration_seconds/60),*proof,id,self.store.car_id))
                self.merged_charges+=1
            key=json.dumps([self.store.car_id,id,lo.isoformat(),hi.isoformat(),event.start,event.end,
                            list(map(str,old)),list(map(str,proof))],separators=(",",":"))
            self.store.remember("export-drive-summary" if drive else "export-charge-summary",key,id)
        else:
            if drive:
                self.skipped_drives+=1
            else:
                self.skipped_charges+=1
            if len(locked)!=1 or not candidate or candidate[2] is None:
                why="competing_or_open"
            elif not (candidate[1]<=start and end<=candidate[2]):
                why="unproved_containment"
            elif start==candidate[1] and end==candidate[2] and drive and (
                    candidate[3] is not None and event.odometer_start is not None and
                    Decimal(str(candidate[3]))!=Decimal(str(event.odometer_start)) or
                    candidate[4] is not None and event.odometer_end is not None and
                    Decimal(str(candidate[4]))!=Decimal(str(event.odometer_end)) or
                    candidate[5] is not None and event.distance_km is not None and
                    abs(Decimal(str(candidate[5]))-Decimal(str(event.distance_km)))>1):
                why="equal_window_conflicting_odometer"
            elif start==candidate[1] and end==candidate[2] and not drive and (
                    candidate[3] is not None and event.soc_start is not None and candidate[3]!=event.soc_start
                    or candidate[4] is not None and event.soc_end is not None and candidate[4]!=event.soc_end):
                why="equal_window_conflicting_soc"
            else:
                why=None  # equal/shorter evidence does not downgrade the existing record
            if why:
                self.held_overlaps[why]=self.held_overlaps.get(why,0)+1
        self.conn.commit()

    def _insert_drive(self, drive: Drive) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO drives
                    (start_date, end_date, distance, duration_min, start_km, end_km,
                     speed_max, power_max, power_min, outside_temp_avg, inside_temp_avg,
                     start_ideal_range_km, end_ideal_range_km, start_rated_range_km,
                     end_rated_range_km, ascent, descent, car_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
                """,
                (
                    dt.datetime.fromtimestamp(drive.start, dt.timezone.utc).replace(tzinfo=None),
                    dt.datetime.fromtimestamp(drive.end, dt.timezone.utc).replace(tzinfo=None),
                    round(drive.distance_km, 2),
                    round(drive.duration_seconds / 60),
                    drive.odometer_start,
                    drive.odometer_end,
                    int(round(drive.speed_max)) if drive.speed_max is not None else None,
                    int(round(drive.power_max)) if drive.power_max is not None else None,
                    int(round(drive.power_min)) if drive.power_min is not None else None,
                    None,
                    None,
                    drive.range_start,
                    drive.range_end,
                    drive.range_start,
                    drive.range_end,
                    None,
                    None,
                    self.store.car_id,
                ),
            )
            drive_id = int(cur.fetchone()[0])
            self.store.remember("export-drive", drive.key(), drive_id)
            self._last_drive_id = drive_id
        self.conn.commit()
        self.added_drives += 1

    # -- charges ----------------------------------------------

    def import_charges(self, charges, samples):
        for event in charges:
            self._reconcile(event, samples, drive=False)

    def _nearest_position(self, start_epoch: int) -> int | None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT id FROM positions
                WHERE car_id = %s
                  AND date BETWEEN to_timestamp(%s) - interval '%s hours'
                               AND to_timestamp(%s) + interval '%s hours'
                ORDER BY abs(extract(epoch FROM date) - %s)
                LIMIT 1
                """,
                (
                    self.store.car_id,
                    start_epoch,
                    POSITION_LINK_TOLERANCE_HOURS,
                    start_epoch,
                    POSITION_LINK_TOLERANCE_HOURS,
                    start_epoch,
                ),
            )
            row = cur.fetchone()
            return int(row[0]) if row else None

    def _insert_charge(self, charge: Charge) -> None:
        position_id = self._nearest_position(charge.start)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO charging_processes
                    (start_date, end_date, charge_energy_added, charge_energy_used,
                     start_battery_level, end_battery_level, duration_min,
                     outside_temp_avg, car_id, position_id, address_id,
                     start_ideal_range_km, end_ideal_range_km,
                     start_rated_range_km, end_rated_range_km, geofence_id, cost)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
                """,
                (
                    dt.datetime.fromtimestamp(charge.start, dt.timezone.utc).replace(tzinfo=None),
                    dt.datetime.fromtimestamp(charge.end, dt.timezone.utc).replace(tzinfo=None),
                    charge.full_pack_kwh,
                    charge.full_input_kwh,
                    charge.soc_start,
                    charge.soc_end,
                    round(charge.duration_seconds / 60),
                    None,
                    self.store.car_id,
                    position_id,
                    None,
                    charge.range_start,
                    charge.range_end,
                    charge.range_start,
                    charge.range_end,
                    None,
                    None,
                ),
            )
            charge_id = int(cur.fetchone()[0])
            cur.execute("""
                INSERT INTO xpengmate_export_charge_coverage
                    (charging_process_id,duration_s,input_s,pack_s,input_observed_kwh,pack_observed_kwh)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT(charging_process_id) DO UPDATE SET
                    duration_s=excluded.duration_s,input_s=excluded.input_s,pack_s=excluded.pack_s,
                    input_observed_kwh=excluded.input_observed_kwh,pack_observed_kwh=excluded.pack_observed_kwh
                """, (charge_id, charge.duration_seconds, charge.input_seconds, charge.pack_seconds,
                      charge.energy_input_kwh, charge.energy_dc_kwh))
            self._insert_charge_sample(cur, charge_id, charge)
            self.store.remember("export-charge", charge.key(), charge_id)
            self._last_charge_id = charge_id
        self.conn.commit()
        self.added_charges += 1

    def _insert_charge_sample(self, cur, charge_id: int, charge: Charge) -> None:
        """Record only quantities established by the export; port power is not a connector type."""
        if charge.full_pack_kwh is None or charge.full_input_kwh is None or charge.range_end is None:
            _LOGGER.info("Leaving summary without a sample: required pack energy or range unavailable")
            return
        cur.execute(
            """
            INSERT INTO charges
                (date, battery_level, usable_battery_level, charge_energy_added,
                 charger_power, charger_phases, fast_charger_present,
                 ideal_battery_range_km, rated_battery_range_km, charging_process_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                dt.datetime.fromtimestamp(charge.end, dt.timezone.utc).replace(tzinfo=None),
                charge.soc_end,
                charge.soc_end,
                charge.energy_dc_kwh,
                int(round(charge.mean_power_kw)),
                None,
                None,
                charge.range_end,
                charge.range_end,
                charge_id,
            ),
        )

    # -- states -----------------------------------------------

    def import_states(self, online: list[tuple[int, int]], sleeping_gap: int = 300) -> None:
        existing = self.existing_windows("states")
        proposed: list[tuple[str, int, int]] = []
        for index, (start, end) in enumerate(online):
            if end - start >= MIN_STATE_SECONDS:
                proposed.append(("online", start, end))
            if index + 1 < len(online):
                next_start = online[index + 1][0]
                if next_start - end >= sleeping_gap:
                    proposed.append(("asleep", end, next_start))
        for state, start, end in proposed:
            # Export spans abut each other; a shared boundary is not overlap.
            if any(start < existing_end and end > existing_start for _id, existing_start, existing_end in existing):
                self.skipped_states += 1
                continue
            with self.conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO states (state, start_date, end_date, car_id)
                    VALUES (%s,%s,%s,%s) RETURNING id
                    """,
                    (
                        state,
                        dt.datetime.fromtimestamp(start, dt.timezone.utc).replace(tzinfo=None),
                        dt.datetime.fromtimestamp(end, dt.timezone.utc).replace(tzinfo=None),
                        self.store.car_id,
                    ),
                )
                state_id = int(cur.fetchone()[0])
                self.store.remember("export-state", f"export-state:{state}:{start}", state_id)
            self.conn.commit()
            existing.append((state_id, start, end))
            self.added_states += 1

    # -- tyres + enrichment -----------------------------------

    def import_tyres(self, tyres: dict[int, tuple]) -> None:
        rows = []
        for hour, values in sorted(tyres.items()):
            if not any(value is not None for value in values):
                continue
            rows.append((hour * 3600, *values))
        if not rows:
            return
        with self.conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS xpengmate_export_tyres")
            cur.execute(
                """
                CREATE TEMP TABLE xpengmate_export_tyres (
                    recorded_at bigint PRIMARY KEY,
                    fl numeric, fr numeric, rl numeric, rr numeric
                )
                """
            )
            cur.executemany(
                "INSERT INTO xpengmate_export_tyres VALUES (%s,%s,%s,%s,%s)", rows
            )
            cur.execute(
                """
                UPDATE positions p SET
                    tpms_pressure_fl = COALESCE(p.tpms_pressure_fl, (
                        SELECT t.fl FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1)),
                    tpms_pressure_fr = COALESCE(p.tpms_pressure_fr, (
                        SELECT t.fr FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1)),
                    tpms_pressure_rl = COALESCE(p.tpms_pressure_rl, (
                        SELECT t.rl FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1)),
                    tpms_pressure_rr = COALESCE(p.tpms_pressure_rr, (
                        SELECT t.rr FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1))
                WHERE p.car_id = %s
                """,
                (self.store.car_id,),
            )
            self.tyre_updates = cur.rowcount
        self.conn.commit()

    def enrich_from(self, paths: list[str]) -> None:
        for path in paths:
            try:
                self.enriched += export_enrich.enrich(self.store, path)
            except Exception:  # noqa: BLE001 - enrichment is additive
                _LOGGER.warning("could not enrich from %s", path, exc_info=True)

    # -- finish -----------------------------------------------

    def summary(self) -> dict[str, Any]:
        return {
            "held_overlaps": self.held_overlaps,
            "added_drives": self.added_drives,
            "skipped_drives": self.skipped_drives,
            "merged_drives": self.merged_drives,
            "added_charges": self.added_charges,
            "skipped_charges": self.skipped_charges,
            "added_states": self.added_states,
            "skipped_states": self.skipped_states,
            "tyre_positions": self.tyre_updates,
            "enriched_positions": self.enriched,
            "files": self.imports,
        }


def import_exports(dsn: str, vin: str, usable_kwh: float, paths: list[str]) -> dict[str, Any]:
    importer = Importer(dsn, vin, usable_kwh)
    try:
        validate_destinations(importer.conn, paths, vin)
        importer.prepare()
        fresh: list[str] = []
        for path in paths:
            sha = file_sha256(path)
            if importer.seen(sha):
                _LOGGER.info("%s was already imported (sha %s); skipping", Path(path).name, sha[:12])
                continue
            fresh.append(path)
        if not fresh:
            return {"ok": True, "duplicates": len(paths), **importer.summary()}

        with parse_for_import(fresh, verified_vin=vin.strip().upper()) as (merged, samples):
            if any(not float(t).is_integer() for f in merged.files
                   for t in (f.timer_start,f.timer_end) if t is not None):
                raise ValueError("fractional archive coverage cannot fit the receipt schema")
            importer.import_drives(merged.drives, samples)
            importer.import_charges(merged.charges, samples)
        importer.import_states(merged.online)
        importer.import_tyres(merged.tyres)
        importer.enrich_from(fresh)
        # Recorded only after the rows landed, so a failed import can be retried.
        for path in fresh:
            data = next(item for item in merged.files if item.path == path)
            importer.record_file(data, file_sha256(path), os.path.getsize(path))
        summary = importer.summary()
        summary.update(
            {
                "ok": True,
                "duplicates": len(paths) - len(fresh),
                "files_imported": len(fresh),
                "vin": merged.vin or vin,
            }
        )
        _LOGGER.info("export import complete: %s", json.dumps(summary, default=str)[:800])
        return summary
    finally:
        importer.store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zips", nargs="*", help="export zip paths")
    parser.add_argument("--database-url", default=os.environ.get("XPENGMATE_DATABASE_URL", ""))
    parser.add_argument("--vin", default=os.environ.get("XPENG_VIN", ""))
    parser.add_argument(
        "--usable-kwh", default=os.environ.get("XPENG_USABLE_BATTERY_KWH", "87.5")
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    paths = args.zips or [
        item
        for item in os.environ.get("XPENG_EXPORT_ZIPS", "").split(os.pathsep)
        if item
    ]
    if not paths:
        print("no export zips given", file=sys.stderr)
        return 2
    if not args.database_url or not args.vin:
        print("XPENGMATE_DATABASE_URL and XPENG_VIN are required", file=sys.stderr)
        return 2
    summary = import_exports(
        args.database_url, args.vin, float(args.usable_kwh), paths
    )
    print(json.dumps(summary, indent=2, default=str))
    # A single line the service can find unambiguously in the log stream.
    print("EXPORT_IMPORT_SUMMARY " + json.dumps(summary, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
