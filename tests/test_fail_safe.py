from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from supervisor_fixture import commissioned_service
from examples.probe import synthetic_cycle
from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.contracts import DomainConfig, EvaluationRequest
from energAIze_fail_safe.service import FailSafe, Rejected

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
NOW = datetime(2026, 11, 28, 18, tzinfo=timezone.utc)


def example():
    return tuple(json.loads((EXAMPLES / name).read_text()) for name in ("installation.json", "policy.json"))


def config(mode="enforce"):
    context, policy = example()
    policy["mode"] = mode
    return compile_configuration(context, policy)


def request(document):
    return EvaluationRequest.model_validate_json(json.dumps(document, allow_nan=False))


def values(actions):
    return [a.value for a in actions]


class EngineTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state.sqlite3"
        self.now = NOW

    def create(self, mode="enforce", configuration=None):
        service = commissioned_service(configuration or config(mode), self.state, clock=lambda: self.now)
        self.addCleanup(service.journal.close)
        return service

    def test_equipment_phase_and_total_simultaneously(self):
        service = self.create()
        proposal = request(synthetic_cycle(self.now, 1, "correct"))
        result = service.evaluate(proposal)
        self.assertTrue(result.dispatch_authorized)
        self.assertEqual(result.outcome, "corrected")
        self.assertEqual(values(result.original.actions), [8, 7])
        self.assertEqual(values(result.effective_actions), [3, 1])
        self.assertEqual({r.code for r in result.reasons}, {"equipment_bounds", "aggregate_above_upper"})
        self.assertEqual({r.rule_id for r in result.reasons if r.rule_id}, {"grid", "phase-l1"})
        self.assertTrue(all(change.applied for change in result.changes))

    def test_measured_net_meter_does_not_double_count_existing_load(self):
        service = self.create()
        document = synthetic_cycle(self.now, 1, "pass")
        document["observations"][2]["value"] = 9
        document["observations"][3]["value"] = 6
        document["proposal"]["actions"][0]["value"] = 1
        result = service.evaluate(request(document))
        self.assertEqual(result.outcome, "passed")
        self.assertEqual(values(result.effective_actions), [1, 1])

    def test_partial_send_cannot_exchange_unchanged_total_at_limit(self):
        service = self.create()
        document = synthetic_cycle(self.now, 1, "pass")
        document["observations"][0]["value"] = 4
        document["observations"][3]["value"] = 6
        document["proposal"]["actions"][0]["value"] = 1
        document["proposal"]["actions"][1]["value"] = 4
        result = service.evaluate(request(document))
        self.assertEqual(result.outcome, "corrected")
        self.assertEqual(values(result.effective_actions), [1, 1])

    def test_separate_phases_share_the_same_connection_limit(self):
        context, policy = example()
        context["equipment"][1]["phases"] = ["L2"]
        context["grid_connection"]["phases"].append({"phase": "L2", "import_limit_kw": 4, "export_limit_kw": 0})
        second_meter = deepcopy(context["channels"][-1])
        second_meter.update(channel_id="grid.l2.power", measurement_phase="L2")
        context["channels"].append(second_meter)
        second_observation = deepcopy(policy["observations"][-1])
        second_observation["observation_id"] = "grid.l2.power"
        policy["observations"].append(second_observation)
        second_phase = deepcopy(policy["limits"][1])
        second_phase.update(rule_id="phase-l2", phase="L2", baseline_observation_id="grid.l2.power")
        second_phase["terms"].pop(0)
        policy["limits"][1]["terms"].pop()
        policy["limits"].append(second_phase)
        service = self.create(configuration=compile_configuration(context, policy))
        document = synthetic_cycle(self.now, 1, "correct")
        document["observations"].append({**document["observations"][-1], "observation_id": "grid.l2.power", "value": 2})
        result = service.evaluate(request(document))
        self.assertTrue(result.dispatch_authorized)
        self.assertEqual(values(result.effective_actions), [3, 2])
        self.assertEqual({reason.rule_id for reason in result.reasons if reason.rule_id}, {"grid", "phase-l1", "phase-l2"})

    def test_fractional_state_uses_a_feasible_neighbour_before_projection(self):
        service = self.create()
        document = synthetic_cycle(self.now, 1, "pass")
        for sample, value in zip(document["observations"], [5.96, 0, 5.99, 5.99]):
            sample["value"] = value
        for action, value in zip(document["proposal"]["actions"], [7, 0]):
            action["value"] = value
        result = service.evaluate(request(document))
        self.assertEqual(result.outcome, "corrected")
        self.assertEqual(values(result.effective_actions), [5.9, 0])

    def test_command_uncertainty_leaves_headroom(self):
        context, policy = example()
        policy["actions"][0]["command_uncertainty"] = 0.1
        service = self.create(configuration=compile_configuration(context, policy))
        result = service.evaluate(request(synthetic_cycle(self.now, 1, "correct")))
        self.assertEqual(values(result.effective_actions), [2.9, 1])

    def test_explicit_zero_export_and_signed_setpoint(self):
        context, policy = example()
        context["channels"][0]["physical_bounds"]["lower"] = -5
        service = self.create(configuration=compile_configuration(context, policy))
        document = synthetic_cycle(self.now, 1, "pass")
        document["observations"][0]["value"] = 0
        document["observations"][2]["value"] = 1
        document["observations"][3]["value"] = 0.5
        document["proposal"]["actions"][0]["value"] = -2
        result = service.evaluate(request(document))
        self.assertEqual(values(result.effective_actions), [-0.5, 1])
        self.assertTrue(any(r.code == "aggregate_below_lower" for r in result.reasons))

    def test_negative_contribution_limits_a_positive_command(self):
        context, policy = example()
        for channel in context["channels"][:2]:
            channel["meaning"]["positive_direction"] = "discharge"
        for rule in policy["limits"]:
            rule["terms"][0]["factor"] = -1
        service = self.create(configuration=compile_configuration(context, policy))
        document = synthetic_cycle(self.now, 1, "pass")
        document["observations"][3]["value"] = 2
        document["proposal"]["actions"][0]["value"] = 6
        result = service.evaluate(request(document))
        self.assertEqual(values(result.effective_actions), [3, 1])

    def test_missing_zero_and_stale_are_distinct(self):
        service = self.create("observe")
        document = synthetic_cycle(self.now, 1, "block")
        missing = service.evaluate(request(document))
        self.assertEqual(missing.outcome, "would_block")
        self.assertTrue(any(r.code == "observation_missing" for r in missing.reasons))
        self.now += timedelta(seconds=3)
        document = synthetic_cycle(self.now, 2, "pass")
        document["observations"][3].update(value=0, observed_at=(self.now - timedelta(seconds=3)).isoformat())
        stale = service.evaluate(request(document))
        self.assertEqual(stale.outcome, "would_block")
        self.assertTrue(any(r.code == "observation_stale" for r in stale.reasons))
        self.now += timedelta(seconds=3)
        document = synthetic_cycle(self.now, 3, "pass")
        document["observations"][0]["value"] = 0
        document["observations"][1]["value"] = 0
        document["observations"][3].update(value=0, quality="reused")
        actual = service.evaluate(request(document))
        self.assertEqual(actual.outcome, "passed")

    def test_observe_preserves_fallback_original(self):
        service = self.create("observe")
        document = synthetic_cycle(self.now, 1, "correct")
        document["proposal"]["origin"] = "fallback"
        result = service.evaluate(request(document))
        self.assertEqual(result.outcome, "would_correct")
        self.assertEqual(result.original.origin, "fallback")
        self.assertEqual(values(result.effective_actions), [8, 7])
        self.assertEqual(values(result.hypothetical_actions), [3, 1])
        self.assertFalse(result.dispatch_authorized)
        self.assertEqual(result.event.kind, "would_correct")

    def test_off_does_not_evaluate_or_authorize(self):
        service = self.create("off")
        result = service.evaluate(request(synthetic_cycle(self.now, 1, "block")))
        self.assertEqual(result.outcome, "off")
        self.assertEqual(values(result.effective_actions), [8, 7])
        self.assertFalse(result.dispatch_authorized)
        self.assertFalse(result.verified)
        self.assertIsNone(result.event)

    def test_conservative_load_can_be_verified(self):
        context, policy = example()
        policy["limits"][1]["conservative_load"] = {"lower": 1, "upper": 2}
        service = self.create(configuration=compile_configuration(context, policy))
        result = service.evaluate(request(synthetic_cycle(self.now, 1, "block")))
        self.assertEqual(result.outcome, "corrected")
        self.assertEqual(values(result.effective_actions), [3, 1])
        self.assertTrue(any(r.code == "conservative_interval" for r in result.reasons))

    def test_observation_skew_blocks(self):
        service = self.create()
        document = synthetic_cycle(self.now, 1, "pass")
        document["observations"][0]["observed_at"] = (self.now - timedelta(seconds=1)).isoformat()
        result = service.evaluate(request(document))
        self.assertEqual(result.outcome, "blocked")
        self.assertTrue(any(r.code == "observation_skew" for r in result.reasons))

    def test_unreachable_unsafe_existing_state_blocks(self):
        service = self.create()
        document = synthetic_cycle(self.now, 1, "pass")
        document["observations"][3]["value"] = 7
        result = service.evaluate(request(document))
        self.assertEqual(result.outcome, "blocked")
        self.assertIsNone(result.effective_actions)
        self.assertTrue(any(r.code == "no_verified_transition" for r in result.reasons))
        self.assertTrue(any(r.code == "existing_state_above_upper" for r in result.reasons))

    def test_retry_survives_restart_and_settling_is_fenced(self):
        service = self.create()
        original = request(synthetic_cycle(self.now, 1, "pass"))
        first = service.evaluate(original)
        service.journal.close()
        restarted = self.create()
        self.assertEqual(restarted.evaluate(original), first)
        self.now += timedelta(milliseconds=500)
        second = restarted.evaluate(request(synthetic_cycle(self.now, 2, "pass")))
        self.assertEqual(second.reasons[0].code, "previous_dispatch_settling")
        self.now += timedelta(milliseconds=650)
        document = synthetic_cycle(self.now, 3, "pass")
        document["observations"][0]["observed_at"] = NOW.isoformat()
        third = restarted.evaluate(request(document))
        self.assertEqual(third.outcome, "blocked")
        self.assertEqual(third.reasons[0].code, "observation_before_previous_settling")
        self.now += timedelta(milliseconds=100)
        fourth = restarted.evaluate(request(synthetic_cycle(self.now, 4, "pass")))
        self.assertTrue(fourth.dispatch_authorized)

    def test_conflicting_proposals_cannot_both_authorize(self):
        service = self.create()

        def send(index):
            try:
                result = service.evaluate(request(synthetic_cycle(self.now, index, "pass")))
                return result.dispatch_authorized
            except Rejected as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(workers.map(send, (1, 2)), [True, "cycle_conflict"])

    def test_expired_replay_fails(self):
        service = self.create()
        document = request(synthetic_cycle(self.now, 1, "pass"))
        service.evaluate(document)
        self.now += timedelta(seconds=1)
        with self.assertRaisesRegex(Rejected, "dispatch_window_expired"):
            service.evaluate(document)

    def test_rejects_mismatch_without_journal_entry(self):
        service = self.create()
        document = synthetic_cycle(self.now, 1, "pass")
        wrong = deepcopy(document)
        wrong["context_revision"] = "older"
        with self.assertRaisesRegex(Rejected, "revision_mismatch"):
            service.evaluate(request(wrong))
        self.assertTrue(service.evaluate(request(document)).dispatch_authorized)

    def test_second_process_cannot_open_same_state(self):
        self.create()
        with self.assertRaises(BlockingIOError):
            FailSafe(config(), self.state)

    def test_revision_cannot_be_reused_for_changed_configuration(self):
        existing = self.create()
        existing.journal.close()
        document = config().model_dump(mode="json")
        document["limits"][0]["upper"] = "8"
        different = DomainConfig.model_validate_json(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "changed without"):
            FailSafe(different, self.state)


class CompilerTests(TestCase):
    def test_authoritative_bounds_and_phases(self):
        context, policy = example()
        self.assertEqual(compile_configuration(context, policy).limits[0].lower, 0)
        context["channels"][0]["physical_bounds"]["upper"] = 5
        self.assertEqual(compile_configuration(context, policy).actions[0].bounds.upper, 5)
        context["grid_connection"]["export_limit_kw"] = None
        with self.assertRaisesRegex(ValueError, "both|Both"):
            compile_configuration(context, policy)

    def test_meter_requires_verified_boundary_and_aggregation(self):
        for changed in ({"measurement_scope": "connection"}, {"measurement_phase": "L2"},
                        {"measurement_scope": None}, {"measurement_kind": "uncontrolled_load"}):
            with self.subTest(changed):
                context, policy = example()
                context["channels"][-1].update(changed)
                with self.assertRaisesRegex(ValueError, "Meter scope"):
                    compile_configuration(context, policy)

    def test_kw_factor_requires_verified_direction_and_unit(self):
        for factor in (0.1, -1):
            with self.subTest(factor=factor):
                context, policy = example()
                policy["limits"][0]["terms"][0]["factor"] = factor
                with self.assertRaisesRegex(ValueError, "installation direction"):
                    compile_configuration(context, policy)
        context, policy = example()
        for channel in context["channels"][:2]:
            channel["meaning"]["unit"] = "W"
        with self.assertRaisesRegex(ValueError, "electrical contribution"):
            compile_configuration(context, policy)

    def test_multiphase_device_requires_verified_per_phase_control(self):
        context, policy = example()
        context["equipment"][0]["phases"] = ["L1", "L2"]
        with self.assertRaisesRegex(ValueError, "Multi-phase action"):
            compile_configuration(context, policy)

    def test_two_channels_must_not_share_an_actuator(self):
        context, policy = example()
        context["channels"][2]["actuator_reference"] = context["channels"][0]["actuator_reference"]
        with self.assertRaisesRegex(ValueError, "share actuator"):
            compile_configuration(context, policy)

    def test_runtime_power_setpoint_uses_measured_active_power(self):
        installation, policy = example()
        command, state = installation["channels"][:2]
        command["meaning"].update(quantity="active_power_setpoint", positive_direction="consumption")
        state["meaning"].update(quantity="active_power", positive_direction="consumption")
        compiled = compile_configuration(installation, policy)
        self.assertEqual(compiled.actions[0].state_observation_id, state["channel_id"])
        state["meaning"]["quantity"] = "active_energy"
        with self.assertRaisesRegex(ValueError, "quantity"):
            compile_configuration(installation, policy)

    def test_write_access_cannot_come_from_policy(self):
        context, policy = example()
        context["channels"][0]["access"] = "unknown"
        with self.assertRaisesRegex(ValueError, "writable"):
            compile_configuration(context, policy)

    def test_policy_cannot_override_limits(self):
        context, policy = example()
        policy["limits"][0]["upper"] = 100
        with self.assertRaisesRegex(ValueError, "override"):
            compile_configuration(context, policy)

    def test_unsupported_authoritative_phase_limit_prevents_configuration(self):
        context, policy = example()
        context["grid_connection"]["phases"][0]["contracted_power_kva"] = 5
        with self.assertRaisesRegex(ValueError, "Apparent-power limit"):
            compile_configuration(context, policy)

    def test_policy_cannot_omit_an_actuator_in_scope(self):
        context, policy = example()
        policy["limits"][1]["terms"].pop()
        with self.assertRaisesRegex(ValueError, "scope"):
            compile_configuration(context, policy)
