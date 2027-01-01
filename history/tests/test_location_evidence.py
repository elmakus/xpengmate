import datetime as dt
import os
import uuid
import unittest
import psycopg
from unittest.mock import patch
from import_history import Store
from backfill_teslamate import Backfill
from export_import import Importer

@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"disposable PostgreSQL required")
class LocationEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.dsn=os.environ["XPENGMATE_TEST_DSN"]
        self.now=dt.datetime(2026,1,2,9)
        self.vin="SYNTH-"+uuid.uuid4().hex[:7].upper()
        self.store=Store(self.dsn,self.vin,80)
        self.addCleanup(self.store.close)
        with self.store.conn.cursor() as cur:
            cur.execute("SELECT current_database(),inet_server_addr()")
            self.assertEqual(cur.fetchone(),("xpengmate_campaign_test",None))
        self.store.prepare()
        self.a=self.store.car_id
        self.other=Store(self.dsn,self.vin+"B",80)
        self.other.prepare();self.addCleanup(self.other.close)
        self.back=Backfill(self.dsn,self.vin,80)
        self.addCleanup(self.back.conn.close)

    def point(self,store,when,lat=12):
        p=store.conn.execute("INSERT INTO positions (date,latitude,longitude,car_id) VALUES (%s,%s,23,%s) RETURNING id",
                             (when,lat,store.car_id)).fetchone()[0]
        store.remember("position",store.vin+":"+when.isoformat(),p);store.conn.commit()
        return p

    def test_stale_foreign_and_tied_gps_not_attached(self):
        t=self.now
        before=self.point(self.store,t-dt.timedelta(hours=2));self.point(self.other,t+dt.timedelta(minutes=1))
        c=self.store.conn.execute("INSERT INTO charging_processes (car_id,start_date,end_date,cost) VALUES (%s,%s,%s,0) RETURNING id",
                                  (self.a,t,t+dt.timedelta(minutes=10))).fetchone()[0]
        self.store.conn.commit()
        with patch.object(self.back,"_reverse_geocode",side_effect=AssertionError("no remote lookup")):
            self.back.link_positions_and_locations()
            def result():
                with psycopg.connect(self.dsn) as reader:
                    return reader.execute("SELECT position_id,cost FROM charging_processes WHERE id=%s",(c,)).fetchone()
            self.assertEqual(result(),(None,0))
            good=self.point(self.store,t+dt.timedelta(minutes=4))
            self.back.link_positions_and_locations()
            self.assertEqual(result(),(good,0))
            self.store.conn.execute("UPDATE charging_processes SET position_id=NULL WHERE id=%s",(c,))
            self.store.conn.commit()
            self.point(self.store,t+dt.timedelta(minutes=4),lat=8)
            self.back.link_positions_and_locations()
            self.assertEqual(result(),(None,0))
