"""Resolve only actual in-session GPS evidence, never a nearest parked car."""
def session_positions(conn, car_id, start, end, *, drive_id=None, charge_id=None):
    if end is None or end <= start:
        return None
    # A stored EVConduit coordinate is timestamped at acquisition. Legacy relay
    # numeric coordinates by themselves cannot prove that a fix was fresh.
    has_tracker = conn.execute("SELECT to_regclass('xpengmate_import') IS NOT NULL").fetchone()[0]
    has_fix = conn.execute("""SELECT EXISTS (SELECT FROM pg_attribute
        WHERE attrelid='positions'::regclass AND attname='gps_as_of' AND NOT attisdropped)""").fetchone()[0]
    if not has_tracker and not has_fix:
        return None
    when = "p.gps_as_of" if has_fix else "NULL::timestamp"
    if has_tracker:
        when = f"""COALESCE({when},CASE WHEN EXISTS (SELECT 1 FROM xpengmate_import i
                    WHERE i.kind='position' AND i.target_id=p.id) THEN p.date END)"""
    rows = conn.execute(f"""
        WITH fixes AS (
            SELECT p.id, p.latitude, p.longitude, {when} AS acquired
            FROM positions p WHERE p.car_id=%(car)s
              AND p.date BETWEEN %(start)s AND %(end)s
              AND p.latitude BETWEEN -90 AND 90 AND p.longitude BETWEEN -180 AND 180
              AND NOT EXISTS (SELECT 1 FROM positions q WHERE q.car_id=p.car_id AND q.date=p.date
                  AND q.latitude IS NOT NULL AND q.longitude IS NOT NULL
                  AND (q.latitude,q.longitude) IS DISTINCT FROM (p.latitude,p.longitude))
        ), unambiguous AS (
            SELECT f.* FROM fixes f
            WHERE f.acquired >= %(start)s AND f.acquired < %(end)s
              AND NOT EXISTS (SELECT 1 FROM drives d WHERE d.car_id=%(car)s
                  AND d.id IS DISTINCT FROM %(drive)s AND f.acquired >= d.start_date
                  AND (d.end_date IS NULL OR f.acquired <= d.end_date))
              AND NOT EXISTS (SELECT 1 FROM charging_processes c WHERE c.car_id=%(car)s
                  AND c.id IS DISTINCT FROM %(charge)s AND f.acquired >= c.start_date
                  AND (c.end_date IS NULL OR f.acquired <= c.end_date))
        )
        SELECT min(id) FROM unambiguous GROUP BY acquired
        HAVING count(DISTINCT (latitude,longitude))=1 ORDER BY acquired
        """, dict(car=car_id,start=start,end=end,drive=drive_id,charge=charge_id)).fetchall()
    return (rows[0][0],rows[-1][0]) if rows else None
