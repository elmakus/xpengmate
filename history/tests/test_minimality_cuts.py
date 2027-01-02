"""Private synthetic PostgreSQL, no provider or live data."""
import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import psycopg
from backfill_teslamate import Backfill
from export_enrich import enrich
from export_parser import parse_for_import
from export_receipts import STAGES, lookup_receipt
from server import HistoryService


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class MinimalityCuts(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                         ("xpengmate_campaign_test","agent",None,""))

    def test_receipt_list_two_queries_matches_exact_lookup(self):
        self.db.execute("""CREATE TEMP TABLE xpengmate_export_imports
            (filename text,sha256 text,timer_start bigint,timer_end bigint,samples int,drives int,charges int,tyre_hours int,
             imported_at timestamp, vin text,verification jsonb)""")
        proofs = [None, '{"version":0}', '{"version":1,"stages":'+__import__("json").dumps(list(STAGES))+'}',
                  '{"version":1,"stages":'+__import__("json").dumps(list(STAGES))+',"pending_corrections":["a"]}']
        for i in range(100):
            self.db.execute("INSERT INTO xpengmate_export_imports VALUES (%s,%s,1,2,3,4,5,6,to_timestamp(%s), 'SYNTH',%s::jsonb)",
                            (str(i),f"{i:064x}",i,proofs[i%4]))
        self.db.execute("INSERT INTO xpengmate_export_imports VALUES ('other',%s,1,2,3,4,5,6,now(),'OTHER',NULL)", ("b"*64,))
        service = HistoryService()
        service._config = {"vin":"SYNTH"}
        db = self.db
        calls=[]
        class Counted:
            def __enter__(self): return self
            def __exit__(self,*exc): pass
            def execute(self,*args,**kwargs):
                calls.append(args[0])
                return db.execute(*args,**kwargs)
        with patch("server.psycopg.connect",return_value=Counted()):
            listed=service._list_imports()
        self.assertEqual(len(listed),100)
        self.assertEqual(len(calls),2)
        for row in listed:
            expected=lookup_receipt(self.db,"SYNTH",row["sha256"])
            self.assertEqual({k:row[k] for k in expected},expected)

    def test_validated_index_is_reused_and_unverified_rejected(self):
        self.db.execute("""CREATE TEMP TABLE positions (id int primary key,car_id int,date timestamp,drive_id int,
            battery_level int,odometer numeric,est_battery_range_km numeric);
            CREATE TEMP TABLE drives (id int,car_id int,start_date timestamp,end_date timestamp);
            CREATE TEMP TABLE xpengmate_import(kind text,source_key text,target_id bigint,PRIMARY KEY(kind,source_key));
            INSERT INTO positions VALUES (1,1,to_timestamp(1000),NULL,NULL,NULL,NULL),
            (2,1,to_timestamp(1000),NULL,42,99,77),(3,2,to_timestamp(1000),NULL,NULL,NULL,NULL)""")
        store=SimpleNamespace(conn=self.db,vin="A",car_id=1,checkpoint=lambda:None)
        with TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.zip"
            with ZipFile(source,"w") as archive:
                archive.writestr("driving_operation_di.csv","timer,vin,cdcu_totalodometer\n1000,A,25\n")
                archive.writestr("driving_power_energy_di.csv","timer,vin,ldcu_bms_soc_disp\n1000,A,22\n")
                archive.writestr("driving_status_di.csv","timer,vin,v\n1000,A,1\n")
            with parse_for_import([str(source)],verified_vin="A",with_index=True) as (_,_,index):
                with patch("export_enrich._stage",side_effect=AssertionError("repeated staging")):
                    with self.assertRaises(ValueError):
                        enrich(store,[str(source)],staged_index=index)
                    self.assertEqual(enrich(store,[str(source)],verified_vin="A",staged_index=index),1)
                    self.assertEqual(enrich(store,[str(source)],verified_vin="A",staged_index=index),0)
                    self.assertEqual(self.db.execute("SELECT battery_level,odometer,est_battery_range_km FROM positions ORDER BY id").fetchall(),
                                     [(22,25,None),(42,99,77),(None,None,None)])

    def test_endpoint_selection_keeps_exact_bounds_and_rejects_ties(self):
        self.db.execute("""CREATE TEMP TABLE positions(id int primary key,car_id int,date timestamp);
            INSERT INTO positions VALUES(1,1,'2026-01-01 10:00:00'),(2,1,'2026-01-01 10:00:01'),
            (3,1,'2026-01-01 10:00:02'),(4,2,'2026-01-01 10:00:00')""")
        worker=object.__new__(Backfill)
        worker.conn=self.db
        worker.car_id=1
        start=datetime(2026,1,1,10)
        end=datetime(2026,1,1,10,0,2)
        self.assertEqual(worker._position_ids(start,end),(1,3))
        self.db.execute("INSERT INTO positions VALUES(5,1,'2026-01-01 10:00:02')")
        self.assertIsNone(worker._position_ids(start,end))
