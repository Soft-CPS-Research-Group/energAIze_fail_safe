import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from energAIze_fail_safe.authority import standalone_deadline
from energAIze_fail_safe.journal import Journal, commission_state
from energAIze_fail_safe.service import FailSafe, Rejected
from examples.probe import synthetic_cycle
from test_fail_safe import config, NOW, request


class RuntimeAuthorityTests(TestCase):
    def test_reused_identifiers_after_retention_create_a_distinct_event(self):
        service = FailSafe(config("observe"), self.path, clock=lambda: self.now)
        self.addCleanup(service.journal.close)

        def evaluate(sequence):
            return service.evaluate(request(synthetic_cycle(self.now, sequence, "correct")))

        first = evaluate("reused")
        self.now += timedelta(days=2)
        evaluate("prune")
        self.now += timedelta(seconds=1)
        later = evaluate("reused")
        self.assertNotEqual(first.evaluation_id, later.evaluation_id)
        self.assertNotEqual(first.event.event_id, later.event.event_id)
        self.assertEqual(later.evaluation_id, evaluate("reused").evaluation_id)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state"
        self.now = NOW
        self.until = NOW + timedelta(seconds=1)
        self.configuration = config()

    def commission(self):
        commission_state(self.path, self.configuration.site_id, self.configuration.protection_domain_id)

    def start(self):
        service = FailSafe(self.configuration, self.path, clock=lambda: self.now,
                           authorization_deadline=lambda: self.until)
        self.addCleanup(service.journal.close)
        return service

    def cycle(self, index):
        return request(synthetic_cycle(self.now, index, "pass"))

    def test_requires_explicit_state_commissioning_including_after_disk_loss(self):
        with self.assertRaisesRegex(ValueError, "commissioned"):
            self.start()
        self.assertFalse(self.path.exists())
        self.configuration = config("observe")
        observed = self.start()
        observed.journal.close()
        self.configuration = config()
        with self.assertRaisesRegex(ValueError, "commissioned"):
            self.start()
        self.commission()
        service = self.start()
        self.assertTrue(service.evaluate(self.cycle(1)).dispatch_authorized)
        service.journal.close()
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "commissioned"):
            self.start()

    def test_prior_receipt_cannot_reopen_superseded_cycle(self):
        self.commission()
        service = self.start()
        previous = self.cycle(1)
        service.evaluate(previous)
        self.now += timedelta(milliseconds=10)
        self.assertEqual(service.evaluate(self.cycle(2)).outcome, "blocked")
        with self.assertRaisesRegex(Rejected, "cycle_superseded"):
            service.evaluate(previous)

    def test_deadline_clamps_fresh_and_cached_verdict(self):
        self.commission()
        service = self.start()
        payload = self.cycle(1)
        self.until = self.now + timedelta(milliseconds=200)
        self.assertEqual(service.evaluate(payload).valid_until, self.until)
        self.until = self.now + timedelta(milliseconds=100)
        self.assertEqual(service.evaluate(payload).valid_until, self.until)
        self.until = None
        with self.assertRaisesRegex(Rejected, "lease_unavailable"):
            service.evaluate(payload)
        with self.assertRaisesRegex(Rejected, "lease_unavailable"):
            service.ready()

    def test_revocation_during_storage_commit_withholds_response(self):
        self.commission()
        service = self.start()
        record = Journal.record

        def revoke(*args):
            record(*args)
            self.until = None

        with patch.object(Journal, "record", side_effect=revoke):
            with self.assertRaisesRegex(Rejected, "lease_unavailable"):
                service.evaluate(self.cycle(1))

    def test_exhausted_store_is_unready_until_a_durable_write_can_succeed(self):
        self.configuration = config("observe")
        service = self.start()
        db = service.journal.connection
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={pages}")
        with self.assertRaises(sqlite3.OperationalError):
            for i in range(40):
                self.now += timedelta(seconds=15)
                service.evaluate(self.cycle(i))
        with self.assertRaises(sqlite3.OperationalError):
            service.ready()
        db.execute("PRAGMA max_page_count=10000")
        self.assertTrue(service.ready())
        self.now += timedelta(seconds=15)
        self.assertEqual(service.evaluate(self.cycle(99)).outcome, "passed")

    def test_shadow_timing_fence_survives_restart_and_never_reserves_physical_authority(self):
        self.configuration = config("observe").model_copy(update={"observe_settling": True})
        self.commission()
        service = self.start()
        first = service.evaluate(self.cycle(1))
        self.assertTrue(first.verified)
        self.assertFalse(first.dispatch_authorized)
        service.journal.close()
        self.now += timedelta(milliseconds=10)
        service = self.start()
        second = service.evaluate(self.cycle(2))
        self.assertEqual(second.outcome, "would_block")
        self.assertEqual(second.reasons[0].code, "previous_dispatch_settling")
        self.assertIsNone(service.journal.fence(service.journal.connection)[1])

    def test_standalone_lease_is_bounded_and_revision_scoped(self):
        lease = self.path.with_name("lease.json")
        current = datetime.now(timezone.utc)
        self.assertIsNone(standalone_deadline(lease, self.configuration))
        data = self.configuration.model_dump(include={"site_id", "protection_domain_id", "rules_revision", "context_revision"})
        until = current + timedelta(seconds=60)
        data.update(issued_at=current.isoformat(), valid_until=until.isoformat())
        lease.write_text(json.dumps(data))
        self.assertEqual(standalone_deadline(lease, self.configuration), until)
        for key, invalid in (("site_id", "other"), ("rules_revision", "other"),
                             ("valid_until", (current + timedelta(seconds=121)).isoformat()),
                             ("issued_at", (current + timedelta(seconds=10)).isoformat())):
            lease.write_text(json.dumps({**data, key: invalid}))
            self.assertIsNone(standalone_deadline(lease, self.configuration))
