import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from energAIze_fail_safe.api import create_app
from energAIze_fail_safe.configure import compile_configuration
from examples.probe import synthetic_cycle
from supervisor_fixture import commissioned_service
from test_fail_safe import NOW, config, example, request


class ConfigurationStartupTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.installation = self.root / "installation.json"
        self.policy = self.root / "policy.json"
        self.candidate = self.root / "candidate.json"
        token = self.root / "token"
        token.write_text("test-only-percepta-credential")
        environment = patch.dict(os.environ, {
            "FAIL_SAFE_CONFIG": str(self.candidate), "FAIL_SAFE_INSTALLATION": str(self.installation),
            "FAIL_SAFE_POLICY": str(self.policy), "FAIL_SAFE_TOKEN_FILE": str(token),
            "FAIL_SAFE_STATE": str(self.root / "state.sqlite"),
        })
        environment.start()
        self.addCleanup(environment.stop)

    def prepare(self, mode):
        context, policy = example()
        policy["mode"] = mode
        self.installation.write_text(json.dumps(context))
        self.policy.write_text(json.dumps(policy))
        compiled = compile_configuration(context, policy)
        self.candidate.write_text(compiled.model_dump_json())
        return compiled

    def test_scoped_configurations_must_match_reviewed_sources_in_both_modes(self):
        for mode in ("observe", "enforce"):
            with self.subTest(mode=mode):
                compiled = self.prepare(mode)
                self.assertIsNotNone(create_app())
                candidate = compiled.model_dump(mode="json")
                candidate["limits"][0]["upper"] = "9.5"
                self.candidate.write_text(json.dumps(candidate))
                with self.assertRaisesRegex(ValueError, "differs from"):
                    create_app()
                self.installation.unlink()
                with self.assertRaises(FileNotFoundError):
                    create_app()

    def test_off_can_start_from_identified_compiled_configuration_alone(self):
        self.prepare("off")
        self.installation.unlink()
        self.policy.unlink()
        self.assertIsNotNone(create_app())

    def test_invalid_or_absent_actions_never_gain_a_destination(self):
        for mode, outcome in (("off", "off"), ("observe", "would_block"), ("enforce", "blocked")):
            for field, invalid in (("equipment_id", "other"), ("unit", "W"), ("channel_id", "unknown")):
                with self.subTest(mode=mode, field=field):
                    service = commissioned_service(config(mode), self.root / f"{mode}-{field}.db", clock=lambda: NOW)
                    try:
                        document = synthetic_cycle(NOW, "mismatched", "pass")
                        document["proposal"]["actions"][0][field] = invalid
                        proposal = request(document)
                        result = service.evaluate(proposal)
                        self.assertEqual(result.outcome, outcome)
                        self.assertFalse(result.dispatch_authorized)
                        self.assertEqual(result.actuator_targets, {"ev2.setpoint": "bench/ev2"})
                        if mode != "enforce":
                            self.assertEqual(result.effective_actions, proposal.proposal.actions)
                        # Exercise the on-disk format from the release that included
                        # the full destination map even on a mismatched proposal.
                        old_receipt = result.model_dump(mode="json")
                        old_receipt["actuator_targets"]["ev1.setpoint"] = "bench/ev1"
                        with service.journal.transaction() as db:
                            db.execute("UPDATE receipts SET result = ?", (json.dumps(old_receipt),))
                        self.assertEqual(service.evaluate(proposal).actuator_targets, result.actuator_targets)
                    finally:
                        service.journal.close()
