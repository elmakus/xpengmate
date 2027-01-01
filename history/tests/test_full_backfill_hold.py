import os
import unittest
from datetime import datetime,timedelta,timezone
from uuid import uuid4
import psycopg
from export_import import Importer
from backfill_teslamate import Backfill
from export_parser import Charge
from types import SimpleNamespace


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"dedicated synthetic PostgreSQL required")
class PublicGuardTest(unittest.TestCase):
    def setUp(self):
        self.dsn=os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                             ("xpengmate_campaign_test","agent",None,""))
        self.vin="SYNTH-"+uuid4().hex[:9].upper()
        self.i=Importer(self.dsn,self.vin,80);self.addCleanup(self.i.store.close);self.i.prepare()
        self.t=datetime(2026,1,2,1)
    def native(self,car):
        return self.i.conn.execute("INSERT INTO charging_processes(car_id,start_date,end_date,cost) VALUES (%s,%s,%s,0) RETURNING id",
                              (car,self.t,self.t+timedelta(seconds=800))).fetchone()[0]
    def contents(self,ids):
        with psycopg.connect(self.dsn) as c:
            return c.execute("SELECT id,to_jsonb(cp) FROM charging_processes cp WHERE id=ANY(%s) ORDER BY id",(ids,)).fetchall()
    def test_full_backfill_cannot_rewrite_a_held_unproven_session(self):
        pk=self.native(self.i.store.car_id);self.i.conn.commit()
        b=self.t.replace(tzinfo=timezone.utc).timestamp()
        event=Charge(start=b-120,end=b+860,soc_start=15,soc_end=40,energy_dc_kwh=6,energy_input_kwh=8,
                     peak_power_kw=18,power_sum=18,power_samples=1)
        self.i.import_charges([event],lambda *_:iter(()));self.i.conn.commit()
        self.assertTrue(self.i.held_overlaps)
        old=self.contents([pk])
        worker=Backfill(self.dsn,self.vin,80,geocode=False);self.addCleanup(worker.conn.close)
        worker.run(SimpleNamespace(drives=[],charges=[event]))
        self.assertEqual(self.contents([pk]),old)
