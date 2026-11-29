#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

image=${FAIL_SAFE_IMAGE:-energai-ze/fail-safe:dev}
python_bin=${FAIL_SAFE_PYTHON:-python3}
work=$(mktemp -d -t energai-ze-fail-safe.XXXXXXXX)
container_ids=()
cleanup() {
    if ((${#container_ids[@]})); then
        docker rm -f -v "${container_ids[@]}" >/dev/null 2>&1 || true
    fi
    rm -r -- "$work"
}
trap cleanup EXIT
mkdir "$work/inputs"
chmod 700 "$work"
"$python_bin" -c 'from secrets import token_urlsafe; print(token_urlsafe(32))' > "$work/inputs/launch.token"
chmod 444 "$work/inputs/launch.token"

declare -A origins
for mode in enforce observe off; do
    "$python_bin" - "$mode" "$work" <<'PY'
import json
from pathlib import Path
import sys

mode, directory = sys.argv[1:]
context = json.loads(Path('examples/installation.json').read_text())
policy = json.loads(Path('examples/policy.json').read_text())
context['site_id'] = f'bench-{mode}'
policy['protection_domain_id'] = f'bench-grid-{mode}'
policy['mode'] = mode
for name, document in (("installation", context), ("policy", policy)):
    path = Path(directory) / f'{name}.json'
    path.write_text(json.dumps(document))
    path.chmod(0o644)
PY
    docker run --rm --entrypoint python \
        --mount "type=bind,src=$work/installation.json,dst=/inputs/installation.json,readonly" \
        --mount "type=bind,src=$work/policy.json,dst=/inputs/policy.json,readonly" \
        "$image" -m energAIze_fail_safe.configure /inputs/installation.json /inputs/policy.json \
        > "$work/inputs/$mode.json"
    chmod 444 "$work/inputs/$mode.json"
    container_id=$(docker run -d --cpus 1 --memory 128m --read-only \
        --security-opt no-new-privileges --cap-drop ALL \
        --mount "type=bind,src=$work/inputs/$mode.json,dst=/etc/energaize/fail-safe.json,readonly" \
        --mount "type=bind,src=$work/inputs/launch.token,dst=/run/secrets/fail-safe-token,readonly" \
        -v /var/lib/energaize/fail-safe -p 127.0.0.1::8080 "$image")
    container_ids+=("$container_id")
    origins[$mode]="http://$(docker port "$container_id" 8080/tcp)"
    for attempt in {1..70}; do
        if curl -fsS "${origins[$mode]}/readyz" >/dev/null 2>&1; then break; fi
        sleep 0.1
    done
    curl -fsS "${origins[$mode]}/readyz" >/dev/null || { docker logs "$container_id"; exit 1; }
done

"$python_bin" - "${origins[enforce]}" "$work/inputs/launch.token" <<'PY'
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
import sys
from urllib.parse import urlsplit
from examples.probe import response, synthetic_cycle

origin = urlsplit(sys.argv[1])
token = Path(sys.argv[2]).read_text().strip()
client = HTTPConnection(origin.hostname, origin.port, timeout=2)
try:
    assert response(client, 'GET', '/v1/configuration', 'wrong-token')[0] == 401
    status, config = response(client, 'GET', '/v1/configuration', token)
    assert status == 200 and config['site_id'] == 'bench-enforce'
    request = synthetic_cycle(datetime.now(timezone.utc), 'contract-check', 'pass')
    assert response(client, 'POST', '/v1/evaluations', token, request)[0] == 404
    request.update(site_id=config['site_id'], protection_domain_id=config['protection_domain_id'])
    request['proposal']['actions'][0]['value'] = float('nan')
    assert response(client, 'POST', '/v1/evaluations', token, request)[0] == 422
    client.request('POST', '/v1/evaluations', body=b'0' * (128 * 1024 + 1))
    reply = client.getresponse()
    assert reply.status == 413
    reply.read()
    status, api = response(client, 'GET', '/openapi.json', token)
    assert status == 200 and '/v1/evaluations' in api['paths']
finally:
    client.close()
PY

"$python_bin" examples/probe.py "${origins[off]}" "$work/inputs/launch.token"
"$python_bin" examples/probe.py "${origins[observe]}" "$work/inputs/launch.token" --rounds "${FAIL_SAFE_OBSERVE_ROUNDS:-300}"
"$python_bin" examples/probe.py "${origins[enforce]}" "$work/inputs/launch.token" --rounds "${FAIL_SAFE_ENFORCE_ROUNDS:-50}"
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "${container_ids[@]}"
