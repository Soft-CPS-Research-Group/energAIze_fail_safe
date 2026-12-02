from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.service import FailSafe
from examples.managed_observe_pilot import COMMAND, CONNECTION, EV, PHASE, STATE, build_fixture
from test_fail_safe import NOW, request, values


class ManagedObserveReplayTests(TestCase):
    def setUp(self):
        fixture = build_fixture("test-site", "test-community", "inventory-1", "collection-1")
        self.config = compile_configuration(fixture["context"], fixture["policy"])
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.sqlite3"

    def cycle(self, target, state, connection, phase, age_ms=0):
        stamp = NOW - timedelta(milliseconds=age_ms)
        readings = [(STATE, state), (CONNECTION, connection), (PHASE, phase)]
        return request({
            "schema_version": "fail-safe.request.v1", "site_id": self.config.site_id,
            "protection_domain_id": self.config.protection_domain_id,
            "context_revision": self.config.context_revision, "rules_revision": self.config.rules_revision,
            "cycle_id": "replay-1", "cycle_end": NOW.isoformat(),
            "dispatch_deadline": (NOW + timedelta(seconds=1)).isoformat(),
            "proposal": {"proposal_id": "proposal-1", "controller_id": "replay",
                         "controller_revision": "1", "origin": "primary",
                         "actions": [{"channel_id": COMMAND, "equipment_id": EV,
                                      "unit": "kW", "value": target}]},
            "observations": [{"observation_id": key, "source_id": key, "unit": "kW",
                              "value": val, "observed_at": stamp.isoformat(), "quality": "measured"}
                             for key, val in readings if val is not None],
        })

    def test_scoped_revisions(self):
        self.assertEqual(self.config.mode, "observe")
        self.assertEqual(self.config.actions[0].positive_minimum, Decimal("1.4"))
        self.assertEqual(self.config.actions[0].response_model, "setpoint")
        self.assertEqual(self.config.actions[0].actuator_reference, "replay-only/virtual-ev")
        def revision(*args):
            return build_fixture(*args)["context"]["revision"]
        base = ("test-site", "test-community", "inventory-1", "collection-1")
        self.assertEqual(revision(*base), self.config.context_revision)
        for i in range(len(base)):
            self.assertNotEqual(revision(*base[:i], "different", *base[i+1:]), self.config.context_revision)

    def test_proposals_and_meter_interpretation(self):
        cases = [
            # The historical vector is a stopped EV, 3 kW load and a 7 kW request.
            ("historic", 7, 0, 3, 3, 0, "would_correct", [2], None),
            # Each independent reading can constrain the proposal.
            ("connection", 4, 0, 3, 1, 0, "would_correct", [2], "site-power"),
            ("phase", 4, 0, 1, 3, 0, "would_correct", [2], "phase-L1"),
            # The 3 kW net reading already includes the measured 2 kW EV.
            ("charging", 7, 2, 3, 3, 0, "would_correct", [4], None),
            ("minimum", 1, 0, 1, 1, 0, "would_correct", [0], None),
            ("on", 2, 0, 1, 1, 0, "passed", None, None),
            ("stale", 7, 0, 3, 3, 4001, "would_block", None, None),
            ("missing-phase", 7, 0, 3, None, 0, "would_block", None, None),
        ]
        for label, target, state, net, phase, age, outcome, expected, limit in cases:
            with self.subTest(label=label):
                request_data = self.cycle(target, state, net, phase, age)
                path = self.path.with_name(label + ".sqlite3")
                service = FailSafe(self.config, path, clock=lambda: NOW)
                try:
                    result = service.evaluate(request_data)
                    self.assertEqual(result.outcome, outcome)
                    self.assertFalse(result.dispatch_authorized)
                    self.assertEqual(values(result.effective_actions), [target])
                    self.assertTrue(all(not ch.applied for ch in result.changes))
                    if expected is not None:
                        self.assertEqual(values(result.hypothetical_actions), expected)
                    if limit:
                        self.assertEqual({r.rule_id for r in result.reasons if r.rule_id}, {limit})
                finally:
                    service.journal.close()
                restarted = FailSafe(self.config, path, clock=lambda: NOW)
                try:
                    cached = restarted.evaluate(request_data)
                    self.assertEqual(cached.evaluation_id, result.evaluation_id)
                    self.assertFalse(cached.dispatch_authorized)
                finally:
                    restarted.journal.close()
