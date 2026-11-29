"""Compile a reviewed Percepta binding policy against a verified Runtime snapshot."""
import argparse
import json
from pathlib import Path

from .contracts import DomainConfig
from .engine import Engine


def index(items, field):
    result = {item[field]: item for item in items}
    if len(result) != len(items):
        raise ValueError(f"Duplicate {field} in installation context")
    return result


def with_authority(binding, **fields):
    if set(binding) & fields.keys():
        raise ValueError("Binding policy attempts to override Runtime evidence")
    return {**binding, **fields}


def electrical_bounds(scope, unit):
    if unit == "kW":
        exported, imported = (scope.get(key) for key in ("export_limit_kw", "import_limit_kw"))
        if any(value is not None and (type(value) not in (int, float) or value < 0) for value in (exported, imported)):
            raise ValueError("Grid limits must be nonnegative numbers")
        return (None if exported is None else -exported), imported
    if unit == "A":
        current = scope.get("current_limit_a")
        if type(current) not in (int, float) or current <= 0:
            raise ValueError("Missing or invalid authoritative signed current limit")
        return -current, current
    raise ValueError(f"Unsupported electrical limit unit {unit}")


def compile_configuration(context, policy):
    if context.get("schema_version") != "installation.v1-draft" or context.get("runtime_state") != "verified":
        raise ValueError("Expected a verified installation.v1-draft Runtime snapshot")
    if not all(context.get(key) for key in ("sources", "percepta_revision", "site_id", "grid_connection")):
        raise ValueError("Runtime snapshot requires provenance, applied Percepta and grid connection")
    if context.get("aggregate_limits"):
        raise ValueError("Additional Runtime aggregate constraints require an explicit supported mapping")
    for key in ("schema_version", "site_id", "context_revision"):
        if key in policy:
            raise ValueError(f"Binding policy attempts to override {key}")
    channels = index(context["channels"], "channel_id")
    equipment = index(context["equipment"], "equipment_id")
    grid = context["grid_connection"]
    phases = index(grid["phases"], "phase")
    actions, observations, limits = [], [], []
    for binding in policy["actions"]:
        channel = channels[binding["channel_id"]]
        meaning = channel["meaning"]
        if (channel["role"] != "action" or channel["access"] not in {"write", "read_write"}
                or channel["enabled"] is not True or not channel.get("actuator_reference")
                or meaning["value_type"] != "number" or meaning["value_semantics"] != "command"
                or meaning["positive_direction"] in {"unknown", "unspecified"}):
            raise ValueError(f"Runtime has no writable scalar command channel {binding['channel_id']}")
        state = channels[binding["state_observation_id"]]
        if state.get("equipment_id") != channel["equipment_id"]:
            raise ValueError(f"State observation belongs to another equipment for {binding['channel_id']}")
        state_meaning = state["meaning"]
        if state_meaning["positive_direction"] != meaning["positive_direction"]:
            raise ValueError(f"Command and state sign differ for {binding['channel_id']}")
        if state_meaning["quantity"] != meaning["quantity"]:
            raise ValueError(f"Command and state quantity differ for {binding['channel_id']}")
        asset = equipment[channel["equipment_id"]]
        if asset.get("lifecycle_status") in {"planned", "retired"}:
            raise ValueError(f"Equipment {channel['equipment_id']} is not installed")
        actions.append(with_authority(binding, equipment_id=channel["equipment_id"], unit=meaning["unit"],
                                      bounds=channel["physical_bounds"], phases=asset["phases"],
                                      decimal_places=channel["command_decimal_places"]))
    for binding in policy["observations"]:
        channel = channels[binding["observation_id"]]
        meaning = channel["meaning"]
        if (channel["role"] != "observation" or channel["access"] not in {"read", "read_write"}
                or channel["enabled"] is not True or meaning["value_type"] != "number"
                or meaning["value_semantics"] not in {"instantaneous", "state"}
                or meaning["positive_direction"] in {"unknown", "unspecified"}):
            raise ValueError(f"Runtime has no readable instantaneous scalar channel {binding['observation_id']}")
        observations.append(with_authority(binding, unit=meaning["unit"]))
    configured_phases = {phase for action in actions for phase in action["phases"]}
    covered = set()
    for binding in policy["limits"]:
        scope = (binding["scope"], binding.get("phase"), binding["unit"])
        if scope in covered:
            raise ValueError(f"Duplicate electrical scope {scope}")
        covered.add(scope)
        source = grid if scope[0] == "connection" else phases[scope[1]]
        if scope[0] == "connection" and scope[2] != "kW":
            raise ValueError("Grid connection must use authoritative active-power bounds")
        baseline = channels[binding["baseline_observation_id"]]["meaning"]
        if scope[2] == "kW" and baseline["quantity"] != "active_power":
            raise ValueError(f"Active-power limit requires an active-power observation for {binding['rule_id']}")
        if binding["baseline_kind"] == "net_meter" and baseline["positive_direction"] != "import":
            raise ValueError(f"Net meter must be positive on import for {binding['rule_id']}")
        lower, upper = electrical_bounds(source, scope[2])
        limits.append(with_authority(binding, lower=lower, upper=upper))
    if ("connection", None, "kW") not in covered or None in electrical_bounds(grid, "kW"):
        raise ValueError("Both authoritative grid connection directions are required, including explicit zero export")
    for phase in configured_phases:
        source = phases[phase]
        if source.get("contracted_power_kva") is not None:
            raise ValueError(f"Apparent-power limit for {phase} requires a supported conservative mapping")
        active, current = ("phase", phase, "kW"), ("phase", phase, "A")
        active_bounds = electrical_bounds(source, "kW")
        if (any(value is not None for value in active_bounds) and active not in covered
                or source.get("current_limit_a") is not None and current not in covered):
            raise ValueError(f"Authoritative phase limits lack a measurement mapping for {phase}")
        if current not in covered and None in active_bounds:
            raise ValueError(f"Both phase directions require authoritative bounds for {phase}")
    result = DomainConfig.model_validate_json(json.dumps({
        **policy, "schema_version": "fail-safe.config.v1", "site_id": context["site_id"],
        "context_revision": context["revision"], "actions": actions, "observations": observations, "limits": limits,
    }, allow_nan=False))
    Engine(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("policy", type=Path)
    args = parser.parse_args()
    try:
        context = json.loads(args.installation.read_bytes())
        policy = json.loads(args.policy.read_bytes())
        result = compile_configuration(context, policy)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(2, f"Cannot compile fail-safe configuration: {exc}\n")
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
