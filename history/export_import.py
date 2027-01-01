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
import csv
import sqlite3
import datetime as dt
import hashlib
import json
import logging
import os
import sys
import tempfile
import zipfile
from export_receipts import ATTEMPTS, note_attempt, STAGES, GroupHeld, alias, lookup_receipt, overlapping_groups
from pathlib import Path
from typing import Any

from export_inbox import MAX_FILE_BYTES, MAX_BATCH_BYTES
from frozen_zip import copy_zip
from history_writer import writer, WriterBusy
from export_owned import allow_revision, ownership, digest
from dataclasses import asdict
from decimal import Decimal

import psycopg

from location_evidence import session_positions

import export_enrich
from export_parser import Charge, ExportData, MergedExport, Drive, parse_for_import, parse_zip, validate_destinations
from import_history import Store, naive_utc

_LOGGER = logging.getLogger("xpengmate.export_import")

from export_parser import MAX_STEP_SECONDS, DRIVE_SPEED_FLOOR_KMH, CHARGE_POWER_FLOOR_KW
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
    def __init__(self, dsn: str, vin: str, usable_kwh: float, *, conn=None) -> None:
        self.store = Store(dsn, vin, usable_kwh,conn=conn)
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
        self.prior = {}
        self.owned = set()

    # -- schema / bookkeeping ---------------------------------

    def prepare(self) -> None:
        self.store.prepare()
        with self.conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute("ALTER TABLE xpengmate_export_imports ADD COLUMN IF NOT EXISTS verification jsonb")
        self.store.checkpoint()

    def record_file(self, data, sha, size, proof):
        name=Path(data.path).name
        self.conn.execute("""
            INSERT INTO xpengmate_export_imports
                (filename,sha256,vin,filesize,timer_start,timer_end,samples,drives,charges,tyre_hours,verification)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        """,(name,sha,self.store.vin,size,int(data.timer_start),int(data.timer_end),data.samples,
             len(data.drives),len(data.charges),len(data.tyres),json.dumps(proof)))
        self.imports.append({"sha256":sha,"state":"committed"})

    # -- existing coverage ------------------------------------

    def state_windows(self):
        # Match staged observations at their actual instant; casting epoch to bigint rounds.
        rows=self.conn.execute("""
            SELECT id, extract(epoch FROM start_date), extract(epoch FROM end_date)
            FROM states WHERE car_id=%s""",(self.store.car_id,))
        return [(i,float(a),float(b) if b is not None else None) for i,a,b in rows]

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
        if locked==rows and candidate and allow_revision(self.conn,self.store.car_id,event,drive,candidate,samples,
                self.prior.get(("drive:" if drive else "charge:")+str(candidate[0]))):
            if drive:
                self._insert_drive(event,replace_id=candidate[0])
            else:
                self._insert_charge(event,replace_id=candidate[0])
            return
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
        self.store.checkpoint()

    def _insert_drive(self, drive: Drive, *, replace_id=None) -> None:
        with self.conn.cursor() as cur:
            columns="start_date end_date distance duration_min start_km end_km speed_max power_max power_min outside_temp_avg inside_temp_avg start_ideal_range_km end_ideal_range_km start_rated_range_km end_rated_range_km ascent descent car_id".split()
            values=(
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
                )
            if replace_id is None:
                cur.execute(f"INSERT INTO drives ({','.join(columns)}) VALUES ({','.join(['%s']*len(columns))}) RETURNING id", values)
            else:
                cur.execute(f"UPDATE drives SET {','.join(k+'=%s' for k in columns)} WHERE id=%s AND car_id=%s RETURNING id",(*values,replace_id,self.store.car_id))
            drive_id = int(cur.fetchone()[0])
            self.store.remember("export-drive", self.store.vin+":"+str(drive_id), drive_id)
            self._last_drive_id = drive_id
            self.owned.add("drive:"+str(drive_id))
        self.store.checkpoint()
        self.added_drives += 1

    # -- charges ----------------------------------------------

    def import_charges(self, charges, samples):
        for event in charges:
            self._reconcile(event, samples, drive=False)

    def _insert_charge(self, charge: Charge, *, replace_id=None) -> None:
        bounds = tuple(dt.datetime.fromtimestamp(t, dt.timezone.utc).replace(tzinfo=None)
                       for t in (charge.start,charge.end))
        fixes = session_positions(self.conn,self.store.car_id,*bounds)
        position_id = fixes[0] if fixes else None
        with self.conn.cursor() as cur:
            columns="start_date end_date charge_energy_added charge_energy_used start_battery_level end_battery_level duration_min outside_temp_avg car_id position_id address_id start_ideal_range_km end_ideal_range_km start_rated_range_km end_rated_range_km geofence_id cost".split()
            values=(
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
                )
            if replace_id is None:
                cur.execute(f"INSERT INTO charging_processes ({','.join(columns)}) VALUES ({','.join(['%s']*len(columns))}) RETURNING id", values)
            else:
                fields = {k:v for k,v in zip(columns,values) if k not in
                          {"cost","address_id","geofence_id","position_id","car_id","outside_temp_avg"}}
                cur.execute(f"UPDATE charging_processes SET {','.join(k+'=%s' for k in fields)} WHERE id=%s AND car_id=%s RETURNING id",
                            (*fields.values(),replace_id,self.store.car_id))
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
            # No native sample can be removed here: receipt fingerprints cover the
            # whole row and all children, and only our own synthetic projection was recorded.
            if replace_id is not None:
                old_sample=cur.execute("SELECT id FROM charges WHERE charging_process_id=%s",(charge_id,)).fetchone()
            else:
                old_sample=None
            self._insert_charge_sample(cur, charge_id, charge, old_sample[0] if old_sample else None)
            self.store.remember("export-charge", self.store.vin+":"+str(charge_id), charge_id)
            self._last_charge_id = charge_id
            self.owned.add("charge:"+str(charge_id))
        self.store.checkpoint()
        self.added_charges += 1

    def _insert_charge_sample(self, cur, charge_id: int, charge: Charge, replace_id=None) -> None:
        """Record only quantities established by the export; port power is not a connector type."""
        if charge.full_pack_kwh is None or charge.full_input_kwh is None or not charge.power_samples or charge.range_end is None:
            if replace_id is not None:
                # Caller has verified ownership/fingerprint of this synthetic sample.
                cur.execute("DELETE FROM charges WHERE id=%s AND charging_process_id=%s", (replace_id,charge_id))
            _LOGGER.info("Leaving summary without a sample: required pack energy or port power unavailable")
            return
        columns="date battery_level usable_battery_level charge_energy_added charger_power ideal_battery_range_km rated_battery_range_km charging_process_id".split()
        values=(
                dt.datetime.fromtimestamp(charge.end, dt.timezone.utc).replace(tzinfo=None),
                charge.soc_end,
                charge.soc_end,
                charge.energy_dc_kwh,
                int(round(charge.mean_power_kw)),
                charge.range_end,
                charge.range_end,
                charge_id,
            )
        if replace_id is None:
            cur.execute(f"INSERT INTO charges ({','.join(columns)}) VALUES ({','.join(['%s']*len(columns))})",values)
        else:
            cur.execute(f"UPDATE charges SET {','.join(k+'=%s' for k in columns)} WHERE id=%s AND charging_process_id=%s",(*values,replace_id,charge_id))

    # -- states -----------------------------------------------

    def import_states(self, online: list[tuple[int, int]], sleeping_gap: int = 300) -> None:
        existing = self.state_windows()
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
            if any(end > a and b is None for _,a,b in existing):
                raise GroupHeld("overlapping_open_state")
            overlaps=[row for row in existing if row[2] is not None and start<row[2] and end>row[1]]
            if overlaps:
                self.skipped_states+=1
                if len(overlaps)==1:
                    ident,a,b=overlaps[0]
                    key="state:"+str(ident)
                    old=self.prior.get(key)
                    if old and self._state_proof(ident)!=old["row"]:
                        raise GroupHeld("unproved_state_revision")
                    if old and (a,b)!=(start,end):
                        cov=old["coverage"]
                        if not (start<=a<b<=end and
                                (start==a or a==cov[0]) and (end==b or b==cov[1])):
                            raise GroupHeld("unproved_state_revision")
                        revised=self.conn.execute("""UPDATE states SET start_date=to_timestamp(%s) AT TIME ZONE 'UTC',
                             end_date=to_timestamp(%s) AT TIME ZONE 'UTC' WHERE car_id=%s AND id=%s AND state=%s""",
                             (start,end,self.store.car_id,ident,state))
                        if revised.rowcount!=1:
                            raise GroupHeld("unproved_state_revision")
                        self.owned.add(key)
                elif any("state:"+str(i) in self.prior for i,_,_ in overlaps):
                    raise GroupHeld("unproved_state_revision")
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
                self.store.remember("export-state", self.store.vin+":"+str(state_id),state_id)
                self.owned.add("state:"+str(state_id))
            self.store.checkpoint()
            existing.append((state_id, start, end))
            self.added_states += 1

    def _state_proof(self,ident):
        row=self.conn.execute("SELECT to_jsonb(s) FROM states s WHERE s.car_id=%s AND s.id=%s FOR UPDATE",
                              (self.store.car_id,ident)).fetchone()
        return digest(row) if row else None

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
            cur.execute("DROP TABLE IF EXISTS pg_temp.xpengmate_export_tyres")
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
        self.store.checkpoint()

    def enrich_from(self, paths: list[str]) -> None:
        self.enriched += export_enrich.enrich(self.store, paths)

    def backfill_links(self, drive, row):
        """Only this canonical session, no car-wide edits and no address lookup."""
        ident,lo,hi,*_=row
        params={"drive_id":ident} if drive else {"charge_id":ident}
        fixes=session_positions(self.conn,self.store.car_id,lo,hi,**params)
        if not fixes:
            return
        if drive:
            self.conn.execute("""UPDATE drives SET start_position_id=coalesce(start_position_id,%s),
                end_position_id=coalesce(end_position_id,%s)
                WHERE id=%s AND car_id=%s AND (start_position_id IS NULL OR end_position_id IS NULL)""",
                (*fixes,ident,self.store.car_id))
        else:
            self.conn.execute("UPDATE charging_processes SET position_id=%s WHERE id=%s AND car_id=%s AND position_id IS NULL",
                              (fixes[0],ident,self.store.car_id))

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


def import_exports(dsn, vin, usable_kwh, paths, *, conn=None, retained=()):
    """Freeze an overlapping set's proof and its rows in a single writer transaction."""
    vin=vin.strip().upper()
    result={"ok":True,"files":[],"groups_committed":0,"duplicates":0}
    frozen = {}
    used = 0

    def freeze(source):
        # Every parser, validator, enrichment and receipt must see the very same bytes.
        nonlocal used
        source = Path(source)
        if source in frozen:
            return frozen[source]
        folder = Path(tempfile.mkdtemp(dir=scratch))
        try:
            path,size,digest=copy_zip(source,folder,min(MAX_FILE_BYTES,MAX_BATCH_BYTES-used))
        except ValueError as exc:
            if str(exc) in ("published_batch_changed","source_snapshot_size_limit"):
                raise GroupHeld(str(exc)) from exc
            raise
        used += size
        frozen[source] = path,digest
        return frozen[source]

    def outcome(sha,state,reason=None):
        result["files"].append({"sha256":sha,"state":state,"retry":state in ("busy","failed","held"),
                                **({"reason":reason} if reason else {})})
        if sha and state in ("held","failed"):
            note_attempt(locked,vin,sha,state,reason)
        if state not in ("committed","duplicate"):
            result["ok"]=False
    def pending(old, fresh):
        # Only verified roots in this proven overlap component receive a notice.
        for item in old:
            proof = item["proof"]
            if proof.get("version") == 1 and proof.get("stages") == list(STAGES):
                hashes = sorted(set(proof.get("pending_corrections", ())) | {x["sha"] for x in fresh})
                locked.execute("""UPDATE xpengmate_export_imports SET verification=jsonb_set(
                    verification,'{pending_corrections}',%s::jsonb) WHERE vin=%s AND sha256=%s""",
                    (json.dumps(hashes),vin,item["sha"]))

    def check_duplicates():
        for item in result["files"]:
            if item["state"] == "duplicate":
                receipt = lookup_receipt(locked,vin,item["sha256"])
                if receipt["state"] == "pending_correction":
                    item.update(receipt)
                    result["ok"] = False
        return result

    try:
        with writer(dsn,conn) as locked, tempfile.TemporaryDirectory(prefix="xpeng-history-") as scratch:
            # A legacy table can precede this version, but its rows are never
            # silently upgraded on the basis of a filename or timestamp.
            with locked.transaction():
                locked.execute(SCHEMA)
                locked.execute(ATTEMPTS)
                locked.execute("ALTER TABLE xpengmate_export_imports ADD COLUMN IF NOT EXISTS verification jsonb")
            inputs={}
            for raw in paths:
                sha=None
                try:
                    path,sha=freeze(raw)
                    with locked.transaction():
                        alias(locked,vin,path.name,sha)
                    state=lookup_receipt(locked,vin,sha)["state"]
                    if state in ("committed","pending_correction"):
                        outcome(sha,"duplicate"); result["duplicates"]+=1
                        continue
                    if state in ("unverified","legacy_unverified"):
                        outcome(sha,state)
                        continue
                    if state not in ("unknown","failed","held"):
                        raise GroupHeld(state)
                    if sha in inputs:
                        inputs[sha]["aliases"].append(path.name)
                        continue
                    validate_destinations(locked,[str(path)],vin)
                    data=parse_zip(str(path),verified_vin=vin)
                    if data.timer_start is None or data.timer_end is None:
                        raise GroupHeld("missing_coverage")
                    inputs[sha]={"sha":sha,"path":str(path),"aliases":[path.name],"lo":data.timer_start,
                                 "hi":data.timer_end,"moving_edges":[data.first_moving_odo,data.last_moving_odo],"charge_edges":[data.first_charge_odo,data.last_charge_odo],"old":False}
                except GroupHeld as exc:
                    outcome(sha,"held",str(exc))
                except (ValueError,OSError,csv.Error,RuntimeError,zipfile.BadZipFile):
                    outcome(sha,"held","unverified_input")
                except sqlite3.Error:
                    outcome(sha,"failed","staging_failed")
            if not inputs:
                return check_duplicates()
            retained_by_sha={}
            # Eligible older receipts need their actual source bytes, not the old
            # per-session totals. A missing source blocks only its overlap component.
            previous=locked.execute("""SELECT sha256,timer_start,timer_end,verification FROM xpengmate_export_imports
                                    WHERE upper(vin)=%s OR vin=''""",(vin,)).fetchall()
            entries=list(inputs.values())
            for sha,lo,hi,proof in previous:
                if lo is None or hi is None:
                    for item in inputs.values():
                        outcome(item["sha"],"held","unbounded_previous_receipt")
                    return result
                lo,hi=(proof or {}).get("coverage",[lo,hi])
                entries.append({"sha":sha,"lo":lo,"hi":hi,"old":True,"proof":proof or {},
                                "moving_edges":(proof or {}).get("moving_edges", [None,None]),
                                "charge_edges":(proof or {}).get("charge_edges", [None,None])})
            for group in overlapping_groups(entries):
                fresh=[i for i in group if not i["old"]]
                if not fresh:
                    continue
                try:
                    old=[i for i in group if i["old"]]
                    if old and not retained_by_sha:
                        for original in set(map(str,retained))|set(map(str,paths)):
                            if Path(original).is_file():
                                retained_by_sha[file_sha256(original)]=original
                    for item in old:
                        sha=item["sha"]
                        if lookup_receipt(locked,vin,sha)["state"] not in ("committed","pending_correction") or sha not in retained_by_sha:
                            raise GroupHeld("missing_verified_prior_bytes")
                        stable,actual = freeze(retained_by_sha[sha])
                        if actual != sha:
                            raise GroupHeld("source_changed")
                        item["path"]=str(stable)
                    sources=[i["path"] for i in group]
                    validate_destinations(locked,sources,vin)
                    with parse_for_import(sources,verified_vin=vin) as (merged,samples), locked.transaction():
                        if merged.held:
                            raise GroupHeld("conflicting_session_boundary")
                        imp=Importer(dsn,vin,usable_kwh,conn=locked)
                        imp.prepare()
                        for item in old:
                            for key,rec in item["proof"].get("targets",{}).items():
                                if imp.prior.setdefault(key,rec)!=rec:
                                    raise GroupHeld("inconsistent_prior_proofs")
                        seen_names={}
                        for item in fresh:
                            for name in item["aliases"]:
                                if seen_names.setdefault(name,item["sha"])!=item["sha"]:
                                    raise GroupHeld("name_conflict")
                                alias(locked,vin,name,item["sha"])
                        imp.import_drives(merged.drives,samples)
                        imp.import_charges(merged.charges,samples)
                        if imp.held_overlaps:
                            raise GroupHeld("unproved_session_overlap")
                        imp.import_states(merged.online)
                        imp.import_tyres(merged.tyres)
                        imp.enrich_from(sources)
                        # Verify every resulting session resolves to exactly one target
                        # or wholly contained previously known row, on this car.
                        targets={}
                        group_coverage=[min(i["lo"] for i in group),max(i["hi"] for i in group)]
                        for drive,events in ((True,merged.drives),(False,merged.charges)):
                            for e in events:
                                lo,hi=(dt.datetime.fromtimestamp(t,dt.timezone.utc).replace(tzinfo=None)
                                       for t in (e.start,e.end))
                                found=imp._overlap_rows(drive,lo,hi)
                                if len(found)!=1 or found[0][1]>lo or found[0][2] is None or found[0][2]<hi:
                                    raise GroupHeld("unverified_session_link")
                                imp.backfill_links(drive,found[0])
                                rid=found[0][0]
                                fingerprint=ownership(locked,imp.store.car_id,drive,rid)
                                key=("drive:" if drive else "charge:")+str(rid)
                                if key in imp.owned and not fingerprint:
                                    raise GroupHeld("unverified_archive_ownership")
                                if fingerprint and (key in imp.owned or key in imp.prior):
                                    targets[key]={"row":fingerprint,"event":digest(asdict(e)),"coverage":group_coverage}
                        for key in imp.prior.keys() | imp.owned:
                            if key.startswith("state:"):
                                current=imp._state_proof(int(key[6:]))
                                if current is None or (key not in imp.owned and current!=imp.prior[key]["row"]):
                                    raise GroupHeld("unproved_state_revision")
                                targets[key]={"row":current,"coverage":group_coverage}
                        if any(file_sha256(i["path"])!=i["sha"] for i in group):
                            raise GroupHeld("source_changed")
                        constituent_shas=sorted(i["sha"] for i in group)
                        for item in old:
                            newproof={**item["proof"],"targets":targets,"inputs":constituent_shas}
                            unresolved=set(newproof.pop("pending_corrections",())) - set(constituent_shas)
                            if unresolved:
                                newproof["pending_corrections"]=sorted(unresolved)
                            locked.execute("UPDATE xpengmate_export_imports SET verification=%s::jsonb WHERE sha256=%s AND vin=%s",
                                           (json.dumps(newproof),item["sha"],vin))
                        parts={d.path:d for d in merged.files}
                        for item in fresh:
                            data=parts[item["path"]]
                            proof={"version":1,"odometer_provenance":"tracked","stages":list(STAGES),"coverage":[item["lo"],item["hi"]],
                                   "aliases":sorted(set(item["aliases"])-{Path(item["path"]).name}),
                                   "inputs":constituent_shas,"targets":targets,"charge_edges":item["charge_edges"],"moving_edges":item["moving_edges"],
                                   "rows":{"drives":len(merged.drives),"charges":len(merged.charges)}}
                            imp.record_file(data,item["sha"],os.path.getsize(item["path"]),proof)
                    for item in fresh:
                        outcome(item["sha"],"committed")
                    result["groups_committed"]+=1
                except GroupHeld as exc:
                    pending(old,fresh)
                    for item in fresh:
                        outcome(item["sha"],"held",str(exc))
                except (ValueError, OSError, RuntimeError, csv.Error, sqlite3.Error, zipfile.BadZipFile, psycopg.Error):
                    if locked.closed:
                        raise
                    pending(old,fresh)
                    for item in fresh:
                        outcome(item["sha"],"failed","required_stage_failed")
            check_duplicates()
    except WriterBusy:
        result.update(ok=False,state="busy",retry=True)
    return result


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
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
