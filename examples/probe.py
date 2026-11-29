"""Send synthetic Percepta cycles or measure HTTP round-trip latency on a fresh demo instance."""
import argparse
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from math import ceil
from pathlib import Path
from time import perf_counter, sleep
from urllib.parse import urlsplit


def synthetic_cycle(now, sequence, scenario, ttl_ms=1000):
    values = {
        "pass": (2, 1),
        "correct": (8, 7),
        "block": (8, 7),
    }[scenario]
    observed = [("ev1.power", "charger1", 1), ("ev2.power", "charger2", 1),
                ("grid.power", "meter", 6), ("grid.l1.power", "meter", 4)]
    if scenario == "block":
        observed.pop()
    return {
        "schema_version": "fail-safe.request.v1", "site_id": "bench-site",
        "protection_domain_id": "bench-grid", "context_revision": "bench-context-1",
        "rules_revision": "bench-1", "cycle_id": f"bench-{sequence}",
        "cycle_end": now.isoformat(), "dispatch_deadline": (now + timedelta(milliseconds=ttl_ms)).isoformat(),
        "proposal": {"proposal_id": f"proposal-{sequence}", "controller_id": "synthetic-model",
                     "controller_revision": "1", "origin": "primary",
                     "actions": [{"channel_id": f"ev{i}.setpoint", "equipment_id": f"ev{i}",
                                  "unit": "kW", "value": value} for i, value in enumerate(values, start=1)]},
        "observations": [{"observation_id": name, "source_id": source, "unit": "kW", "value": value,
                          "observed_at": now.isoformat(), "quality": "measured"} for name, source, value in observed],
    }


def response(connection, method, path, token, data=None):
    connection.request(method, path, body=json.dumps(data) if data is not None else None,
                       headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    reply = connection.getresponse()
    return reply.status, json.loads(reply.read())


def quantiles(samples):
    ordered = sorted(samples)
    return {f"p{p}": round(ordered[ceil(len(ordered) * p / 100) - 1], 3) for p in (50, 95, 99)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url", help="Local HTTP origin of a demo instance")
    parser.add_argument("token_file", type=Path)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--enforce-deadline-ms", type=int, default=100)
    args = parser.parse_args()
    if args.rounds < 1 or not 1 <= args.enforce_deadline_ms <= 5000:
        parser.error("Use positive rounds and an enforce deadline from 1 to 5000 ms")
    origin = urlsplit(args.base_url)
    if origin.scheme != "http" or not origin.hostname or origin.path not in ("", "/"):
        parser.error("Provide a local HTTP origin")
    token = args.token_file.read_text().strip()
    client = HTTPConnection(origin.hostname, origin.port, timeout=2)
    samples = {case: [] for case in ("pass", "correct", "block")}
    statuses = {
        "enforce": ["passed", "corrected", "blocked"],
        "observe": ["passed", "would_correct", "would_block"],
        "off": ["off", "off", "off"],
    }
    try:
        status, config = response(client, "GET", "/v1/configuration", token)
        if status != 200:
            raise RuntimeError(f"Configuration lookup failed: {status} {config}")
        mode = config["mode"]
        for _ in range(args.rounds):
            for case, expected in zip(samples, statuses[mode]):
                now = datetime.now(timezone.utc)
                ttl = args.enforce_deadline_ms if mode == "enforce" else 1000
                data = synthetic_cycle(now, now.strftime("%Y%m%dT%H%M%S%f"), case, ttl)
                for field in ("site_id", "protection_domain_id", "context_revision", "rules_revision"):
                    data[field] = config[field]
                start = perf_counter()
                status, result = response(client, "POST", "/v1/evaluations", token, data)
                elapsed = (perf_counter() - start) * 1000
                if status != 200 or result["outcome"] != expected or result["original"] != data["proposal"]:
                    raise RuntimeError(f"Unexpected {case} result: {status} {result}")
                if result["dispatch_authorized"] != (mode == "enforce" and case != "block"):
                    raise RuntimeError("Unexpected dispatch authorization")
                samples[case].append(elapsed)
                if result["dispatch_authorized"]:
                    fence = datetime.fromisoformat(result["valid_until"]) + timedelta(milliseconds=110)
                    sleep(max(0, (fence - datetime.now(timezone.utc)).total_seconds()))
        print(json.dumps({"mode": mode, "requests": sum(map(len, samples.values())), "unit": "ms",
                          "total": quantiles(sum(samples.values(), [])),
                          "by_scenario": {case: quantiles(values) for case, values in samples.items()}}, indent=2))
    finally:
        client.close()


if __name__ == "__main__":
    main()
