from datetime import timedelta

from energAIze_fail_safe.journal import commission_state
from energAIze_fail_safe.service import FailSafe


def commissioned_service(config, path, *, clock):
    commission_state(path, config.site_id, config.protection_domain_id)
    return FailSafe(config, path, clock=clock, authorization_deadline=lambda: clock() + timedelta(seconds=120))
