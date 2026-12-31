import unittest
from xpeng_engine.teslamate_mapping import Telemetry, build_drive_state, stream_value, STREAM_COLUMNS
from xpeng_engine.proxy import checked_fix, stream_without_location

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
        self.assertEqual(stream_without_location("100,40,12,33,3",["speed","est_lat","est_lng","power"]),"100,40,,,3")
