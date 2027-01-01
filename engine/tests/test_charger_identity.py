"""Power is a measurement, not a connector or a charger manufacturer."""
import unittest
from xpeng_engine.teslamate_mapping import Telemetry, build_charge_state, normalise_charge_state


class ChargerIdentityTests(unittest.TestCase):
    def test_native_connector_not_guessed_from_power_or_plug(self):
        for power in (8, 11, 22, 120):
            with self.subTest(power=power):
                raw={"instant":{"charge":{"charging_state":2, "charge_gun_status":1}},
                     "interval":{"charge":{"power":power}}}
                charge=build_charge_state(Telemetry(vin="SYNTH-ONLY", raw=raw))
                self.assertEqual(charge["charger_power"],power)
                self.assertEqual(charge["charging_state"],"Charging")
                self.assertTrue(charge["charge_port_door_open"])
                for field in ("charger_phases","fast_charger_present","fast_charger_brand",
                              "fast_charger_type","conn_charge_cable"):
                    self.assertIsNone(charge.get(field),field)

    def test_explicit_relay_hardware_survives_normalisation(self):
        for power, phases, fast, cable in ((11,3,False,"Type2"),(22,3,False,"Type2"),(8,None,True,"CCS")):
            state={"charger_power":power,"fast_charger_present":fast,"conn_charge_cable":cable}
            if phases is not None:state["charger_phases"]=phases
            expected=state.copy()
            normalise_charge_state(state)
            self.assertEqual(state,expected)
