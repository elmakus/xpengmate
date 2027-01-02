"""Two sessions/processes, guarded disposable PG only. No HA, EVConduit, geocoding or real vehicle."""
import contextlib
import hashlib
import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile
import psycopg

from history_writer import writer, WriterBusy
from export_import import import_exports, lookup_receipt

def guard(conn):
    assert conn.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone()==("xpengmate_campaign_test","agent",None,"")
def worker_lock(dsn,pipe):
    with writer(dsn) as c:
        guard(c)
        with c.transaction():
            c.execute("SELECT 1")
        pipe.send("stage committed")
        pipe.recv()

def sample(path,vin,start=1700000000,end=1700000200):
    with ZipFile(path,"w") as z:
        for dataset,fields,values in [("driving_operation_di","esp_vehspd,cdcu_totalodometer","36,100"),
                                     ("driving_power_energy_di","bms_battvolt,bms_battcurr","400,10"),
                                     ("driving_status_di","other","0")]:
            z.writestr(dataset+".csv","timer,vin,"+fields+"\n"+
                       "".join(f"{t},{vin},{values}\n" for t in range(start,end+1)))
    return hashlib.sha256(path.read_bytes()).hexdigest()

@unittest.skipUnless(os.environ.get("XPENGMATE_TEST_DSN"),"dedicated test cluster required")
class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.dsn=os.environ["XPENGMATE_TEST_DSN"]
        self.vin="SYNTH-"+uuid4().hex[:9].upper()
        with psycopg.connect(self.dsn) as c:
            guard(c)
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.p=self.root/(uuid4().hex+".zip")
        self.sha=sample(self.p,self.vin)

    def test_changed_published_manifest_never_creates_a_different_receipt(self):
        import json
        batch=self.root/"batch-example"; batch.mkdir()
        path=batch/"original.zip"; path.write_bytes(self.p.read_bytes())
        (batch/"manifest.json").write_text(json.dumps([dict(name=path.name,owns=True,size=path.stat().st_size,sha256=self.sha)]))
        new=sample(path,self.vin,1700500000,1700500200)
        good=self.root/(uuid4().hex+".zip"); accepted=sample(good,self.vin,1700800000,1700800200)
        result=import_exports(self.dsn,self.vin,80,[path,good])
        self.assertFalse(result["ok"],result)
        self.assertEqual([(r["state"],r.get("reason")) for r in result["files"]], [("held","published_batch_changed"),("committed",None)])
        with psycopg.connect(self.dsn) as c:
            for key in (self.sha,new):
                self.assertNotEqual(lookup_receipt(c,self.vin,key)["state"],"committed")
            self.assertEqual(lookup_receipt(c,self.vin,accepted)["state"],"committed")

    def test_every_stage_reads_the_same_snapshot_after_original_is_replaced(self):
        from unittest.mock import patch
        import export_import
        real=export_import.validate_destinations
        seen=[]
        def change_after_read(conn,paths,vin):
            real(conn,paths,vin)
            if not seen:
                seen.append(paths[0])
                sample(self.p,self.vin,1700500000,1700500200)
        with patch.object(export_import,"validate_destinations",side_effect=change_after_read):
            result=import_exports(self.dsn,self.vin,80,[self.p])
        self.assertTrue(result["ok"],result)
        self.assertNotEqual(Path(seen[0]),self.p)
        self.assertFalse(Path(seen[0]).exists())
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(lookup_receipt(c,self.vin,self.sha)["state"],"committed")
            self.assertEqual(c.execute("SELECT timer_start,timer_end FROM xpengmate_export_imports WHERE sha256=%s",(self.sha,)).fetchone(),(1700000000,1700000200))
    def test_consecutive_moving_fragments_form_one_drive_in_both_delivery_orders(self):
        for reverse in (False,True):
            vin="SYNTH-"+uuid4().hex[:9].upper()
            a,b=(self.root/(uuid4().hex+".zip") for _ in range(2))
            t=1700100000
            sample(a,vin,t,t+39);sample(b,vin,t+40,t+80)
            first,second=(b,a) if reverse else (a,b)
            self.assertTrue(import_exports(self.dsn,vin,80,[first])["ok"])
            self.assertTrue(import_exports(self.dsn,vin,80,[second],retained=[a,b])["ok"])
            with psycopg.connect(self.dsn) as c:
                self.assertEqual(c.execute("""SELECT count(*), max(extract(epoch from (end_date-start_date)))
                    FROM drives d JOIN cars c ON c.id=d.car_id WHERE vin=%s""",(vin,)).fetchone(),(1,80))

    def test_missing_or_different_motion_evidence_never_bridges_silence(self):
        from export_receipts import overlapping_groups
        def groups(right_start, left, right):
            files=[dict(sha="a",lo=0,hi=40,moving_edges=[100,left]),
                   dict(sha="b",lo=right_start,hi=right_start+40,moving_edges=[right,101])]
            return [len(component) for component in overlapping_groups(files)]
        self.assertEqual(groups(41,100,100), [2])
        for t,lo,hi in ((41,None,100),(41,100,None),(41,100,101),(520,100,100)):
            self.assertEqual(groups(t,lo,hi), [1,1])

    def test_legacy_receipt_returns_terminal_reason_and_does_not_claim_retry(self):
        self.assertTrue(import_exports(self.dsn,self.vin,80,[self.p])["ok"])
        with psycopg.connect(self.dsn) as c:
            c.execute("UPDATE xpengmate_export_imports SET verification=NULL WHERE sha256=%s",(self.sha,))
        r=import_exports(self.dsn,self.vin,80,[self.p])
        self.assertFalse(r["ok"]);self.assertEqual([(x["state"],x["retry"]) for x in r["files"]],[("legacy_unverified",False)])

    def test_overlarge_csv_field_is_isolated_to_its_archive(self):
        import csv
        bad=self.root/(uuid4().hex+".zip")
        with ZipFile(bad,"w") as z:
            z.writestr("driving_operation_di.csv","timer,vin,esp_vehspd\n1000,"+self.vin+","+"9"*(csv.field_size_limit()+1)+"\n")
        expected=hashlib.sha256(bad.read_bytes()).hexdigest()
        r=import_exports(self.dsn,self.vin,80,[bad,self.p])
        self.assertFalse(r["ok"]);self.assertEqual({f["sha256"]:f["state"] for f in r["files"]},{expected:"held",self.sha:"committed"})

    def test_corrupt_compressed_member_is_held_and_other_archive_commits(self):
        import lzma
        import zipfile
        import zlib
        from zip_read_fixtures import corrupt_member
        for codec, expected in ((zipfile.ZIP_DEFLATED, zlib.error), (zipfile.ZIP_LZMA, lzma.LZMAError)):
            for reverse in (False, True):
                with self.subTest(codec=codec, reverse=reverse):
                    vin = "SYNTH-" + uuid4().hex[:9].upper()
                    valid, broken = (self.root / (uuid4().hex + ".zip") for _ in range(2))
                    good_sha = sample(valid, vin)
                    broken.write_bytes(corrupt_member(valid.read_bytes(), codec))
                    bad_sha = hashlib.sha256(broken.read_bytes()).hexdigest()
                    # Prove a genuine decompressor failure, not an invalid central directory.
                    with zipfile.ZipFile(broken) as archive, self.assertRaises(expected):
                        archive.read(archive.namelist()[0])
                    result = import_exports(self.dsn, vin, 80, [valid, broken] if reverse else [broken, valid])
                    self.assertFalse(result["ok"])
                    self.assertEqual({f["sha256"]: (f["state"], f.get("reason")) for f in result["files"]},
                                     {bad_sha: ("held", "unverified_input"), good_sha: ("committed", None)})
                    with psycopg.connect(self.dsn) as conn:
                        self.assertNotEqual(lookup_receipt(conn, vin, bad_sha)["state"], "committed")
                        self.assertEqual(lookup_receipt(conn, vin, good_sha)["state"], "committed")
                        self.assertEqual(conn.execute("SELECT count(*) FROM drives d JOIN cars c ON c.id=d.car_id WHERE vin=%s", (vin,)).fetchone()[0], 1)

    def test_eof_at_member_reader_is_held_and_independent_archive_commits(self):
        import zipfile
        from unittest.mock import patch
        for reverse in (False, True):
            vin = "SYNTH-" + uuid4().hex[:9].upper()
            valid, broken = (self.root / (uuid4().hex + ".zip") for _ in range(2))
            good_sha = sample(valid, vin)
            bad_sha = sample(broken, vin, 1700100000, 1700100200)
            original_open = zipfile.ZipFile.open

            def read_member(archive, *args, **kwargs):
                if Path(archive.filename).name == broken.name:
                    raise EOFError("synthetic truncated member read")
                return original_open(archive, *args, **kwargs)

            with patch.object(zipfile.ZipFile, "open", read_member):
                result = import_exports(self.dsn, vin, 80, [valid, broken] if reverse else [broken, valid])
            self.assertFalse(result["ok"])
            self.assertEqual({f["sha256"]: (f["state"], f.get("reason")) for f in result["files"]},
                             {bad_sha: ("held", "unverified_input"), good_sha: ("committed", None)})
            with psycopg.connect(self.dsn) as conn:
                self.assertNotEqual(lookup_receipt(conn, vin, bad_sha)["state"], "committed")
                self.assertEqual(lookup_receipt(conn, vin, good_sha)["state"], "committed")

    def test_compressed_read_failure_during_group_stage_rolls_back_and_next_group_commits(self):
        import lzma
        import zlib
        from unittest.mock import patch
        import export_import
        real = export_import.export_enrich.enrich
        for failure in (EOFError, zlib.error, lzma.LZMAError):
            vin = "SYNTH-" + uuid4().hex[:9].upper()
            broken, valid = (self.root / (uuid4().hex + ".zip") for _ in range(2))
            bad_sha = sample(broken, vin)
            good_sha = sample(valid, vin, 1700100000, 1700100200)

            def fail_second_read(store, paths, **kwargs):
                if Path(paths[0]).name == broken.name:
                    # The failed group has already inserted a drive in its transaction.
                    self.assertEqual(store.conn.execute("SELECT count(*) FROM drives WHERE car_id=%s", (store.car_id,)).fetchone()[0], 1)
                    raise failure("synthetic compressed member read failure during enrichment")
                return real(store, paths, **kwargs)

            with patch.object(export_import.export_enrich, "enrich", side_effect=fail_second_read):
                result = import_exports(self.dsn, vin, 80, [broken, valid])
            self.assertFalse(result["ok"])
            self.assertEqual({f["sha256"]: (f["state"], f.get("reason")) for f in result["files"]},
                             {bad_sha: ("failed", "required_stage_failed"), good_sha: ("committed", None)})
            with psycopg.connect(self.dsn) as conn:
                self.assertNotEqual(lookup_receipt(conn, vin, bad_sha)["state"], "committed")
                self.assertEqual(lookup_receipt(conn, vin, good_sha)["state"], "committed")
                self.assertEqual(conn.execute("SELECT count(*) FROM drives d JOIN cars c ON c.id=d.car_id WHERE vin=%s", (vin,)).fetchone()[0], 1)

    def test_group_import_reuses_verified_index_without_restaging(self):
        from unittest.mock import patch
        with patch("export_enrich._stage", side_effect=AssertionError("repeated ZIP staging")):
            result = import_exports(self.dsn, self.vin, 80, [self.p])
        self.assertTrue(result["ok"], result)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(lookup_receipt(conn, self.vin, self.sha)["state"], "committed")

    def test_writer_retains_session_lock_across_commits_and_death_releases_it(self):
        ctx=multiprocessing.get_context("spawn")
        a,b=ctx.Pipe();p=ctx.Process(target=worker_lock,args=(self.dsn,b));p.start()
        try:
            self.assertTrue(a.poll(10));self.assertEqual(a.recv(),"stage committed")
            with self.assertRaises(WriterBusy), writer(self.dsn):
                self.fail("two writers")
        finally:
            p.terminate();p.join(10)
        with writer(self.dsn) as c:
            guard(c)

    def test_after_failed_required_enrichment_no_receipt_and_no_drive_then_retry(self):
        from unittest.mock import patch
        with patch("export_import.export_enrich.enrich", side_effect=RuntimeError("fixture")):
            result=import_exports(self.dsn,self.vin,80,[str(self.p)])
        self.assertFalse(result["ok"])
        with psycopg.connect(self.dsn) as reader:
            self.assertNotEqual(lookup_receipt(reader,self.vin,self.sha)["state"],"committed")
            self.assertEqual(reader.execute("SELECT count(*) FROM drives d JOIN cars c ON c.id=d.car_id WHERE vin=%s",(self.vin,)).fetchone()[0],0)
        good=import_exports(self.dsn,self.vin,80,[str(self.p)])
        self.assertTrue(good["ok"],good)
        with psycopg.connect(self.dsn) as reader:
            self.assertEqual(lookup_receipt(reader,self.vin,self.sha)["state"],"committed")
        alias=self.root/("alias-"+self.p.name);alias.write_bytes(self.p.read_bytes())
        self.assertTrue(import_exports(self.dsn,self.vin,80,[str(alias)])["ok"])
        sample(alias,self.vin,1700000000,1700000250)
        self.assertFalse(import_exports(self.dsn,self.vin,80,[str(alias)])["ok"])

    def test_rolling_archive_converges_without_double_counting_or_replacing_pk(self):
        expected=None
        for order in [(0,1),(1,0)]:
            vin="SYNTH-"+uuid4().hex[:9].upper()
            parts=[self.root/(uuid4().hex+".zip") for _ in order]
            for p,span in zip(parts,[(1700100000,1700100120),(1700100080,1700100250)]):
                sample(p,vin,*span)
            def drive():
                with psycopg.connect(self.dsn) as c:
                    return c.execute("""SELECT d.id,extract(epoch FROM start_date)::bigint,
                        extract(epoch FROM end_date)::bigint,distance FROM drives d JOIN cars c ON c.id=d.car_id
                        WHERE c.vin=%s ORDER BY d.id""",(vin,)).fetchall()
            self.assertTrue(import_exports(self.dsn,vin,80,[parts[order[0]]])["ok"])
            pk=drive()[0][0]
            out=import_exports(self.dsn,vin,80,[parts[order[1]]],retained=parts)
            self.assertTrue(out["ok"],out)
            result=drive();self.assertEqual(len(result),1)
            self.assertEqual(result[0][0],pk)
            self.assertEqual(result[0][1:3],(1700100000,1700100250))
            if expected is None: expected=result[0][1:]
            self.assertEqual(result[0][1:],expected)

    def test_same_window_keeps_manual_state_and_subsecond_boundaries(self):
        # The second file adds no new observation; its different bytes force canonical receipt review.
        extra=self.root/(uuid4().hex+".zip")
        sample(self.p,self.vin,1700200000,1700200100)
        from zipfile import ZIP_STORED
        def fractional(src,dst):
            with ZipFile(src) as a, ZipFile(dst,"w",ZIP_STORED) as z:
                for name in a.namelist():
                    lines=a.read(name).decode().splitlines()
                    z.writestr(name,"\n".join([lines[0]]+[line.replace(",",".25,",1) for line in lines[1:]])+"\n")
        frac=self.root/(uuid4().hex+".zip");fractional(self.p,frac)
        extra.write_bytes(frac.read_bytes())
        with ZipFile(extra,"a") as z:z.comment=b"a different delivery"
        self.assertTrue(import_exports(self.dsn,self.vin,80,[frac])["ok"])
        good=import_exports(self.dsn,self.vin,80,[extra],retained=[frac,extra])
        self.assertTrue(good["ok"],good)
        latest=self.root/(uuid4().hex+".zip");latest.write_bytes(extra.read_bytes())
        with ZipFile(latest,"a") as z:z.comment=b"one more delivery"
        with psycopg.connect(self.dsn) as c:
            state=c.execute("SELECT s.id,extract(epoch FROM s.start_date) FROM states s JOIN cars c ON c.id=s.car_id WHERE vin=%s",(self.vin,)).fetchone()
            self.assertIsNotNone(state)
            self.assertEqual(float(state[1]),1700200000.25)
            c.execute("UPDATE states SET state='offline' WHERE id=%s",(state[0],))
        res=import_exports(self.dsn,self.vin,80,[latest],retained=[frac,extra,latest])
        self.assertFalse(res["ok"],res)
        self.assertEqual(res["files"][0]["reason"],"unproved_state_revision")
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute("SELECT state FROM states WHERE id=%s",(state[0],)).fetchone(),("offline",))

    def test_same_integer_window_never_adopts_manual_change_as_its_own(self):
        other=self.root/(uuid4().hex+".zip");other.write_bytes(self.p.read_bytes())
        with ZipFile(other,"a") as z:z.comment=b"different receipt"
        self.assertTrue(import_exports(self.dsn,self.vin,80,[self.p])["ok"])
        with psycopg.connect(self.dsn) as c:
            c.execute("UPDATE states SET state='offline' WHERE car_id=(SELECT id FROM cars WHERE vin=%s)",(self.vin,))
        result=import_exports(self.dsn,self.vin,80,[other],retained=[other,self.p])
        self.assertFalse(result["ok"],result)
        self.assertEqual(result["files"][0]["reason"],"unproved_state_revision")

    def test_missing_prior_and_source_changed_rows_do_not_undo_independent_file(self):
        parts=[self.root/(uuid4().hex+".zip") for _ in range(3)]
        shas=[sample(p,self.vin,*span) for p,span in zip(parts,[(1700200000,1700200120),
                                             (1700200080,1700200250),(1700210000,1700210120)])]
        self.assertTrue(import_exports(self.dsn,self.vin,80,[parts[0]])["ok"])
        mixed=import_exports(self.dsn,self.vin,80,parts[1:])
        self.assertFalse(mixed["ok"])
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(lookup_receipt(c,self.vin,shas[1])["reason"],"missing_verified_prior_bytes")
            self.assertEqual(lookup_receipt(c,self.vin,shas[2])["state"],"committed")
            c.execute("""UPDATE drives SET distance=789 WHERE car_id=(SELECT id FROM cars WHERE vin=%s)
                         AND start_date=to_timestamp(1700200000) AT TIME ZONE 'UTC'""",(self.vin,))
        self.assertFalse(import_exports(self.dsn,self.vin,80,[parts[1]],retained=parts)["ok"])
        with psycopg.connect(self.dsn) as c:
            self.assertNotEqual(lookup_receipt(c,self.vin,shas[1])["state"],"committed")
            self.assertEqual(c.execute("""SELECT distance FROM drives WHERE car_id=(SELECT id FROM cars WHERE vin=%s)
                         AND start_date=to_timestamp(1700200000) AT TIME ZONE 'UTC'""",(self.vin,)).fetchone()[0],789)

    def test_old_receipt_reports_pending_overlap_until_new_file_is_committed(self):
        new=self.root/(uuid4().hex+".zip")
        sha=sample(new,self.vin,1700000150,1700000250)
        self.assertTrue(import_exports(self.dsn,self.vin,80,[self.p])["ok"])
        self.assertFalse(import_exports(self.dsn,self.vin,80,[new])["ok"])
        with psycopg.connect(self.dsn) as reader:
            self.assertEqual(lookup_receipt(reader,self.vin,self.sha)["state"],"pending_correction")
            self.assertEqual(lookup_receipt(reader,self.vin,self.sha)["retry_files"],[sha])
        self.assertTrue(import_exports(self.dsn,self.vin,80,[new,self.p],retained=[self.p,new])["ok"])
        with psycopg.connect(self.dsn) as reader:
            self.assertEqual(lookup_receipt(reader,self.vin,self.sha)["state"],"committed")
            self.assertEqual(lookup_receipt(reader,self.vin,sha)["state"],"committed")

    def test_verified_private_backup_before_visibility_and_verified_hash_delivery(self):
        from unittest.mock import patch
        from private_delivery import deliver
        from export_inbox import committed_files
        import subprocess
        backup=self.root/"backup";backup.mkdir(mode=0o700)
        inbox=self.root/"inbox"
        with patch("private_delivery.subprocess.run", side_effect=subprocess.CalledProcessError(1,["pg_dump"])):
            with self.assertRaises(subprocess.CalledProcessError):
                deliver(self.dsn,self.vin,80,[self.p],inbox,backup)
        self.assertFalse(list(committed_files(inbox)))
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(lookup_receipt(c,self.vin,self.sha)["state"],"unknown")
        if not os.getenv("XPENGMATE_TEST_PG_TOOLS"):
            self.skipTest("guarded PostgreSQL backup tools not enabled")
        self.assertTrue(deliver(self.dsn,self.vin,80,[self.p],inbox,backup)["ok"])
        dumps=list(backup.glob("*.dump"))
        self.assertEqual(len(dumps),1)
        self.assertEqual(dumps[0].stat().st_mode&0o777,0o600)
        self.assertTrue(subprocess.check_output(["pg_restore","-l",dumps[0]]))
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(lookup_receipt(c,self.vin,self.sha)["state"],"committed")

    def test_precommit_kill_rolls_back_and_postcommit_kill_is_exactly_once(self):
        ctx=multiprocessing.get_context("spawn")
        for stage in ("before_receipt","after_commit"):
            a,b=ctx.Pipe(); p=ctx.Process(target=crash_worker,args=(self.dsn,self.vin,str(self.p),stage,b))
            p.start()
            try:
                self.assertTrue(a.poll(15)); self.assertEqual(a.recv(),stage)
                # Kill only the fixture child while its transaction is open / immediately after commit.
                p.kill();p.join(10)
            finally:
                if p.is_alive():p.terminate();p.join()
            with psycopg.connect(self.dsn) as c:
                expected=1 if stage=="after_commit" else 0
                self.assertEqual(c.execute("SELECT count(*) FROM drives d JOIN cars c ON c.id=d.car_id WHERE vin=%s",(self.vin,)).fetchone()[0],expected)
                self.assertEqual(lookup_receipt(c,self.vin,self.sha)["state"]=="committed",bool(expected))
        self.assertEqual(import_exports(self.dsn,self.vin,80,[self.p])["duplicates"],1)

    def test_exact_hash_outside_recent_page_and_legacy_hash_is_not_a_success(self):
        self.assertTrue(import_exports(self.dsn,self.vin,80,[self.p])["ok"])
        with psycopg.connect(self.dsn) as c:
            prefix=uuid4().hex
            for i in range(101):
                name=f"{prefix}-{i:03}.zip"
                c.execute("INSERT INTO xpengmate_export_imports(filename,sha256,vin) VALUES(%s,%s,%s)",
                          (name,hashlib.sha256(name.encode()).hexdigest(),self.vin))
            self.assertNotIn((self.sha,),c.execute("SELECT sha256 FROM xpengmate_export_imports WHERE vin=%s ORDER BY imported_at DESC,filename LIMIT 100",(self.vin,)).fetchall())
            self.assertEqual(lookup_receipt(c,self.vin,self.sha)["state"],"committed")
            self.assertEqual(lookup_receipt(c,self.vin,hashlib.sha256(name.encode()).hexdigest())["state"],"legacy_unverified")
            self.assertEqual(lookup_receipt(c,"SYNTH-OTHER",self.sha)["state"],"unverified")

def crash_worker(dsn,vin,path,stage,pipe):
    from unittest.mock import patch
    from export_import import Importer
    def wait(*args):
        pipe.send(stage)
        pipe.recv()
    if stage=="before_receipt":
        with patch.object(Importer,"record_file",new=wait):
            import_exports(dsn,vin,80,[path])
    elif import_exports(dsn,vin,80,[path])["ok"]:
        wait()
