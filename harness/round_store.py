"""Transactional round queue. Only the coordinator opens this host-local database."""

from contextlib import closing, contextmanager
import json
import math
import random
import secrets
import sqlite3
import time


class LeaseLost(ValueError):
    """A late worker must not change the outcome of a reassigned task."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS target (singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT, version TEXT);
CREATE TABLE IF NOT EXISTS snapshots (revision TEXT PRIMARY KEY, cases_sha256 TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY, revision TEXT NOT NULL, version TEXT NOT NULL, manifest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    round INTEGER NOT NULL, alias TEXT NOT NULL, task TEXT NOT NULL, position INTEGER NOT NULL,
    host TEXT, cpuset TEXT, token TEXT UNIQUE, expires REAL, result TEXT,
    PRIMARY KEY (round, alias, task)
);
CREATE UNIQUE INDEX IF NOT EXISTS leased_slot ON jobs(host, cpuset) WHERE token IS NOT NULL;
CREATE INDEX IF NOT EXISTS due ON jobs(expires) WHERE expires IS NOT NULL;
CREATE INDEX IF NOT EXISTS available ON jobs(round) WHERE result IS NULL AND token IS NULL;
CREATE TABLE IF NOT EXISTS failures (
    round INTEGER, alias TEXT, task TEXT, host TEXT, cpuset TEXT, ended REAL, reason TEXT
);
"""


class Store:
    def __init__(self, path, *, lease_seconds, seed):
        if type(lease_seconds) not in (int, float) or not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("invalid lease duration")
        if type(seed) not in (int, str):
            raise ValueError("missing round seed")
        self.path, self.lease_seconds, self.seed = path, lease_seconds, seed
        with closing(sqlite3.connect(path)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now = time.time()  # Sample after taking the lock, always on the coordinator.
            db.execute("""INSERT INTO failures SELECT round, alias, task, host, cpuset, ?, 'lease expired'
                          FROM jobs WHERE expires <= ?""", (now, now))
            db.execute("UPDATE jobs SET token=NULL, expires=NULL WHERE expires <= ?", (now,))
            yield db, now

    def activate(self, commit, version):
        """Change the pin allowed to open new rounds. Already issued work retains its pin."""
        with self._transaction() as (db, _):
            db.execute("INSERT OR REPLACE INTO target VALUES(1, ?, ?)", (commit, version))

    def bind(self, commit, digest):
        with self._transaction() as (db, _):
            db.execute("INSERT OR IGNORE INTO snapshots VALUES (?, ?)", (commit, digest))
            if db.execute("SELECT cases_sha256 FROM snapshots WHERE revision=?", (commit,)).fetchone()[0] != digest:
                raise ValueError("workers disagree on frozen cases or references")

    def claim(self, host, cpuset, commit, version, tasks, *, pressure_budget=None):
        tasks = list(tasks)
        if (not tasks or not all(isinstance(item, (list, tuple)) and len(item) == 2 for item in tasks)
                or not all(isinstance(s, str) and s for item in tasks for s in item)
                or len(set(map(tuple, tasks))) != len(tasks)
                or not all(isinstance(s, str) and s for s in (host, cpuset, commit, version))):
            raise ValueError("invalid round plan or worker")
        tasks = sorted(map(tuple, tasks))
        manifest = json.dumps(dict(seed=self.seed, lease_seconds=self.lease_seconds, tasks=tasks))
        with self._transaction() as (db, now):
            if db.execute("SELECT 1 FROM jobs WHERE host=? AND cpuset=? AND token IS NOT NULL",
                          (host, cpuset)).fetchone():
                return None
            known = db.execute("SELECT manifest FROM rounds WHERE revision=? AND version=? LIMIT 1",
                               (commit, version)).fetchone()
            if known and known["manifest"] != manifest:
                raise ValueError("round plan changed for the same pin")
            # Exhaustion follows the host, even after reconnect. Other hosts may recover the task.
            job = db.execute("""SELECT round, alias, task FROM jobs JOIN rounds ON round=id
                                WHERE revision=? AND version=? AND result IS NULL AND token IS NULL
                                AND (? IS NULL OR (SELECT count(*) FROM failures f WHERE f.round=jobs.round
                                    AND f.alias=jobs.alias AND f.task=jobs.task AND f.host=?
                                    AND f.reason='host_memory_pressure') <= ?)
                                ORDER BY round, host IS NULL, position LIMIT 1""",
                             (commit, version, pressure_budget, host, pressure_budget)).fetchone()
            if job:
                number, alias, case = job
            else:
                target = db.execute("SELECT revision, version FROM target").fetchone()
                if target and tuple(target) != (commit, version):
                    return None
                last = db.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT 1").fetchone()
                if last and (last["revision"], last["version"]) != (commit, version):
                    # Only an unseen pin may take over, and only after all slots were issued.
                    if known or db.execute("SELECT 1 FROM jobs WHERE round=? AND host IS NULL",
                                           (last["id"],)).fetchone():
                        return None
                number = db.execute("INSERT INTO rounds(revision, version, manifest) VALUES (?, ?, ?)",
                                    (commit, version, manifest)).lastrowid
                random.Random(json.dumps([self.seed, number])).shuffle(tasks)
                db.executemany("INSERT INTO jobs(round, alias, task, position) VALUES (?, ?, ?, ?)",
                               ((number, a, c, i) for i, (a, c) in enumerate(tasks)))
                alias, case = tasks[0]
            token, expires = secrets.token_hex(), now + self.lease_seconds
            db.execute("""UPDATE jobs SET host=?, cpuset=?, token=?, expires=?
                          WHERE round=? AND alias=? AND task=?""", (host, cpuset, token, expires, number, alias, case))
            return dict(round=number, alias=alias, case=case, commit=commit, version=version,
                        token=token, expires=expires, host=host, cpuset=cpuset)

    @staticmethod
    def _lease(db, token):
        job = db.execute("""SELECT round, alias, task AS "case", revision AS "commit", version, host, cpuset
                            FROM jobs JOIN rounds ON round=id WHERE token=?""", (token,)).fetchone()
        if not job:
            raise LeaseLost("unknown or expired round lease")
        return dict(job)

    def renew(self, token):
        with self._transaction() as (db, now):
            self._lease(db, token)
            expires = now + self.lease_seconds
            db.execute("UPDATE jobs SET expires=? WHERE token=?", (expires, token))
            return expires

    def fail(self, token, reason):
        with self._transaction() as (db, now):
            self._lease(db, token)
            db.execute("""INSERT INTO failures SELECT round, alias, task, host, cpuset, ?, ?
                          FROM jobs WHERE token=?""", (now, reason, token))
            db.execute("UPDATE jobs SET token=NULL, expires=NULL WHERE token=?", (token,))

    def complete(self, token, row):
        with self._transaction() as (db, _):
            job = self._lease(db, token)
            if (not isinstance(row, dict) or row.get("state") != "verified" or not {"case", "host", "version"} <= row.keys()
                    or any(row[k] != v for k, v in job.items() if k in row)):
                raise ValueError("audit row does not match lease")
            data = json.dumps({**row, **job}, allow_nan=False)
            db.execute("UPDATE jobs SET result=?, token=NULL, expires=NULL WHERE token=?", (data, token))

    @staticmethod
    def _summary(db, round_id):
        row = db.execute("""SELECT round, revision AS "commit", version, count(*) planned,
                            count(result) verified, count(token) active,
                            count(*)-count(result)-count(token) pending
                            FROM jobs JOIN rounds ON round=id WHERE round=? GROUP BY round""", (round_id,)).fetchone()
        if not row:
            raise ValueError("unknown round")
        return dict(row)

    def summary(self, round_id):
        with self._transaction() as (db, _):
            return self._summary(db, round_id)

    def pending(self):
        with self._transaction() as (db, _):
            number, = db.execute("SELECT min(round) FROM jobs WHERE token IS NULL AND result IS NULL").fetchone()
            return self._summary(db, number) if number else None

    def results(self, round_id):
        with self._transaction() as (db, _):
            return [json.loads(row[0]) for row in db.execute(
                "SELECT result FROM jobs WHERE round=? AND result IS NOT NULL ORDER BY position", (round_id,))]

    def failures(self, round_id):
        with self._transaction() as (db, _):
            return [dict(row) for row in db.execute(
                'SELECT round, alias, task AS "case", host, cpuset, ended, reason FROM failures WHERE round=?',
                (round_id,))]

    def tasks(self, round_id):
        with self._transaction() as (db, _):
            row = db.execute("SELECT manifest FROM rounds WHERE id=?", (round_id,)).fetchone()
            if not row:
                raise ValueError("unknown round")
            return [tuple(task) for task in json.loads(row[0])["tasks"]]
