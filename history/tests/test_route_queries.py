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

    def test_selected_drive_and_parked_acquisition_time(self):
        base=Path(__file__).resolve().parents[2]/"grafana"/"dashboards"
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as db:
            self.assertEqual(db.execute("SELECT current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
            db.execute("CREATE TEMP TABLE drives(id int,start_date timestamp)")
            db.execute("CREATE TEMP TABLE positions(id int,car_id int,drive_id int,date timestamp,gps_as_of timestamp,latitude float,longitude float)")
            db.execute("""INSERT INTO positions VALUES
                (1,1,7,'2024-01-01 01:00',NULL,0,0),
                (2,1,8,'2024-01-01 01:01',NULL,7,8),
                (3,1,NULL,'2024-01-01 01:02','2023-12-31 23:00',3,4),
                (4,1,NULL,'2024-01-01 02:10','2024-01-01 01:03',5,6),
                (5,2,7,'2024-01-01 01:03',NULL,16,16)""")
            for name,expected in (("internal/drive-details",[(0,0)]),("trip",[(5,6)])):
                q=json.loads((base/(name+".json")).read_text())["panels"][1]["targets"][0]["rawSql"]
                q=q.replace("$__time(fix_time)","fix_time").replace("$drive_id","7").replace("${drive_id:sqlstring}","'7'").replace("$car_id","1")
                q=re.sub(r"\$__timeFilter\(([\w.]+)\)",r"(\1 BETWEEN '2024-01-01 00:59' AND '2024-01-01 01:05')",q)
                q=q.replace("$__timeGroup(fix_time, '5s')","date_bin(interval '5s',fix_time,timestamp '2000-01-01')")
                with self.subTest(dashboard=name):
                    self.assertEqual([(x,y) for _,x,y in db.execute(q)],expected)

    def test_absent_coordinates_have_no_edit_url_but_equator_has_one(self):
        base=Path(__file__).resolve().parents[2]/"grafana"/"dashboards"
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as db:
            self.assertEqual(db.execute("SELECT current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
            counts=[]
            for name,panel in (("charges",5),("timeline",1)):
                q=json.loads((base/(name+".json")).read_text())["panels"][panel]["targets"][0]["rawSql"]
                exprs=re.findall(r"CASE WHEN [^;\n]*? THEN CONCAT\('new\?lat='.*?END AS (?:start_path|end_path|path)",q,re.S|re.I)
                counts.append(len(exprs))
                for expr in exprs:
                    # Only strip qualifier from the very same expression; keep distinct start/end IDs.
                    expr=re.sub(r"\b[a-zA-Z0-9_]+\.(?=(?:latitude|longitude|(?:start_|end_)?geofence_id)\b)","",expr)
                    for g,x,y,expected in ((None,None,None,None),(None,0,0,"new?lat=0&lng=0"),(8,None,None,"8/edit")):
                        with self.subTest(name=name,expression=expr,case=(g,x,y)):
                            self.assertEqual(db.execute("SELECT "+expr+" FROM (SELECT %s::int latitude,%s::int longitude,%s::int geofence_id,%s::int start_geofence_id,%s::int end_geofence_id) v",(x,y,g,g,g)).fetchone()[0],expected)
            self.assertEqual(counts,[1,6])

    def test_trip_drives_and_addresses_do_not_link_missing_coordinates(self):
        base=Path(__file__).resolve().parents[2]/"grafana"/"dashboards"
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as db:
            self.assertEqual(db.execute("SELECT current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
            for name,panel,aliases in (("drives",2,["start_path","end_path"]),("trip",36,["path"]),("locations",2,["path"])):
                q=next(p for p in json.loads((base/(name+".json")).read_text())["panels"] if p["id"]==panel)["targets"][0]["rawSql"]
                for alias in aliases:
                    # Extract the actual flat CASE or legacy CONCAT at SELECT-list level.
                    expression=re.search(r"(?is)(case\s+when\s+(?:(?!\bcase\b|\bend\b).)*?concat\('new\?lat='(?:(?!\bend\b).)*?\bend|concat\('new\?lat='[^\n]+?\))\s+as\s+"+alias+r"\b",q).group(1)
                    expression=re.sub(r"\b(?:start|end)_position\.","",expression)
                    expression=re.sub(r"\b(?:start|end)_geofence\.id","geofence_id",expression)
                    for x,y in ((None,None),(0,None),(None,0),(0,0),(-12,42)):
                        expected=None if x is None or y is None else f"new?lat={x}&lng={y}"
                        self.assertEqual(db.execute("SELECT "+expression+" FROM (SELECT %s::int latitude,%s::int longitude,NULL::int geofence_id) s",(x,y)).fetchone()[0],expected,(name,alias,x,y))
