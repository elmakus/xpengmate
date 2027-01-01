import unittest
from xpeng_engine.teslamate_mapping import Telemetry, build_drive_state, stream_value, STREAM_COLUMNS
from xpeng_engine.proxy import checked_fix, stream_without_unproved_fields

class SourceClockTests(unittest.TestCase):
    def test_newer_transport_cannot_refresh_a_fix(self):
        current=1782000123
        def body(second,lat,lon,ts):
            return dict(gps_as_of=second,latitude=lat,longitude=lon,timestamp=ts,speed=24)
        self.assertEqual(checked_fix(body(current,0,0,current*1000+380)),(0,0,current))
        self.assertEqual(checked_fix(body(current,10,20,(current+20)*1000)),(10,20,current))
        for sec,lat,lon,ts in ((current*1000,10,20,current*1000),(current,10,None,current*1000),
                               (current+1800,10,20,current*1000),(None,10,20,current*1000)):
            self.assertEqual(checked_fix(body(sec,lat,lon,ts)),(None,None,None))

    def test_unclocked_native_and_stream_fields_do_not_invent_a_route(self):
        t=Telemetry(vin="SYNTH", data_ms=1782000123000,raw={"interval":{"drive":{"latitude":12,"longitude":33,"speed":40}}})
        drive=build_drive_state(t)
        self.assertEqual((drive["latitude"],drive["longitude"],drive["gps_as_of"]),(None,None,None))
        parsed=dict(zip(("time",*STREAM_COLUMNS),stream_value(t).split(",")))
        self.assertEqual((parsed["est_lat"],parsed["est_lng"]),("",""))
        self.assertNotEqual(parsed["speed"],"")
        self.assertEqual(stream_without_unproved_fields("100,40,12,33,3",["speed","est_lat","est_lng","power"]),"100,40,,,3")

class OptionalFieldTests(unittest.IsolatedAsyncioTestCase):
    async def test_optional_bad_charger_reading_does_not_restore_an_unconfirmed_fix(self):
        import json
        from xpeng_engine.proxy import ProviderProxy
        proxy=ProviderProxy(upstream_url="http://example.invalid",upstream_token="",local_token="",port=0)
        for invalid in ("NaN","Infinity", "-Infinity"):
            source={"response":{"drive_state":{"latitude":12,"longitude":33,"speed":19},
                                "charge_state":{"charger_voltage":invalid,"battery_level":71}}}
            result=json.loads(await proxy._enrich_vehicle_data(json.dumps(source).encode()))["response"]
            self.assertIsNone(result["drive_state"]["latitude"])
            self.assertEqual(result["drive_state"]["speed"],19)
            self.assertNotIn("charger_voltage",result["charge_state"])
            self.assertEqual(result["charge_state"]["battery_level"],71)


class OrderedRelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_time_order_and_rest_fix_order_are_independent(self):
        from types import SimpleNamespace
        import json, time
        import aiohttp
        from xpeng_engine.proxy import ProviderProxy
        from unittest.mock import AsyncMock
        proxy=ProviderProxy(upstream_url="http://example.invalid",upstream_token="",local_token="",port=0)
        async def messages():
            for stamp in (1000000,900000,int(time.time()*1000)+9999999,1001000):
                msg={"msg_type":"data:update","tag":"t","value":f"{stamp},8"}
                yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT,data=json.dumps(msg))
        client=AsyncMock()
        await proxy._pump_upstream(messages(),client,{"t":["speed"]})
        self.assertEqual([c.args[0]["value"] for c in client.send_json.await_args_list],["1000000,8","1001000,8"])
        def body(t,f):
            return json.dumps({"drive_state":{"timestamp":t*1000,"gps_as_of":f,"latitude":0,"longitude":0,"speed":28}}).encode()
        for t,f,seen in [(1000,1000,0),(1100,999,None),(1101,1101,0)]:
            d=json.loads(await proxy._enrich_vehicle_data(body(t,f),"car"))["drive_state"]
            self.assertEqual((d["latitude"],d["speed"]),(seen,28))
        future=int(time.time())+999999
        with self.assertRaises(ValueError): await proxy._enrich_vehicle_data(body(future,future),"car")
