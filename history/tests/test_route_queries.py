"""Check the actual Grafana route queries with two fixes in one sampling bucket."""
import json
import os
import re
import unittest
from pathlib import Path

import psycopg


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"requires disposable PostgreSQL")
class RouteQueriesTest(unittest.TestCase):
    def test_route_uses_observed_coordinates_including_first_and_last(self):
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as db:
            self.assertEqual(db.execute("SELECT current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
            db.execute("CREATE TEMP TABLE drives(id int,start_date timestamp)")
            db.execute("CREATE TEMP TABLE positions(id int,car_id int,drive_id int,date timestamp,gps_as_of timestamp,latitude float,longitude float)")
            db.execute("""INSERT INTO positions VALUES
                (1,1,NULL,'2020-02-01 00:00:00',NULL,0,0),
                (2,1,NULL,'2020-02-01 00:00:01',NULL,NULL,NULL),
                (3,1,NULL,'2020-02-01 00:00:03','2020-02-01 00:00:02',4,6),
                (4,2,NULL,'2020-02-01 00:00:01',NULL,9,9)""")
            for name,panel,ref in (("trip",6,"A"),("visited",10,"Positions")):
                dashboard=Path(__file__).resolve().parents[2]/"grafana"/"dashboards"/(name+".json")
                query=next(t["rawSql"] for p in json.loads(dashboard.read_text())["panels"] if p["id"]==panel for t in p["targets"] if t["refId"]==ref)
                query=re.sub(r"\$__timeFilter\([^)]+\)","TRUE",query).replace("$car_id","1").replace("$__timezone","UTC")
                query=query.replace("$__timeGroup(fix_time, '5s')","date_bin(interval '5s',fix_time,timestamp '2000-01-01')")
                with self.subTest(dashboard=name):
                    rows=db.execute(query).fetchall()
                    self.assertEqual([(int(x[0].second),*x[1:]) for x in rows],[(0,0,0),(2,4,6)])
