"""Seeded replay and durable, evidence-bound human review records."""
from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import uuid
from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from analysis_report import review_notes
from tradeguard import ENGINE, Event, compare, replay, workload

MODES = ("clean", "duplicate-fill", "slow")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def stress_workload(orders, seed):
    """Interleave independent order streams without changing their causal order."""
    if not 1 <= orders <= 1000:
        raise ValueError("orders must be between 1 and 1000")
    rng = random.Random(seed)
    streams = defaultdict(deque)
    for event in workload(orders):
        streams[event.order_id].append(event)
    # Malformed lifecycle events and conflicting retransmissions are intentional.
    streams["UNKNOWN"].append(Event("X0", "UNKNOWN", "FILL", 1))
    streams["EDGE"].extend([
        Event("X1", "EDGE", "NEW", 10), Event("X2", "EDGE", "FILL", 1),
        Event("X3", "EDGE", "ACK"), Event("X4", "EDGE", "FILL", 4),
        Event("X4", "EDGE", "FILL", 5), Event("X5", "EDGE", "FILL", 7),
        Event("X6", "EDGE", "CANCEL_REQUEST"), Event("X7", "EDGE", "FILL", 6),
        Event("X8", "EDGE", "CANCEL_ACK"),
    ])
    active = list(streams)
    events = []
    while active:
        index = rng.randrange(len(active))
        order = active[index]
        events.append(streams[order].popleft())
        if not streams[order]:
            active[index] = active[-1]
            active.pop()
    return events


def evaluate(mode, orders, seed, model=None):
    if mode not in MODES:
        raise ValueError("Unknown candidate")
    events = stress_workload(orders, seed)
    source_hash = hashlib.sha256(ENGINE.read_bytes()).hexdigest()
    report = compare(replay(events, "clean"), replay(events, mode), mode)
    report["identity"] = {
        "engine_source_sha256": source_hash,
        "baseline_mode": "clean",
        "candidate_mode": mode,
        "workload_sha256": digest([asdict(event) for event in events]),
        "seed": seed,
        "orders": orders,
        "workload_version": 1,
    }
    return report, review_notes(report, model)


def now():
    return datetime.now(timezone.utc).isoformat()


class ReleaseStore:
    def __init__(self, path):
        self.path = Path(path)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS releases (
                id TEXT PRIMARY KEY, created TEXT NOT NULL, report TEXT NOT NULL,
                report_hash TEXT NOT NULL, notes TEXT NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reviews (
                release_id TEXT PRIMARY KEY REFERENCES releases(id),
                reviewer TEXT NOT NULL, reason TEXT NOT NULL,
                decision TEXT NOT NULL, created TEXT NOT NULL, report_hash TEXT NOT NULL
            );
            """)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def save(self, report, notes):
        release_id = uuid.uuid4().hex
        state = report["decision"]
        with self.connect() as db:
            db.execute("INSERT INTO releases VALUES (?, ?, ?, ?, ?, ?)",
                       (release_id, now(), json.dumps(report), digest(report), json.dumps(notes), state))
        return release_id

    def get(self, release_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM releases WHERE id=?", (release_id,)).fetchone()
            if row is None:
                raise KeyError(release_id)
            result = dict(row)
            result["report"] = json.loads(result["report"])
            result["notes"] = json.loads(result["notes"])
            if digest(result["report"]) != result["report_hash"]:
                raise ValueError("Stored evidence hash mismatch")
            review = db.execute("SELECT * FROM reviews WHERE release_id=?", (release_id,)).fetchone()
            result["review"] = dict(review) if review else None
            return result

    def list(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, created, state, report_hash FROM releases ORDER BY created DESC LIMIT 100")]

    def review(self, release_id, reviewer, reason, decision, report_hash):
        reviewer, reason = reviewer.strip(), reason.strip()
        if decision not in ("APPROVED", "REJECTED") or not reviewer or not reason:
            raise ValueError("Reviewer, reason and valid decision required")
        if len(reviewer) > 100 or len(reason) > 2000:
            raise ValueError("Review fields too long")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM releases WHERE id=?", (release_id,)).fetchone()
            if row is None:
                raise KeyError(release_id)
            report = json.loads(row["report"])
            if row["report_hash"] != report_hash or digest(report) != report_hash:
                raise ValueError("Evidence hash mismatch")
            if row["state"] != "REVIEW_REQUIRED" or report["decision"] != "REVIEW_REQUIRED" or not all(report["gates"].values()):
                raise ValueError("Release is blocked or already reviewed")
            db.execute("INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?)",
                       (release_id, reviewer, reason, decision, now(), report_hash))
            db.execute("UPDATE releases SET state=? WHERE id=?", (decision, release_id))
