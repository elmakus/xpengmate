"""A retained activity flag is not a fresh signal from the vehicle."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xpeng_engine.service import Engine
from xpeng_engine.teslamate_mapping import Telemetry,tesla_vehicle_state
from xpeng_engine.teslamate_provider import StaticSource,TeslaMateProvider,ProviderOptions

class NativeFreshnessTest(unittest.IsolatedAsyncioTestCase):
    async def test_cached_motion_cannot_become_a_heartbeat_or_force_poll(self):
        for connected,age,active in [(False,1,False),(True,100000,False),(True,1,True)]:
            snap=Telemetry(vin="SYNTH",now_ms=100001000,data_ms=1000,data_age_seconds=age,
                           mqtt_connected=connected,raw={"instant":{"drive":{"shift_state":1}}})
            p=TeslaMateProvider(StaticSource([snap]),ProviderOptions(token="synthetic",port=0))
            writer=AsyncMock();writer.closed=False;p._clients[writer]="test"
            await p._broadcast()
            self.assertEqual(writer.send_json.await_count,int(active))
            engine=SimpleNamespace(state=SimpleNamespace(snapshot=lambda:snap))
            self.assertIs(Engine._is_active(engine),active)
            self.assertEqual(tesla_vehicle_state(data_age_seconds=age,mqtt_connected=connected,
                charging=True,driving=False),"online" if active else "offline")
