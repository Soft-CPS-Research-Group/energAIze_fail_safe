# EnergAIze fail-safe

Independent CPU service for Percepta's pre-dispatch check. Percepta sends the selected primary or fallback proposal and receives the result on the same HTTP call. Percepta retains every optimiser proposal, dispatches the command and forwards proposals, evaluations, interventions and acknowledgements to Telemetry.

## Percepta integration

- `POST /v1/evaluations` with `Authorization: Bearer …` and `Content-Type: application/json`. The endpoint accepts one complete selected proposal for the configured installation and cycle. Percepta may forward evaluations and intervention events using the IDs returned by the service.
- `GET /v1/configuration` uses the same credential and returns the installation, protection domain, active context revision, rules revision and mode. The OpenAPI schema at `/openapi.json` describes all request and response fields. `GET /readyz` checks the loaded instance and its state store.
- Use a private network. For a remote hop, terminate TLS at a private ingress. Rotate the credential through deployment and keep it in a separately mounted file.

The request identifies the cycle and dispatch deadline, the expected configuration revisions, the original proposal and its origin, and the current observations. Send the actual sampling timestamp with a time-zone offset, plus source ID, channel ID, units and quality. Use `missing` or omit the observation when unavailable. A reused reading retains its original sample timestamp. See [the synthetic request builder](examples/probe.py) for a complete payload.

| Mode | Response | Percepta uses |
| --- | --- | --- |
| `enforce` | `passed`, `corrected` or `blocked` | For `passed` and `corrected`, check the cycle, proposal and revisions, require `verified` and `dispatch_authorized`, and send the `effective_actions` once before `valid_until`. For `blocked`, omit the new command. |
| `observe` | `passed`, `would_correct` or `would_block` | The existing authorised path keeps the original actions. `hypothetical_actions` holds a verifiable correction when available. |
| `off` | `off` | The existing authorised path keeps its original actions. The result records that checks were skipped. |

`original` is retained in each successful evaluation response. `event` is present for corrections, blocks and their hypothetical counterparts. The same request can be retried while valid and returns the same evaluation and event IDs. Percepta still needs duplicate-command protection for a retried evaluation. `401` identifies failed authentication, `404` a different scope, `409` a revision, identity or ordering conflict, `410` an expired window, `413` an oversized request, `422` invalid input and `503` unavailable state. A timeout, an omitted call in a latency experiment and `off` are distinct events in the caller. In `enforce`, a transport failure or rejected request leaves the cycle without a new command. Percepta must record that outcome and use the agreed policy for the last setpoint.

## Configuration and deployment

The [standalone observation fixture](examples/softcps_observe/README.md) reinstalls the synthetic SoftCPS pilot with the pinned v0.2.0 image and an operator-supplied identity.

The Runtime owns the verified installation snapshot and applies its revisions at deployment. The [policy example](examples/policy.json) adds the Percepta observation bindings, age and skew budgets, equipment settling time, uncertainty, optional conservative intervals and a fixed correction order. The compiler takes writable channels, equipment and phase membership, bounds, precision, and electrical limit values from the [installation snapshot](examples/installation.json). Physical limits supplied as policy overrides are rejected. Only reviewed operators prepare and mount the resulting snapshot. Compile updates into a separate candidate file. Apply them by recreating the service with the same state volume.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m energAIze_fail_safe.configure installation.json policy.json > fail-safe.json
```

The image can also compile a snapshot on machines without a Python environment. Mount the two input files as read-only and run the compiler as the entrypoint:

```sh
docker run --rm --entrypoint python \
  --mount type=bind,src=/absolute/path/to/installation.json,dst=/in/installation.json,readonly \
  --mount type=bind,src=/absolute/path/to/policy.json,dst=/in/policy.json,readonly \
  energai-ze/fail-safe:dev -m energAIze_fail_safe.configure /in/installation.json /in/policy.json > fail-safe.json
```

The compiler produces `fail-safe.config.v2`. Recompile existing snapshots and increment the rules revision when upgrading. The HTTP request and result contracts stay at v1. The standalone service in `observe` and `enforce` recompiles the mounted installation and policy and compares the result to the candidate. A managed service uses the configuration freshly compiled by Runtime.

Each active-power target needs an installed phase and a state sensor on the same equipment. The compiler checks the sign of its contribution and requires coverage of every writable active-power target. The meter binding identifies its location, phase and whether it measures net power or uncontrolled load. On a confirmed single-phase connection the total meter can also serve that phase. A three-phase connection needs its own phase readings. Import and export caps for the connection are explicit active kW values. Multi-phase actuator splits and shared limits across sites require additional commissioning support.

A per-phase apparent-power or RMS current rating can further tighten the active-power range. Runtime accepts optional site evidence in `.secrets/fail-safe-phase-envelopes/<site UUID>.json`. For example:

```json
{"site_id":"00000000-0000-4000-8000-000000000001","phases":{"L1":{"reference":"synthetic-lab/phase-test","max_nonactive_kva":2,"min_voltage_v":250}}}
```

The reference must identify a verified bound on **total non-active power of the phase**, including distortion, over the complete operating range and dispatch horizon. A current cap also requires a guaranteed lower phase-to-neutral RMS voltage. These sample values describe a laboratory fixture. A nominal voltage or a single reactive-power reading cannot establish the guarantees. For each phase the compiler takes the tighter available apparent-power rating from contracted kVA and `current_limit_a × min_voltage_v / 1000`. It rounds `sqrt(rating² − max_nonactive_kva²)` down and intersects both signs with the directional kW limits. Missing evidence or an impossible envelope rejects the configuration.

An instance serves one installation and protection domain, with one combined command proposal per cycle. Run additional Compose projects on the same server for independent domains, with their own credentials, host ports and named state volumes. Keep one active owner for each domain and its state volume. Synchronise clocks between Percepta and the service. Before a revision or mode change, quiesce dispatch, wait for the equipment to settle and retain the existing volume. For a joint electrical limit spanning installations, enforcement needs a shared authoritative snapshot and coordinated writer. That topology remains open.

```sh
docker build -t energai-ze/fail-safe:dev .
export FAIL_SAFE_CONFIG=/absolute/path/to/fail-safe.json
export FAIL_SAFE_INSTALLATION=/absolute/path/to/installation.json
export FAIL_SAFE_POLICY=/absolute/path/to/policy.json
export FAIL_SAFE_TOKEN_FILE=/absolute/path/to/percepta.token
export FAIL_SAFE_PORT=8080
export FAIL_SAFE_AUTHORITY_DIR=/absolute/path/to/this-domains-lease-directory
# First enforcement commissioning, or explicit recovery after state loss:
# isolate the previous owner and wait for every pending command to settle first.
docker compose -p fail-safe-domain-a run --rm --entrypoint python fail-safe \
  -m energAIze_fail_safe.journal /var/lib/energaize/fail-safe/state.sqlite3 SITE_ID DOMAIN_ID
# Issue a short lease only after verifying the configured installation and revisions.
python -m energAIze_fail_safe.authority "$FAIL_SAFE_CONFIG" > "$FAIL_SAFE_AUTHORITY_DIR/candidate"
mv "$FAIL_SAFE_AUTHORITY_DIR/candidate" "$FAIL_SAFE_AUTHORITY_DIR/lease.json"
docker compose -p fail-safe-domain-a up -d --wait
```

The two commissioning steps apply to `enforce`. A preserved volume retains its approval across restarts. Stop the service and verify the volume before explicitly commissioning an existing journal during the upgrade. `observe` and `off` can start with an empty volume and lease directory. In managed deployments Runtime supplies the active installation lease. Standalone enforcement reads `FAIL_SAFE_LEASE_FILE` on each evaluation. The standalone authority must verify the site and both revisions before renewing, then atomically replace `lease.json` in the mounted directory. A lease lasts at most 120 seconds. Remove it to withdraw authority. Each enforced response expires by the current lease deadline, including cached replies. Percepta must recheck the authority at dispatch, including retries. A state volume belongs to one site and protection domain; exclusivity across hosts is the deployment owner's responsibility.

The mounted config and credential must be readable by container user `10001`, and the host directory containing the credential should be restricted. Generate a different 24–256 character ASCII token for each domain. The template publishes to loopback. For Percepta on a different container or host, deployment provides the private network or private ingress and a routable origin. Use the same image for each instance. To run directly on Linux, set the same config and token variables plus `FAIL_SAFE_STATE` to a SQLite file inside a writable, persistent directory, then run one worker:

```sh
python -m uvicorn energAIze_fail_safe.api:create_app --factory --host 127.0.0.1 --port 8080 --workers 1
```

Only the most recent cycle can return a cached receipt. A superseded retry returns `409 cycle_superseded`. A journal write failure marks readiness degraded until a durable write probe succeeds; `duration_ms` measures server decision preparation up to result construction. The successful response’s `Server-Timing` header includes journal commit and the final authority check. Measure HTTP round-trip latency at the caller for deadline sizing.

SQLite keeps short-lived retry receipts and the latest dispatch fence across restarts. Operational records travel through Percepta and Telemetry. The service has no equipment, broker or Mongo credentials. Its readiness covers local state and configuration. Runtime still needs to check the Percepta-to-supervisor route and the physical deployment evidence before enabling `enforce`.

## Verification model

By default `observe` simulates the timing of enforce authorizations. Its hypothetical reservations persist over restarts in a separate field. The independent-proposal benchmark sets `observe_settling` to false. Both `observe` and `off` always return the original actions with `dispatch_authorized=false`. A successful HTTP exchange does not imply a hardware command.

For each real actuator, set the reviewed `response_model` to `setpoint` for a tracked power command, or `power_limit` when the device can draw anything between zero and the cap. Provide the catalogued minimum for each allowed charge/discharge direction of a battery or EV. A confirmed zero denotes a continuous range. The guard checks command uncertainty, equipment rating, minimum executable power and quantisation together. It can reduce a proposal toward zero or block it. A zero proposal remains zero whenever authorised.

Observation `max_change_per_second` bounds change under the previous command, in units of the channel per second, including possible resumption of consumption. The calculation covers the interval from sampling to the dispatch deadline plus settling. An explicit zero requires a demonstrated constant signal, as in the synthetic fixtures. An observation without a proven rate requires an approved absolute fallback interval for that horizon. Fresh readings outside the sensor's physical range, a measured overload or a contradiction with the conservative interval block the decision.

Checks use conservative intervals for equipment response, uncontrolled load and the permitted measurement error. For a net meter, each controlled load contributes the difference between the new command and its measured state. The engine considers every combination of old and new commands, including partial sends and out-of-order application. It uses quantised command values, returns a correction only after verifying the whole vector, and blocks when the configured correction order cannot reach a verifiable state. A measured overload already present before the proposal is identified in the block reasons. The caller must handle the existing condition under the site’s approved protection procedure. When no approved conservative interval makes the check possible, absent, stale or mismatched observations block an enforced proposal.

An enforced authorization reserves the domain through the latest dispatch time and configured settling window. A subsequent authorization requires current observations after that window or applicable approved conservative intervals. The settling window must bound the physical gateway behaviour, including pending commands after a timeout, and the configured uncertainty must cover the possible power excursion during application. Direct provider acknowledgements, timeouts and state reconciliation are Percepta responsibilities. Watchdog behaviour between cycles is outside this interface.

## Reproduce the checks

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
examples/smoke_docker.sh
```

The [Tests workflow](.github/workflows/tests.yml) runs the unit tests on pushes to `main`, pull requests, and manual runs. It needs no Docker Hub credentials.

The stability tests use four synthetic building profiles covering single- and three-phase connections, no export, batteries, PV, EV charging and heat pumps. A deterministic 2,000-cycle test checks every combination of old and effective setpoints for allowed transitions. Other tests cover the 32-actuator limit, rejection of nominal kW-to-ampere conversion, concurrent retries across isolated installations, restart recovery and rollback after an injected storage failure.

The compiler requires a control channel's state measurement to belong to the same equipment and represent the same quantity and sign. Net meters must report positive values on import. Validate the real meter placement, phase mapping, measurement uncertainty and timing against installation evidence before using an enforcement policy. Equivalent timestamp offsets are accepted for new retry receipts. The latest receipt accepts an exact retry while its dispatch window and active authority remain valid.

The Docker check launches three temporary instances of the same image in parallel, verifies their modes and scope separation over HTTP, measures round-trip latency with persistent state, and cleans up test containers, volumes and files. It uses synthetic equipment and observations.

## Local benchmark

Reference HTTP round trip for v0.1.1 on an Intel i9-13980HX, Linux amd64, with each container limited to one CPU and 128 MiB. The synthetic cycle had two actuators, a grid limit and a phase limit. The test used SQLite on the local persistent Docker volume and saw no expired requests in this run.

| Mode | Requests | p50 | p95 | p99 |
| --- | ---: | ---: | ---: | ---: |
| `observe` | 900 | 3.66 ms | 9.62 ms | 12.73 ms |
| `enforce` | 150 | 8.13 ms | 12.52 ms | 16.63 ms |

A separate engine-only run corrected a vector of 32 actuators under four limits in 0.92 ms at p95 over 500 evaluations. That timing excludes HTTP and SQLite. Confirm the end-to-end budget on the selected deployment with actual Percepta traffic and hardware conditions.

## Docker Hub releases

The [release workflow](.github/workflows/release.yml) tests the container on Linux amd64 and arm64 before publishing both platforms under one Docker Hub digest for `calof/energaize-fail-safe`. Configure `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` as repository Actions secrets. Run the workflow from a version tag. Use the reported image digest for deployment.
