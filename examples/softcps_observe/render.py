"""Compile a fresh standalone observation-only fixture from the synthetic examples."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.contracts import Contract, Name

EXAMPLES = Path(__file__).resolve().parents[1]


class FixtureIdentity(Contract):
    site_id: Name
    community_id: Name
    context_revision: Name
    percepta_revision: Name
    protection_domain_id: Name
    rules_revision: Name


def render(identity: FixtureIdentity, destination: Path):
    if destination.exists():
        raise FileExistsError(f"Choose a new release directory: {destination}")
    installation = json.loads((EXAMPLES / "installation.json").read_bytes())
    policy = json.loads((EXAMPLES / "policy.json").read_bytes())
    installation.update(site_id=identity.site_id, community_id=identity.community_id,
                        revision=identity.context_revision, percepta_revision=identity.percepta_revision)
    policy.update(mode="observe", protection_domain_id=identity.protection_domain_id,
                  rules_revision=identity.rules_revision)
    compiled = compile_configuration(installation, policy)
    with TemporaryDirectory(dir=destination.parent) as temp:
        candidate = Path(temp) / "release"
        candidate.mkdir()
        (candidate / "installation.json").write_text(json.dumps(installation, indent=2) + "\n")
        (candidate / "policy.json").write_text(json.dumps(policy, indent=2) + "\n")
        (candidate / "fail-safe.json").write_text(compiled.model_dump_json(indent=2) + "\n")
        candidate.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("identity", type=Path, help="Operator-supplied identity JSON")
    parser.add_argument("destination", type=Path, help="New directory for the three configuration files")
    args = parser.parse_args()
    render(FixtureIdentity.model_validate_json(args.identity.read_bytes()), args.destination)


if __name__ == "__main__":
    main()
