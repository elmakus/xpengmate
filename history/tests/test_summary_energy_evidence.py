"""Run the actual panel SQL against synthetic two-car mixed-source measurements."""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import unittest

import psycopg
from psycopg.rows import dict_row


D = Path(__file__).resolve().parents[2] / "grafana/dashboards"


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class SummaryEnergyEvidence(unittest.TestCase):
    def setUp(self):
        self.c = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.c.close)
        self.assertEqual(self.c.execute("SELECT current_database(),inet_server_addr()").fetchone(),
                         ("xpengmate_campaign_test", None))
        self.c.execute("""CREATE TEMP TABLE cars(id int PRIMARY KEY,efficiency numeric);
          CREATE TEMP TABLE drives(id int PRIMARY KEY,car_id int,start_date timestamp,end_date timestamp,
            distance numeric,start_rated_range_km numeric,end_rated_range_km numeric);
          CREATE TEMP TABLE addresses(id int, name text,road text,house_number text,city text,neighbourhood text);
          CREATE TEMP TABLE geofences(id int,name text);
          CREATE TEMP TABLE positions(id int,latitude double precision,longitude double precision,odometer numeric);
          CREATE TEMP TABLE charging_processes(id int PRIMARY KEY,car_id int,geofence_id int,
            position_id int,address_id int,start_date timestamp,end_date timestamp,
            start_battery_level int,end_battery_level int,start_rated_range_km numeric,end_rated_range_km numeric,
            outside_temp_avg numeric,charge_energy_added numeric,charge_energy_used numeric,cost numeric,duration_min int);
          CREATE TEMP TABLE charges(charging_process_id int,charger_voltage numeric,fast_charger_present boolean,charger_phases int);
          CREATE FUNCTION pg_temp.convert_km(numeric,text) RETURNS numeric LANGUAGE sql AS 'select $1';
          CREATE FUNCTION pg_temp.convert_celsius(numeric,text) RETURNS numeric LANGUAGE sql AS 'select $1';
          INSERT INTO cars VALUES (1,.16),(2,.15);
          INSERT INTO drives VALUES
            (10,1,'2026-01-01','2026-01-02',10,300,296),(20,2,'2026-01-01','2026-01-02',1,400,300);
          INSERT INTO charging_processes(id,car_id,charge_energy_added,charge_energy_used,cost,duration_min,start_date,end_date)
          SELECT id,car,pack,input,cost,10,'2026-01-01'::timestamp + id * interval '1 hour',
          '2026-01-01'::timestamp + id * interval '1 hour' + interval '10 minutes'
          FROM (VALUES (1,1,8,NULL::numeric,100),(2,1,10,12,12),(3,1,NULL,10,0),(4,1,4,5,NULL),
             (5,2,0,12,0),(6,1,NULL,0,2),(7,1,12,10,10)) s(id,car,pack,input,cost);
          INSERT INTO charges SELECT id,230,false,1 FROM charging_processes;""")

    def panel(self, name, num, car=1, *, verified=False, target=0):
        p=next(p for p in json.loads((D/(name+".json")).read_text())["panels"] if p["id"]==num)
        q=p["targets"][target]["rawSql"]
        for k,v in {"${preferred_range}":"rated","${geofence:pipe}":"-1","$geofence":"1",
                    "$car_id":str(car),"$drive_id":"10","$charging_process_id":"7","$length_unit":"km","$temp_unit":"C",
                    "$location":"","$min_duration_min":"0","$charge_type":"'AC','DC','Unknown'","$cost":""}.items():
            q=q.replace(k,v)
        q=re.sub(r"\$__timeFilter\([^)]*\)", "TRUE", q)
        q=q.replace("convert_km(","pg_temp.convert_km(").replace("convert_celsius(","pg_temp.convert_celsius(")
        if verified:
            src="SELECT NULL::int AS car_id, NULL::int AS drive_id, NULL::numeric AS kwh_per_km WHERE FALSE"
            self.assertIn(src,q)
            q=q.replace(src,"SELECT 1 AS car_id,10 AS drive_id,0.2::numeric AS kwh_per_km")
        with self.c.cursor(row_factory=dict_row) as cur:
            return cur.execute(q).fetchall()

    def test_recorded_charger_input_and_genuine_zero_survive(self):
        rows={r["id"]:r for r in self.panel("charges",6)}
        self.assertEqual(set(rows),{1,2,3,4,6,7})
        self.assertIsNone(rows[1]["charge_energy_used"])
        self.assertEqual(rows[1]["cost"],100)
        self.assertIsNone(rows[1]["cost_per_kwh"])
        self.assertIsNone(rows[1]["charging_efficiency"])
        self.assertEqual(rows[7]["charging_efficiency"],Decimal("1.2")) # Preserve paired disagreement, do not clamp.
        self.assertIsNone(rows[6]["cost_per_kwh"])
        self.assertEqual(rows[6]["charge_energy_used"],0)
        self.assertEqual(rows[3]["cost_per_kwh"],0)
        for name,p in [("charges",6),("trip",36)]:
            (zero,)=self.panel(name,p,2)
            self.assertEqual((zero["id"],zero["charge_energy_used"],zero["charge_energy_added"],zero["cost"]),(5,12,0,0))
        self.assertEqual(self.panel("internal/charge-details",8,target=2)[0]["Efficiency"],120)
        self.c.execute("DELETE FROM charges WHERE charging_process_id=5")
        self.assertEqual(self.panel("trip",40,2,target=1),[{"metric":"Total Energy added (Unknown)","energy_added":0}])
        totals=self.panel("visited",7)[0]
        self.assertEqual(totals["Total Energy added"],34)
        self.assertEqual(totals["Total Energy used"],37)
        self.assertAlmostEqual(totals["Charging Efficiency"],Decimal(26)*100/27)
        self.assertEqual(list(self.panel("visited",7,2)[0].values()),[0,12,0])

    def test_dynamic_range_cannot_create_consumption_in_any_summary(self):
        for f,p in [("overview",14),("overview",22),("internal/drive-details",12),("internal/drive-details",18)]:
            self.assertEqual(list(self.panel(f,p)[0].values()),[None],(f,p))
        self.assertEqual(self.panel("internal/drive-details",12,2),[])
        for f,p,expected in [("overview",14,80),("internal/drive-details",12,Decimal(".8")),
                             ("internal/drive-details",18,80)]:
            self.assertEqual(list(self.panel(f,p,verified=True)[0].values()),[expected],(f,p))
