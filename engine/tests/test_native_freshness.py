"""A retained activity flag is not a fresh signal from the vehicle."""
import json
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

    async def test_heartbeat_is_transport_only_but_next_source_event_is_a_measurement(self):
        snapshot = Telemetry(vin="SYNTH", now_ms=5000, data_ms=4999,
            data_age_seconds=1, mqtt_connected=True, raw={"instant": {"drive": {"shift_state": 1}}})
        provider = TeslaMateProvider(StaticSource([snapshot]), ProviderOptions(token="synthetic", port=0))
        writer = AsyncMock()
        writer.closed = False
        provider._clients[writer] = "test"
        await provider._broadcast()
        await provider._broadcast(heartbeat=True)
        await provider._broadcast()
        messages = [c.args[0] for c in writer.send_json.await_args_list]
        self.assertEqual([m["msg_type"] for m in messages], ["data:update", "control:hello", "data:update"])
        self.assertNotIn("value", messages[1])
        self.assertEqual(provider._stream_frames, 2)

    async def test_vehicle_data_cannot_retimestamp_measurements_during_outage(self):
        snapshot = Telemetry(vin="SYNTH", now_ms=200000, data_ms=1000,
            data_age_seconds=199, mqtt_connected=False, raw={"instant":{"drive":{"shift_state":1}}})
        p=TeslaMateProvider(StaticSource([snapshot]),ProviderOptions(token="synthetic",port=0))
        p._prepared()
        car_id=p._cars[snapshot.vin].ids[0]
        response=await p._handle_vehicle_data(SimpleNamespace(match_info={"vehicle_id":str(car_id)}))
        body=json.loads(response.text)["response"]
        self.assertEqual(body["state"],"offline")
        for key in ("drive_state","charge_state","climate_state"):
            self.assertIsNone(body.get(key))
