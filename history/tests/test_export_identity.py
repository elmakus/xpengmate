import tempfile
import unittest
import zipfile
from pathlib import Path

from export_parser import validate_identity

TARGET = "ABCD1234567890123"
OTHER = "ABCD1234567890999"
DATASETS = ("driving_operation_di", "driving_power_energy_di", "driving_status_di")


class ExportIdentityTests(unittest.TestCase):
    def archive(self, rows, header="timer,vin"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "anonymous.zip"
        with zipfile.ZipFile(path, "w") as z:
            for name, vins in zip(DATASETS, rows):
                z.writestr(name + ".csv", header + "\n" + "".join(
                    "1000," + vin + "\n" for vin in vins))
        return path

    def test_masked_unique_even_with_whitespace_and_case(self):
        p = self.archive([[" abcd**********123 "], ["????1234567890123"], [TARGET]])
        validate_identity(p, TARGET, [TARGET, OTHER])
        from export_parser import parse_zip,parse_files
        with self.assertRaisesRegex(ValueError,"identity"):
            parse_zip(str(p))  # no authority to equate these raw aliases
        self.assertEqual(parse_zip(str(p),verified_vin=TARGET).vin,TARGET)
        self.assertEqual(parse_files([str(p)],verified_vin=TARGET).vin,TARGET)

    def test_late_foreign_status_rejects_everything_without_exposing_vin(self):
        p = self.archive([[TARGET], [TARGET], [TARGET, OTHER]])
        with self.assertRaises(ValueError) as error:
            validate_identity(p, TARGET, [TARGET, OTHER])
        self.assertNotIn(OTHER, str(error.exception))

    def test_rejects_ambiguous_uninformative_or_unproven_rows(self):
        for vin in ("ABCD*************", "*****************", "", OTHER, "XBCD**********123"):
            with self.subTest(vin=vin), self.assertRaises(ValueError):
                validate_identity(self.archive([[TARGET], [TARGET], [vin]]),
                                  TARGET, [TARGET, OTHER])
        for rows, header in (([[TARGET]], "timer,vin"),
                             ([[TARGET], [TARGET], []], "timer,vin"),
                             ([[TARGET], [TARGET], [TARGET]], "timer,unknown")):
            with self.subTest(header=header), self.assertRaises(ValueError):
                validate_identity(self.archive(rows, header), TARGET, [TARGET])

    def test_distinct_members_accept_realistic_prefix_and_numbered_parts_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"source.zip"
            with zipfile.ZipFile(p,"w") as z:
                for name in DATASETS:
                    for suffix in (".csv","_part1.csv"):
                        z.writestr("export/synthetic_eu_"+name+suffix,"timer,vin\n1000,"+TARGET+"\n")
            validate_identity(p,TARGET,[TARGET])
            with zipfile.ZipFile(p,"a") as z:
                z.writestr("export/synthetic_eu_driving_status_di_partunknown.csv","timer,vin\n1001,"+TARGET+"\n")
            with self.assertRaises(ValueError):validate_identity(p,TARGET,[TARGET])
