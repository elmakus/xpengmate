import os
import unittest
from datetime import datetime,timedelta,timezone
from uuid import uuid4
from unittest.mock import patch
import psycopg
from import_history import Store
import api_import


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"dedicated synthetic PostgreSQL required")
class PublicGuardTest(unittest.TestCase):
    def setUp(self):
        self.dsn=os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                             ("xpengmate_campaign_test","agent",None,""))
        self.vin="SYNTH-"+uuid4().hex[:9].upper()
        self.store=Store(self.dsn,self.vin,80);self.addCleanup(self.store.close);self.store.prepare()
        self.t=datetime(2026,1,2,1)
    def native(self,car):
        return self.store.conn.execute("INSERT INTO charging_processes(car_id,start_date,end_date,cost) VALUES (%s,%s,%s,0) RETURNING id",
                              (car,self.t,self.t+timedelta(seconds=800))).fetchone()[0]
    def contents(self,ids):
        with psycopg.connect(self.dsn) as c:
            return c.execute("SELECT id,to_jsonb(cp) FROM charging_processes cp WHERE id=ANY(%s) ORDER BY id",(ids,)).fetchall()
    def test_empty_six_endpoint_api_refuses_without_touching_either_car(self):
        car2=Store(self.dsn,self.vin+"B",80);self.addCleanup(car2.close);car2.prepare()
        ids=[self.native(car) for car in (self.store.car_id,car2.car_id)]
        for pk in ids: self.store.remember("charging_process","api:legacy-synthetic:"+str(pk),pk)
        self.store.conn.commit();before=self.contents(ids)
        with patch("api_import.XpengDataApi") as client:
            for name in ("trips","charging_sessions","positions","tyre_pressures","charge_curves","state_spans"):
                getattr(client.return_value,name).return_value=[]
            client.return_value.requests=6
            with patch.dict(os.environ,{"XPENGMATE_DATABASE_URL":self.dsn,"XPENG_VIN":self.vin,
                          "EVCONDUIT_API_URL":"http://synthetic.invalid","EVCONDUIT_API_KEY":"fixture"}):
                with self.assertRaisesRegex(ValueError,"empty full snapshot"): api_import.run()
        self.assertEqual(self.contents(ids),before)
