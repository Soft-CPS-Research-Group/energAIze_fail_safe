# Standalone observation fixture

This profile reinstalls the standalone synthetic SoftCPS pilot using fail-safe v0.2.0. It uses two simulated chargers from the repository examples. The operator supplies six identifiers and revisions for this installation. The renderer fixes the policy to `observe` and runs the service's configuration compiler. The service listens on port 8080 inside its private network and returns hypothetical interventions. No host port or enforcement lease is configured.

## Prepare a release

From the repository root, install `requirements.txt` as described in the main README. Keep the filled identity file outside the checkout. Use the existing installation's identifiers and revisions for a reinstall. The example contains fictitious values for a fresh local test.

```sh
profile=examples/softcps_observe
python -m examples.softcps_observe.render /absolute/path/to/identity.json /absolute/path/to/new-release
```

The destination must be new. It receives `installation.json`, `policy.json` and `fail-safe.json`; each must be readable by the image's UID 10001. A private operator environment file supplies the resource references below. Use the existing values from the accepted deployment for a reinstall. Test instances need a separate project, network and state volume.

```dotenv
FAIL_SAFE_RELEASE_DIR=/absolute/path/to/new-release
FAIL_SAFE_TOKEN_FILE=/absolute/path/to/existing-token
FAIL_SAFE_STATE_VOLUME=example-observe-state
FAIL_SAFE_NETWORK=example-private-network
FAIL_SAFE_NETWORK_ALIAS=example-observe
FAIL_SAFE_SCOPE_LABEL=example-synthetic-observe
```

## Start the standalone service

The credential is an existing read-only file and the Docker network and journal volume are external resources. Choose the project name that owns this fixture. Compose preserves the project's service name and runs only the fail-safe.

```sh
docker compose --env-file /absolute/path/to/fixture.env -p softcps-inference-pilot \
  -f "$profile/compose.yaml" up -d --wait --no-deps fail-safe
```

On an offline Linux amd64 host, load the verified v0.2.0 release image. Append `-f "$profile/compose.preloaded-amd64.yaml"` before `up` to run the exact amd64 image ID without a registry pull. The main Compose file pins the multi-platform index for hosts with registry access.

For a fresh disposable instance, [the synthetic probe](../probe.py) exercises passing, would-correct and would-block evaluations and checks that all three leave dispatch unauthorised. Point it at the private fixture address from the same test network.
