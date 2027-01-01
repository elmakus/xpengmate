import asyncio
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xpeng_engine.runtime import load_runtime_config
from xpeng_engine.service import Engine
from xpeng_engine.healthcheck import healthy


class SetupReadiness(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_process_serves_only_setup_on_loopback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{},clear=True):
            cfg=replace(load_runtime_config(str(Path(tmp)/"config.json")),admin_bind="127.0.0.1",admin_port=0,
                      admin_token="fixture-token",provider_port=0,cert_dir=tmp,token_file=str(Path(tmp)/"tokens"),
                      tenant_file=str(Path(tmp)/"tenant"))
            engine=Engine(cfg)
            task=asyncio.create_task(engine.run()); self.addAsyncCleanup(self.stop_engine,engine,task)
            for _ in range(100):
                if engine.admin and engine.admin._site and engine.admin._site._server:
                    break
                await asyncio.sleep(.01)
            port=engine.admin._site._server.sockets[0].getsockname()[1]
            self.assertTrue(await asyncio.to_thread(healthy,0,port,"fixture-token"))
            self.assertFalse(await asyncio.to_thread(healthy,0,port,"not-the-token"))
            engine.admin.config=replace(cfg,source="provider")
            self.assertFalse(await asyncio.to_thread(healthy,0,port,"fixture-token"))
            self.assertIsNone(engine.api)
            self.assertIsNone(engine.mqtt)
            self.assertIsNone(engine.relay)
            self.assertIsNone(engine.provider)
            self.assertEqual(engine._admin_status()["mode"],"setup")
            self.assertIsNone(engine._admin_status()["last_data_timestamp"])
    async def stop_engine(self,engine,task):
        engine._stopping.set()
        await asyncio.wait_for(task,2)
