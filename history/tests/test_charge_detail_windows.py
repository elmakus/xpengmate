"""Real PostgreSQL checks of the actual scoped Grafana queries, independent of UI rendering."""
import json
import os
from pathlib import Path
import re
import unittest
import psycopg

DASH = Path(__file__).resolve().parents[2] / "grafana/dashboards"

@unittest.skipUnless(os.environ.get("XPENGMATE_TEST_DSN"), "disposable database required")
class ChargeWindows(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("select current_database(),inet_server_addr()").fetchone(),
                         ("xpengmate_campaign_test", None))
        self.db.execute("""CREATE TEMP TABLE charging_processes(id int, car_id int, start_date timestamp,
          end_date timestamp, cost numeric, charge_energy_added numeric, charge_energy_used numeric,
          end_battery_level int,duration_min int);
          CREATE TEMP TABLE charges(id int, charging_process_id int, date timestamp,
          charger_power numeric, charger_phases smallint, charger_voltage smallint,
          charger_actual_current smallint, charger_pilot_current smallint, battery_level int,
          battery_heater_on bool,battery_heater bool, fast_charger_present bool,
          rated_battery_range_km numeric,outside_temp numeric);
          INSERT INTO charging_processes(id, car_id,start_date) VALUES
          (10,1,'2026-01-01'),(11,2,'2026-01-01'),(9,1,'2025-12-31');
          INSERT INTO charges SELECT i,10,'2026-01-01'::timestamp + i*interval '1 min',
          CASE WHEN i <= 16 THEN 2.3 ELSE 6.9 END,CASE WHEN i <= 16 THEN 1 ELSE 3 END,
          230,10,12,50,false,false,true,false::int,12 FROM generate_series(1,32) i;
          UPDATE charges SET fast_charger_present=false WHERE charging_process_id=10;
          INSERT INTO charges SELECT 500,11,'2026-01-01 00:32',60,NULL,700,155,40,20,false,false,true,80,20;
          INSERT INTO charges SELECT 33,10,'2026-01-01 00:32',0,NULL,0,0,0,51,false,false,NULL,83,12;
          CREATE FUNCTION pg_temp.convert_km(numeric,text) RETURNS numeric LANGUAGE sql AS 'select $1';
          CREATE FUNCTION pg_temp.convert_celsius(numeric,text) RETURNS numeric LANGUAGE sql AS 'select $1';""")

    def runq(self, dash, panel, target=None, sid=10, car=1):
        d=json.loads((DASH / (dash+".json")).read_text())
        ts=next(p for p in d["panels"] if p["id"]==panel)["targets"]
        q=(ts[0] if target is None else next(t for t in ts if t["refId"]==target))["rawSql"]
        q=q.replace("$car_id",str(car)).replace("$charging_process_id",str(sid)).replace("${preferred_range}","rated")
        q=q.replace("$length_unit","km").replace("$temp_unit","C").replace("convert_km(","pg_temp.convert_km(").replace("convert_celsius(","pg_temp.convert_celsius(")
        q=re.sub(r"\$__timeFilter\(([^)]+)\)",r"(\1 = timestamp '2026-01-01 00:32')",q)
        q=re.sub(r"\$__timeGroupAlias\(([^,]+),\$__interval\)",r"\1",q)
        q=re.sub(r"\$__time\(([^)]+)\)",r"\1",q)
        return self.db.execute(q).fetchall()

    def test_whole_session_detects_phase_groups_before_clipping_and_never_mixes_cars(self):
        rows=self.runq("internal/charge-details",2)
        self.assertEqual([(r[1],r[6],r[7],r[8]) for r in rows],[(50,3,10,12),(51,None,None,None)])
        self.assertEqual(self.runq("internal/charge-details",13)[0][1],(rows[0][2]+rows[1][2])/2)
        self.assertEqual(self.runq("internal/charge-details",2,sid=11),[])
        self.assertEqual(self.runq("internal/charge-details",13,sid=11),[])
        self.assertEqual(self.runq("internal/charge-details",16)[0][0],31*60)
        self.assertIsNone(self.runq("internal/charge-details",16,sid=11)[0][0])
        self.db.execute("UPDATE charges SET charger_actual_current=155,charger_voltage=230 WHERE charging_process_id=10")
        self.assertTrue(self.runq("internal/charge-details",13))

    def test_open_closed_empty_ties_and_late_child(self):
        self.assertEqual(self.runq("overview",11)[0][1],0)
        self.assertEqual(self.runq("overview",10)[0][1],0)
        self.assertEqual(self.runq("overview",11,car=2)[0][1],60)
        self.db.execute("UPDATE charging_processes SET end_date='2026-01-01 00:01' WHERE id=10")
        self.assertEqual(self.runq("overview",11),[])
        # Session duration uses all owned children despite an earlier summary endpoint.
        self.assertEqual(self.runq("internal/charge-details",16)[0][0],31*60)
        self.db.execute("INSERT INTO charging_processes(id,car_id,start_date) VALUES (12,1,'2026-01-01')")
        self.assertEqual(self.runq("overview",11),[])
        self.assertIsNone(self.runq("internal/charge-details",16,sid=12)[0][0])
        self.assertEqual(self.runq("charges",17)[0][0],12)
