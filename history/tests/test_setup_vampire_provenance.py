"""Legacy range values and efficiency are not evidence of energy drained."""
import json
import os
from pathlib import Path
import unittest

import psycopg

ROOT = Path(__file__).resolve().parents[2] / "grafana/dashboards"


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class SetupVampireProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute(
            "SELECT current_database(),inet_server_addr(),current_setting('listen_addresses')"
        ).fetchone(), ("xpengmate_campaign_test", None, ""))
        self.db.execute("""
            CREATE TEMP TABLE cars(id int, name text, efficiency numeric);
            INSERT INTO cars VALUES(1,'SYNTH',0.2),(2,'OTHER',0.2);
            CREATE TEMP TABLE drives(id int,car_id int,start_date timestamp,end_date timestamp,
              distance numeric,duration_min int,outside_temp_avg numeric,
              start_rated_range_km numeric,end_rated_range_km numeric,
              start_ideal_range_km numeric,end_ideal_range_km numeric,
              start_position_id int,end_position_id int,start_km numeric,end_km numeric);
            CREATE TEMP TABLE positions(id int,battery_level int,usable_battery_level int,odometer numeric);
            CREATE TEMP TABLE charging_processes(car_id int,start_date timestamp,end_date timestamp,
              start_ideal_range_km numeric,end_ideal_range_km numeric,start_rated_range_km numeric,
              end_rated_range_km numeric,start_battery_level int,end_battery_level int,position_id int);
            CREATE TEMP TABLE car_setups(car_id int,aspect text,label text,started_at date,ended_at date);
            CREATE TEMP TABLE states(car_id int,start_date timestamp,end_date timestamp,state text);
            CREATE FUNCTION pg_temp.convert_km(d numeric,u text) RETURNS numeric LANGUAGE SQL
              AS 'SELECT CASE WHEN u = ''mi'' THEN d / 1.609344 ELSE d END';
            CREATE FUNCTION pg_temp.convert_celsius(d numeric,u text) RETURNS numeric LANGUAGE SQL
              AS 'SELECT CASE WHEN u = ''F'' THEN d * 1.8 + 32 ELSE d END';
            INSERT INTO car_setups VALUES(1,'tyres','Winter','2026-01-01',NULL),
              (2,'tyres','Wrong car','2026-01-01',NULL);
            INSERT INTO drives VALUES
             (1,1,'2026-01-10','2026-01-10 01:00',50,60,10,400,350,400,350,1,2,0,50),
             (2,1,'2026-01-10 03:00','2026-01-10 04:00',25,30,20,NULL,NULL,NULL,NULL,3,4,50,75),
             (3,1,'2026-01-10 06:00','2026-01-10 07:00',30,60,30,320,350,320,350,5,6,75,105),
             (4,2,'2026-01-10','2026-01-10 01:00',100,60,99,400,350,400,350,7,8,0,100),
             (5,1,'2026-01-10 09:00','2026-01-10 10:00',35,60,40,330,300,330,300,9,10,105,140);
            INSERT INTO positions VALUES (1,80,80,0),(2,70,70,50),(3,65,65,50),
              (4,60,60,75),(5,NULL,NULL,75),(6,55,55,105),(7,90,90,0),(8,80,80,100),(9,50,50,105),(10,40,40,140);
            INSERT INTO states VALUES(1,'2026-01-10 01:00','2026-01-10 03:00','asleep'),
              (1,'2026-01-10 04:00','2026-01-10 06:00','asleep'),
              (1,'2026-01-10 07:00','2026-01-10 09:00','asleep');
        """)

    def query(self, dashboard, panel):
        p = next(p for p in json.loads((ROOT/(dashboard+".json")).read_text())["panels"]
                 if p["id"] == panel)
        q = p["targets"][0]["rawSql"]
        for a,b in {"${preferred_range}":"rated", "${length_unit}":"km", "$length_unit":"km",
                    "$temp_unit":"C", "$car_id":"1", "$min_distance":"1", "$duration":"0",
                    "$__timezone":"UTC", "$__timeFilter(d.start_date)":"TRUE",
                    "$__timeFilter(start_date)":"TRUE",
                    "convert_km(":"pg_temp.convert_km(", "convert_celsius(":"pg_temp.convert_celsius("}.items():
            q = q.replace(a,b)
        return self.db.execute(q).fetchall()

    def test_setup_unknown_energy_but_measured_cohort_survives(self):
        self.assertEqual(self.query("setups",4),[("Tyres · Winter","tyres",None)])
        month, consumption, tyres = self.query("setups",5)[0]
        self.assertEqual((month.year,month.month,consumption,tyres),(2026,1,None,"Winter"))
        row, = self.query("setups",6)
        self.assertEqual(tuple(row),("SYNTH","tyres","Winter",4,140,None,None,25,40))

    def test_vampire_keeps_parked_gaps_and_measured_soc(self):
        rows = sorted(self.query("vampire-drain",2), key=lambda r:r[0])
        self.assertEqual(len(rows),3)
        for row in rows:
            self.assertEqual((row[4],row[5],row[9],row[10]),(7200,1,None,None))
        self.assertEqual([r[6] for r in rows],[-5,None,-5])
        self.assertEqual(rows[-1][8],20)
