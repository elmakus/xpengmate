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

    def test_inconsistent_intermediate_total_duplicate_page_and_terminal_cursor_hold(self):
        client=XpengDataApi("http://synthetic.invalid","fixture")
        first={"data":[{"id":1}],"pagination":{"has_more":True,"next_cursor":"a","total":2}}
        for second in ({"data":[{"id":2}],"pagination":{"has_more":False}},
                       {"data":[{"id":1}],"pagination":{"has_more":False,"total":2}},
                       {"data":[{"id":2}],"pagination":{"has_more":False,"next_cursor":"b","total":2}}):
            with self.subTest(second=second),patch.object(client,"_request",side_effect=[first,second]),self.assertRaises(ApiError):
                client.collect("trips")

    def test_offset_source_holds_when_a_stable_identity_shifts_across_pages(self):
        from evconduit import Evconduit,EvconduitError
        api=Evconduit("http://synthetic.invalid","fixture")
        with patch.object(api,"_get",side_effect=[([{"id":1},{"id":2}],"0-1/3"),([{"id":2}],"2-2/3")]),self.assertRaises(EvconduitError):
            list(api._pages("synthetic",{"order":"recorded_at.asc"}))

    def test_cumulative_input_rejects_negative_and_nonfinite_but_preserves_zero(self):
        row=dict(vin="CAR",started_at="2026-01-01T01:00:00Z",ended_at="2026-01-01T02:00:00Z",energy_input_kwh=0)
        self.assertEqual(validated_rows([row],"CAR","sessions"),[row])
        signed=dict(row,energy_dc_kwh=-0.2)
        self.assertEqual(validated_rows([signed],"CAR","sessions"),[signed])
        for value in (-1,float("nan"),float("inf")):
            with self.assertRaises(ValueError):validated_rows([dict(row,energy_input_kwh=value)],"CAR","sessions")

    def test_blank_or_masked_destination_is_rejected_before_fetch_or_database(self):
        import api_import
        for vin in ("   ", "SYNTH-*"):
            with self.subTest(vin=vin), patch.dict(os.environ, {"XPENG_VIN":vin,
                "XPENGMATE_DATABASE_URL":"fixture-only","EVCONDUIT_API_URL":"http://synthetic.invalid",
                "EVCONDUIT_API_KEY":"fixture"}), patch.object(api_import,"XpengDataApi") as api:
                with self.assertRaisesRegex(ValueError,"complete destination"):
                    api_import.run()
                api.assert_not_called()
            with patch("import_history.psycopg.connect") as connect:
                with self.assertRaisesRegex(ValueError,"complete destination"): Store("fixture-only",vin,80)
                connect.assert_not_called()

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

    def test_contracted_owned_interval_and_wrong_original_start_hold(self):
        self.apply([self.trip])
        original=self.rows()
        with self.assertRaisesRegex(ValueError,"contract"):
            self.apply([dict(self.trip,ended_at="2026-01-01T03:10:00Z",distance_km=1)])
        self.assertEqual(self.rows(),original)
        with psycopg.connect(self.dsn) as c:
            c.execute("UPDATE drives SET start_date=start_date-interval '10 minutes' WHERE id=%s",(original[0][0],))
        with self.assertRaisesRegex(ValueError,"changed"):
            self.apply([dict(self.trip,distance_km=12)])
        self.assertEqual(self.rows(),original)

    def test_adjacent_period_applies_but_ambiguous_overlap_does_not_advance_manifest(self):
        adjacent=dict(self.trip,id=8,started_at=self.trip["ended_at"],ended_at="2026-01-01T04:10:00Z")
        self.apply([self.trip,adjacent])
        self.assertEqual(len(self.rows()),2)
        before=self.rows()
        middle=dict(self.trip,id=9,started_at="2026-01-01T03:50:00Z",ended_at="2026-01-01T04:05:00Z")
        with self.assertRaisesRegex(ValueError,"overlap"):self.apply([self.trip,adjacent,middle])
        self.assertEqual(self.rows(),before)

    def test_open_native_and_overlapping_new_rows_hold_without_inserting_any(self):
        first=dict(self.trip,id=8,started_at="2026-01-01T03:50:00Z",ended_at="2026-01-01T04:20:00Z")
        with self.assertRaisesRegex(ValueError,"overlap"):self.apply([self.trip,first])
        self.assertEqual(self.rows(),[])
        self.store.prepare()
        self.store.conn.commit()
        with psycopg.connect(self.dsn) as c:
            c.execute("INSERT INTO drives(car_id,start_date) VALUES (%s,'2026-01-01 02:00')",(self.store.car_id,))
        original=self.rows()
        with self.assertRaisesRegex(ValueError,"overlap"):self.apply([self.trip])
        self.assertEqual(self.rows(),original)

    def test_link_never_chooses_between_ambiguous_legacy_windows(self):
        from import_history import _containing_drive
        self.assertIsNone(_containing_drive([(0,9,1),(3,5,2)], [0,3], [9,9], 4))
        self.assertEqual(_containing_drive([(0,9,1),(9,10,2)], [0,9], [9,10], 9),2)

    def test_manual_owned_field_edit_makes_whole_refresh_abort(self):
        self.apply([self.trip])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE drives SET distance=123 WHERE car_id=%s",(self.store.car_id,))
        manual = self.rows()
        with self.assertRaisesRegex(ValueError,"changed"):
            self.apply([dict(self.trip,distance_km=11)])
        self.assertEqual(self.rows(),manual)

    def test_missing_snapshot_token_cannot_adopt_an_existing_scoped_record(self):
        self.apply([self.trip])
        before=self.rows()
        for clear in ("manifest = manifest - 'trips'", None):
            with self.subTest(partial=clear is not None):
                with psycopg.connect(self.dsn) as conn:
                    cond=" WHERE car_id=%s AND source='api'"
                    sql=("UPDATE xpengmate_snapshot SET "+clear if clear else "DELETE FROM xpengmate_snapshot")+cond
                    conn.execute(sql,(self.store.car_id,))
                with self.assertRaisesRegex(ValueError,"ownership"):
                    self.apply([dict(self.trip,distance_km=28)])
                self.assertEqual(self.rows(),before)
                with psycopg.connect(self.dsn) as conn:
                    rem=conn.execute("SELECT manifest FROM xpengmate_snapshot"+cond,(self.store.car_id,)).fetchone()
                    self.assertFalse(rem and rem[0].get("trips"))

    def test_unattributed_legacy_or_lost_receipt_cannot_advance_manifest(self):
        self.apply([self.trip])
        before=self.rows()
        conn=self.store.conn
        get=lambda:conn.execute("SELECT manifest FROM xpengmate_snapshot WHERE car_id=%s AND source='api'",(self.store.car_id,)).fetchone()
        original=get()
        conn.execute("UPDATE xpengmate_import SET source_key=substr(source_key,5) WHERE kind='drive' AND target_id=%s",(before[0][0],))
        conn.commit()
        with self.assertRaisesRegex(ValueError,"ownership"):
            self.apply([dict(self.trip,distance_km=22)])
        self.assertEqual(get(),original)
        conn.execute("DELETE FROM xpengmate_snapshot WHERE car_id=%s",(self.store.car_id,));conn.commit()
        with self.assertRaisesRegex(ValueError,"legacy"):
            self.apply([dict(self.trip,distance_km=22)])
        self.assertIsNone(get());self.assertEqual(self.rows(),before)

class CliModeTests(unittest.TestCase):
    def test_enrich_only_uses_no_provider_credentials(self):
        import import_history
        from evconduit import EvconduitError
        import tempfile
        from pathlib import Path
        from zipfile import ZipFile
        with tempfile.TemporaryDirectory() as tmp:
            original=Path(tmp)/"example.zip"
            def write(vin):
                with ZipFile(original,"w") as z:
                    for dataset in ("driving_operation_di","driving_power_energy_di","driving_status_di"):
                        z.writestr(dataset+".csv","timer,vin\n100,"+vin+"\n")
            write("TEST-CAR")
            checked=[]
            def validate(conn,paths,vin):
                from export_parser import validate_identity
                validate_identity(paths[0],vin,[vin]);checked.append(paths[0])
                write("OTHER-CAR")
            def consume(store,path,*,verified_vin=None):
                self.assertEqual(verified_vin,"TEST-CAR")
                from export_parser import validate_identity
                validate_identity(path,"TEST-CAR",["TEST-CAR"])
                self.assertNotEqual(Path(path),original)
                self.assertEqual(path,checked[0])
            args=["--database-url","fixture","--vin","test-car","--export-zip",str(original)]
            from contextlib import ExitStack
            with ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ,{},clear=True))
                stack.enter_context(patch.object(import_history,"Store"))
                if hasattr(import_history,"writer"):
                    stack.enter_context(patch.object(import_history,"writer"))
                stack.enter_context(patch.object(import_history,"validate_destinations",side_effect=validate))
                enrich=stack.enter_context(patch("import_history.export_enrich.enrich",side_effect=consume))
                self.assertEqual(import_history.main(args+["--enrich-only"]),0)
                enrich.assert_called_once()
                self.assertFalse(Path(checked[0]).exists())
                with self.assertRaises(EvconduitError):import_history.main(args[:4])

    def test_case_insensitive_provider_filter_cannot_match_another_vehicle(self):
        from evconduit import Evconduit
        client=Evconduit("http://synthetic.invalid","fixture")
        with patch.object(client,"_pages",return_value=[]) as query:
            for method in (client.trips,client.charging_sessions,client.positions,client.tyre_pressures):
                method(" test-car ")
                self.assertEqual(query.call_args.args[1]["vin"],"ilike.TEST-CAR")
                for invalid in ("","*","car_%","a.b","?"):
                    with self.assertRaises(ValueError):method(invalid)
