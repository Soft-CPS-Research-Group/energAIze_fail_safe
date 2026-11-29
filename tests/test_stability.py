import asyncio
import json
import sqlite3
from copy import deepcopy
from datetime import timedelta, timezone
from itertools import product
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from energAIze_fail_safe.api import create_app
from energAIze_fail_safe.configure import compile_configuration
from energAIze_fail_safe.engine import Engine
from energAIze_fail_safe.journal import Journal
from energAIze_fail_safe.service import FailSafe, Rejected, digest
from examples.probe import synthetic_cycle
from test_fail_safe import NOW, config, example, request


def building(name, equipment, export_limit):
    context, policy = example()
    context.update(site_id=name, equipment=[], channels=[])
    policy.update(protection_domain_id=f"{name}-grid", actions=[], observations=[], limits=[])
    template, policy_template = example()
    grid = context["grid_connection"]
    phases = sorted({phase for _, phase, _, _ in equipment})
    grid.update(import_limit_kw=12, export_limit_kw=export_limit, phases=[
        {"phase": phase, "import_limit_kw": 8, "export_limit_kw": export_limit} for phase in phases
    ])
    for index, (kind, phase, lower, upper) in enumerate(equipment):
        asset = f"asset-{index}"
        command, reading = f"{asset}.setpoint", f"{asset}.power"
        context["equipment"].append({"equipment_id": asset, "kind": kind, "phases": [phase],
                                     "lifecycle_status": "installed", "is_simulated": True})
        action, state = deepcopy(template["channels"][:2])
        action.update(channel_id=command, equipment_id=asset, actuator_reference=command,
                      physical_bounds={"lower": lower, "upper": upper})
        state.update(channel_id=reading, equipment_id=asset)
        context["channels"].extend([action, state])
        policy["actions"].append({"channel_id": command, "state_observation_id": reading, "command_uncertainty": 0})
        policy["observations"].append({"observation_id": reading, "source_id": asset,
                                       "max_age_ms": 2000, "uncertainty": 0})

    for phase in [None, *phases]:
        meter = "grid.power" if phase is None else f"grid.{phase}.power"
        sensor = deepcopy(template["channels"][-1])
        sensor["channel_id"] = meter
        context["channels"].append(sensor)
        policy["observations"].append({"observation_id": meter, "source_id": "meter",
                                       "max_age_ms": 2000, "uncertainty": 0})
        limit = deepcopy(policy_template["limits"][0 if phase is None else 1])
        limit.update(rule_id=meter, baseline_observation_id=meter, terms=[
            {"channel_id": item["channel_id"], "factor": 1}
            for item, (_, asset_phase, _, _) in zip(policy["actions"], equipment)
            if phase is None or phase == asset_phase
        ])
        if phase is not None:
            limit["phase"] = phase
        policy["limits"].append(limit)
    return compile_configuration(context, policy)


def building_request(settings, equipment, sequence, current, setpoints):
    payload = synthetic_cycle(NOW, sequence, "pass")
    payload.update(site_id=settings.site_id, protection_domain_id=settings.protection_domain_id)
    payload["proposal"]["actions"] = [
        {"equipment_id": item.equipment_id, "channel_id": item.channel_id, "unit": item.unit, "value": target}
        for item, target in zip(settings.actions, setpoints)
    ]
    readings = dict(zip([item.state_observation_id for item in settings.actions], current))
    phases = sorted({phase for _, phase, _, _ in equipment})
    readings["grid.power"] = len(phases) + sum(current)
    for phase in phases:
        readings[f"grid.{phase}.power"] = 1 + sum(
            value for (_, asset_phase, _, _), value in zip(equipment, current) if asset_phase == phase
        )
    payload["observations"] = [
        {"observation_id": item.observation_id, "source_id": item.source_id, "unit": item.unit,
         "observed_at": NOW.isoformat(), "quality": "measured", "value": readings[item.observation_id]}
        for item in settings.observations
    ]
    return request(payload)


class StabilityTests(TestCase):
    def test_randomized_buildings_verify_every_partial_dispatch(self):
        rng = Random(7524)
        buildings = {
            "home-no-export": ([("ev_charger", "L1", 0, 7)], 0),
            "home-with-storage": ([("battery", "L1", -4, 4), ("solar", "L1", -6, 0)], 4),
            "office-three-phase": ([("ev_charger", "L1", 0, 7), ("ev_charger", "L2", 0, 7),
                                    ("heat_pump", "L3", 0, 5)], 0),
            "mixed-retail": ([("battery", "L1", -4, 4), ("ev_charger", "L1", 0, 7),
                              ("heat_pump", "L2", 0, 5)], 3),
        }
        for name, (equipment, export_limit) in buildings.items():
            with self.subTest(building=name):
                settings = building(name, equipment, export_limit)
                engine = Engine(settings)
                outcomes = set()
                for sequence in range(500):
                    current = [rng.randint(max(-2, lower), min(2, upper)) for _, _, lower, upper in equipment]
                    requested = [rng.randint(lower - 3, upper + 3) for _, _, lower, upper in equipment]
                    payload = building_request(settings, equipment, sequence, current, requested)
                    verdict, actions, *_ = engine.evaluate(payload, NOW, None)
                    outcomes.add(verdict)
                    if verdict == "blocked":
                        self.assertIsNone(actions)
                        continue
                    self.assertEqual(len(actions), len(equipment))
                    command = [item.value for item in actions]
                    for (_, _, lower, upper), value in zip(equipment, command):
                        self.assertLessEqual(lower, value)
                        self.assertLessEqual(value, upper)
                        self.assertAlmostEqual(value * 10, round(value * 10))
                    phases = {phase for _, phase, _, _ in equipment}
                    for realization in product(*zip(current, command)):
                        self.assertLessEqual(-export_limit - 1e-9, len(phases) + sum(realization))
                        self.assertLessEqual(len(phases) + sum(realization), 12 + 1e-9)
                        for phase in phases:
                            power = 1 + sum(value for (_, asset_phase, _, _), value in zip(equipment, realization)
                                            if asset_phase == phase)
                            self.assertLessEqual(-export_limit - 1e-9, power)
                            self.assertLessEqual(power, 8 + 1e-9)
                self.assertIn("passed", outcomes)
                self.assertIn("corrected", outcomes)

    def test_large_building_accepts_the_supported_maximum_of_32_actuators(self):
        equipment = [("ev_charger", f"L{index % 3 + 1}", 0, 7) for index in range(32)]
        settings = building("charging-depot", equipment, 0)
        payload = building_request(settings, equipment, 1, [0] * 32, [7] * 32)
        verdict, actions, *_ = Engine(settings).evaluate(payload, NOW, None)
        self.assertEqual(verdict, "corrected")
        self.assertEqual(len(actions), 32)
        self.assertAlmostEqual(sum(item.value for item in actions) + 3, 12)
        for phase in ("L1", "L2", "L3"):
            self.assertLessEqual(1 + sum(action.value for action, (_, asset_phase, _, _) in zip(actions, equipment)
                                         if asset_phase == phase), 8)

    def test_retries_accept_equivalent_offsets_after_restart(self):
        with TemporaryDirectory() as directory:
            state = Path(directory) / "state.sqlite3"
            document = synthetic_cycle(NOW, "offset", "pass")
            service = FailSafe(config(), state, clock=lambda: NOW)
            try:
                initial = service.evaluate(request(document))
            finally:
                service.journal.close()
            offset = timezone(timedelta(hours=5, minutes=30))
            document.update(cycle_end=NOW.astimezone(offset).isoformat(),
                            dispatch_deadline=(NOW + timedelta(seconds=1)).astimezone(offset).isoformat())
            for sample in document["observations"]:
                sample["observed_at"] = NOW.astimezone(offset).isoformat()
            service = FailSafe(config(), state, clock=lambda: NOW)
            try:
                self.assertEqual(initial, service.evaluate(request(document)))
                document["proposal"]["actions"][0]["value"] = 4
                with self.assertRaisesRegex(Rejected, "cycle_conflict"):
                    service.evaluate(request(document))
            finally:
                service.journal.close()

    def test_exact_retry_preserves_a_pre_upgrade_receipt(self):
        with TemporaryDirectory() as directory:
            service = FailSafe(config(), Path(directory) / "state.sqlite3", clock=lambda: NOW)
            self.addCleanup(service.journal.close)
            document = synthetic_cycle(NOW, "legacy", "pass")
            document["cycle_end"] = NOW.astimezone(timezone(timedelta(hours=-3))).isoformat()
            payload = request(document)
            old_digest = digest([payload.model_dump(mode="json"), "enforce"])
            with patch("energAIze_fail_safe.service.request_fingerprints", return_value=(old_digest, old_digest)):
                first = service.evaluate(payload)
            self.assertEqual(first, service.evaluate(payload))

    def test_unrepresentable_utc_timestamp_is_a_client_error(self):
        with TemporaryDirectory() as directory:
            service = FailSafe(config(), Path(directory) / "state.sqlite3", clock=lambda: NOW)
            self.addCleanup(service.journal.close)
            document = synthetic_cycle(NOW, "invalid-utc", "pass")
            document["observations"][0]["observed_at"] = "0001-01-01T00:00:00+01:00"
            with self.assertRaisesRegex(Rejected, "timestamp_outside_utc_range") as error:
                service.evaluate(request(document))
            self.assertEqual(422, error.exception.status)

    def test_concurrent_http_retries_are_isolated_between_sites(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)

            def make_app(site):
                configuration = config("observe").model_copy(update={"site_id": site, "protection_domain_id": f"{site}-grid"})
                config_file = root / f"{site}.json"
                token_file = root / f"{site}.token"
                config_file.write_text(configuration.model_dump_json())
                token = f"test-{site}-credentials-unique"
                token_file.write_text(token)
                with patch.dict("os.environ", {"FAIL_SAFE_CONFIG": str(config_file), "FAIL_SAFE_TOKEN_FILE": str(token_file),
                                               "FAIL_SAFE_STATE": str(root / f"{site}.db")}):
                    app = create_app()
                return app, {"Authorization": f"Bearer {token}"}

            first, headers_a = make_app("house")
            second, headers_b = make_app("office")
            async def send(app, payload, credentials):
                body = json.dumps(payload).encode()
                scope = {"type": "http", "method": "POST", "path": "/v1/evaluations", "query_string": b"",
                         "headers": [(b"content-type", b"application/json"),
                                     (b"authorization", credentials["Authorization"].encode())]}
                response = []

                async def receive():
                    return {"type": "http.request", "body": body}

                async def send_message(message):
                    response.append(message)

                await app(scope, receive, send_message)
                return response[0]["status"], json.loads(response[1]["body"])

            async def check():
                async with first.router.lifespan_context(first), second.router.lifespan_context(second):
                    first.state.service.clock = second.state.service.clock = lambda: NOW
                    document_a = synthetic_cycle(NOW, "same-id", "correct")
                    document_a.update(site_id="house", protection_domain_id="house-grid")
                    document_b = synthetic_cycle(NOW, "same-id", "block")
                    document_b.update(site_id="office", protection_domain_id="office-grid")
                    self.assertEqual(401, (await send(second, document_a, headers_a))[0])
                    self.assertEqual(404, (await send(second, document_a, headers_b))[0])
                    inputs = [(first, document_a, headers_a), (second, document_b, headers_b)] * 16
                    responses = await asyncio.gather(*(send(*item) for item in inputs))
                    self.assertTrue(all(status == 200 for status, _ in responses))
                    results = [result for _, result in responses]
                    for group, site, verdict in [(results[::2], "house", "would_correct"),
                                                  (results[1::2], "office", "would_block")]:
                        self.assertEqual(1, len({item["evaluation_id"] for item in group}))
                        self.assertTrue(all(item["site_id"] == site and item["outcome"] == verdict
                                            and item["dispatch_authorized"] is False for item in group))
                    self.assertNotEqual(results[0]["evaluation_id"], results[1]["evaluation_id"])

            asyncio.run(check())

    def test_failed_journal_write_rolls_back_receipt_and_dispatch_fence(self):
        with TemporaryDirectory() as directory:
            service = FailSafe(config(), Path(directory) / "state.sqlite3", clock=lambda: NOW)
            self.addCleanup(service.journal.close)
            payload = request(synthetic_cycle(NOW, "storage-retry", "pass"))
            record = Journal.record

            def write_then_fail(*args):
                record(*args)
                raise sqlite3.OperationalError("injected write failure")

            with patch.object(Journal, "record", side_effect=write_then_fail):
                with self.assertRaises(sqlite3.OperationalError):
                    service.evaluate(payload)
            with service.journal.transaction() as db:
                self.assertEqual([], service.journal.find(db, payload.cycle_end, payload.cycle_id))
                self.assertEqual((None, None), service.journal.fence(db))
            self.assertTrue(service.evaluate(payload).dispatch_authorized)

    def test_phase_current_can_constrain_a_proposal_that_passes_power_limits(self):
        context, policy = example()
        context["grid_connection"]["phases"][0]["current_limit_a"] = 24
        meter = deepcopy(context["channels"][-1])
        meter.update(channel_id="grid.l1.current")
        meter["meaning"].update(unit="A", quantity="current")
        context["channels"].append(meter)
        policy["observations"].append({"observation_id": "grid.l1.current", "source_id": "meter",
                                       "max_age_ms": 2000, "uncertainty": 0})
        policy["limits"].append({
            "rule_id": "phase-current", "scope": "phase", "phase": "L1", "unit": "A",
            "baseline_kind": "net_meter", "baseline_observation_id": "grid.l1.current",
            "terms": [{"channel_id": action["channel_id"], "factor": 4} for action in policy["actions"]],
        })
        document = synthetic_cycle(NOW, "current", "pass")
        reading = deepcopy(document["observations"][-1])
        reading.update(observation_id="grid.l1.current", unit="A", value=23)
        document["observations"].append(reading)
        settings = compile_configuration(context, policy)
        verdict, actions, _, reasons, *_ = Engine(settings).evaluate(request(document), NOW, None)
        self.assertEqual("corrected", verdict)
        self.assertEqual([1.2, 1], [action.value for action in actions])
        self.assertEqual({"phase-current"}, {reason.rule_id for reason in reasons})

    def test_compiler_rejects_miswired_readings(self):
        with self.subTest("different equipment"):
            context, policy = example()
            policy["actions"][0]["state_observation_id"] = "ev2.power"
            with self.assertRaisesRegex(ValueError, "another equipment"):
                compile_configuration(context, policy)
        with self.subTest("different quantity"):
            context, policy = example()
            context["channels"][1]["meaning"]["quantity"] = "reactive_power"
            with self.assertRaisesRegex(ValueError, "state quantity"):
                compile_configuration(context, policy)
        with self.subTest("reversed meter"):
            context, policy = example()
            context["channels"][-1]["meaning"]["positive_direction"] = "export"
            with self.assertRaisesRegex(ValueError, "positive on import"):
                compile_configuration(context, policy)
        with self.subTest("different meter quantity"):
            context, policy = example()
            context["channels"][-1]["meaning"]["quantity"] = "reactive_power"
            with self.assertRaisesRegex(ValueError, "active-power observation"):
                compile_configuration(context, policy)
