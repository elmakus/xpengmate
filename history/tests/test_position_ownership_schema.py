"""A nullable observation-origin marker must not invalidate an unchanged ZIP receipt."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import psycopg

from export_import import import_exports
from export_owned import allow_revision, ownership
from export_parser import Drive
from export_receipts import GroupHeld
from test_delivery_receipts import guard, sample


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "guarded synthetic PostgreSQL required")
class PositionOwnershipSchemaTest(unittest.TestCase):
    def test_only_null_streamed_is_compatible_with_the_old_receipt(self):
        dsn = os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(dsn) as c:
            guard(c)
        vin = "SYNTH-" + uuid4().hex[:9].upper()
        start = 1700000000
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (vin + ".zip")
            sample(path, vin, start, start + 60)
            imported = import_exports(dsn, vin, 80, [path])
            self.assertTrue(imported["ok"], imported)

        with psycopg.connect(dsn) as c:
            ident, car, lo, hi = c.execute("""SELECT d.id,d.car_id,d.start_date,d.end_date
                FROM drives d JOIN cars v ON v.id=d.car_id WHERE v.vin=%s""", (vin,)).fetchone()
            receipt = c.execute("SELECT verification FROM xpengmate_export_imports WHERE vin=%s",
                                (vin,)).fetchone()[0]["targets"][f"drive:{ident}"]
            self.assertEqual(c.execute("SELECT count(*) FROM positions WHERE drive_id=%s",
                                       (ident,)).fetchone()[0], 0)
            self.assertEqual(ownership(c, car, True, ident), receipt["row"])

            # Clone only the position row type into this private connection. Never alter
            # the real relation, whether the surrounding test DB is pre- or post-port.
            c.execute("CREATE TEMP TABLE positions AS SELECT * FROM public.positions WITH NO DATA")
            c.execute("ALTER TABLE pg_temp.positions DROP COLUMN IF EXISTS streamed")
            c.execute("""INSERT INTO pg_temp.positions(id, car_id, drive_id, date, speed)
                VALUES (2,%s,%s,%s,40),(1,%s,%s,%s,30)""", (car, ident, hi, car, ident, lo))
            event = Drive(start, start + 120, 1)
            row = (ident, lo, hi)

            def can_extend(proof):
                return allow_revision(c, car, event, True, row,
                                      lambda a, b: ((t, {"speed": 30}) for t in range(a, b + 1)), proof)

            def held(proof):
                with self.assertRaisesRegex(GroupHeld, "archive_target_changed"):
                    can_extend(proof)

            held(receipt)  # Adding children after a genuine no-child receipt is an edit.
            # Independently freeze the historical ordered whole-row serialization.
            parent = c.execute("SELECT to_jsonb(d) FROM drives d WHERE id=%s", (ident,)).fetchone()[0]
            children = c.execute("SELECT row_to_json(p)::jsonb FROM pg_temp.positions p ORDER BY id").fetchall()
            expected = hashlib.sha256(json.dumps([parent, children], sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()
            before = dict(receipt, row=expected)
            self.assertTrue(can_extend(before))
            c.execute("ALTER TABLE pg_temp.positions ADD COLUMN streamed boolean")
            self.assertEqual(ownership(c, car, True, ident), expected)
            self.assertTrue(can_extend(before))
            marked = {}
            for value in (False, True):
                with self.subTest(streamed=value):
                    c.execute("UPDATE pg_temp.positions SET streamed=%s WHERE id=1", (value,))
                    held(before)
                    marked[value] = ownership(c, car, True, ident)
            self.assertNotEqual(marked[False], marked[True])
            c.execute("UPDATE pg_temp.positions SET streamed=NULL, speed=speed+1 WHERE id=1")
            held(before)
            c.execute("UPDATE pg_temp.positions SET speed=speed-1 WHERE id=1")
            self.assertTrue(can_extend(before))
            c.execute("ALTER TABLE pg_temp.positions ADD COLUMN future_evidence integer")
            held(before)  # Even a new, unrelated all-NULL column remains in the proof.
