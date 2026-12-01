from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, localcontext

from .contracts import Action, Change, DomainConfig, EvaluationRequest, Reason

ZERO = Decimal(0)
EVIDENCE_RESOLUTION = Decimal("0.000001")


@dataclass(frozen=True)
class Interval:
    lower: Decimal
    upper: Decimal

    def scale(self, factor):
        signs = self.lower * factor, self.upper * factor
        return Interval(min(signs), max(signs))


@dataclass(frozen=True)
class CommandGrid:
    quantum: Decimal
    lower: int
    upper: int

    def tick(self, value):
        rounded = int((value / self.quantum).to_integral_value(rounding=ROUND_HALF_EVEN))
        return max(self.lower, min(self.upper, rounded))


@dataclass(frozen=True)
class Contribution:
    factor: Decimal
    current: Interval
    uncertainty: Decimal


@dataclass(frozen=True)
class Envelope:
    rule_id: str
    lower: Decimal | None
    upper: Decimal | None
    baseline: Interval
    relative_to_current: bool
    terms: dict[str, Contribution]

    def contribution(self, key, value):
        term = self.terms[key]
        target = term.factor * value
        lower, upper = target - term.uncertainty, target + term.uncertainty
        if self.relative_to_current:
            return Interval(min(ZERO, lower - term.current.upper), max(ZERO, upper - term.current.lower))
        return Interval(min(term.current.lower, lower), max(term.current.upper, upper))

    def before_command(self, key):
        return Interval(ZERO, ZERO) if self.relative_to_current else self.terms[key].current

    def initial_totals(self):
        parts = [self.before_command(key) for key in self.terms]
        return Interval(self.baseline.lower + sum(part.lower for part in parts),
                        self.baseline.upper + sum(part.upper for part in parts))

    def initial_violation(self):
        total = self.initial_totals()
        if self.upper is not None and total.lower > self.upper:
            return Reason(code="existing_state_above_upper", rule_id=self.rule_id)
        if self.lower is not None and total.upper < self.lower:
            return Reason(code="existing_state_below_lower", rule_id=self.rule_id)
        if self.violation(total) is not None:
            return Reason(code="existing_state_uncertain", rule_id=self.rule_id)
        return None

    def totals(self, values):
        lower, upper = self.baseline.lower, self.baseline.upper
        for key in self.terms:
            part = self.contribution(key, values[key])
            lower += part.lower
            upper += part.upper
        return Interval(lower, upper)

    def violation(self, totals):
        if self.lower is not None and totals.lower < self.lower:
            return Reason(code="aggregate_below_lower", rule_id=self.rule_id)
        if self.upper is not None and totals.upper > self.upper:
            return Reason(code="aggregate_above_upper", rule_id=self.rule_id)
        return None

    def headroom_ticks(self, key, remaining, quantum):
        term = self.terms[key]
        # Other terms are held fixed at a verified point. The old setting can always
        # remain in effect, so headroom only needs to constrain the added endpoint.
        floor = ceiling = None
        if self.lower is not None:
            floor = self.lower - remaining.lower + term.uncertainty
            if self.relative_to_current:
                floor += term.current.upper
        if self.upper is not None:
            ceiling = self.upper - remaining.upper - term.uncertainty
            if self.relative_to_current:
                ceiling += term.current.lower
        slope = term.factor * quantum
        if slope < 0:
            floor, ceiling = ceiling, floor
        minimum = None if floor is None else int((floor / slope).to_integral_value(rounding=ROUND_CEILING))
        maximum = None if ceiling is None else int((ceiling / slope).to_integral_value(rounding=ROUND_FLOOR))
        return minimum, maximum


class Evidence:
    def __init__(self, config, request, now, after):
        self.samples = {sample.observation_id: sample for sample in request.observations}
        self.rules = {rule.observation_id: rule for rule in config.observations}
        self.now = now
        self.after = after
        self.max_skew = timedelta(milliseconds=config.max_sample_skew_ms)
        self.oldest = None
        self.newest = None
        self.valid_until = request.dispatch_deadline
        self.reasons = []
        self.missing = False

    def interval(self, observation_id, fallback):
        sample = self.samples.get(observation_id)
        rule = self.rules[observation_id]
        code = "observation_missing"
        if sample is not None:
            code = "observation_invalid"
            if sample.quality == "missing":
                code = "observation_missing"
            elif sample.quality == "invalid" or (
                    sample.unit, sample.source_id, sample.source_entity, sample.source_parameter
            ) != (rule.unit, rule.source_id, rule.source_entity, rule.source_parameter):
                pass
            elif sample.observed_at > self.now:
                code = "observation_in_future"
            elif self.after is not None and sample.observed_at <= self.after:
                code = "observation_before_previous_settling"
            else:
                expires = sample.observed_at + timedelta(milliseconds=rule.max_age_ms)
                code = "observation_stale"
                if expires > self.now:
                    at = sample.observed_at
                    value = Decimal(str(sample.value))
                    self.oldest = at if self.oldest is None else min(at, self.oldest)
                    self.newest = at if self.newest is None else max(at, self.newest)
                    self.valid_until = min(self.valid_until, expires)
                    lower = value.quantize(EVIDENCE_RESOLUTION, rounding=ROUND_FLOOR) - rule.uncertainty
                    upper = value.quantize(EVIDENCE_RESOLUTION, rounding=ROUND_CEILING) + rule.uncertainty
                    return Interval(lower, upper), True
        self.reasons.append(Reason(code=code, reference=observation_id))
        if fallback is not None:
            self.reasons.append(Reason(code="conservative_interval", reference=observation_id))
            return Interval(fallback.lower, fallback.upper), False
        self.missing = True
        return None, False

    def complete(self):
        if self.oldest is not None and self.newest - self.oldest > self.max_skew:
            self.reasons.append(Reason(code="observation_skew"))
            return False
        return not self.missing


class Engine:
    def __init__(self, config: DomainConfig):
        self.config = config
        self.actions = {rule.channel_id: rule for rule in config.actions}
        self.grids = {}
        for key, rule in self.actions.items():
            quantum = Decimal(1).scaleb(-rule.decimal_places)
            minimum = int((rule.bounds.lower / quantum).to_integral_value(rounding=ROUND_CEILING))
            maximum = int((rule.bounds.upper / quantum).to_integral_value(rounding=ROUND_FLOOR))
            if minimum > maximum:
                raise ValueError(f"No representable command for {key}")
            self.grids[key] = CommandGrid(quantum, minimum, maximum)

    def evaluate(self, request: EvaluationRequest, now: datetime, after: datetime | None):
        with localcontext() as precision:
            precision.prec = 128
            return self._evaluate(request, now, after)

    def _evaluate(self, request, now, after):
        original = request.proposal.actions
        if self.config.mode == "off":
            return "off", original, None, [], [], None
        reasons = self._verify_actions(original)
        if reasons:
            return self._blocked(original, reasons)
        evidence = Evidence(self.config, request, now, after)
        states = {}
        measured_states = set()
        for key, rule in self.actions.items():
            state, measured = evidence.interval(rule.state_observation_id, rule.conservative_state)
            if state is not None:
                states[key] = state
            if measured:
                measured_states.add(key)
        envelopes = []
        for rule in self.config.limits:
            baseline, measured = evidence.interval(rule.baseline_observation_id, rule.conservative_load)
            if baseline is None or any(term.channel_id not in states for term in rule.terms):
                continue
            net_meter = rule.baseline_kind == "net_meter" and measured
            # Only subtract controlled load from a net meter when its corresponding state is observed.
            # The policy's fallback interval always describes the uncontrolled load.
            if net_meter and any(term.channel_id not in measured_states for term in rule.terms):
                if rule.conservative_load is None:
                    evidence.missing = True
                    evidence.reasons.append(Reason(code="net_meter_state_unverified", rule_id=rule.rule_id))
                    continue
                baseline = Interval(rule.conservative_load.lower, rule.conservative_load.upper)
                net_meter = False
                evidence.reasons.append(Reason(code="conservative_interval", rule_id=rule.rule_id))
            envelopes.append(Envelope(
                rule.rule_id, rule.lower, rule.upper, baseline, net_meter,
                {term.channel_id: Contribution(
                    term.factor, states[term.channel_id].scale(term.factor),
                    abs(term.factor) * self.actions[term.channel_id].command_uncertainty,
                ) for term in rule.terms},
            ))
        if not evidence.complete():
            return self._blocked(original, evidence.reasons)

        goal = {a.channel_id: self.grids[a.channel_id].tick(Decimal(str(a.value))) for a in original}
        reasons = evidence.reasons.copy()
        for action in original:
            key = action.channel_id
            proposed = Decimal(str(action.value))
            if self.grids[key].quantum * goal[key] != proposed:
                bounds = self.actions[key].bounds
                code = "equipment_bounds" if not bounds.lower <= proposed <= bounds.upper else "command_precision"
                reasons.append(Reason(code=code, reference=key))
        violations = self._violations(envelopes, goal)
        reasons.extend(violations)
        corrected = goal
        if violations:
            initial = [reason for rule in envelopes if (reason := rule.initial_violation()) is not None]
            if initial:
                return self._blocked(original, [*reasons, *initial, Reason(code="no_verified_transition")])
            corrected = self._project(envelopes, goal, states)
            if corrected is None:
                return self._blocked(original, [*reasons, Reason(code="no_verified_transition")])
        # Validate the exact, representable wire values against all rules again.
        proposed_values = self._values(corrected)
        result = [a.model_copy(update={"value": float(proposed_values[a.channel_id])}) for a in original]
        if self._violations_for_values(envelopes, {a.channel_id: Decimal(str(a.value)) for a in result}):
            return self._blocked(original, [*reasons, Reason(code="unrepresentable_correction")])
        if any(Decimal(str(a.value)) != proposed_values[a.channel_id] for a in result):
            return self._blocked(original, [*reasons, Reason(code="unrepresentable_correction")])
        enforce = self.config.mode == "enforce"
        changes = [Change(channel_id=a.channel_id, original=a.value, value=b.value, applied=enforce)
                   for a, b in zip(original, result) if a.value != b.value]
        if not changes:
            return "passed", original, None, reasons, [], evidence.valid_until
        if enforce:
            return "corrected", result, None, reasons, changes, evidence.valid_until
        return "would_correct", original, result, reasons, changes, evidence.valid_until

    def _blocked(self, original, reasons):
        if self.config.mode == "observe":
            return "would_block", original, None, reasons, [], None
        return "blocked", None, None, reasons, [], None

    def _verify_actions(self, original):
        seen, reasons = set(), []
        for action in original:
            key = action.channel_id
            seen.add(key)
            rule = self.actions.get(key)
            if rule is None or (rule.equipment_id, rule.unit) != (action.equipment_id, action.unit):
                reasons.append(Reason(code="action_binding_mismatch", reference=key))
        reasons.extend(Reason(code="action_missing", reference=key) for key in self.actions if key not in seen)
        return reasons

    def _values(self, ticks):
        return {key: self.grids[key].quantum * tick for key, tick in ticks.items()}

    def _violations(self, envelopes, ticks):
        return self._violations_for_values(envelopes, self._values(ticks))

    @staticmethod
    def _violations_for_values(envelopes, values):
        return [violation for rule in envelopes if (violation := rule.violation(rule.totals(values))) is not None]

    def _project(self, envelopes, goal, states):
        # Insert a representable hold for each channel without rounding across a limit.
        # Channels still awaiting a hold contribute only their measured old state.
        holds = {key: self.grids[key].tick((state.lower + state.upper) / 2) for key, state in states.items()}
        ticks = {}
        values = {}
        summaries = {rule.rule_id: rule.initial_totals() for rule in envelopes}
        for targets in (holds, goal):
            for key, grid in self.grids.items():
                if key in ticks:
                    lower, upper = sorted((ticks[key], targets[key]))
                else:
                    lower, upper = grid.lower, grid.upper
                remainders = []
                for rule in envelopes:
                    if key not in rule.terms:
                        continue
                    total = summaries[rule.rule_id]
                    old = rule.contribution(key, values[key]) if key in values else rule.before_command(key)
                    remaining = Interval(total.lower - old.lower, total.upper - old.upper)
                    minimum, maximum = rule.headroom_ticks(key, remaining, grid.quantum)
                    if minimum is not None:
                        lower = max(lower, minimum)
                    if maximum is not None:
                        upper = min(upper, maximum)
                    remainders.append((rule, remaining))
                if lower > upper:
                    return None
                ticks[key] = max(lower, min(upper, targets[key]))
                values[key] = grid.quantum * ticks[key]
                for rule, remaining in remainders:
                    part = rule.contribution(key, values[key])
                    summaries[rule.rule_id] = Interval(remaining.lower + part.lower, remaining.upper + part.upper)
        return ticks
