"""Synthetic archive delivery and publication, never a vehicle endpoint."""
import asyncio
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
import server

VIN = "SYNTH000000000001"

def archive(suffix=""):
    f=io.BytesIO()
    with zipfile.ZipFile(f,"w") as z:
        for cat in ("driving_operation_di","driving_status_di","driving_power_energy_di"):
            z.writestr(zipfile.ZipInfo(cat+".csv"),"timer,vin,extra\n100,"+VIN+","+suffix+"\n")
    return f.getvalue()

class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        for name,value in (("EXPORT_UPLOAD_DIR",self.tmp.name),("DATABASE_URL","")):
            p=patch.object(server,name,value);p.start();self.addCleanup(p.stop)
        self.service=server.HistoryService()
        self.service._config={"vin":VIN}
        self.jobs=[]
        self.runner=AsyncMock(side_effect=self.record)
        self.service._run_export_import=self.runner
        app=web.Application()
        app.router.add_post("/",self.service.handle_export_upload)
        self.client=TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def record(self,paths):
        self.jobs.append(paths)
        return True

    async def send(self,items):
        form=FormData()
        for name,data in items:
            form.add_field("file",data,filename=name,content_type="application/zip")
        r=await self.client.post("/",data=form)
        await r.read()
        if self.service._export_task:
            await self.service._export_task
        return r.status

    async def test_uppercase_legacy_name_remains_unique_and_is_discoverable(self):
        legacy=self.root/"legacy.ZIP"
        legacy.write_bytes(archive())
        self.assertEqual(list(server.committed_files(self.root)),[legacy])
        self.assertEqual(await self.send([("legacy.ZIP",archive("updated"))]),409)
        self.assertEqual(legacy.read_bytes(),archive())
        self.assertEqual(self.jobs,[])

    async def test_discard_entire_batch_if_last_file_invalid(self):
        self.assertEqual(await self.send([("first.zip",archive()),("second.zip",b"incomplete")]),400)
        self.assertEqual(list(server.committed_files(self.root)),[])
        self.assertEqual(self.jobs,[])

    async def test_corrupt_compressed_member_rejects_whole_upload_before_publication(self):
        from zip_read_fixtures import corrupt_member
        for codec in (zipfile.ZIP_DEFLATED, zipfile.ZIP_LZMA):
            with self.subTest(codec=codec):
                broken = bytes(corrupt_member(archive(), codec))
                self.assertEqual(await self.send([("first.zip", archive()), ("broken.zip", broken)]), 400)
                self.assertEqual(list(server.committed_files(self.root)), [])
                self.assertEqual(self.jobs, [])

    async def test_alias_is_idempotent_and_collision_keeps_original_batch(self):
        self.assertEqual(await self.send([("first.zip",archive())]),200)
        paths=list(server.committed_files(self.root))
        self.assertEqual(len(paths),1)
        self.assertEqual(await self.send([("alias.zip",archive())]),200)
        self.assertEqual(await self.send([("other.zip",archive("new")),("alias.zip",archive("wrong"))]),409)
        self.assertEqual([p.read_bytes() for p in server.committed_files(self.root)],[paths[0].read_bytes()])
        self.assertEqual(len(self.jobs),1)

    async def test_changed_published_bytes_remain_pending_and_do_not_block_next_batch(self):
        with patch.object(self.service,"_schedule_exports"):
            await self.send([("one.zip",archive("a"))])
        path=list(server.committed_files(self.root))[0]
        original=path.read_bytes()
        with patch.object(server,"EXPORT_LAST_RUN",str(self.root/"result.json")):
            path.write_bytes(archive("b"))
            self.assertEqual(path.stat().st_size,len(original))
            await self.send([("second.zip",archive("c"))])
            self.assertFalse((path.parent/".done").exists())
            self.assertEqual([Path(job[0]).name for job in self.jobs],["second.zip"])
            status=json.loads((await self.service.handle_exports_status(None)).text)
            self.assertFalse(status["ok"]); self.assertEqual(status["failed_batches"],1)
            self.assertFalse(json.loads((await self.service.handle_status(None)).text)["ok"])
            path.write_bytes(original);await self.service._drain_exports()
            self.assertEqual(json.loads((await self.service.handle_exports_status(None)).text)["failed_batches"],0)
            self.assertTrue((path.parent/".done").exists())

    async def test_duplicate_multipart_name_rejects_without_publishing(self):
        self.assertEqual(await self.send([("first.zip",archive()),("first.zip",archive("other"))]),400)
        self.assertEqual(list(server.committed_files(self.root)),[])
        self.assertFalse(self.runner.await_count)

    async def test_restart_after_rename_before_dispatch_recovers_batch_once(self):
        with patch.object(self.service,"_schedule_exports"):
            self.assertEqual(await self.send([("one.zip",archive())]),200)
        self.assertEqual(self.jobs,[])
        await self.service._drain_exports()
        await self.service._drain_exports()
        self.assertEqual(len(self.jobs),1)


def _race(root, name, content, barrier, outcomes):
    from export_inbox import NameConflict, publish, stage_batch
    import hashlib
    with stage_batch(root) as scratch:
        (scratch/name).write_bytes(content)
        barrier.wait(10)
        try:
            path=publish(root,scratch,[dict(name=name,sha256=hashlib.sha256(content).hexdigest(),size=len(content))])
            outcomes.put("new" if path else "alias")
        except NameConflict:
            outcomes.put("conflict")


class PublishProcessTests(unittest.TestCase):
    def race(self,names,values):
        import multiprocessing as mp
        ctx=mp.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            barrier,queue=ctx.Barrier(2),ctx.Queue()
            writers=[ctx.Process(target=_race,args=(root,n,v,barrier,queue)) for n,v in zip(names,values)]
            for p in writers: p.start()
            for p in writers: p.join(20);self.assertEqual(p.exitcode,0)
            self.assertEqual(len(list(server.committed_files(root))),1)
            return {queue.get(timeout=2),queue.get(timeout=2)}

    def test_competing_identical_contents_claim_one_copy(self):
        self.assertEqual(self.race(["a.zip","b.zip"],[b"one",b"one"]),{"new","alias"})

    def test_collision_has_one_winner_and_cannot_replace_it(self):
        self.assertEqual(self.race(["a.zip","a.zip"],[b"one",b"two"]),{"new","conflict"})


def _publication_child(root,after,pipe):
    from export_inbox import publish,stage_batch
    from hashlib import sha256
    import os
    from unittest.mock import patch
    actual=os.rename
    def paused(src,dst):
        if after:
            actual(src,dst)
        pipe.send(True)
        pipe.recv()
        if not after:
            actual(src,dst)
    with stage_batch(root) as stage:
        contents=archive()
        (stage/"a.zip").write_bytes(contents)
        with patch("export_inbox.os.rename",paused):
            publish(root,stage,[dict(name="a.zip",sha256=sha256(contents).hexdigest(),size=len(contents))])


class PublishCrashTests(unittest.TestCase):
    def test_actual_process_death_on_either_side_of_single_publication_point(self):
        import multiprocessing as mp
        from export_inbox import clean_stages
        ctx=mp.get_context("spawn")
        for after in (False,True):
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);a,b=ctx.Pipe()
                process=ctx.Process(target=_publication_child,args=(root,after,b));process.start()
                try:
                    self.assertTrue(a.poll(10));self.assertTrue(a.recv())
                    process.kill();process.join(10)
                finally:
                    if process.is_alive():process.terminate();process.join()
                clean_stages(root)
                self.assertEqual(len(list(server.committed_files(root))),int(after))
                self.assertEqual(list(root.glob(".stage-*")),[])
