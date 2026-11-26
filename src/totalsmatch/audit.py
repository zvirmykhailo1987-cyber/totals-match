# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The append-only audit log: every answer, undo and upload, each entry hashed over the one before.

The decisions are not stored anywhere else; they are read off the log. SQLite triggers refuse UPDATE,
DELETE, and an INSERT that is not the next entry (which is what INSERT OR REPLACE would be). ``verify``
finds an entry that was changed, removed from the middle or inserted; ``problem`` also compares with the
last hash the pipeline kept in the warehouse, so it finds a log that was cut off or rewritten whole. A log
with a problem decides nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch.engine import Decision
from totalsmatch.ledger import Alloc, Candidate, Component

GENESIS = "0" * 64


@dataclass(frozen=True)
class Entry:
    seq: int
    at: str
    who: str
    action: str
    payload: dict[str, Any]
    prev: str
    hash: str


def _hash(seq: int, at: str, who: str, action: str, payload: str, prev: str) -> str:
    return hashlib.sha256("\x1f".join([str(seq), at, who, action, payload, prev]).encode()).hexdigest()


class LogBroken(RuntimeError):
    """The log does not verify: its decisions are not applied and nothing is added to it."""


def allocs_to(parts: Iterable[Alloc]) -> list[list[str]]:
    return [[a.item, f"{a.amount:f}", f"{a.base:f}"] for a in parts]


def allocs_from(parts: list[list[str]]) -> tuple[Alloc, ...]:
    return tuple(Alloc(str(i), Decimal(a), Decimal(b)) for i, a, b in parts)


class AuditLog:
    def __init__(self, path: Path | None = None, clock: Callable[[], datetime] | None = None) -> None:
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path) if path else ":memory:", check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.db.execute("PRAGMA busy_timeout=5000")
        if path is not None:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS log (seq INTEGER PRIMARY KEY, at TEXT NOT NULL, who TEXT NOT NULL, action TEXT NOT NULL,
              payload TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log
              BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log
              BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS log_next_only BEFORE INSERT ON log
              WHEN NEW.seq <> (SELECT coalesce(max(seq), 0) + 1 FROM log)
              BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
            """
        )

    def append(self, who: str, action: str, payload: dict[str, Any]) -> Entry:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        at = self.clock().isoformat(timespec="seconds")
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")  # two processes may share the file
            try:
                row = self.db.execute("SELECT seq, hash FROM log ORDER BY seq DESC LIMIT 1").fetchone()
                seq, prev = (row[0] + 1, row[1]) if row else (1, GENESIS)
                h = _hash(seq, at, who, action, body, prev)
                self.db.execute("INSERT INTO log VALUES (?, ?, ?, ?, ?, ?, ?)", (seq, at, who, action, body, prev, h))
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
        return Entry(seq, at, who, action, payload, prev, h)

    def _rows(self) -> list[tuple[Any, ...]]:
        with self.lock:
            return list(self.db.execute("SELECT seq, at, who, action, payload, prev, hash FROM log ORDER BY seq").fetchall())

    def entries(self) -> list[Entry]:
        return [Entry(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5], r[6]) for r in self._rows()]

    def verify(self) -> tuple[bool, str]:
        """(True, last hash), or (False, what is wrong)."""
        prev = GENESIS
        for n, (seq, at, who, action, payload, p, h) in enumerate(self._rows(), 1):
            if seq != n:
                return False, f"entry {n} is missing"
            if p != prev or h != _hash(seq, at, who, action, payload, p):
                return False, f"entry {n} does not fit the chain"
            prev = h
        return True, prev

    def head(self) -> tuple[int, str]:
        """(number, hash) of the last entry: changes whenever the log does."""
        with self.lock:
            row = self.db.execute("SELECT seq, hash FROM log ORDER BY seq DESC LIMIT 1").fetchone()
        return (int(row[0]), str(row[1])) if row else (0, GENESIS)

    def problem(self, kept: str = "") -> str:
        """What is wrong with the log, or an empty text. ``kept``: the last hash somebody kept elsewhere."""
        ok, told = self.verify()
        if not ok:
            return told
        if kept and kept != GENESIS and kept not in {r[6] for r in self._rows()}:
            return f"the entry {kept[:16]} that the last run saw is not in it: cut off, or another log"
        return ""

    def close(self) -> None:
        self.db.close()

    # ── decisions, read off the log ──────────────────────────────────────────────────────────────

    def live(self) -> dict[int, Decision]:
        """Entry number -> decision in force. One answer per item: a new one replaces the old one."""
        out: dict[int, Decision] = {}
        slot: dict[tuple[str, str], int] = {}
        for e in self.entries():
            d = e.payload
            if e.action == "revoke":
                out.pop(d["seq"], None)
                continue
            if e.action not in ("choose", "leave", "undo"):
                continue
            place = (d["leg"], d["pivot"] if e.action != "undo" else f"match:{d['key']}")
            out.pop(slot.get(place, -1), None)
            slot[place] = e.seq
            cand = candidate_from(d["candidate"]) if d.get("candidate") else None
            state = (Decimal(d["state"][0]), Decimal(d["state"][1])) if d.get("state") else None
            items = tuple(d.get("items", ()))
            out[e.seq] = Decision(
                e.action, d["leg"], d["key"], d.get("pivot", ""), cand, e.who, d.get("reason", ""), items, state
            )
        return out

    def decisions(self, kept: str = "") -> list[Decision]:
        """The decisions in force. Raises when the log does not verify: a changed entry must not move money."""
        if told := self.problem(kept):
            raise LogBroken(f"the audit log is broken: {told}")
        return list(self.live().values())


def candidate_to(c: Candidate) -> dict[str, Any]:
    def side(pairs: tuple[tuple[str, Decimal | None], ...]) -> list[list[str | None]]:
        return [[i, None if a is None else f"{a:f}"] for i, a in pairs]

    return {
        "kind": c.kind,
        "left": side(c.left),
        "right": side(c.right),
        "components": [[x.kind, f"{x.base:f}", f"{x.amount:f}", x.currency] for x in c.components],
        "why": list(c.why),
        "about": list(c.about),
        "takes": allocs_to(c.takes),
    }


def candidate_from(d: dict[str, Any]) -> Candidate:
    def side(pairs: list[list[Any]]) -> tuple[tuple[str, Decimal | None], ...]:
        return tuple((str(i), None if a is None else Decimal(a)) for i, a in pairs)

    comps = tuple(Component(k, Decimal(b), Decimal(a), cur) for k, b, a, cur in d["components"])
    takes = allocs_from(d.get("takes", []))
    return Candidate(d["kind"], side(d["left"]), side(d["right"]), comps, tuple(d["why"]), tuple(d["about"]), takes)
