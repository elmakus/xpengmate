"""Resolve the one existing local history car, never create or guess one."""
def vehicle_id(cursor, vin):
    value = (vin or "").strip().upper()
    if value:
        cursor.execute("SELECT id FROM cars WHERE upper(vin)=%s LIMIT 2", (value,))
        matches = cursor.fetchall()
        if len(matches) == 1:
            return matches[0][0]
    raise ValueError("destination vehicle is missing or ambiguous")
