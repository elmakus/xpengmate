"""Verified receipts are separate from legacy filename bookkeeping."""
import json
import re

STAGES = ("vehicle","coverage","rows","enrichment","scoped_backfill","links")
class GroupHeld(ValueError):
    pass

ATTEMPTS = """CREATE TABLE IF NOT EXISTS xpengmate_export_attempts (
    vin text NOT NULL, sha256 text NOT NULL, state text NOT NULL CHECK (state IN ('held','failed')),
    reason text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(vin,sha256))"""

def note_attempt(conn,vin,sha,state,reason):
    conn.execute("""INSERT INTO xpengmate_export_attempts(vin,sha256,state,reason) VALUES (%s,%s,%s,%s)
        ON CONFLICT(vin,sha256) DO UPDATE SET state=EXCLUDED.state,reason=EXCLUDED.reason,updated_at=now()""",
        (vin,sha,state,reason))

def lookup_receipt(conn,vin,sha):
    if not re.fullmatch("[0-9a-f]{64}",sha):
        raise ValueError("expected a complete SHA-256")
    if not conn.execute("SELECT to_regclass('xpengmate_export_imports')").fetchone()[0]:
        return {"state":"unknown","retry":True}
    row=conn.execute("""SELECT vin,to_jsonb(r)->'verification' FROM xpengmate_export_imports r
                        WHERE sha256=%s""",(sha,)).fetchone()
    if not row:
        if conn.execute("SELECT to_regclass('xpengmate_export_attempts')").fetchone()[0]:
            attempt=conn.execute("SELECT state,reason FROM xpengmate_export_attempts WHERE vin=%s AND sha256=%s",
                                 (vin.strip().upper(),sha)).fetchone()
            if attempt:
                return {"state":attempt[0],"reason":attempt[1],"retry":True}
        return {"state":"unknown","retry":True}
    return receipt_state(vin, *row)

def receipt_state(vin, recorded_vin, verification):
    if not recorded_vin or recorded_vin.strip().upper()!=vin.strip().upper():
        return {"state":"unverified","retry":False}
    proof=verification or {}
    if proof.get("version")!=1 or proof.get("stages")!=list(STAGES):
        return {"state":"legacy_unverified","retry":False}
    unresolved = proof.get("pending_corrections") or []
    if unresolved:
        return {"state":"pending_correction","committed_original":True,"retry":False,
                "retry_files":unresolved,"stages":list(STAGES)}
    return {"state":"committed","retry":False,"stages":list(STAGES)}

def _overlaps(entries):
    """Closed samples share an instant even when their file ranges only touch."""
    group=[]
    for item in sorted(entries,key=lambda i:(i["lo"],i["hi"],i["sha"])):
        if group and item["lo"]>end:
            yield group
            group=[]
        end=max(end,item["hi"]) if group else item["hi"]
        group.append(item)
    if group:
        yield group

def overlapping_groups(entries):
    # Reading consecutive files together is justified only when the charging
    # observation agrees on both sides of their exact one-second boundary.
    group = []
    for following in _overlaps(entries):
        lo = following[0]["lo"]
        if group:
            hi = max(i["hi"] for i in group)
            # One-second continuous archive acquisition, independently proved
            # on both sides: agreement on stationary charging OR moving odometer.
            # An absent edge (including a legacy receipt) proves nothing.
            def continuous(field):
                edges = {i.get(field, (None, None))[1] for i in group if i["hi"] == hi}
                edges.update(i.get(field, (None, None))[0] for i in following if i["lo"] == lo)
                return None not in edges and len(edges) == 1
            if lo-hi != 1 or not (continuous("charge_edges") or continuous("moving_edges")):
                yield group
                group = []
        group.extend(following)
    if group:
        yield group

def alias(conn,vin,name,sha):
    row=conn.execute("""SELECT filename,sha256,vin FROM xpengmate_export_imports
                     WHERE filename=%s OR verification->'aliases' ? %s""",(name,name)).fetchone()
    if row and (row[1]!=sha or row[2]!=vin):
        raise GroupHeld("name_conflict")
    if lookup_receipt(conn,vin,sha)["state"] not in ("committed","pending_correction"):
        return
    conn.execute("""UPDATE xpengmate_export_imports
                 SET verification=jsonb_set(verification,'{aliases}',(verification->'aliases') || %s::jsonb)
                 WHERE sha256=%s AND filename<>%s AND NOT(verification->'aliases' ? %s)""",
                 (json.dumps([name]),sha,name,name))
