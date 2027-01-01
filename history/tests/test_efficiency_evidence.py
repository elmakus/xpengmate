"""Exercise dashboard calculations on synthetic evidence only, never qualify a real car by identity."""
from decimal import Decimal as N
import json
import os
from pathlib import Path
import re
import unittest
import psycopg

D = Path(__file__).resolve().parents[2] / "grafana/dashboards"

@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "disposable PostgreSQL required")
class EfficiencyEvidence(unittest.TestCase):
    def setUp(self):
        self.db=psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("select current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
        self.db.execute("""CREATE TEMP TABLE cars(id int primary key,efficiency numeric);
          CREATE TEMP TABLE drives(id int primary key,car_id int,start_date timestamp,end_date timestamp,
          start_km numeric,end_km numeric,distance numeric,duration_min int,start_rated_range_km numeric,
          end_rated_range_km numeric,start_ideal_range_km numeric,end_ideal_range_km numeric,outside_temp_avg numeric);
          CREATE TEMP TABLE positions(id int,car_id int,drive_id int,date timestamp,odometer numeric,rated_battery_range_km numeric);
          CREATE TEMP TABLE charging_processes(id int, car_id int, start_date timestamp,end_date timestamp,position_id int,
          start_rated_range_km numeric,end_rated_range_km numeric,charge_energy_added numeric,charge_energy_used numeric);
          CREATE FUNCTION pg_temp.convert_km(numeric,text) RETURNS numeric LANGUAGE sql AS
          'select case when $2=''mi'' then $1/1.609344 else $1 end';
          CREATE FUNCTION pg_temp.convert_celsius(numeric,text) RETURNS numeric LANGUAGE sql AS 'select $1';
          INSERT INTO cars VALUES (1,1.5),(2,2);
          INSERT INTO drives VALUES (1,1,'2026-01-01','2026-01-02',0,100,100,60,300,200,310,210,15),
          (2,2,'2026-01-01','2026-01-02',100,900,800,60,900,200,910,210,15);
          INSERT INTO charging_processes(id,car_id,start_date,charge_energy_added,charge_energy_used) VALUES
          (1,1,'2026-01-01',10,12),(2,1,'2026-01-01',100,NULL),(3,1,'2026-01-01',NULL,20),
          (4,1,'2026-01-01',0,0),(5,2,'2026-01-01',100,900);""")

    def query(self,idx,unit='km',verified=False):
        p=next(x for x in json.loads((D/'efficiency.json').read_text())['panels'] if x['id']==idx)
        q=p['targets'][0]['rawSql']
        q=q.replace('$car_id','1').replace('$length_unit',unit).replace('$min_distance','0').replace('${preferred_range}','rated').replace('$temp_unit','C')
        q=q.replace('convert_km(', 'pg_temp.convert_km(').replace('convert_celsius(', 'pg_temp.convert_celsius(')
        q=re.sub(r'\$__timeFilter\([^)]*\)','TRUE',q)
        q=q.replace('$__timeGroupAlias(start_date, $__interval, NULL)',"date_trunc('day',start_date) AS time")
        if verified:
            stub='SELECT NULL::int AS car_id, NULL::int AS drive_id, NULL::numeric AS kwh_per_km WHERE FALSE'
            self.assertIn(stub,q)
            q=q.replace(stub,'SELECT * FROM (VALUES (1,1,0.1::numeric),(1,3,0.1::numeric),(1,4,0.1::numeric),(1,5,0.1::numeric)) proof(car_id,drive_id,kwh_per_km)')
        return self.db.execute(q).fetchall()

    def test_unsupported_factor_is_unavailable_but_activity_and_observed_energy_stay(self):
        self.assertEqual(self.query(6)[0][0],100)
        self.assertEqual(self.query(19),[(4,110)])
        for i in (2,16,17,18):
            self.assertEqual(self.query(i),[])
        for i in (4,8):
            self.assertIsNone(self.query(i)[0][0])

    def test_verified_control_weighted_units_and_no_implied_charging_factor(self):
        for unit,factor in [('km',N('1')),('mi',N('1.609344'))]:
            self.assertAlmostEqual(self.query(4,unit,True)[0][0],10*factor)
            self.assertAlmostEqual(self.query(8,unit,True)[0][0],12*factor)
            self.assertAlmostEqual(self.query(2,unit,True)[0][2],10*factor)
            self.assertAlmostEqual(self.query(16,unit,True)[0][1],10*factor)
            self.assertAlmostEqual(self.query(17,unit,True)[0][1],10*factor)
        self.db.execute("UPDATE charging_processes SET charge_energy_used=NULL")
        self.assertIsNone(self.query(8,verified=True)[0][0])

    def test_speed_numeric_bins_and_distinct_point_one_threshold(self):
        self.db.execute("""INSERT INTO drives SELECT 3,1,'2026-01-01','2026-01-02',0,20,20,60,300,280,300,280,15;
        INSERT INTO drives SELECT 4,1,'2026-01-02','2026-01-03',0,10,10,60,5,4.9,5,4.9,15;
        INSERT INTO drives SELECT 5,1,'2026-01-02','2026-01-03',0,10,10,0,300,280,300,280,15;""")
        self.assertEqual([r[0] for r in self.query(17,verified=True)],[20,100])
        self.assertEqual(len(self.query(16,verified=True)),2)
        self.assertAlmostEqual(self.query(16,verified=True)[1][1],N('0.1'))

    def test_adjacent_drive_ids_same_clock_and_48_hour_boundary(self):
        dash=json.loads((D/'trip.json').read_text())
        q=next(x for x in dash['panels'] if x['id']==32)['targets'][0]['rawSql']
        self.db.execute("UPDATE drives SET start_date='2026-01-01',end_date='2026-01-01 00:02',start_km=0,end_km=1,distance=1 WHERE id=1")
        self.db.execute("""INSERT INTO drives(id,car_id,start_date,end_date,start_km,end_km,distance)
          VALUES (3,1,'2026-01-01 00:02','2026-01-01 00:03',99,100,1),(4,1,'2026-01-01 00:04',NULL,105,NULL,NULL);
          INSERT INTO positions VALUES (1,1,1,'2026-01-01 00:01',0,100),(2,1,1,'2026-01-01 00:02',1,99),
          (4,1,3,'2026-01-01 00:03',100,97),(3,1,3,'2026-01-01 00:02',99,98),
          (5,2,2,'2026-01-01 00:02',450,300);""")
        q=re.sub(r'\$__timeFilter\([^)]*\)','TRUE',q).replace('$car_id','1').replace('${preferred_range}','rated')
        q=q.replace('${__from:date:seconds}','0').replace('convert_km(', 'pg_temp.convert_km(').replace('$length_unit','km')
        # Observe the actual intermediate row attribution; no alternative step query.
        for hours,expected in [(47,2),(48,2),(49,2)]:
            active=q.replace('${__to:date:seconds}',str(hours*3600))
            # Replacement before slicing changes the offset; locate SELECT in the interpolated SQL.
            step=active[:active.rindex("\nselect\n")]+" SELECT sum(distance) FROM final"
            self.assertEqual(self.db.execute(step).fetchone()[0],expected)
            self.assertEqual(self.db.execute(active).fetchone()[1:],(None,None))
