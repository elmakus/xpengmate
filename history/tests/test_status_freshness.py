import unittest
from server import source_freshness

class Response:
    def __init__(self, payload, status=200):
        self.payload, self.status = payload, status
    async def __aenter__(self): return self
    async def __aexit__(self,*exc): pass
    async def json(self): return self.payload

class Pages:
    def __init__(self, *pages): self.pages=iter(pages)
    def get(self,*args,**kwargs): return next(self.pages)

class StatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_complete_pagination_yields_latest(self):
        config = {"mode":"api","api_url":"http://test.invalid","api_key":"unused"}
        def page(t, more, cursor=None):
            return Response({"data":[{"started_at":t}],"pagination":{"has_more":more,"next_cursor":cursor}})
        first=page("2026-01-01T00:00:00Z", True,"next")
        last=page("2026-12-01T00:00:00Z", False)
        actual=await source_freshness(Pages(first,last),config,"TEST")
        self.assertEqual(actual["visible_trips"],2)
        self.assertEqual(actual["newest_event"],"2026-12-01T00:00:00+00:00")
        for bad in (Response({}, 500),Response({"error":{"message":"fail"}}),first,page("unknown",False),page("2026-01-01T00:00:00Z",True,None)):
            failed=await source_freshness(Pages(first,bad),config,"TEST")
            self.assertFalse(failed["complete"])
            self.assertIsNone(failed.get("newest_event"))

    async def test_inconsistent_counts_or_repeated_trip_do_not_look_current(self):
        config={"mode":"api","api_url":"http://test.invalid","api_key":"unused"}
        def page(day, more, total=None, cursor=None, trip_id=None):
            pagination={"has_more":more,"next_cursor":cursor}
            if total is not None:
                pagination["total"]=total
            return Response({"data":[{"id":trip_id,"started_at":f"2026-01-{day:02}T00:00:00Z"}],"pagination":pagination})
        for first,last in [
            (page(1,True,3,"next"),page(2,False,2)),
            (page(1,True,2,"next"),page(2,False)),
            (page(1,True,True,"next"),page(2,False,2)),
            (page(1,True,2,"next",101),page(2,False,2,None,101)),
            (page(1,True,2,"next"),page(1,False,2)),
            (page(1,True,2,"next"),page(2,False,2,"unexpected")),
        ]:
            with self.subTest(first=first.payload,last=last.payload):
                result=await source_freshness(Pages(first,last),config,"TEST")
                self.assertFalse(result["complete"])
                self.assertNotIn("newest_event",result)

import os
import datetime as dt
import psycopg
from backfill_temperatures import fill_positions


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"requires disposable PostgreSQL")
class HistoricalWeatherTest(unittest.TestCase):
    def test_sharp_boundary_and_disagreeing_equidistant_buckets(self):
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as db:
            self.assertEqual(db.execute("select current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
            db.execute("create temp table positions(id int primary key, car_id int, date timestamp, outside_temp numeric)")
            epoch=1700000000
            for i,t in enumerate([1799,1800,1801,7800,1]):
                db.execute("insert into positions values(%s,1,to_timestamp(%s) at time zone 'UTC',%s)",(i,t+epoch,23 if i==4 else None))
            self.assertEqual(fill_positions(db,1,{epoch:4,epoch+6000:5,epoch+9600:7}),2)
            self.assertEqual([r[0] for r in db.execute("select outside_temp from positions order by id")],[4,4,None,None,23])

class DurableStatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_corrupt_required_result_is_not_healthy_and_not_never_run(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import AsyncMock, patch
        from server import HistoryService
        with TemporaryDirectory() as tmp:
            missing = str(Path(tmp,"missing.json"))
            current = Path(tmp,"stage.json")
            svc=HistoryService();svc._config={"mode":"api","api_url":"http://test.invalid","api_key":"synthetic","vin":"TEST"}
            svc._session=object()
            with patch("server.LAST_RUN_PATH",str(current)), patch("server.EXPORT_LAST_RUN",missing), patch("server.database_freshness",return_value={"tables":{}}), patch("server.source_freshness",new=AsyncMock(return_value={"complete":True})):
                never=json.loads((await svc.handle_status(None)).text)
                self.assertEqual(never["last_run"].get("state"),"never_run")
                for content in ("{","[]","{}"):
                    current.write_text(content)
                    result=json.loads((await svc.handle_status(None)).text)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["last_run"]["state"],"unreadable")
                current.write_text('{"ok":true}')
                self.assertTrue(json.loads((await svc.handle_status(None)).text)["ok"])

@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"requires disposable PostgreSQL")
class VehicleFreshnessTest(unittest.TestCase):
    def test_normalized_vin_has_one_target_for_weather_and_status(self):
        from unittest.mock import patch
        from uuid import uuid4
        import server
        from history_vehicle import vehicle_id
        dsn=os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(dsn) as db, db.cursor() as cur:
            self.assertEqual(db.execute("SELECT current_database(),inet_server_addr()").fetchone(),("xpengmate_campaign_test",None))
            cur.execute("CREATE TEMP TABLE cars (id int,vin text)")
            cur.executemany("INSERT INTO cars VALUES (%s,%s)",[(71,'TeSt-Car'),(72,'other-car')])
            self.assertEqual(vehicle_id(cur,'  TEST-CAR '),71)
            cur.execute("INSERT INTO cars VALUES(73,'test-car')")
            with self.assertRaises(ValueError):
                vehicle_id(cur,'Test-Car')
            with self.assertRaises(ValueError):
                vehicle_id(cur,' ')
        with patch.object(server,'DATABASE_URL',dsn):
            self.assertIn("error",server.database_freshness("MISSING-"+uuid4().hex))
