"""Durable state. The broker writes its intent here before it touches a container."""

import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, image TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, opened REAL NOT NULL, closed REAL,
  model INTEGER NOT NULL DEFAULT 0, clock REAL NOT NULL, queued REAL NOT NULL DEFAULT 0,
  cpu REAL NOT NULL DEFAULT 0, peak REAL NOT NULL DEFAULT 0, usage REAL NOT NULL DEFAULT 0,
  oom INTEGER NOT NULL DEFAULT 0, procs INTEGER NOT NULL DEFAULT 0,
  lease TEXT NOT NULL DEFAULT 'idle', since REAL NOT NULL, base REAL NOT NULL DEFAULT 0,
  mem REAL NOT NULL DEFAULT 0, cpus REAL NOT NULL DEFAULT 0, mark REAL NOT NULL DEFAULT 0,
  applied INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), key TEXT NOT NULL, spec TEXT NOT NULL,
  mem REAL, cpus REAL, state TEXT NOT NULL, reason TEXT, run TEXT, cancel INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, started REAL, ended REAL, oom INTEGER, exit INTEGER, output BLOB, truncated INTEGER,
  UNIQUE(task, key));
CREATE TABLE IF NOT EXISTS waits(
  task TEXT NOT NULL, lane TEXT NOT NULL, start REAL NOT NULL, end REAL, outcome TEXT);
CREATE INDEX IF NOT EXISTS open_waits ON waits(task) WHERE end IS NULL;
CREATE INDEX IF NOT EXISTS ended_waits ON waits(end);
"""
VERSION = "1"


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        # A broker crash loses nothing. A host crash may lose the last commits, but it ends every container too.
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        if self.meta("version", VERSION) != VERSION:
            raise ValueError("state directory was written by another version")

    def meta(self, key, value):
        """Return the stored value, keeping the first one ever written."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES(?, ?)", (key, value))
            return self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]

    def all(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def run(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args)

    def set(self, table, key, **values):
        names = ", ".join(f"{name}=?" for name in values)
        self.run(f"UPDATE {table} SET {names} WHERE id=?", *values.values(), key)

    def close(self):
        with self.lock:
            self.db.close()
