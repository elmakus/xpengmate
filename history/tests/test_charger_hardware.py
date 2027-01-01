import datetime as dt
import os
import unittest
from uuid import uuid4

import psycopg
from backfill_teslamate import Backfill
from export_import import Importer
from export_parser import Charge
from import_history import Store


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "guarded disposable PostgreSQL required")
class ChargerEvidenceTests(unittest.TestCase):
    def test_full_backfill_preserves_reported_hardware_and_new_export_does_not_guess(self):
        dsn=os.environ["XPENGMATE_TEST_DSN"]
        vin="SYNTH-"+uuid4().hex[:11].upper()
        t=dt.datetime(2026,1,1)
        with psycopg.connect(dsn) as c:
            self.assertEqual(c.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                             ("xpengmate_campaign_test","agent",None,""))
        store=Store(dsn,vin,80)
        self.addCleanup(store.close)
        store.prepare()
        with psycopg.connect(dsn) as c:
            for i,(power,phases,fast) in enumerate([(11,3,False),(22,3,False),(8,None,True),(22,None,None)]):
                a=t+dt.timedelta(hours=i)
                cp=c.execute("INSERT INTO charging_processes(car_id,start_date,end_date) VALUES (%s,%s,%s) RETURNING id",(store.car_id,a,a+dt.timedelta(minutes=1))).fetchone()[0]
                c.execute("INSERT INTO charges(charging_process_id,date,charger_power,charger_phases,fast_charger_present,ideal_battery_range_km,charge_energy_added) VALUES (%s,%s,%s,%s,%s,50,1)",(cp,a,power,phases,fast))
            extra=c.execute("INSERT INTO charging_processes(car_id,start_date,end_date) VALUES (%s,%s,%s) RETURNING id",
                            (store.car_id,t+dt.timedelta(hours=5),t+dt.timedelta(hours=6))).fetchone()[0]
            from types import SimpleNamespace
            sample=SimpleNamespace(start=1000,end=1060,soc_end=40,range_end=55,energy_dc_kwh=.8,power_samples=61,mean_power_kw=22,peak_power_kw=22)
            Importer._insert_charge_sample(None,c.cursor(),extra,sample)
        back=Backfill(dsn,vin,80,geocode=False);self.addCleanup(back.conn.close);back.run(None)
        with psycopg.connect(dsn) as c:
            rows=c.execute("SELECT c.charger_power,c.charger_phases,c.fast_charger_present FROM charges c JOIN charging_processes cp ON cp.id=c.charging_process_id WHERE cp.car_id=%s ORDER BY cp.id",(store.car_id,)).fetchall()
            self.assertEqual(rows,[(11,3,False),(22,3,False),(8,None,True),(22,None,None),(22,None,None)])
