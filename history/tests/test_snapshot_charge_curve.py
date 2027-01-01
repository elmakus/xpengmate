import os
import unittest
from uuid import uuid4

import psycopg
from import_history import Store, apply_snapshot


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "guarded disposable PostgreSQL required")
class LateCurveTests(unittest.TestCase):
    def test_first_curve_for_same_owned_session_is_atomic(self):
        dsn = os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(dsn) as db:
            self.assertEqual(db.execute(
                "SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')"
            ).fetchone(), ("xpengmate_campaign_test", "agent", None, ""))
        vin = "SYNTH-" + uuid4().hex[:10].upper()
        store = Store(dsn, vin, 80)
        self.addCleanup(store.close)
        original = dict(vin=vin, id=87, started_at="2026-01-01T01:00:00Z",
                        ended_at="2026-01-01T01:05:00Z", energy_input_kwh=1.0, energy_dc_kwh=.8)
        curve = {"t":[0,30], "amp":[-8.,None], "volt":[400.,400.]}

        def sync(record):
            apply_snapshot(store, "api", [], [record], [], [], [])

        sync(original)
        with psycopg.connect(dsn) as db:
            pk = db.execute("SELECT id FROM charging_processes WHERE car_id=%s", (store.car_id,)).fetchone()[0]
            db.execute("UPDATE charging_processes SET cost=0 WHERE id=%s", (pk,))
        sync(dict(original, curve=curve))
        sync(dict(original, curve=curve))
        with self.assertRaises(ValueError):
            sync(dict(original, curve={**curve, "amp":[8.,None]}))
        with psycopg.connect(dsn) as db:
            row = db.execute("""SELECT cp.id,cp.cost,raw.source,raw.samples FROM charging_processes cp
                JOIN xpengmate_evconduit_curve raw ON raw.charging_process_id=cp.id WHERE cp.car_id=%s""",
                (store.car_id,)).fetchall()
            self.assertEqual(row, [(pk, 0, "api", curve)])
            self.assertEqual(db.execute("SELECT count(*) FROM charges WHERE charging_process_id=%s", (pk,)).fetchone(), (0,))
