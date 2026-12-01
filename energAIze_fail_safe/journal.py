from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
import json
import sqlite3
from threading import Lock

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ONE_US = timedelta(microseconds=1)
RETENTION = timedelta(hours=24)


def instant_us(value):
    return (value - EPOCH) // ONE_US


class Journal:
    def __init__(self, path, domain, *, require_commissioned=False):
        self.path = Path(path)
        self.lock = self.path.with_suffix(self.path.suffix + ".lock").open("a")
        self.connection = None
        self.mutex = Lock()
        self.storage_degraded = False
        try:
            flock(self.lock, LOCK_EX | LOCK_NB)
            if require_commissioned and not self.path.is_file():
                raise ValueError("Enforcement requires a previously commissioned state volume")
            self.connection = sqlite3.connect(self.path, timeout=0.2, check_same_thread=False)
            self.connection.execute("PRAGMA journal_mode = WAL")
            self.connection.execute("PRAGMA synchronous = FULL")
            self._initialize(domain)
            if require_commissioned:
                with self.transaction() as db:
                    if not db.execute("SELECT commissioned FROM supervision_state").fetchone()[0]:
                        raise ValueError("Enforcement requires a previously commissioned state volume")
        except BaseException:
            self.close()
            raise

    def _initialize(self, domain):
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS domain (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                identity TEXT NOT NULL,
                latest_cycle INTEGER,
                settling_until INTEGER
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                cycle_end INTEGER PRIMARY KEY,
                cycle_id TEXT NOT NULL UNIQUE,
                request_digest TEXT NOT NULL,
                result TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS configurations (
                context_revision TEXT NOT NULL,
                rules_revision TEXT NOT NULL,
                config_digest TEXT NOT NULL,
                PRIMARY KEY (context_revision, rules_revision)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS supervision_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                commissioned INTEGER NOT NULL DEFAULT 0,
                shadow_settling INTEGER
            )""")
            db.execute("INSERT OR IGNORE INTO supervision_state(singleton) VALUES (1)")
            db.execute("CREATE TABLE IF NOT EXISTS readiness_probe (payload BLOB NOT NULL)")
            db.execute("INSERT OR IGNORE INTO domain VALUES (1, ?, NULL, NULL)", (domain,))
            if db.execute("SELECT identity FROM domain").fetchone()[0] != domain:
                raise ValueError("State belongs to another protection domain")

    def register_configuration(self, context, rules, digest):
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO configurations VALUES (?, ?, ?)", (context, rules, digest))
            stored = db.execute(
                "SELECT config_digest FROM configurations WHERE context_revision = ? AND rules_revision = ?",
                (context, rules),
            ).fetchone()[0]
            if stored != digest:
                raise ValueError("Configuration content changed without a corresponding revision change")

    def close(self):
        with self.mutex:
            if self.connection is not None:
                self.connection.close()
                self.connection = None
            self.lock.close()

    @contextmanager
    def transaction(self):
        if not self.mutex.acquire(timeout=0.2):
            raise sqlite3.OperationalError("Protection domain state is busy")
        try:
            with self.connection as db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.Error:
            self.storage_degraded = True
            raise
        finally:
            self.mutex.release()

    def ready(self):
        with self.transaction() as db:
            if self.storage_degraded:
                # A SELECT or BEGIN IMMEDIATE can succeed while the next receipt cannot grow.
                db.execute("INSERT INTO readiness_probe VALUES (zeroblob(131072))")
                db.execute("DELETE FROM readiness_probe")
                self.storage_degraded = False
            return db.execute("SELECT identity FROM domain").fetchone() is not None

    @staticmethod
    def find(db, cycle_end, cycle_id):
        return db.execute(
            "SELECT request_digest, result FROM receipts WHERE cycle_end = ? OR cycle_id = ?",
            (instant_us(cycle_end), cycle_id),
        ).fetchall()

    @staticmethod
    def fence(db):
        latest, settling = db.execute("SELECT latest_cycle, settling_until FROM domain").fetchone()
        return latest, EPOCH + settling * ONE_US if settling is not None else None

    @staticmethod
    def shadow_fence(db, physical):
        micros = db.execute("SELECT shadow_settling FROM supervision_state").fetchone()[0]
        if micros is None:
            return physical
        shadow = EPOCH + micros * ONE_US
        return max(physical, shadow) if physical else shadow

    @staticmethod
    def reserve_shadow(db, settling):
        db.execute("UPDATE supervision_state SET shadow_settling=?", (instant_us(settling),))

    @staticmethod
    def record(db, request, digest, result, settling, now):
        cycle_end = instant_us(request.cycle_end)
        db.execute("DELETE FROM receipts WHERE cycle_end < ?", (instant_us(now - RETENTION),))
        db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (
            cycle_end, request.cycle_id, digest, result.model_dump_json(),
        ))
        db.execute(
            "UPDATE domain SET latest_cycle = ?, settling_until = COALESCE(?, settling_until)",
            (cycle_end, instant_us(settling) if settling is not None else None),
        )


def commission_state(path, site_id, protection_domain_id):
    """Mark a quiesced, exclusively owned volume as approved for enforcement."""
    journal = Journal(path, json.dumps([site_id, protection_domain_id]))
    try:
        with journal.transaction() as db:
            db.execute("UPDATE supervision_state SET commissioned=1 WHERE singleton=1")
    finally:
        journal.close()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=commission_state.__doc__)
    parser.add_argument("path")
    parser.add_argument("site_id")
    parser.add_argument("protection_domain_id")
    commission_state(**vars(parser.parse_args()))
