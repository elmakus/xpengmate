import unittest
from xpeng_engine.teslamate_mapping import Telemetry, is_charging,shift_state
from xpeng_engine.teslamate_provider import StaticSource,TeslaMateProvider,ProviderOptions

class LiveChargeSessionTest(unittest.TestCase):
    def test_completed_estimate_does_not_leak_into_an_unplugged_sample(self):
        p=TeslaMateProvider(StaticSource([]),ProviderOptions(token="synthetic",port=0))
        def sample(soc,code):
            return p._prepare(Telemetry(vin="SYNTH",usable_kwh=75,now_ms=100000,
                raw={"instant":{"charge":{"battery_soc":soc,"charging_state":code}}}))
        self.assertEqual(p._session_values(sample(50,2))[0],0)
        self.assertEqual(p._session_values(sample(60,2))[0],7.5)
        self.assertEqual(p._session_values(sample(60,0)),(None,None))

    def test_fractional_state_codes_are_not_valid_enumerations(self):
        self.assertFalse(is_charging({"instant":{"charge":{"charging_state":"2.9"}}}))
        self.assertIsNone(shift_state({"instant":{"drive":{"shift_state":1.9}}}))
        self.assertTrue(is_charging({"instant":{"charge":{"charging_state":"2.0"}}}))
