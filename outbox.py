"""Bounded, durable FIFO for samples acknowledged by one Zabbix destination."""
from contextlib import contextmanager, closing
import fcntl
import json
from pathlib import Path
import sqlite3

MAX_WIRE_BYTES = 4096
MAX_PAGES = 2048


class SampleRejected(RuntimeError):
    """The new sample was rejected. Existing unconfirmed rows remain intact."""


@contextmanager
def open_outbox(path, destination, capacity):
    path = Path(path)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"outbox already in use: {path}") from exc
        with closing(sqlite3.connect(path, timeout=3)) as db:
            yield Outbox(db, destination, capacity)


class Outbox:
    def __init__(self, db, destination, capacity):
        self.db = db
        self.capacity = capacity
        db.execute(f"PRAGMA max_page_count = {MAX_PAGES}")
        db.execute("PRAGMA synchronous = FULL")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS samples (clock_ns INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS state "
                       "(singleton INTEGER PRIMARY KEY CHECK (singleton=1), "
                       "destination TEXT NOT NULL, latest_clock_ns INTEGER NOT NULL)")
            destination = json.dumps(destination)
            db.execute("INSERT OR IGNORE INTO state VALUES (1, ?, 0)", (destination,))
            known, = db.execute("SELECT destination FROM state WHERE singleton=1").fetchone()
            if known != destination:
                raise RuntimeError("outbox destination does not match server, port and host")

    def __len__(self):
        return self.db.execute("SELECT count(*) FROM samples").fetchone()[0]

    def put(self, clock_ns, payload):
        if len(payload.encode("utf-8")) > MAX_WIRE_BYTES:
            raise SampleRejected("sample exceeds the local size limit")
        with self.db:
            last, = self.db.execute("SELECT latest_clock_ns FROM state WHERE singleton=1").fetchone()
            if clock_ns <= last:
                raise SampleRejected("sample clock is not newer than the last stored clock")
            if len(self) >= self.capacity:
                raise SampleRejected(f"outbox full ({self.capacity}); new sample dropped")
            self.db.execute("INSERT INTO samples VALUES (?, ?)", (clock_ns, payload))
            self.db.execute("UPDATE state SET latest_clock_ns=? WHERE singleton=1", (clock_ns,))

    def oldest(self, limit):
        return self.db.execute("SELECT clock_ns, payload FROM samples ORDER BY clock_ns LIMIT ?", (limit,)).fetchall()

    def acknowledge(self, rows):
        with self.db:
            self.db.executemany("DELETE FROM samples WHERE clock_ns=?", ((clock,) for clock, _ in rows))


def timestamped_batch(rows):
    for clock_ns, payload in rows:
        seconds, ns = divmod(clock_ns, 1_000_000_000)
        for line in payload.splitlines():
            host, key, value = line.split()
            yield f"{host} {key} {seconds} {ns} {value}\n"
