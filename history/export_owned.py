"""Only a proven, previously receipt-owned projection may be revised in place."""
from dataclasses import asdict
from datetime import timezone
import hashlib
import json

from export_receipts import GroupHeld
from export_parser import MAX_STEP_SECONDS, DRIVE_SPEED_FLOOR_KMH, CHARGE_POWER_FLOOR_KW

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str,separators=(",",":")).encode()).hexdigest()

def stamp(t):
    return t.replace(tzinfo=timezone.utc).timestamp()

def ownership(conn,car,drive,ident):
    table,kind=("drives","export-drive") if drive else ("charging_processes","export-charge")
    record=conn.execute(f"""SELECT to_jsonb(s) FROM {table} s WHERE car_id=%s AND id=%s
        AND EXISTS(SELECT 1 FROM xpengmate_import WHERE kind=%s AND target_id=s.id) FOR UPDATE""",
        (car,ident,kind)).fetchone()
    if not record:
        return None
    if drive:
        if any(record[0].get(k) is not None for k in
               ("start_address_id","end_address_id","start_geofence_id","end_geofence_id")):
            return None
        # Links and associated samples are evidence, not permission to replace them.
        children=conn.execute("SELECT to_jsonb(p) FROM positions p WHERE drive_id=%s ORDER BY id FOR UPDATE",(ident,)).fetchall()
        # The nullable origin flag is absent from pre-port receipts. Only its
        # unknown value is equivalent to absence; keep every other field.
        for (position,) in children:
            if position.get("streamed") is None:
                position.pop("streamed", None)
    else:
        if any(record[0].get(k) is not None for k in ("cost","address_id","geofence_id")):
            return None
        children=conn.execute("SELECT to_jsonb(c) FROM charges c WHERE charging_process_id=%s ORDER BY id LIMIT 2 FOR UPDATE",(ident,)).fetchall()
        if len(children)>1:
            return None
        # This independently stored evidence is part of the write-ownership proof too.
        coverage = conn.execute("SELECT to_jsonb(q) FROM xpengmate_export_charge_coverage q WHERE charging_process_id=%s FOR UPDATE", (ident,)).fetchone()
        if coverage:
            children.append(coverage)
    return digest([record[0],children])

def uninterrupted(samples,event,drive):
    trigger="speed" if drive else "charge_power"
    floor=DRIVE_SPEED_FLOOR_KMH if drive else CHARGE_POWER_FLOOR_KW
    first=last=None
    for t,data in samples(event.start,event.end):
        if trigger in data.get("_conflicts",()):
            return False
        value=data.get(trigger)
        if value is None:
            continue
        if not floor<value<(255 if drive else 650) or (last is not None and not 0<t-last<=MAX_STEP_SECONDS):
            return False
        if first is None: first=t
        last=t
    return first==event.start and last==event.end

def allow_revision(conn,car,event,drive,row,samples,prior):
    ident,start,end,*_=row
    if not prior:
        return False
    if not start or not end:
        raise GroupHeld("open_archive_target")
    current=ownership(conn,car,drive,ident)
    if current!=prior["row"] or not current:
        raise GroupHeld("archive_target_changed")
    if digest(asdict(event))==prior["event"]:
        return False
    a,b=stamp(start),stamp(end)
    if not (event.start<=a<b<=event.end and (event.start==a or a==prior["coverage"][0])
            and (event.end==b or b==prior["coverage"][1]) and uninterrupted(samples,event,drive)):
        raise GroupHeld("unproved_archive_continuity")
    return True
