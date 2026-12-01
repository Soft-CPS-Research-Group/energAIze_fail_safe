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
    bands: tuple[tuple[int, int], ...]

    @classmethod
    def for_action(cls, rule):
        quantum = Decimal(1).scaleb(-rule.decimal_places)
        uncertainty = rule.command_uncertainty
        # Every response to the selected command must fit the certified envelope.
        lower = int(((rule.bounds.lower + uncertainty) / quantum).to_integral_value(rounding=ROUND_CEILING))
        upper = int(((rule.bounds.upper - uncertainty) / quantum).to_integral_value(rounding=ROUND_FLOOR))
        if rule.response_model == "power_limit" and not lower <= 0 <= upper:
            raise ValueError(f"Zero response of a power limit exceeds the bounds for {rule.channel_id}")
        if rule.positive_minimum or rule.negative_minimum:
            positive = rule.positive_minimum
            negative = rule.negative_minimum
            if rule.response_model == "setpoint":
                positive += uncertainty if positive else ZERO
                negative += uncertainty if negative else ZERO
            positive = (positive / quantum).to_integral_value(rounding=ROUND_CEILING)
            negative = (-negative / quantum).to_integral_value(rounding=ROUND_FLOOR)
            # The minima describe accepted nonzero setpoints. Off is a separate command.
            bands = [(lower, min(-1, int(negative), upper)), (max(lower, 0), min(upper, 0)),
                     (max(lower, 1, int(positive)), upper)]
        else:
            bands = [(lower, upper)]
        feasible = tuple((low, high) for low, high in bands if low <= high)
        if not feasible:
            raise ValueError(f"No representable command for {rule.channel_id}")
        return cls(quantum, feasible)

    @property
    def lower(self):
        return self.bands[0][0]

    @property
    def upper(self):
        return self.bands[-1][1]

    def closest(self, target, lower, upper):
        candidates = []
        for start, end in self.bands:
            low, high = max(start, lower), min(end, upper)
            if low <= high:
                candidates.append(min(high, max(low, target)))
        return min(candidates, key=lambda tick: (abs(tick - target), abs(tick)), default=None)

    def tick(self, value):
        rounded = int((value / self.quantum).to_integral_value(rounding=ROUND_HALF_EVEN))
        return self.closest(rounded, self.lower, self.upper)


@dataclass(frozen=True)
class Contribution:
    factor: Decimal
    current: Interval
    uncertainty: Decimal
    power_limit: bool = False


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
        lower = (min(ZERO, target) if term.power_limit else target) - term.uncertainty
        upper = (max(ZERO, target) if term.power_limit else target) + term.uncertainty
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
        # A limit can draw zero at any setting. Both zero and the ordered endpoint
        # must fit this headroom even if the device was drawing power when sampled.
        if term.power_limit and ((floor is not None and floor > 0) or (ceiling is not None and ceiling < 0)):
            return 1, 0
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
        self.deadline = request.dispatch_deadline
        self.settling = timedelta(milliseconds=config.settling_ms)
        self.first_sample = min((sample.observed_at for sample in request.observations
                                 if sample.observation_id in self.rules and sample.quality in {"measured", "reused"}),
                                default=now)
        self.readings = {}
        self.oldest = None
        self.newest = None
        self.valid_until = request.dispatch_deadline
        self.reasons = []
        self.missing = False

    def reject(self, code, *, reference=None, rule_id=None):
        self.missing = True
        self.reasons.append(Reason(code=code, reference=reference, rule_id=rule_id))

    def _sample_issue(self, sample, rule):
        if sample is None or sample.quality == "missing":
            return "observation_missing"
        if sample.quality == "invalid" or (
                sample.unit, sample.source_id, sample.source_entity, sample.source_parameter
        ) != (rule.unit, rule.source_id, rule.source_entity, rule.source_parameter):
            return "observation_invalid"
        if sample.observed_at > self.now:
            return "observation_in_future"
        if self.after is not None and sample.observed_at <= self.after:
            return "observation_before_previous_settling"
        if self.now - sample.observed_at >= timedelta(milliseconds=rule.max_age_ms):
            return "observation_stale"
        return None

    def interval(self, observation_id, fallback, *, net_meter=False):
        sample = self.samples.get(observation_id)
        rule = self.rules[observation_id]
        code = self._sample_issue(sample, rule)
        if code is None:
            at = sample.observed_at
            value = Decimal(str(sample.value))
            bounds = rule.physical_bounds
            if bounds is not None and ((bounds.lower is not None and value < bounds.lower)
                                       or (bounds.upper is not None and value > bounds.upper)):
                self.reject("observation_outside_physical_bounds", reference=observation_id)
                return None, False
            self.oldest = at if self.oldest is None else min(at, self.oldest)
            self.newest = at if self.newest is None else max(at, self.newest)
            self.valid_until = min(self.valid_until, at + timedelta(milliseconds=rule.max_age_ms))
            lower = value.quantize(EVIDENCE_RESOLUTION, rounding=ROUND_FLOOR) - rule.uncertainty
            upper = value.quantize(EVIDENCE_RESOLUTION, rounding=ROUND_CEILING) + rule.uncertainty
            self.readings[observation_id] = Interval(lower, upper)
            if not net_meter and fallback and (upper < fallback.lower or lower > fallback.upper):
                self.reject("observation_contradicts_conservative_interval", reference=observation_id)
                return None, False
            if rule.max_change_per_second is not None:
                # Cover the original sampling times and every instant through the
                # last permitted dispatch plus the equipment settling window.
                horizon = max(self.deadline - at + self.settling, min(at - self.first_sample, self.max_skew))
                seconds = Decimal(horizon // timedelta(microseconds=1)).scaleb(-6)
                drift = seconds * rule.max_change_per_second
                return Interval(lower - drift, upper + drift), True
            code = "observation_drift_unbounded"
        self.reasons.append(Reason(code=code, reference=observation_id))
        if fallback is not None:
            self.reasons.append(Reason(code="conservative_interval", reference=observation_id))
            return Interval(fallback.lower, fallback.upper), False
        self.missing = True
        return None, False

    def check_net_meter(self, rule, terms):
        reading = self.readings.get(rule.baseline_observation_id)
        if reading is None:
            return
        if ((rule.upper is not None and reading.upper > rule.upper)
                or (rule.lower is not None and reading.lower < rule.lower)):
            self.reject("net_measurement_outside_limit", rule_id=rule.rule_id)
        lower = rule.conservative_load.lower + sum(term.current.lower for term in terms.values())
        upper = rule.conservative_load.upper + sum(term.current.upper for term in terms.values())
        if reading.lower > upper or reading.upper < lower:
            self.reject("net_measurement_contradicts_conservative_load", rule_id=rule.rule_id)

    def complete(self):
        if self.oldest is not None and self.newest - self.oldest > self.max_skew:
            self.reasons.append(Reason(code="observation_skew"))
            return False
        return not self.missing


class Engine:
    def __init__(self, config: DomainConfig):
        self.config = config
        self.actions = {rule.channel_id: rule for rule in config.actions}
        self.grids = {key: CommandGrid.for_action(rule) for key, rule in self.actions.items()}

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
        for key, rule in self.actions.items():
            state, _ = evidence.interval(rule.state_observation_id, rule.conservative_state)
            if state is not None:
                states[key] = state
        envelopes = []
        for rule in self.config.limits:
            is_net = rule.baseline_kind == "net_meter"
            baseline, measured = evidence.interval(rule.baseline_observation_id, rule.conservative_load,
                                                   net_meter=is_net)
            if baseline is None or any(term.channel_id not in states for term in rule.terms):
                continue
            terms = {
                term.channel_id: Contribution(
                    term.factor, states[term.channel_id].scale(term.factor),
                    abs(term.factor) * self.actions[term.channel_id].command_uncertainty,
                    power_limit=self.actions[term.channel_id].response_model == "power_limit",
                ) for term in rule.terms
            }
            # The fallback for a net meter describes *uncontrolled* load. Preserve
            # any fresh net reading as independent evidence of the original state.
            if is_net and rule.conservative_load is not None:
                evidence.check_net_meter(rule, terms)
            envelopes.append(Envelope(rule.rule_id, rule.lower, rule.upper, baseline, is_net and measured, terms))
        if not evidence.complete():
            return self._blocked(original, evidence.reasons)

        goal, allowed = {}, {}
        reasons = evidence.reasons.copy()
        for action in original:
            key = action.channel_id
            proposed = Decimal(str(action.value))
            grid = self.grids[key]
            requested_tick = int(proposed / grid.quantum)
            allowed[key] = (min(0, requested_tick), max(0, requested_tick))
            goal[key] = grid.closest(requested_tick, *allowed[key])
            if goal[key] is None:
                reason = "equipment_zero_unverified" if proposed == 0 else "no_representable_reduction"
                return self._blocked(original, [*reasons, Reason(code=reason, reference=key)])
            rule = self.actions[key]
            if (0 < proposed < rule.positive_minimum or 0 < -proposed < rule.negative_minimum):
                reasons.append(Reason(code="equipment_minimum", reference=key))
                continue
            if self.grids[key].quantum * goal[key] != proposed:
                if not rule.bounds.lower <= proposed <= rule.bounds.upper:
                    code = "equipment_bounds"
                elif proposed - rule.command_uncertainty < rule.bounds.lower or proposed + rule.command_uncertainty > rule.bounds.upper:
                    code = "equipment_response_bounds"
                else:
                    code = "command_precision"
                reasons.append(Reason(code=code, reference=key))
        violations = self._violations(envelopes, goal)
        reasons.extend(violations)
        corrected = goal
        if violations:
            initial = [reason for rule in envelopes if (reason := rule.initial_violation()) is not None]
            if initial:
                return self._blocked(original, [*reasons, *initial, Reason(code="no_verified_transition")])
            corrected = self._project(envelopes, goal, states, allowed)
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

    def _project(self, envelopes, goal, states, allowed):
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
                    lower, upper = allowed[key]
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
                candidate = grid.closest(targets[key], lower, upper)
                if candidate is None:
                    return None
                ticks[key] = candidate
                values[key] = grid.quantum * ticks[key]
                for rule, remaining in remainders:
                    part = rule.contribution(key, values[key])
                    summaries[rule.rule_id] = Interval(remaining.lower + part.lower, remaining.upper + part.upper)
        return ticks
