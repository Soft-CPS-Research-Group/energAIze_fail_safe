from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/+@-]*$")]
Unit = Annotated[str, Field(min_length=1, max_length=32)]
Number = Annotated[int | float, Field(ge=-1_000_000_000_000, le=1_000_000_000_000)]
Fixed = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=14, decimal_places=6)]
Phase = Literal["L1", "L2", "L3"]
Mode = Literal["enforce", "observe", "off"]
Outcome = Literal["passed", "corrected", "blocked", "would_correct", "would_block", "off"]


def time_with_offset(value):
    if not isinstance(value, (str, datetime)):
        raise ValueError("Expected an ISO 8601 timestamp with an offset")
    return value


Timestamp = Annotated[AwareDatetime, Field(strict=False), BeforeValidator(time_with_offset)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, strict=True)


def distinct(items, field):
    keys = [getattr(item, field) for item in items]
    if len(set(keys)) != len(keys):
        raise ValueError(f"Duplicate {field}")


class Bounds(Contract):
    lower: Fixed
    upper: Fixed

    @model_validator(mode="after")
    def ordered(self):
        if self.lower > self.upper:
            raise ValueError("Lower bound exceeds upper bound")
        return self


class MeasurementBounds(Contract):
    lower: Fixed | None = None
    upper: Fixed | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.lower is None and self.upper is None:
            raise ValueError("A measurement range needs at least one bound")
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError("Lower measurement bound exceeds upper bound")
        return self


class ObservationRule(Contract):
    source_entity: Name | None = None
    source_parameter: Name | None = None
    observation_id: Name
    source_id: Name
    unit: Unit
    max_age_ms: Annotated[int, Field(gt=0, le=600_000)]
    uncertainty: Annotated[Fixed, Field(ge=0)]
    physical_bounds: MeasurementBounds | None = None
    # Bound on change per second while previous commands can still apply.
    max_change_per_second: Annotated[Fixed, Field(ge=0)] | None = None


class ActionRule(Contract):
    actuator_reference: Name | None = None
    channel_id: Name
    equipment_id: Name
    unit: Unit
    phases: Annotated[list[Phase], Field(min_length=1, max_length=3)]
    bounds: Bounds
    positive_minimum: Annotated[Fixed, Field(ge=0)]
    negative_minimum: Annotated[Fixed, Field(ge=0)]
    response_model: Literal["setpoint", "power_limit"]
    decimal_places: Annotated[int, Field(ge=0, le=6)]
    state_observation_id: Name
    command_uncertainty: Annotated[Fixed, Field(ge=0)]
    conservative_state: Bounds | None = None


class Term(Contract):
    channel_id: Name
    factor: Fixed


class Limit(Contract):
    rule_id: Name
    scope: Literal["connection", "phase"]
    phase: Phase | None = None
    unit: Unit
    lower: Fixed | None = None
    upper: Fixed | None = None
    baseline_kind: Literal["uncontrolled_load", "net_meter"]
    baseline_observation_id: Name
    conservative_load: Bounds | None = None
    terms: Annotated[list[Term], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def shape(self):
        if (self.scope == "phase") != (self.phase is not None):
            raise ValueError("Phase limits require a phase and connection limits have no phase")
        if self.lower is None and self.upper is None:
            raise ValueError("Each limit needs at least one bound")
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError("Lower bound exceeds upper bound")
        distinct(self.terms, "channel_id")
        if any(term.factor == 0 for term in self.terms):
            raise ValueError("Contribution factors must be nonzero")
        return self


class DomainConfig(Contract):
    schema_version: Literal["fail-safe.config.v2"]
    site_id: Name
    protection_domain_id: Name
    context_revision: Name
    rules_revision: Name
    mode: Mode
    observe_settling: bool = True
    max_dispatch_ttl_ms: Annotated[int, Field(gt=0, le=60_000)]
    max_sample_skew_ms: Annotated[int, Field(ge=0, le=600_000)]
    settling_ms: Annotated[int, Field(gt=0, le=300_000)]
    # Earlier channels retain as much of the original action as the limits allow.
    actions: Annotated[list[ActionRule], Field(min_length=1, max_length=32)]
    observations: Annotated[list[ObservationRule], Field(min_length=1, max_length=128)]
    limits: Annotated[list[Limit], Field(min_length=1, max_length=16)]

    @model_validator(mode="after")
    def references(self):
        distinct(self.actions, "channel_id")
        distinct(self.actions, "state_observation_id")
        distinct(self.observations, "observation_id")
        distinct(self.limits, "rule_id")
        observations = {item.observation_id: item for item in self.observations}
        actions = {item.channel_id: item for item in self.actions}
        connection = set()
        phases = {key: set() for key in actions}
        for action in self.actions:
            sensor = observations.get(action.state_observation_id)
            if sensor is None or sensor.unit != action.unit:
                raise ValueError(f"Invalid state observation for {action.channel_id}")
            if len(set(action.phases)) != len(action.phases):
                raise ValueError(f"Duplicate phase for {action.channel_id}")
        for limit in self.limits:
            sensor = observations.get(limit.baseline_observation_id)
            if sensor is None or sensor.unit != limit.unit:
                raise ValueError(f"Invalid baseline observation for {limit.rule_id}")
            expected = {a.channel_id for a in self.actions if limit.phase is None or limit.phase in a.phases}
            if {term.channel_id for term in limit.terms} != expected:
                raise ValueError(f"Incomplete or incorrect scope for {limit.rule_id}")
            for key in expected:
                if actions[key].state_observation_id == limit.baseline_observation_id:
                    raise ValueError(f"Invalid action contribution for {limit.rule_id}")
                if limit.phase is None:
                    connection.add(key)
                else:
                    phases[key].add(limit.phase)
        if connection != set(actions) or any(phases[a.channel_id] != set(a.phases) for a in self.actions):
            raise ValueError("Every action requires connection and declared phase coverage")
        return self


class Action(Contract):
    channel_id: Name
    equipment_id: Name
    unit: Unit
    value: Number


class Observation(Contract):
    source_entity: Name | None = None
    source_parameter: Name | None = None
    observation_id: Name
    source_id: Name
    unit: Unit
    observed_at: Timestamp
    quality: Literal["measured", "reused", "missing", "invalid"]
    value: Number | None

    @model_validator(mode="after")
    def measured_value(self):
        if (self.value is None) == (self.quality in ("measured", "reused")):
            raise ValueError("Measured/reused observations need a value and missing/invalid observations do not")
        return self


class Proposal(Contract):
    proposal_id: Name
    controller_id: Name
    controller_revision: Name
    origin: Literal["primary", "fallback"]
    actions: Annotated[list[Action], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def unique_channels(self):
        distinct(self.actions, "channel_id")
        return self


class EvaluationRequest(Contract):
    schema_version: Literal["fail-safe.request.v1"]
    site_id: Name
    protection_domain_id: Name
    context_revision: Name
    rules_revision: Name
    cycle_id: Name
    cycle_end: Timestamp
    dispatch_deadline: Timestamp
    proposal: Proposal
    observations: Annotated[list[Observation], Field(max_length=128)]

    @model_validator(mode="after")
    def valid_period(self):
        if self.dispatch_deadline <= self.cycle_end:
            raise ValueError("Dispatch deadline must follow cycle end")
        distinct(self.observations, "observation_id")
        return self


class Reason(Contract):
    code: Name
    rule_id: Name | None = None
    reference: Name | None = None


class Change(Contract):
    channel_id: Name
    original: Number
    value: Number
    applied: bool


class Intervention(Contract):
    event_id: Name
    kind: Literal["corrected", "blocked", "would_correct", "would_block"]


class EvaluationResult(Contract):
    schema_version: Literal["fail-safe.result.v1"] = "fail-safe.result.v1"
    site_id: Name
    protection_domain_id: Name
    context_revision: Name
    rules_revision: Name
    cycle_id: Name
    evaluation_id: Name
    original: Proposal
    evaluated_at: Timestamp
    duration_ms: float
    valid_until: Timestamp | None
    mode: Mode
    outcome: Outcome
    verified: bool
    dispatch_authorized: bool
    actuator_targets: dict[Name, Name] = Field(default_factory=dict)
    effective_actions: list[Action] | None
    hypothetical_actions: list[Action] | None = None
    reasons: list[Reason]
    changes: list[Change]
    event: Intervention | None = None
