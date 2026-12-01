"""Time-limited standalone installation authority supplied by the deployment owner."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


def standalone_deadline(path, config):
    """Read each time so atomic renewal or revocation is effective without a restart."""
    if not path:
        return None
    try:
        lease = json.loads(Path(path).read_bytes())
        if not isinstance(lease, dict) or any(
            lease.get(field) != getattr(config, field)
            for field in ("site_id", "protection_domain_id", "context_revision", "rules_revision")
        ):
            return None
        issued = datetime.fromisoformat(lease["issued_at"])
        until = datetime.fromisoformat(lease["valid_until"])
        if issued.utcoffset() is None or until.utcoffset() is None:
            return None
        if not timedelta(0) < until - issued <= timedelta(seconds=120):
            return None
        return until if issued <= datetime.now(timezone.utc) else None
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


if __name__ == "__main__":
    import argparse
    from .contracts import DomainConfig

    parser = argparse.ArgumentParser(description="Issue a two-minute lease for a reviewed standalone configuration")
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    config = DomainConfig.model_validate_json(args.config.read_bytes())
    lease = config.model_dump(include={"site_id", "protection_domain_id", "context_revision", "rules_revision"})
    issued = datetime.now(timezone.utc)
    lease.update(issued_at=issued.isoformat(), valid_until=(issued + timedelta(seconds=120)).isoformat())
    print(json.dumps(lease))
