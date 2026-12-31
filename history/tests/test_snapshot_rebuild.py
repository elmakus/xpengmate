import unittest
from unittest.mock import patch
from xpeng_api import ApiError, XpengDataApi
from api_import import validated_rows


class SnapshotTests(unittest.TestCase):
    def test_incomplete_pagination_must_not_look_complete(self):
        client = XpengDataApi("http://example.invalid", "test")
        invalid = (({"data":[],"pagination":{"has_more":True}},),
                   ({"data":[]},),
                   ({"data":[{"id":1}],"pagination":{"has_more":True,"next_cursor":"r"}},)*2)
        for pages in invalid:
            with self.subTest(pages=pages), patch.object(client,"_request",side_effect=pages):
                with self.assertRaises(ApiError):
                    list(client.pages("trips"))

    def test_duplicate_conflict_or_foreign_row_invalidates_whole_collection(self):
        row = {"vin":"CAR","started_at":"2025-01-01T01:00:00Z","ended_at":"2025-01-01T02:00:00Z","id":7}
        self.assertEqual(validated_rows([row,dict(row)],"CAR","trips"),[row])
        for other in (dict(row,vin="OTHER"),dict(row,vin=""),dict(row,id=8),dict(row,ended_at=None)):
            with self.subTest(other=other), self.assertRaises(ValueError):
                validated_rows([row,other],"CAR","trips")

import os
import uuid
import psycopg
from import_history import Store, apply_snapshot


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"requires disposable PostgreSQL")
class SnapshotDBTest(unittest.TestCase):
    def setUp(self):
        self.dsn = os.environ["XPENGMATE_TEST_DSN"]
        self.vin = "TEST-" + uuid.uuid4().hex[:10].upper()
        self.store = Store(self.dsn,self.vin,75)
        self.addCleanup(self.store.close)
        with self.store.conn.cursor() as c:
            c.execute("select current_database(),inet_server_addr()")
            self.assertEqual(c.fetchone(),("xpengmate_campaign_test",None))
        self.store.conn.rollback()
        self.trip = {"vin":self.vin,"id":7,"started_at":"2026-01-01T03:00:00Z",
                     "ended_at":"2026-01-01T04:00:00Z","distance_km":10}

    def apply(self, trips):
        apply_snapshot(self.store,"api",trips,[],[],[],[])

    def rows(self):
        with psycopg.connect(self.dsn) as conn:
            return conn.execute("select d.id,d.distance from drives d join cars c on c.id=d.car_id where c.vin=%s order by d.id",(self.vin,)).fetchall()

    def test_contraction_and_failure_preserve_first_snapshot_and_identifiers(self):
        self.apply([self.trip])
        original = self.rows()
        with self.assertRaises(ValueError): self.apply([])
        self.assertEqual(self.rows(),original)
        extra = dict(self.trip,id=8,started_at="2026-01-02T01:00:00Z",ended_at="2026-01-02T01:10:00Z")
        with patch.object(self.store,"insert_states",side_effect=RuntimeError("write failure")), self.assertRaises(RuntimeError):
            self.apply([dict(self.trip,distance_km=11),extra])
        self.assertEqual(self.rows(),original)
        self.apply([dict(self.trip,distance_km=11),extra])
        revised = self.rows()
        self.assertEqual(revised[0],(original[0][0],11))
        self.apply([dict(self.trip,distance_km=11),extra])
        self.assertEqual(self.rows(),revised)

    def test_unowned_and_other_source_manual_cost_protected_through_failure_and_retry(self):
        session = dict(self.trip,soc_start=30,soc_end=40,energy_input_kwh=10)
        apply_snapshot(self.store,"api",[],[session],[],[],[])
        with psycopg.connect(self.dsn) as conn:
            own_id = conn.execute("SELECT id FROM charging_processes WHERE car_id=%s",(self.store.car_id,)).fetchone()[0]
            conn.execute("UPDATE charging_processes SET cost=0 WHERE id=%s",(own_id,))
        other = Store(self.dsn,self.vin+"B",75)
        self.addCleanup(other.close)
        apply_snapshot(other,"api",[],[dict(session,vin=other.vin)],[],[],[])
        def snapshot():
            with psycopg.connect(self.dsn) as conn:
                return conn.execute("SELECT id,car_id,cost,charge_energy_used FROM charging_processes WHERE car_id=ANY(%s) ORDER BY id",
                                    ([self.store.car_id,other.car_id],)).fetchall()
        original=snapshot()
        apply_snapshot(self.store,"supabase",[],[dict(session,energy_input_kwh=99)],[],[],[])
        self.assertEqual(original,snapshot())
        extra = dict(self.trip, id=77)
        with patch.object(self.store,"remember",side_effect=RuntimeError("ownership write")), self.assertRaises(RuntimeError):
            apply_snapshot(self.store,"api",[extra],[dict(session,energy_input_kwh=11)],[],[],[])
        self.assertEqual(original,snapshot())
        apply_snapshot(self.store,"api",[],[dict(session,energy_input_kwh=11)],[],[],[])
        self.assertEqual(snapshot(),[(own_id,self.store.car_id,0,11),original[1]])

    def test_manual_owned_field_edit_makes_whole_refresh_abort(self):
        self.apply([self.trip])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE drives SET distance=123 WHERE car_id=%s",(self.store.car_id,))
        manual = self.rows()
        with self.assertRaisesRegex(ValueError,"changed"):
            self.apply([dict(self.trip,distance_km=11)])
        self.assertEqual(self.rows(),manual)
