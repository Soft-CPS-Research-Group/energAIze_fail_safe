"""Build the observe-only EV replay fixture against a verified installation identity.

The two independent virtual net meters register total import, including EV power.
Their readings are positive on import and measured in kW. The virtual charger
draws its setpoint exactly after 100 ms, accepts zero or 1.4–7 kW in 0.1 kW
steps and cannot export. Replay samples are exact and held constant until the
next cycle. These assumptions describe the laboratory signals only.

Pass the current site's inventory and applied collection revisions as provenance.
The fixture has its own channels and no physical target or collection route.
"""

import argparse
import hashlib
import json


FIXTURE = "managed-ev-replay-v2"
COMMAND = "lab-v2-ev-setpoint"
STATE = "lab-v2-ev-power"
CONNECTION = "lab-v2-connection-net"
PHASE = "lab-v2-l1-net"
EV = "lab-v2-ev"
METER = "lab-v2-meter"


def build_fixture(site_id, community_id, inventory_revision, applied_revision):
    """Return a deterministic guard input. Callers establish site and source authority."""
    if not all(isinstance(value, str) and value.strip() for value in
               (site_id, community_id, inventory_revision, applied_revision)):
        raise ValueError("Site, community, inventory and applied collection revisions are required")

    def observation(key, equipment, direction, **meter):
        return {
            "channel_id": key, "equipment_id": equipment, "role": "observation",
            "enabled": True, "access": "read",
            "meaning": {"quantity": "active_power", "unit": "kW", "value_type": "number",
                        "value_semantics": "instantaneous", "positive_direction": direction},
            **meter,
        }

    def limit(name, scope, sensor, **phase):
        return {
            "rule_id": name, "scope": scope, **phase, "unit": "kW",
            "baseline_kind": "net_meter", "baseline_observation_id": sensor,
            "terms": [{"channel_id": COMMAND, "factor": 1}],
        }

    context = {
        "schema_version": "installation.v1-draft", "site_id": site_id,
        "community_id": community_id, "timezone": "Europe/Lisbon", "runtime_state": "verified",
        "percepta_revision": applied_revision,
        "sources": [
            {"system": "runtime", "reference": site_id, "revision": inventory_revision},
            {"system": "synthetic_replay", "reference": FIXTURE, "revision": "2"},
        ],
        "equipment": [
            {"equipment_id": EV, "kind": "ev_charger", "phases": ["L1"],
             "lifecycle_status": "installed", "is_simulated": True,
             "technical_values": [{"name": "min_charging_power", "unit": "kW", "value": 1.4}]},
            {"equipment_id": METER, "kind": "grid_meter", "phases": ["L1"],
             "lifecycle_status": "installed", "is_simulated": True},
        ],
        "channels": [
            {"channel_id": COMMAND, "equipment_id": EV, "role": "action", "enabled": True,
             "access": "write", "command_decimal_places": 1,
             "physical_bounds": {"lower": 0, "upper": 7},
             "actuator_reference": "replay-only/virtual-ev",
             "meaning": {"quantity": "active_power", "unit": "kW", "value_type": "number",
                         "value_semantics": "command", "positive_direction": "consumption"}},
            observation(STATE, EV, "consumption"),
            observation(CONNECTION, METER, "import", measurement_scope="connection",
                        measurement_kind="net_meter"),
            observation(PHASE, METER, "import", measurement_scope="phase",
                        measurement_phase="L1", measurement_kind="net_meter"),
        ],
        "aggregate_limits": [],
        "grid_connection": {"phase_type": "single_phase", "import_limit_kw": 5,
                            "export_limit_kw": 0, "phases": [
                                {"phase": "L1", "import_limit_kw": 5, "export_limit_kw": 0}]},
    }
    policy = {
        "protection_domain_id": site_id, "rules_revision": FIXTURE,
        "mode": "observe", "observe_settling": True,
        "max_dispatch_ttl_ms": 5000, "max_sample_skew_ms": 500, "settling_ms": 100,
        "actions": [{"channel_id": COMMAND, "state_observation_id": STATE,
                     "response_model": "setpoint", "command_uncertainty": 0}],
        "observations": [
            {"observation_id": key, "source_id": key, "max_age_ms": 4000,
             "uncertainty": 0, "max_change_per_second": 0}
            for key in (STATE, CONNECTION, PHASE)
        ],
        "limits": [limit("site-power", "connection", CONNECTION),
                   limit("phase-L1", "phase", PHASE, phase="L1")],
    }
    content = json.dumps([context, policy], sort_keys=True, separators=(",", ":")).encode()
    context["revision"] = hashlib.sha256(content).hexdigest()
    return {"context": context, "policy": policy}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("site", "community", "inventory-revision", "applied-revision"):
        parser.add_argument("--" + arg, required=True)
    args = parser.parse_args()
    result = build_fixture(args.site, args.community, args.inventory_revision, args.applied_revision)
    print(json.dumps(result, indent=2, allow_nan=False))
