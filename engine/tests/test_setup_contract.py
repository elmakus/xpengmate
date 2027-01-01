import json, os, pathlib, tempfile, unittest
from unittest.mock import patch
from xpeng_engine import config, runtime

class SetupContract(unittest.TestCase):
    def test_corrupt_is_not_first_run(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{},clear=True):
            p=pathlib.Path(tmp)/'engine.json'
            conf=runtime.load_runtime_config(str(p))
            self.assertEqual(conf.source,'setup')
            self.assertIsNone(conf.usable_battery_kwh)
            for raw in ('{}','[]','{','{"future_schema":1}', '{"source":"typo"}'):
                p.write_text(raw)
                with self.assertRaises(config.ConfigError): runtime.load_runtime_config(str(p))
                self.assertEqual(p.read_text(),raw)

    def test_explicit_settings_atomic_and_never_guess_capacity(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{},clear=True):
            p=pathlib.Path(tmp)/'engine.json'
            runtime.write_runtime(str(p),{'source':'provider','provider_url':'http://test.invalid','provider_token':'test','usable_battery_kwh':'63.7'})
            before=p.read_bytes()
            self.assertEqual(runtime.load_runtime_config(str(p)).usable_battery_kwh,63.7)
            self.assertEqual(runtime.load_runtime_config(str(p)).source,'provider')
            for bad in ('NaN',0,-2,float('inf'),'oops',True):
                with self.assertRaises(config.ConfigError):runtime.write_runtime(str(p),{'usable_battery_kwh':bad})
                self.assertEqual(p.read_bytes(),before)
            with patch('xpeng_engine.runtime.os.replace',side_effect=OSError('interrupted')),self.assertRaises(OSError):
                runtime.write_runtime(str(p),{'usable_battery_kwh':60})
            self.assertEqual(p.read_bytes(),before)
    def test_offline_flag_does_not_mask_invalid_source_or_battery(self):
        with self.assertRaises(config.ConfigError):config.Config(source='providre',allow_offline=True).validate()
        for v in ('NaN','-1','0','1e900','xxx'):
            with patch.dict(os.environ,{'XPENG_USABLE_BATTERY_KWH':v},clear=True),self.assertRaises(config.ConfigError):
                config.load_config()

    def test_empty_update_does_not_create_an_invalid_first_run_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=pathlib.Path(tmp)/"engine.json"
            self.assertEqual(runtime.write_runtime(str(path),{}),{})
            self.assertFalse(path.exists())


class SimulationContractTests(unittest.TestCase):
    def test_setup_simulation_requires_actual_recording_file(self):
        from xpeng_engine.config import Config,ConfigError
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as temp:
            path=Path(temp)/"telemetry.jsonl"
            with self.assertRaises(ConfigError):Config(source="setup",simulate=True,simulate_file=str(path)).validate()
            path.touch();Config(source="setup",simulate=True,simulate_file=str(path)).validate()
