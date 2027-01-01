import tempfile
import unittest
import zipfile
from pathlib import Path

from export_parser import parse_zip


class ExportNetEnergyTests(unittest.TestCase):
    def charge(self, samples):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.zip"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("driving_power_energy_di.csv",
                           "timer,vin,ldcu_chrgpwr,bms_battvolt,bms_battcurr\n" +
                           "".join(f"{1000+t},SYNTHETIC,{port},{v},{a}\n"
                                   for t, port, v, a in samples))
            return parse_zip(str(path)).charges[0]

    def test_opposite_pack_flows_cancel_but_input_does_not(self):
        c = self.charge([(t,10,400,-10 if t < 30 else 10) for t in range(61)])
        self.assertEqual(c.energy_dc_kwh, 0.0)
        self.assertEqual(c.energy_input_kwh, 0.17)
        self.assertEqual(c.pack_seconds, 60)

    def test_left_sample_and_independent_input(self):
        c = self.charge([(t,10,400,-30 if t < 30 else 10) for t in range(61)])
        self.assertEqual(c.energy_dc_kwh, 0.07)
        self.assertEqual(c.input_seconds, 60)

    def test_missing_measurements_and_gap_are_not_zero_or_elapsed_coverage(self):
        c = self.charge([(t,10,"","") for t in [0,1,2,60,61]])
        self.assertIsNone(c.energy_dc_kwh)
        self.assertEqual(c.pack_seconds, 0)
        self.assertEqual(c.input_seconds, 3)
        self.assertEqual(c.energy_input_kwh, 0.01)

    def test_no_two_adjacent_points_is_unknown(self):
        c = self.charge([(0,10,400,-10),(60,10,400,-10)])
        self.assertIsNone(c.energy_dc_kwh)
        self.assertIsNone(c.energy_input_kwh)

    def test_port_coverage_never_extends_past_last_confirmed_charging_instant(self):
        c = self.charge([(t,12,400,-24) for t in range(61)] + [(61,0,400,0),(200,0,400,0)])
        self.assertEqual(c.input_seconds, c.duration_seconds)
        self.assertEqual(c.pack_seconds, c.duration_seconds)
        self.assertEqual(c.energy_input_kwh, 0.20)
