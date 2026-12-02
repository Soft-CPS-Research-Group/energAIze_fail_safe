import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pydantic import ValidationError

from energAIze_fail_safe.configure import compile_configuration
from examples.softcps_observe.render import EXAMPLES, FixtureIdentity, render


class StandaloneObserveProfileTests(TestCase):
    def setUp(self):
        self.identity = FixtureIdentity.model_validate_json(
            (EXAMPLES / "softcps_observe" / "identity.example.json").read_bytes()
        )

    def test_only_scope_and_mode_change_and_compiler_matches(self):
        with TemporaryDirectory() as temp:
            destination = Path(temp) / "release"
            render(self.identity, destination)
            installation = json.loads((destination / "installation.json").read_bytes())
            policy = json.loads((destination / "policy.json").read_bytes())
            compiled = json.loads((destination / "fail-safe.json").read_bytes())
            expected_installation = json.loads((EXAMPLES / "installation.json").read_bytes())
            expected_policy = json.loads((EXAMPLES / "policy.json").read_bytes())
            self.assertEqual(installation, dict(expected_installation, site_id=self.identity.site_id,
                                                community_id=self.identity.community_id,
                                                revision=self.identity.context_revision,
                                                percepta_revision=self.identity.percepta_revision))
            self.assertEqual(policy, dict(expected_policy, mode="observe", rules_revision=self.identity.rules_revision,
                                          protection_domain_id=self.identity.protection_domain_id))
            self.assertEqual(compiled, compile_configuration(installation, policy).model_dump(mode="json"))
            with self.assertRaises(FileExistsError):
                render(self.identity, destination)

    def test_identity_cannot_supply_a_mode_or_omit_a_revision(self):
        fields = self.identity.model_dump()
        with self.assertRaises(ValidationError):
            FixtureIdentity.model_validate(dict(fields, mode="enforce"))
        del fields["context_revision"]
        with self.assertRaises(ValidationError):
            FixtureIdentity.model_validate(fields)
