import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

import psycopg
from export_enrich import enrich


@unittest.skipUnless(os.environ.get("XPENGMATE_TEST_DSN"), "disposable test database required")
class EnrichmentTests(unittest.TestCase):
    def test_exact_nearest_ambiguous_existing_and_other_car(self):
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as conn, tempfile.TemporaryDirectory() as tmp:
            # Only session-local temporary tables; no production writes even for a bad DSN.
            conn.execute("""CREATE TEMP TABLE positions (
                id int primary key, car_id int, date timestamp, drive_id int, battery_level int,
                usable_battery_level int, odometer numeric, est_battery_range_km numeric,
                ideal_battery_range_km numeric)""")
            conn.execute("CREATE TEMP TABLE xpengmate_import(kind text,source_key text,target_id bigint,PRIMARY KEY(kind,source_key))")
            conn.execute("CREATE TEMP TABLE drives (id int primary key, car_id int, start_date timestamp, end_date timestamp, start_km numeric, end_km numeric, start_ideal_range_km numeric, end_ideal_range_km numeric, start_rated_range_km numeric, end_rated_range_km numeric)")
            conn.execute("INSERT INTO drives(id,car_id,start_date,end_date,start_km) VALUES (1,1,to_timestamp(990),to_timestamp(1010),100.01)")
            conn.execute("""INSERT INTO positions(id,car_id,date,drive_id,odometer) VALUES
                (1,1,to_timestamp(1000.1),1,99.99),(2,1,to_timestamp(1000.5),1,NULL),
                (3,2,to_timestamp(1000.9),NULL,NULL),(4,1,to_timestamp(1000.8),1,NULL),
                (5,1,to_timestamp(1030),NULL,NULL)""")
            source = Path(tmp, "archive.zip")
            with zipfile.ZipFile(source, "w") as z:
                z.writestr("driving_status_di.csv","timer,vin,v\n995,A,1\n")
                z.writestr("driving_operation_di.csv","timer,vin,cdcu_totalodometer\n995,A,10\n1000.1,A,20\n1000.9,A,30\n")
                z.writestr("driving_power_energy_di.csv","timer,vin,ldcu_bms_soc_disp\n995,A,21\n1000.1,A,22\n1000.9,A,22\n")
            store = SimpleNamespace(conn=conn, car_id=1, vin="A",checkpoint=lambda: None)
            self.assertEqual(enrich(store, str(source)), 3)
            self.assertEqual([(s, float(o) if o is not None else None) for s,o in
                conn.execute("SELECT battery_level,odometer FROM positions ORDER BY id")],
                [(22,99.99),(22,None),(None,None),(22,30),(None,None)])
            self.assertEqual(enrich(store, str(source)), 0)
            self.assertEqual(conn.execute("SELECT kind,source_key,target_id FROM xpengmate_import").fetchall(),
                             [("export-derived-odometer","A:4",4)])
            self.assertEqual(float(conn.execute("SELECT start_km FROM drives").fetchone()[0]),100.01)

    def test_exact_disputed_soc_is_not_replaced_by_agreeing_neighbors(self):
        from export_parser import _stage
        from export_enrich import _nearest
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "one.zip")
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("driving_power_energy_di.csv","timer,vin,ldcu_bms_soc_disp\n999,A,51\n1000,A,30\n1000,A,70\n1001,A,51\n")
                z.writestr("driving_operation_di.csv","timer,vin,cdcu_totalodometer\n1000,A,224\n")
            with _stage([str(path)]) as db:
                self.assertEqual(_nearest(db,1_000_000_000,999_000_000,1_001_000_000,"A"),(None,224,None))
