import hashlib
import json
from datetime import datetime, timedelta, timezone
from time import perf_counter

from .contracts import EvaluationRequest, EvaluationResult, Intervention, Reason
from .engine import Engine
from .journal import Journal, instant_us


class Rejected(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


def digest(value):
    data = json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(data.encode()).hexdigest()


def utc_now():
    return datetime.now(timezone.utc)


def request_fingerprints(request, mode):
    payload = request.model_dump(mode="json")
    legacy = digest([payload, mode])
    for field in ("cycle_end", "dispatch_deadline"):
        payload[field] = getattr(request, field).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    for serialized, observation in zip(payload["observations"], request.observations):
        serialized["observed_at"] = observation.observed_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return digest([payload, mode]), legacy


class FailSafe:
    def __init__(self, config, state, *, clock=utc_now):
        self.config = config
        self.clock = clock
        self.engine = Engine(config)
        self.journal = Journal(state, json.dumps([config.site_id, config.protection_domain_id]))
        try:
            self.journal.register_configuration(config.context_revision, config.rules_revision,
                                                digest(config.model_dump(mode="json", exclude={"mode"})))
        except BaseException:
            self.journal.close()
            raise

    def evaluate(self, request: EvaluationRequest):
        started = perf_counter()
        config = self.config
        if (request.site_id, request.protection_domain_id) != (config.site_id, config.protection_domain_id):
            raise Rejected(404, "domain_not_found")
        if (request.context_revision, request.rules_revision) != (config.context_revision, config.rules_revision):
            raise Rejected(409, "revision_mismatch")
        identity = digest([config.site_id, config.protection_domain_id, request.cycle_id,
                           request.proposal.proposal_id, request.context_revision, request.rules_revision, config.mode])
        try:
            fingerprint, legacy_fingerprint = request_fingerprints(request, config.mode)
        except OverflowError as exc:
            raise Rejected(422, "timestamp_outside_utc_range") from exc
        ttl = timedelta(milliseconds=config.max_dispatch_ttl_ms)
        with self.journal.transaction() as db:
            now = self.clock()
            if request.cycle_end > now or request.dispatch_deadline - request.cycle_end > ttl:
                raise Rejected(422, "invalid_dispatch_window")
            if now >= request.dispatch_deadline:
                raise Rejected(410, "dispatch_window_expired")
            matches = self.journal.find(db, request.cycle_end, request.cycle_id)
            if matches:
                if len(matches) != 1 or matches[0][0] not in (fingerprint, legacy_fingerprint):
                    raise Rejected(409, "cycle_conflict")
                result = EvaluationResult.model_validate_json(matches[0][1])
            else:
                latest, previous_settling = self.journal.fence(db)
                if latest is not None and latest >= instant_us(request.cycle_end):
                    raise Rejected(409, "cycle_out_of_order")
                result = self._decide(request, identity, started, now, previous_settling)
                settling = None
                if result.dispatch_authorized:
                    settling = result.valid_until + timedelta(milliseconds=config.settling_ms)
                self.journal.record(db, request, fingerprint, result, settling, now)
        # A disk stall can outlast the remaining dispatch budget. The conservative fence is retained.
        valid_until = result.valid_until or request.dispatch_deadline
        if self.clock() >= valid_until:
            raise Rejected(410, "evaluation_expired")
        return result

    def _decide(self, request, identity, started, now, previous_settling):
        config = self.config
        if config.mode == "enforce" and previous_settling is not None and now <= previous_settling:
            outcome, actions, hypothetical, reasons, changes, valid_until = (
                "blocked", None, None, [Reason(code="previous_dispatch_settling")], [], None,
            )
        else:
            after = previous_settling if config.mode == "enforce" else None
            outcome, actions, hypothetical, reasons, changes, valid_until = self.engine.evaluate(request, now, after)
        event = None
        if outcome in ("corrected", "blocked", "would_correct", "would_block"):
            event = Intervention(event_id=f"failsafe-{identity}", kind=outcome)
        verified = outcome in ("passed", "corrected", "would_correct")
        return EvaluationResult(
            site_id=config.site_id,
            protection_domain_id=config.protection_domain_id,
            context_revision=config.context_revision,
            rules_revision=config.rules_revision,
            cycle_id=request.cycle_id,
            evaluation_id=identity,
            original=request.proposal,
            evaluated_at=now,
            duration_ms=round((perf_counter() - started) * 1000, 3),
            valid_until=valid_until,
            mode=config.mode,
            outcome=outcome,
            verified=verified,
            dispatch_authorized=config.mode == "enforce" and verified,
            effective_actions=actions,
            hypothetical_actions=hypothetical,
            reasons=reasons,
            changes=changes,
            event=event,
        )
