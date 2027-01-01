"""An unavailable dynamic display range must not discard observed charge telemetry."""
from datetime import datetime, timezone
import os
import unittest
from uuid import uuid4
import psycopg
from export_import import Importer
from export_parser import Charge


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "disposable PostgreSQL required")
class ChargeRangeTest(unittest.TestCase):
    def test_measured_charge_survives_without_any_range(self):
        dsn = os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(dsn) as check:
            self.assertEqual(check.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(), ("xpengmate_campaign_test","agent",None,""))
        imp=Importer(dsn,"SYNTH-"+uuid4().hex[:10].upper(),80)
        self.addCleanup(imp.store.close)
        imp.prepare()
        now=datetime(2026,1,1,tzinfo=timezone.utc)
        with imp.conn.cursor() as c:
            ident=c.execute("INSERT INTO charging_processes(car_id,start_date,end_date) VALUES (%s,%s,%s) RETURNING id",
                            (imp.store.car_id,now,now)).fetchone()[0]
            event=Charge(start=now.timestamp()-360,end=now.timestamp(),soc_end=42,range_end=None,
                         energy_dc_kwh=0.8,energy_input_kwh=1.0,input_seconds=360,pack_seconds=360,power_sum=20.0,power_samples=2,peak_power_kw=10.0)
            imp._insert_charge_sample(c,ident,event)
            actual=c.execute("SELECT charge_energy_added,battery_level,ideal_battery_range_km,rated_battery_range_km FROM charges WHERE charging_process_id=%s",(ident,)).fetchall()
            self.assertEqual([(float(e),soc,i,r) for e,soc,i,r in actual],[(0.8,42,None,None)])
