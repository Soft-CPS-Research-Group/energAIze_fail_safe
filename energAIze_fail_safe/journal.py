from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
import sqlite3
from threading import Lock

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ONE_US = timedelta(microseconds=1)
RETENTION = timedelta(hours=24)


def instant_us(value):
    return (value - EPOCH) // ONE_US


class Journal:
    def __init__(self, path, domain):
        self.path = Path(path)
        self.lock = self.path.with_suffix(self.path.suffix + ".lock").open("a")
        self.connection = None
        self.mutex = Lock()
        try:
            flock(self.lock, LOCK_EX | LOCK_NB)
            self.connection = sqlite3.connect(self.path, timeout=0.2, check_same_thread=False)
            self.connection.execute("PRAGMA journal_mode = WAL")
            self.connection.execute("PRAGMA synchronous = FULL")
            self._initialize(domain)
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
        finally:
            self.mutex.release()

    def ready(self):
        with self.transaction() as db:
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
