from unittest import TestCase

from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.engine import Engine
from examples.probe import synthetic_cycle
from test_fail_safe import NOW, example, request


class EquipmentPowerTests(TestCase):
    def setUp(self):
        self.context, self.policy = example()
        self.asset = self.context["equipment"][0]
        self.command, self.sensor = self.context["channels"][:2]
        self.document = synthetic_cycle(NOW, 1, "pass")
        for sample in self.document["observations"][:2]:
            sample["value"] = 0
        self.document["proposal"]["actions"][1]["value"] = 0

    def evaluate(self, value):
        self.document["proposal"]["actions"][0]["value"] = value
        config = compile_configuration(self.context, self.policy)
        return Engine(config).evaluate(request(self.document), NOW, None)

    def battery(self, direction="charge"):
        self.asset.update(kind="battery", technical_values=[
            {"name": "min_charge_kw", "value": 0.48, "unit": "kW"},
            {"name": "min_discharge_kw", "value": 0.25, "unit": "kW"},
        ])
        self.command["physical_bounds"] = {"lower": -4.8, "upper": 4.8}
        self.command["meaning"]["positive_direction"] = direction
        self.sensor["meaning"]["positive_direction"] = direction
        for limit in self.policy["limits"]:
            limit["terms"][0]["factor"] = 1 if direction == "charge" else -1

    def test_deadband_in_either_command_convention(self):
        for direction, sign in (("charge", 1), ("discharge", -1)):
            self.battery(direction)
            for value, expected in ((0.4, 0), (0.5, 0.5), (-0.2, 0), (-0.3, -0.3)):
                with self.subTest(direction=direction, value=value):
                    outcome, effective, _, reasons, *_ = self.evaluate(value * sign)
                    self.assertEqual(effective[0].value, expected * sign)
                    if expected == 0:
                        self.assertEqual(outcome, "corrected")
                        self.assertIn("equipment_minimum", {r.code for r in reasons})

    def test_phase_headroom_inside_deadband_yields_off(self):
        self.battery()
        self.document["observations"][-1]["value"] = 5.6
        outcome, effective, *_ = self.evaluate(2)
        self.assertEqual(outcome, "corrected")
        self.assertEqual(effective[0].value, 0)

    def test_rounding_can_only_reduce_the_requested_magnitude(self):
        self.battery()
        for requested, expected in ((1.06, 1), (-1.06, -1)):
            with self.subTest(requested=requested):
                self.assertEqual(self.evaluate(requested)[1][0].value, expected)

    def test_zero_never_starts_an_equipment_with_no_zero_command(self):
        self.command["physical_bounds"] = {"lower": 1, "upper": 7}
        result = self.evaluate(0)
        self.assertEqual(result[0], "blocked")
        self.assertIn("equipment_zero_unverified", {reason.code for reason in result[3]})

    def test_equipment_upper_bound_includes_response_uncertainty(self):
        self.battery()
        self.policy["actions"][0]["command_uncertainty"] = 0.21
        self.document["observations"][2]["value"] = 1
        self.document["observations"][3]["value"] = 1
        result = self.evaluate(4.8)
        self.assertEqual(result[0], "corrected")
        self.assertEqual(result[1][0].value, 4.5)
        self.assertIn("equipment_response_bounds", {r.code for r in result[3]})

    def test_minimum_comes_from_runtime_and_applies_to_chargers(self):
        self.asset["technical_values"] = [{"name": "min_charging_power", "value": 1.4, "unit": "kW"}]
        self.assertEqual(self.evaluate(1.3)[1][0].value, 0)
        self.policy["actions"][0]["positive_minimum"] = 0
        with self.assertRaisesRegex(ValueError, "override"):
            self.evaluate(1.3)

    def test_real_equipment_requires_reviewed_response_model(self):
        self.asset["is_simulated"] = False
        self.policy["actions"][0].pop("response_model", None)
        with self.assertRaisesRegex(ValueError, "response_model"):
            self.evaluate(1)
        self.policy["actions"][0]["response_model"] = "setpoint"
        with self.assertRaisesRegex(ValueError, "min_charging_power"):
            self.evaluate(1)
        self.asset["technical_values"] = [{"name": "min_charging_power", "value": 0, "unit": "kW"}]
        self.assertEqual(self.evaluate(1)[0], "passed")

    def test_power_limit_may_draw_zero_under_export_constraint(self):
        self.policy["actions"][0]["response_model"] = "setpoint"
        self.document["observations"][0]["value"] = 2
        self.document["observations"][2]["value"] = 0.5
        self.document["observations"][3]["value"] = 0.5
        self.assertEqual(self.evaluate(2)[0], "passed")
        self.policy["actions"][0]["response_model"] = "power_limit"
        result = self.evaluate(2)
        self.assertEqual(result[0], "blocked")
        self.assertIsNone(result[1])
        self.assertIn("no_verified_transition", {r.code for r in result[3]})
