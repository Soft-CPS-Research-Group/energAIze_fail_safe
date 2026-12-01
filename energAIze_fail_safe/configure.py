"""Compile a reviewed Percepta binding policy against a verified Runtime snapshot."""
import argparse
import json
from pathlib import Path

from .contracts import DomainConfig
from .electrical import phase_power_bounds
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
        raise ValueError("A phase current limit requires a verified current envelope; a nominal A/kW factor is unsafe")
    raise ValueError(f"Unsupported electrical limit unit {unit}")


# Active power is positive at the connection when it increases imports.
IMPORT_SIGN = {"import": 1, "charge": 1, "consumption": 1,
               "export": -1, "discharge": -1, "production": -1, "generation": -1}


POWER_COMMANDS = {"active_power", "active_power_setpoint", "power_setpoint"}


def minimum_powers(asset, direction, bounds):
    fields = {"battery": ("min_charge_kw", "min_discharge_kw"),
              "ev_charger": ("min_charging_power", "min_discharging_power")}.get(asset["kind"])
    if fields is None:
        return 0, 0
    values = {}
    for item in asset.get("technical_values", []):
        name = item["name"]
        if name in fields:
            if name in values or item["unit"] != "kW":
                raise ValueError(f"Invalid or duplicate equipment minimum {name}")
            value = item["value"]
            if type(value) not in (int, float) or not 0 <= value <= 10**12:
                raise ValueError(f"Invalid equipment minimum {name}")
            values[name] = value
    positive, negative = fields if IMPORT_SIGN[direction] == 1 else reversed(fields)
    if asset.get("is_simulated") is not True:
        for field, permitted in ((positive, bounds["upper"] > 0), (negative, bounds["lower"] < 0)):
            if permitted and field not in values:
                raise ValueError(f"Missing confirmed equipment minimum {field} for {asset['equipment_id']}")
    return values.get(positive, 0), values.get(negative, 0)


def validate_meter(binding, channel, grid):
    meaning = channel["meaning"]
    if channel.get("scope") == "community":
        raise ValueError(f"A community channel cannot measure the protected installation for {binding['rule_id']}")
    if meaning["quantity"] != "active_power" or meaning["unit"] != "kW":
        raise ValueError(f"Active-power limit requires an active-power observation in kW for {binding['rule_id']}")
    if meaning["positive_direction"] != "import":
        raise ValueError(f"Baseline meter must be positive on import for {binding['rule_id']}")
    required = (binding["scope"], binding.get("phase"), binding["baseline_kind"])
    installed = (channel.get("measurement_scope"), channel.get("measurement_phase"), channel.get("measurement_kind"))
    if (binding["scope"] == "phase" and binding["baseline_kind"] == "net_meter"
            and installed == ("connection", None, "net_meter")
            and grid.get("phase_type") == "single_phase"
            and [phase["phase"] for phase in grid["phases"]] == [binding.get("phase")]):
        return
    if installed != required:
        raise ValueError(f"Meter scope, phase or measurement kind does not match installation for {binding['rule_id']}")


def validate_factors(binding, channels, equipment):
    for term in binding["terms"]:
        channel = channels[term["channel_id"]]
        meaning = channel["meaning"]
        sign = IMPORT_SIGN.get(meaning["positive_direction"])
        if meaning["quantity"] not in POWER_COMMANDS or meaning["unit"] != "kW" or sign is None:
            raise ValueError(f"Unverified electrical contribution of {channel['channel_id']}")
        if binding["scope"] == "phase" and len(equipment[channel["equipment_id"]]["phases"]) != 1:
            raise ValueError(f"Multi-phase action requires verified per-phase power for {channel['channel_id']}")
        if type(term["factor"]) not in (int, float) or term["factor"] != sign:
            raise ValueError(f"Power contribution must use the installation direction for {channel['channel_id']}")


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
    writable_power = {key for key, channel in channels.items() if channel["role"] == "action"
                      and channel["enabled"] is True and channel["access"] in {"write", "read_write"}
                      and channel["meaning"]["quantity"] in POWER_COMMANDS}
    if writable_power - {action["channel_id"] for action in policy["actions"]}:
        raise ValueError("The policy must include every writable active-power target in the protected installation")
    equipment = index(context["equipment"], "equipment_id")
    grid = context["grid_connection"]
    phases = index(grid["phases"], "phase")
    actions, observations, limits = [], [], []
    actuator_targets = set()
    for binding in policy["actions"]:
        channel = channels[binding["channel_id"]]
        meaning = channel["meaning"]
        if (channel["role"] != "action" or channel["access"] not in {"write", "read_write"}
                or channel["enabled"] is not True or not channel.get("actuator_reference")
                or meaning["value_type"] != "number" or meaning["value_semantics"] != "command"
                or meaning["positive_direction"] in {"unknown", "unspecified"}):
            raise ValueError(f"Runtime has no writable scalar command channel {binding['channel_id']}")
        target = channel["actuator_reference"]
        if target in actuator_targets:
            raise ValueError(f"Two controlled channels share actuator target {target}")
        actuator_targets.add(target)
        state = channels[binding["state_observation_id"]]
        if state.get("equipment_id") != channel["equipment_id"]:
            raise ValueError(f"State observation belongs to another equipment for {binding['channel_id']}")
        state_meaning = state["meaning"]
        if state_meaning["positive_direction"] != meaning["positive_direction"]:
            raise ValueError(f"Command and state sign differ for {binding['channel_id']}")
        if (meaning["quantity"] not in POWER_COMMANDS or state_meaning["quantity"] != "active_power"
                or state_meaning["value_semantics"] != "instantaneous"):
            raise ValueError(f"Command and state quantity differ for {binding['channel_id']}")
        if meaning["positive_direction"] not in IMPORT_SIGN or meaning["unit"] != "kW" or state_meaning["unit"] != "kW":
            raise ValueError(f"Unverified electrical contribution of {binding['channel_id']}")
        asset = equipment[channel["equipment_id"]]
        if asset.get("lifecycle_status") != "installed":
            raise ValueError(f"Equipment {channel['equipment_id']} is not installed")
        if "response_model" not in binding:
            if asset.get("is_simulated") is not True:
                raise ValueError(f"Review the physical response_model for {binding['channel_id']}")
            binding = {**binding, "response_model": "setpoint"}
        positive_minimum, negative_minimum = minimum_powers(asset, meaning["positive_direction"], channel["physical_bounds"])
        actions.append(with_authority(binding, actuator_reference=target, equipment_id=channel["equipment_id"], unit=meaning["unit"],
                                      bounds=channel["physical_bounds"], phases=asset["phases"],
                                      positive_minimum=positive_minimum, negative_minimum=negative_minimum,
                                      decimal_places=channel["command_decimal_places"]))
    for binding in policy["observations"]:
        channel = channels[binding["observation_id"]]
        meaning = channel["meaning"]
        if (channel["role"] != "observation" or channel["access"] not in {"read", "read_write"}
                or channel["enabled"] is not True or meaning["value_type"] != "number"
                or meaning["value_semantics"] not in {"instantaneous", "state"}
                or meaning["positive_direction"] in {"unknown", "unspecified"}):
            raise ValueError(f"Runtime has no readable instantaneous scalar channel {binding['observation_id']}")
        path = channel.get("message_path")
        entity = parameter = None
        if path is not None:
            if not (isinstance(path, list) and len(path) == 7 and path[0] == "entities"
                    and path[2] == "parameters" and path[4:] == ["final_values", "0", "value"]):
                raise ValueError(f"Unverified Percepta observation path for {channel['channel_id']}")
            entity, parameter = path[1], path[3]
        observations.append(with_authority(binding, unit=meaning["unit"], source_entity=entity,
                                           source_parameter=parameter, physical_bounds=channel.get("physical_bounds")))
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
        lower, upper = electrical_bounds(source, scope[2])
        if scope[0] == "phase" and scope[2] == "kW":
            lower, upper = phase_power_bounds(source, context.get("phase_envelopes", {}).get(scope[1]), (lower, upper))
        validate_meter(binding, channels[binding["baseline_observation_id"]], grid)
        validate_factors(binding, channels, equipment)
        limits.append(with_authority(binding, lower=lower, upper=upper))
    if ("connection", None, "kW") not in covered or None in electrical_bounds(grid, "kW"):
        raise ValueError("Both authoritative grid connection directions are required, including explicit zero export")
    for phase in configured_phases:
        source = phases[phase]
        if ("phase", phase, "kW") not in covered:
            raise ValueError(f"Authoritative phase limits lack an active-power measurement mapping for {phase}")
        if (source.get("contracted_power_kva") is None and source.get("current_limit_a") is None
                and None in electrical_bounds(source, "kW")):
            raise ValueError(f"Both phase directions require authoritative bounds for {phase}")
    result = DomainConfig.model_validate_json(json.dumps({
        **policy, "schema_version": "fail-safe.config.v2", "site_id": context["site_id"],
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
