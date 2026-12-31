import unittest
from unittest.mock import patch
from xpeng_engine.outside_temp import _celsius, OutsideTemperature

class TemperatureTest(unittest.TestCase):
    def test_recognized_finite_units_only(self):
        for value,unit,want in [(50,"°F",10),(10,"°C",10),(0,"C",0),("nan","C",None),(12,"cats",None),(0,"",None)]:
            self.assertEqual(_celsius({"state":value,"attributes":{"unit_of_measurement":unit}}),want)
    def test_cache_expires_even_without_another_read(self):
        w=OutsideTemperature("test","test","sensor.temp",ttl=60)
        w._value,w._fetched_at=4,10
        with patch("xpeng_engine.outside_temp.time.monotonic",return_value=130):
            self.assertEqual(w.celsius,4)
        with patch("xpeng_engine.outside_temp.time.monotonic",return_value=131):
            self.assertIsNone(w.celsius)
