"""Run Battery Health's real Grafana queries against synthetic, transaction-local tables."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import unittest

import psycopg

DASH = Path(__file__).resolve().parents[2] / "grafana/dashboards/battery-health.json"
EPOCH = datetime(2026, 1, 1)
D = Decimal


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class BatteryHealth(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("SELECT current_database(),inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                         ("xpengmate_campaign_test", None, ""))
        self.db.execute("""
          CREATE TEMP TABLE cars(id int primary key,settings_id int,name text,efficiency numeric);
          CREATE TEMP TABLE car_settings(id int primary key,usable_kwh_new numeric(5,2),lfp_battery bool);
          CREATE TEMP TABLE charging_processes(id int primary key,car_id int,start_date timestamp,end_date timestamp,
            start_battery_level int,end_battery_level int,position_id int,charge_energy_added numeric,charge_energy_used numeric);
          CREATE TEMP TABLE xpengmate_export_charge_coverage(charging_process_id int primary key,
            duration_s numeric,pack_s numeric,input_s numeric,pack_observed_kwh numeric,input_observed_kwh numeric);
          CREATE TEMP TABLE positions(id int primary key, car_id int,date timestamp,battery_level int,usable_battery_level int,
            odometer numeric,rated_battery_range_km numeric,ideal_battery_range_km numeric,est_battery_range_km numeric);
          CREATE TEMP TABLE charges(id int,charging_process_id int,date timestamp,usable_battery_level int,
            rated_battery_range_km numeric,ideal_battery_range_km numeric,charger_phases int,fast_charger_present boolean);
          INSERT INTO cars VALUES(1,20,'Same',0.15),(2,10,'Same',1.0),(3,30,'Other',1.0);
          INSERT INTO car_settings VALUES(10,75,false),(20,100,false),(30,NULL,false);
          CREATE TEMP TABLE marked_samples(car_id int, session_id int, sampled_at timestamp,
            rated_km numeric,ideal_km numeric,usable_soc numeric,kwh_per_rated_km numeric);
        """)
        # Use the conversion actually shipped by the app (including its unit/precision).
        migration = DASH.parents[2] / "elixir/priv/repo/migrations/20190729142656_add_conversion_functions.exs"
        ddl = migration.read_text().split("CREATE FUNCTION convert_km", 1)[1].split('"""', 1)[0]
        self.db.execute("CREATE FUNCTION pg_temp.convert_km" + ddl)
        dashboard = json.loads(DASH.read_text())
        self.variables = {v["name"]:v for v in dashboard["templating"]["list"]}
        self.panels = {p["id"]:p for p in dashboard["panels"]}
        self.assertEqual(self.variables["aux"]["definition"],self.variables["aux"]["query"])
        self.assertNotIn("custom_kwh_new",json.dumps(dashboard))
        self.assertNotIn("custom_max_range",json.dumps(dashboard))

    def charge(self, key, pack, gain, *, car=1, idx=None, inlet=None, pack_s=600, input_s=None, edges=True):
        start = EPOCH + timedelta(days=key if idx is None else idx)
        end = start+timedelta(minutes=10)
        soc = 40
        self.db.execute("INSERT INTO charging_processes VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (key,car,start,end,soc,soc+gain,key*2,pack,inlet))
        self.db.execute("INSERT INTO xpengmate_export_charge_coverage VALUES (%s,600,%s,%s,%s,%s)",
                        (key,pack_s,(600 if inlet is not None else 0) if input_s is None else input_s,pack,inlet))
        if edges:
            for off,t,level in ((0,start,soc),(1,end,soc+gain)):
                self.db.execute("INSERT INTO positions VALUES (%s,%s,%s,%s,%s,%s,250,250,250)",
                                (key*2+off,car,t,level,level,1000+key))
        return start,end

    def aux(self, car=1, standard=False):
        sql=self.variables["aux"]["query"].replace("$car_id",str(car))
        if standard:
            # Substitute ONLY the source of independently marked synthetic observations. The current XPeng
            # schema does not mark standardized data. Keep eligibility, latest, range and capacity SQL real.
            a,b=sql.index("SELECT NULL::int AS car_id"),sql.index(" WHERE FALSE")+len(" WHERE FALSE")
            sql=sql[:a]+"SELECT * FROM marked_samples"+sql[b:]
        return json.loads(self.db.execute(sql).fetchone()[0],parse_float=D)

    def panel(self, panel, ref=0, car=1, standard=False, unit="km", pref="rated"):
        sql=self.panels[panel]["targets"][ref]["rawSql"]
        # Pass the same JSON Grafana would render; converting numbers to strings preserves numeric precision.
        v=json.dumps(self.aux(car,standard),default=str)
        sql=sql.replace("$aux",v).replace("$car_id",str(car)).replace("$length_unit",unit).replace("$preferred_range",pref)
        sql=sql.replace("$__timezone","Europe/Zurich").replace("convert_km(","pg_temp.convert_km(")
        return self.db.execute(sql).fetchall()

    def test_settings_only_and_untrusted_legacy_ranges(self):
        for car,nominal in [(1,100),(2,75),(3,None)]:
            self.assertEqual(self.panel(13,car=car),[(nominal,None,None,None)])
            for p in (12,17,32):self.assertEqual(self.panel(p,car=car),[(None,)])
        self.db.execute("INSERT INTO positions VALUES (1,1,now(),61,61,100,500,600,800)")
        self.assertEqual(self.panel(25)[0][0],61)
        self.assertIsNone(self.panel(27)[0][0])
        self.assertEqual(self.panel(14),[(None,None,None)])
        self.db.execute("UPDATE positions SET rated_battery_range_km=750, ideal_battery_range_km=900,est_battery_range_km=1200")
        self.assertEqual(self.panel(14),[(None,None,None)])
        self.assertEqual(self.panel(32),[(None,)])

    def test_owner_capacity_reference_80_is_not_an_estimate(self):
        self.db.execute("UPDATE car_settings SET usable_kwh_new=80 WHERE id=20")
        self.assertEqual(self.panel(13), [(80,None,None,None)])
        self.assertEqual(self.panel(13,car=2), [(75,None,None,None)])
        self.charge(1,8,10)
        self.assertEqual(self.aux()["CurrentCapacity"],80)
        self.assertEqual(self.panel(13)[0][:2], (80,80))
        self.assertEqual(self.panel(13,car=3), [(None,None,None,None)])

    def test_recent_eligible_filtered_before_limit_and_tie(self):
        self.charge(1,10,10)
        self.assertEqual(self.aux()["CurrentCapacity"],100)
        self.charge(2,16,20)
        self.assertAlmostEqual(float(self.aux()["CurrentCapacity"]),2600/30,10)
        # Nine, ten, then eleven eligible sessions. Oldest date has two ids with different energy.
        for key in range(3,10):
            self.charge(key,8,10,idx=1 if key==3 else key)
        self.assertAlmostEqual(float(self.aux()["CurrentCapacity"]),8200/100,10)
        self.charge(10,8,10)
        self.assertAlmostEqual(float(self.aux()["CurrentCapacity"]),9000/110,10)
        self.charge(11,8,10)
        self.assertAlmostEqual(float(self.aux()["CurrentCapacity"]),8800/110,10)
        untouched=self.aux()["CurrentCapacity"]
        self.charge(12,8,10,pack_s=599)
        self.charge(13,30,10,edges=False)
        self.charge(14,None,10,inlet=33,pack_s=0)
        self.charge(15,0,10)
        self.charge(16,1,10)
        self.charge(17,8,4)
        self.charge(18,8,10);self.db.execute("UPDATE xpengmate_export_charge_coverage SET pack_observed_kwh=7 WHERE charging_process_id=18")
        self.charge(19,8,10);self.db.execute("UPDATE charging_processes SET end_date=NULL WHERE id=19")
        self.charge(20,8,10);self.db.execute("UPDATE positions SET date=date + interval '1 second' WHERE id=40")
        self.charge(21,8,10);self.db.execute("INSERT INTO positions SELECT 1000,car_id,date,41,41,odometer,0,0,0 FROM positions WHERE id=42")
        self.charge(22,8,10);self.db.execute("UPDATE xpengmate_export_charge_coverage SET pack_s=dur.s,duration_s=dur.s FROM (SELECT 599 AS s) dur WHERE charging_process_id=22")
        self.charge(23,30,10,car=2)
        self.assertEqual(self.aux()["CurrentCapacity"],untouched)
        self.assertEqual(self.aux(2)["CurrentCapacity"],300)

    def test_soc_and_stored_energy_during_missing_ranges(self):
        self.charge(1,8,10)
        self.assertEqual(self.panel(27)[0][0],40)
        self.db.execute("""INSERT INTO charges VALUES(1,1,'2026-01-02 00:12',99,0,0,NULL,NULL);
          INSERT INTO positions VALUES (15,1,'2026-01-03',0,0,100,NULL,NULL,NULL)""")
        self.assertEqual(self.panel(25)[0][0],0)
        self.assertEqual(self.panel(27)[0][0],0)
        self.assertEqual(self.panel(12),[(80,)])
        self.assertEqual(self.panel(17),[(20,)])
        self.db.execute("UPDATE car_settings SET usable_kwh_new=NULL WHERE id=20")
        self.assertEqual(self.panel(12),[(None,)])
        self.assertEqual(self.panel(17),[(None,)])

    def test_pack_input_cycle_and_partial_are_not_substituted(self):
        self.charge(1,8,10,inlet=10)
        self.charge(2,None,0,inlet=20,pack_s=0,edges=False)
        self.charge(3,3,0,pack_s=240,edges=False)
        self.charge(4,0,0,inlet=6,edges=False)
        self.charge(5,-2,0,edges=False)
        self.charge(6,20,20,car=2,inlet=20)
        self.db.execute("INSERT INTO charges VALUES(1,1,NULL,NULL,NULL,NULL,3,false),(2,2,NULL,NULL,NULL,NULL,NULL,true),(3,4,NULL,NULL,NULL,NULL,3,true)")
        self.assertEqual({k:v for _,v,k in self.panel(34)},{"AC":10,"DC":20,"Unknown":6})
        self.assertEqual([self.panel(36,n)[0][0] for n in range(5)],[5,0,6,36,D('0.5')])
        self.db.execute("DELETE FROM xpengmate_export_charge_coverage")
        self.assertEqual([self.panel(36,n)[0][0] for n in range(5)],[5,None,None,36,None])
        self.charge(7,None,0,inlet=0,car=3,pack_s=0,edges=False)
        self.assertEqual(self.panel(36,3,car=3),[(0,)])

    def test_mileage_reference_bins_and_evidence(self):
        for key,idx,pack in [(1,13,8),(2,14,10),(3,15,12)]:
            self.charge(key,pack,10,idx=idx)
        self.assertEqual([r[1:] for r in self.panel(28,1)],[(90,90,'2026011'),(120,120,'2026012')])
        self.assertEqual([r[1:] for r in self.panel(28,0)],[(80,80,'2026-01-14'),(100,100,'2026-01-15'),(120,120,'2026-01-16')])
        self.db.execute("UPDATE positions SET odometer=NULL WHERE id=2; UPDATE charging_processes SET position_id=2 WHERE id=2")
        self.assertEqual(len(self.panel(28,0)),1)
        self.db.execute("UPDATE car_settings SET usable_kwh_new=NULL WHERE id=20")
        self.assertEqual(self.panel(28,0)[0][1:3],(120,None))

    def test_marked_standard_source_control_and_mixed_times(self):
        t,u=self.charge(1,20,0,car=2,pack_s=400,edges=False)
        self.db.execute("INSERT INTO marked_samples VALUES(2,1,%s,225,270,50,.15),(2,1,%s,500,800,50,.15)",(u,u+timedelta(minutes=1)))
        self.assertEqual(self.panel(14,car=2),[(None,None,None)])
        for pref, want in [('rated',(500,450,50)),('ideal',(600,540,60))]:
            self.assertEqual(self.panel(14,car=2,standard=True,pref=pref),[want])
            miles=self.panel(14,car=2,standard=True,pref=pref,unit="mi")[0]
            for v,w in zip(miles,want):self.assertAlmostEqual(float(v),w/1.60934,10)
        self.db.execute("UPDATE charging_processes SET charge_energy_added=14.99 WHERE id=1")
        self.assertIsNone(self.aux(2,True)["CurrentCapacity"])
        self.db.execute("UPDATE charging_processes SET charge_energy_added=20 WHERE id=1")
        self.assertEqual(self.panel(17,car=2,standard=True),[(10,)])
        self.assertEqual(self.panel(32,car=2,standard=True),[(150,)])
        self.assertEqual(self.aux(2,True)['EstimatedMax'],D('67.5'))
        self.assertIsNone(self.aux(1,True)['CurrentCapacity'])
        self.db.execute("UPDATE marked_samples SET ideal_km=NULL WHERE sampled_at=%s",(u,))
        self.assertEqual(self.panel(14,car=2,standard=True,pref="ideal"),[(None,None,None)])
        self.db.execute("INSERT INTO marked_samples SELECT car_id,session_id,sampled_at,rated_km+1,ideal_km,usable_soc,kwh_per_rated_km FROM marked_samples WHERE sampled_at=%s",(u,))
        self.assertEqual(self.panel(14,car=2,standard=True),[(None,None,None)])
        self.db.execute("UPDATE marked_samples SET rated_km=0")
        self.assertEqual(self.panel(14,car=2,standard=True),[(None,None,None)])

    def test_standard_last_ten_mean_separate_from_measured_pack(self):
        for k in range(1,12):
            _,end=self.charge(k,20,0,car=2,pack_s=400,edges=False)
            self.db.execute("INSERT INTO marked_samples VALUES(2,%s,%s,%s,NULL,50,.1)",(k,end,k*50))
        # Eligible standardized capacities 10,20,...,110. Last ten average 65; max 110.
        a=self.aux(2,True);self.assertEqual((a['CurrentCapacity'],a['EstimatedMax']),(65,110))
        self.charge(12,8,10,car=2)
        self.assertEqual(self.aux(2,True)['CurrentCapacity'],80)
