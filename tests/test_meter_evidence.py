from datetime import timedelta
from unittest import TestCase

from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.engine import Engine
from examples.probe import synthetic_cycle
from test_fail_safe import NOW, example, request, values


class MeterEvidenceTests(TestCase):
    def setUp(self):
        self.context, self.policy = example()
        self.cycle = synthetic_cycle(NOW, "meter-evidence", "pass")

    def evaluate(self):
        settings = compile_configuration(self.context, self.policy)
        return Engine(settings).evaluate(request(self.cycle), NOW, None)

    def test_bad_sensor_reading_blocks_even_with_conservative_state(self):
        self.context["channels"][1]["physical_bounds"] = {"upper": 7}
        self.policy["actions"][0]["conservative_state"] = {"lower": 0, "upper": 7}
        self.cycle["observations"][0]["value"] = 8
        outcome, _, _, reasons, *_ = self.evaluate()
        self.assertEqual(outcome, "blocked")
        self.assertIn("observation_outside_physical_bounds", {r.code for r in reasons})

    def test_measurement_bounds_only_come_from_context(self):
        self.policy["observations"][0]["physical_bounds"] = {"upper": 99}
        with self.assertRaisesRegex(ValueError, "override"):
            self.evaluate()

    def test_missing_trajectory_is_not_zero_even_when_samples_are_simultaneous(self):
        self.policy["observations"][0].pop("max_change_per_second")
        result = self.evaluate()
        self.assertEqual(result[0], "blocked")
        self.assertIn("observation_drift_unbounded", {r.code for r in result[3]})

    def test_absolute_old_response_covers_an_ev_resuming_under_a_previous_limit(self):
        self.policy["observations"][0].pop("max_change_per_second")
        self.policy["observations"][-1].pop("max_change_per_second")
        self.policy["actions"][0]["conservative_state"] = {"lower": 0, "upper": 7}
        self.policy["limits"][-1]["conservative_load"] = {"lower": 3, "upper": 3}
        self.cycle["observations"][0]["value"] = 0
        # L1 currently reads 4. The EV is still permitted to resume at 7
        # before the new command arrives, making L1 reach 3 + 1 + 7 kW.
        self.assertEqual(self.evaluate()[0], "blocked")

    def test_skew_and_settling_expand_net_power_until_final_application(self):
        self.cycle["dispatch_deadline"] = (NOW + timedelta(milliseconds=50)).isoformat()
        self.cycle["observations"][0]["value"] = 2
        self.cycle["observations"][1]["value"] = 0
        self.cycle["proposal"]["actions"][0]["value"] = 3
        self.cycle["proposal"]["actions"][1]["value"] = 0
        for sample in self.cycle["observations"][2:]:
            sample.update(value=4, observed_at=(NOW - timedelta(milliseconds=100)).isoformat())
        # During these 100 ms one EV has already taken up 2 kW. The grid
        # can move as fast as 20 kW/s; the unexpanded meter is unsafe.
        for rule in self.policy["observations"][2:]:
            rule["max_change_per_second"] = 20
        self.assertEqual(self.evaluate()[0], "blocked")

    def test_positive_drift_and_settling_reduce_the_available_headroom(self):
        self.cycle["dispatch_deadline"] = (NOW + timedelta(milliseconds=100)).isoformat()
        self.policy["observations"][-1]["max_change_per_second"] = 2
        self.cycle["proposal"]["actions"][0]["value"] = 3
        outcome, effective, *_ = self.evaluate()
        self.assertEqual(outcome, "corrected")
        # 0.1 s dispatch + 0.1 s settling at 2 kW/s consumes 0.4 kW.
        self.assertEqual(values(effective), [2.6, 1])

    def test_fresh_net_evidence_survives_fallback(self):
        self.cycle["observations"].pop(0)
        self.policy["actions"][0]["conservative_state"] = {"lower": 0, "upper": 1}
        self.policy["limits"][-1]["conservative_load"] = {"lower": 1, "upper": 2}
        self.policy["observations"][-1].pop("max_change_per_second")
        for meter, reason in [(7, "net_measurement_outside_limit"),
                              (5, "net_measurement_contradicts_conservative_load")]:
            with self.subTest(meter=meter):
                self.cycle["observations"][-1]["value"] = meter
                outcome, _, _, reasons, *_ = self.evaluate()
                self.assertEqual(outcome, "blocked")
                self.assertIn(reason, {r.code for r in reasons})
        self.cycle["observations"][-1]["value"] = 3
        self.assertEqual(self.evaluate()[0], "passed")
