import os,unittest
from unittest.mock import patch
from capacity import capacity
from backfill_teslamate import Backfill

class MissingCapacityTest(unittest.TestCase):
    def test_missing_and_invalid_never_reach_an_estimator(self):
        b=object.__new__(Backfill); b.usable_kwh=None
        with patch.dict(os.environ,{},clear=True):
            self.assertIsNone(capacity())
            b.derive_efficiency(None);b.clamp_charge_ranges();b.fill_charge_ranges_from_soc()
            for v in (0,-1,'nan','Inf','wrong',True):
                with self.assertRaises(ValueError):capacity(v)
        with patch.dict(os.environ,{"XPENG_USABLE_BATTERY_KWH":"63.7"}):
            self.assertEqual(capacity(),63.7)
            with self.assertRaises(ValueError):capacity(72)
