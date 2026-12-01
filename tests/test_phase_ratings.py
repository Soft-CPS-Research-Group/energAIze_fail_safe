from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.electrical import phase_power_bounds
from examples.probe import synthetic_cycle
from supervisor_fixture import commissioned_service
from test_fail_safe import NOW, example, request, values


class PhaseRatingTests(TestCase):
    def setUp(self):
        self.context, self.policy = example()
        self.context["grid_connection"]["export_limit_kw"] = 9
        self.phase = self.context["grid_connection"]["phases"][0]
        self.phase.update(import_limit_kw=None, export_limit_kw=None, current_limit_a=12)
        self.evidence = {"reference": "fixture/whole-phase", "min_voltage_v": 250, "max_nonactive_kva": 2}
        self.context["phase_envelopes"] = {"L1": self.evidence}

    def test_reverse_flow_under_rms_limit_in_all_modes(self):
        document = synthetic_cycle(NOW, "rms-reversal", "pass")
        for sample, value in zip(document["observations"], (0, 0, -1.5, -1.5)):
            sample["value"] = value
        for action, value in zip(document["proposal"]["actions"], (4, 0)):
            action["value"] = value
        for mode, expected in (("off", "off"), ("observe", "would_correct"), ("enforce", "corrected")):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                config = compile_configuration(self.context, {**self.policy, "mode": mode})
                service = commissioned_service(config, Path(tmp) / "state", clock=lambda: NOW)
                try:
                    result = service.evaluate(request(deepcopy(document)))
                finally:
                    service.journal.close()
                self.assertEqual(expected, result.outcome)
                self.assertEqual(mode == "enforce", result.dispatch_authorized)
                self.assertEqual(mode != "off", result.verified)
                self.assertEqual([4, 0], values(result.original.actions))
                self.assertEqual([3.7, 0] if mode == "enforce" else [4, 0], values(result.effective_actions))
                if mode == "observe":
                    self.assertEqual([3.7, 0], values(result.hypothetical_actions))
                # The submitted +4 kW crosses the 12 A rating. The corrected +3.7 kW stays within it.
                self.assertGreater((Decimal("2.5") ** 2 + 4).sqrt() / Decimal(".25"), 12)
                self.assertLess((Decimal("2.2") ** 2 + 4).sqrt() / Decimal(".25"), 12)

    def test_intersection_of_all_ratings_rounded_inwards(self):
        self.phase["contracted_power_kva"] = 2.5
        self.assertEqual(("-1.500000", "1.1"), phase_power_bounds(self.phase, self.evidence, (-4, 1.1)))
        self.phase.pop("contracted_power_kva")
        lower, upper = phase_power_bounds(self.phase, self.evidence, (None, None))
        self.assertEqual(Decimal(lower), -Decimal(upper))
        self.assertLessEqual(Decimal(upper) ** 2, 5)
        self.assertGreater((Decimal(upper) + Decimal(".000001")) ** 2, 5)

    def test_only_a_verified_single_phase_connection_can_supply_its_phase_reading(self):
        baseline = self.policy["limits"][0]["baseline_observation_id"]
        self.policy["limits"][1]["baseline_observation_id"] = baseline
        with self.assertRaisesRegex(ValueError, "scope"):
            compile_configuration(self.context, self.policy)
        self.context["grid_connection"]["phase_type"] = "single_phase"
        compiled = compile_configuration(self.context, self.policy)
        self.assertEqual(compiled.limits[1].baseline_observation_id, baseline)
        channel = next(ch for ch in self.context["channels"] if ch["channel_id"] == baseline)
        channel["scope"] = "community"
        with self.assertRaisesRegex(ValueError, "community"):
            compile_configuration(self.context, self.policy)

    def test_no_assumption_of_unity_power_factor_or_nominal_voltage(self):
        for invalid in ({}, {"L1": {"reference": "missing-voltage", "max_nonactive_kva": 2}},
                        {"L1": {**self.evidence, "max_nonactive_kva": 3.1}},
                        {"L1": {**self.evidence, "max_nonactive_kva": True}}):
            with self.subTest(evidence=invalid), self.assertRaises(ValueError):
                compile_configuration({**self.context, "phase_envelopes": invalid}, self.policy)
        self.context.pop("phase_envelopes")
        self.policy["phase_envelopes"] = {"L1": self.evidence}
        with self.assertRaises(ValueError):
            compile_configuration(self.context, self.policy)

    def test_policy_cannot_omit_a_writable_power_target_from_every_limit(self):
        self.policy["actions"].pop()
        for limit in self.policy["limits"]:
            limit["terms"].pop()
        with self.assertRaisesRegex(ValueError, "every writable active-power target"):
            compile_configuration(self.context, self.policy)
