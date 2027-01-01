import os
import unittest
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4

import psycopg
from backfill_teslamate import Backfill
from capacity import capacity
from import_history import Store


class MissingCapacityTest(unittest.TestCase):
    def test_invalid_never_reaches_an_estimator(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(capacity())
            for value in (0, -1, "nan", "Inf", "wrong", True):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    capacity(value)
        with patch.dict(os.environ, {"XPENG_USABLE_BATTERY_KWH": "63.7"}):
            self.assertEqual(capacity(), 63.7)
            with self.assertRaises(ValueError):
                capacity(72)

    @unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "disposable PostgreSQL required")
    def test_public_backfill_with_no_capacity_keeps_unmeasured_values_unknown(self):
        dsn = os.environ["XPENGMATE_TEST_DSN"]
        vin = "SYNTH-" + uuid4().hex[:9].upper()
        with psycopg.connect(dsn) as conn:
            self.assertEqual(conn.execute("select current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                             ("xpengmate_campaign_test", "agent", None, ""))
        with patch.dict(os.environ, {}, clear=True):
            store = Store(dsn, vin, None)
            self.addCleanup(store.close)
            car = store.prepare()
            charge = store.conn.execute("""INSERT INTO charging_processes
                (car_id,start_date,end_date,start_battery_level,end_battery_level,charge_energy_added)
                VALUES (%s,%s,%s,40,50,8) RETURNING id""",
                (car, datetime(2026,2,1), datetime(2026,2,1,1))).fetchone()[0]
            store.conn.commit()
            worker = Backfill(dsn, vin, None, geocode=False)
            self.addCleanup(worker.conn.close)
            worker.run(None)
            with psycopg.connect(dsn) as after:
                self.assertEqual(after.execute("""SELECT charge_energy_added,start_ideal_range_km,
                        end_ideal_range_km,start_rated_range_km,end_rated_range_km FROM charging_processes
                        WHERE id=%s AND car_id=%s""",(charge,car)).fetchone(),(8,None,None,None,None))
                self.assertEqual(after.execute("SELECT efficiency FROM cars WHERE id=%s",(car,)).fetchone(),(None,))
