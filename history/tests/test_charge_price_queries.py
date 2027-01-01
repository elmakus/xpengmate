"""Execute the actual geofence and Grafana SQL with a transaction-local synthetic schema."""
import json
import os
from pathlib import Path
import re
import unittest

import psycopg


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class ChargePriceQueries(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("SELECT current_database(),inet_server_addr()").fetchone(),
                         ("xpengmate_campaign_test", None))
        self.db.execute("""
          CREATE TEMP TABLE charging_processes (id int PRIMARY KEY, car_id int DEFAULT 1,
            geofence_id int DEFAULT 1, start_date timestamp DEFAULT '2024-01-01',
            end_date timestamp DEFAULT '2024-01-01 00:10', duration_min int DEFAULT 10,
            cost numeric, charge_energy_added numeric, charge_energy_used numeric);
          CREATE TEMP TABLE charges (charging_process_id int, charger_phases int, fast_charger_present bool);
          CREATE TEMP TABLE geofences (id int PRIMARY KEY, billing_type text, cost_per_unit numeric, session_fee numeric);
        """)

    def query(self, name, panel, target=0):
        q = json.loads((ROOT / "grafana" / "dashboards" / (name + ".json")).read_text())["panels"][panel]["targets"][target]["rawSql"]
        q = re.sub(r"\$__timeFilter\([^)]+\)", "TRUE", q)
        return q.replace("${geofence:pipe}", "-1").replace("$geofence", "1").replace("$car_id", "1").replace("$min_duration", "0").replace("$__timeTo()", "'2024-01-02'::timestamp").replace("$__timeFrom()", "'2023-12-30'::timestamp")

    def test_unknown_price_is_not_final_or_free(self):
        body = (ROOT / "elixir/lib/teslamate/locations.ex").read_text().split("def calculate_charge_costs(",1)[1]
        sql = body.split('query = """',1)[1].split('"""',1)[0].replace("$1", "%s")
        self.db.execute("INSERT INTO geofences VALUES (1,'per_kwh',1.25,2),(2,'per_minute',0.5,2),(3,'per_kwh',NULL,3),(4,'per_kwh',0,NULL)")
        self.db.execute("""INSERT INTO charging_processes(id,geofence_id,charge_energy_used,duration_min,cost)
          VALUES (1,1,NULL,20,NULL),(2,2,5,NULL,NULL),(3,3,NULL,NULL,NULL),(4,4,NULL,NULL,NULL),
                 (5,1,4,10,NULL),(6,1,NULL,NULL,7),(7,1,0,8,NULL)""")
        self.db.execute("INSERT INTO charging_processes(id,geofence_id,charge_energy_used,charge_energy_added) VALUES (8,1,4,10),(9,1,NULL,10),(10,1,-1,10)")
        for g in range(1,5):
            self.db.execute(sql, [g])
        self.assertEqual([r[0] for r in self.db.execute("SELECT cost FROM charging_processes ORDER BY id")],
                         [None, None, 3, 0, 7, 7, 2, 7, None, None])

    def test_cost_per_kwh_uses_same_rows_and_handles_zero(self):
        self.db.execute("""INSERT INTO charging_processes(id,cost,charge_energy_used) VALUES
          (1,10,10),(2,100,NULL),(3,NULL,20),(4,10,10),(5,100,NULL),(6,NULL,20);
          INSERT INTO charges VALUES (1,NULL,true),(2,NULL,true),(3,NULL,true),(4,3,false),(5,3,false),(6,3,false)""")
        self.db.execute("UPDATE charging_processes SET charge_energy_added=30 WHERE id IN (1,4)")
        for panel in (6,7,8):
            self.assertEqual(self.db.execute(self.query("charging-stats",panel)).fetchone()[0],1)
        self.db.execute("UPDATE charging_processes SET cost=0 WHERE id IN (1,4)")
        self.assertEqual(self.db.execute(self.query("charging-stats",6)).fetchone()[0],0)
        self.db.execute("UPDATE charging_processes SET charge_energy_used=0")
        self.assertIsNone(self.db.execute(self.query("charging-stats",7)).fetchone()[0])

    def test_unknown_energy_keeps_interval_and_known_input(self):
        self.db.execute("""INSERT INTO charging_processes(id,charge_energy_added,charge_energy_used)
          VALUES (1,NULL,3),(2,NULL,NULL),(3,0,0);
          INSERT INTO charges VALUES(1,NULL,true)""")
        time = self.db.execute(self.query("trip",3,1)).fetchall()
        self.assertEqual({k:int(v) for _,v,k in time},{"charging (Unknown)":600,"charging (DC)":600})
        health = self.db.execute(self.query("battery-health",3)).fetchall()
        self.assertEqual([(v,k) for _,v,k in health], [(3,"DC")])
