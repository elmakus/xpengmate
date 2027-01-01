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

    def test_backfill_matches_one_car_case_insensitively(self):
        back=Backfill(self.dsn,self.vin.lower(),80)
        try: self.assertEqual(back.car_id,self.a)
        finally: back.conn.close()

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

    def test_full_backfill_separates_odometer_from_unproved_or_shared_geography(self):
        t=self.now
        def at(s):return t+dt.timedelta(seconds=s)
        c=self.store.conn
        car=self.a
        def drive(start,end):
            return c.execute("INSERT INTO drives (car_id,start_date,end_date) VALUES (%s,%s,%s) RETURNING id",
                             (car,at(start),at(end))).fetchone()[0]
        d1,d2=drive(0,60),drive(60,120)
        # An unowned legacy relay coordinate and a single shared endpoint are not fixes.
        c.execute("INSERT INTO positions (car_id,date,latitude,longitude,odometer) VALUES (%s,%s,12,23,10)",(car,at(15)))
        shared=self.point(self.store,at(60))
        c.execute("UPDATE positions SET odometer=11 WHERE id=%s",(shared,))
        cp=c.execute("INSERT INTO charging_processes(car_id,start_date,end_date,cost) VALUES (%s,%s,%s,0) RETURNING id",
                     (car,at(150),at(210))).fetchone()[0]
        c.execute("INSERT INTO positions (car_id,date,latitude,longitude,odometer) VALUES (%s,%s,12,23,12)",(car,at(160)))
        c.commit()
        with patch.object(self.back,"_reverse_geocode",side_effect=AssertionError("no lookup")):
            self.back.run(None)
            with psycopg.connect(self.dsn) as reader:
                coords=reader.execute("SELECT start_position_id,end_position_id FROM drives WHERE id IN (%s,%s) ORDER BY id",(d1,d2)).fetchall()
                self.assertEqual(coords,[(None,None),(None,None)])
                self.assertEqual(reader.execute("SELECT start_km FROM drives WHERE id=%s",(d1,)).fetchone()[0],10)
                self.assertEqual(reader.execute("SELECT position_id,cost FROM charging_processes WHERE id=%s",(cp,)).fetchone(),(None,0))
            valid=self.point(self.store,at(80))
            old_manual=self.point(self.store,at(-200))
            c.execute("UPDATE drives SET start_position_id=%s WHERE id=%s",(old_manual,d2));c.commit()
            self.back.run(None)
            with psycopg.connect(self.dsn) as reader:
                self.assertEqual(reader.execute("SELECT start_position_id,end_position_id FROM drives WHERE id=%s",(d2,)).fetchone(),(old_manual,valid))
