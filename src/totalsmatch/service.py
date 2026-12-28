# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One set of books: the rows, what people answered, and the result of both. The console, the MCP server,
the CLI and the pipeline all work through this, so they cannot show different numbers."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch import alerts as alerts_
from totalsmatch.audit import AuditLog, LogBroken, candidate_to
from totalsmatch.cash import reconcile
from totalsmatch.engine import Core, Result, comp
from totalsmatch.ledger import CASH, CONFIRMED, LEGS, PAYOUTS, SALES, Ask, Candidate, Component, Item, Leg, Match, TieError
from totalsmatch.load import reject_id
from totalsmatch.money import ZERO, show, total
from totalsmatch.sources import SOURCES, Parsed, file_hash, natural_keys, parse_csv, row_hash, tidy
from totalsmatch.world import Rows, Settings, World, build, excluded_totals, with_keys

MAX_PICKED = 12  # documents a person can put against one line by hand
MAX_STAGED = 4  # files looked at and not written yet, per set of books


class Refused(ValueError):
    """The change is not possible; the message is for the person."""


@dataclass
class Upload:
    """Rows a person added, and the log entry that says so (0 until it is written)."""

    source: str
    rows: dict[str, dict[str, str]]
    seq: int = 0
    origin: str = ""
    fixed: list[dict[str, Any]] = field(default_factory=list)  # rows unread before that this file brought readable


@dataclass(frozen=True)
class Way:
    """One way a person can book a line against documents they picked themselves."""

    code: str  # exact | part | charge | discount | write_off | overpaid
    kind: str  # the kind of match it becomes
    title: str
    says: str
    needs_reason: bool = False


@dataclass(frozen=True)
class Pairing:
    """A line, the documents a person put against it, and what can be done with the difference."""

    left: tuple[str, ...]
    right: tuple[str, ...]
    line_sum: Decimal  # what is left of the line
    docs_sum: Decimal  # what is left of the picked documents
    currency: str
    ways: tuple[Way, ...]
    problem: str = ""  # why nothing can be recorded, in words for the person

    @property
    def gap(self) -> Decimal:
        return self.docs_sum - self.line_sum


@dataclass(frozen=True)
class Step:
    label: str
    amount: Decimal
    kind: str  # total | part
    note: str = ""


@dataclass(frozen=True)
class Bridge:
    """From sales to the bank in steps that add up."""

    steps: tuple[Step, ...]
    ties: bool


class Books:
    def __init__(
        self,
        rows: Rows,
        settings: Settings,
        log: AuditLog,
        store: Path | None = None,
        loaded: Collection[tuple[str, str]] = (),
        kept: str = "",
        outside: dict[str, Any] | None = None,
    ) -> None:
        """``store``: where uploads are kept (real books); ``loaded``: (name, hash) of files the warehouse already has;
        ``kept``: the last audit hash the pipeline saw; ``outside``: what could not be loaded at all."""
        self.store, self.kept = store, kept
        self.loaded = frozenset(loaded)
        given = outside or {"refused": [], "rejected": []}
        self.outside: dict[str, Any] = {k: list(v) for k, v in given.items()}
        self.log_problem = ""
        self.base_rows = {k: list(v) for k, v in rows.items()}
        self.settings = settings
        self.log = log
        self.lock = threading.RLock()
        self.uploads: list[Upload] = []
        self.staged: dict[str, tuple[str, str, bytes]] = {}  # looked at, not written: ticket -> (source, name, bytes)
        self._rows: dict[str, list[dict[str, str]]] | None = None
        self._world: World | None = None
        self._result: Result | None = None
        self._alerts: list[alerts_.Alert] | None = None
        self.memo: dict[Any, Any] = {}  # what pages derived from the current result; emptied with it
        self._seen = log.head()
        self._drop_outside({str(e.payload.get("id", "")) for e in log.entries() if e.action == "resolve"})
        if store is not None:
            self._replay(store, loaded)

    # ── reading ──────────────────────────────────────────────────────────────────────────────────

    @property
    def rows(self) -> dict[str, list[dict[str, str]]]:
        with self.lock:
            if self._rows is None:
                out = dict(self.base_rows)
                for up in self.uploads:
                    merged = dict(zip(natural_keys(up.source, out[up.source]), out[up.source], strict=True))
                    merged.update(up.rows)
                    out[up.source] = with_keys(up.source, merged)
                self._rows = out
            return self._rows

    @property
    def world(self) -> World:
        with self.lock:
            if self._world is None:
                self._world = build(self.rows, self.settings)
            return self._world

    @property
    def result(self) -> Result:
        with self.lock:
            if self._result is None:
                try:
                    decisions = self.log.decisions(self.kept)
                    self.log_problem = ""
                except LogBroken as exc:
                    decisions, self.log_problem = [], str(exc)
                self._result = reconcile(self.world, decisions)
            return self._result

    @property
    def alerts(self) -> list[alerts_.Alert]:
        with self.lock:
            if self._alerts is None:
                self._alerts = alerts_.find(self.result)
            return self._alerts

    def refresh(self) -> None:
        """Somebody else may have written to the log (another process, another worker)."""
        with self.lock:
            if (head := self.log.head()) != self._seen:
                self._seen = head
                self.changed()

    def _replay(self, store: Path, loaded: Collection[tuple[str, str]]) -> None:
        gone = self.taken_back()
        for e in self.log.entries():
            name = str(e.payload.get("stored", "")) if e.action == "upload" else ""
            source = str(e.payload.get("source", ""))
            path = store / Path(name).name
            if not name or source not in SOURCES or not path.is_file() or e.seq in gone:
                continue
            data = path.read_bytes()
            if (tidy(path.name), file_hash(source, data)) not in loaded:
                self._merge(source, parse_csv(source, data), str(e.payload.get("file", name)), e.seq)

    def taken_back(self) -> set[int]:
        """Numbers of the log entries somebody took back."""
        return {int(e.payload["seq"]) for e in self.log.entries() if e.action == "revoke"}

    def parked(self) -> dict[tuple[str, str], tuple[int, str, str]]:
        """Lines a person left open: (leg, line) -> (log entry, who, why)."""
        _ = self.result  # says whether the log can be believed
        if self.log_problem:
            return {}

        def read() -> dict[tuple[str, str], tuple[int, str, str]]:
            return {(d.leg, d.pivot): (n, d.who, d.reason) for n, d in self.log.live().items() if d.action == "leave"}

        out: dict[tuple[str, str], tuple[int, str, str]] = self.once("parked", read)
        return out

    def entry_of(self, m: Match) -> int:
        """The log entry behind a match a person confirmed; 0 when a rule made it."""
        if m.status != CONFIRMED:
            return 0
        live = self.log.live().items()
        return next(
            (n for n, d in live if d.action == "choose" and d.leg == m.leg and d.candidate and _is(candidate_to(d.candidate), m)),
            0,
        )

    def _writable(self) -> None:
        self.refresh()
        _ = self.result
        if self.log_problem:
            raise Refused(f"Nothing can be decided now: {self.log_problem}.")

    def changed(self, data: bool = False) -> None:
        self._result = self._alerts = None
        self.memo.clear()
        if data:
            self._rows = self._world = None

    def find_ask(self, key: str) -> Ask:
        for a in self.result.asks:
            if a.key == key:
                return a
        raise Refused("This question is not open any more.")

    def find_match(self, key: str) -> Match:
        for m in self.result.matches:
            if m.key == key:
                return m
        raise Refused("There is no match with this number.")

    # ── changing: every change is an entry in the log ────────────────────────────────────────────

    def answer(self, ask_key: str, choice: str, who: str, reason: str) -> Match | None:
        """``choice`` is a candidate's key, or ``leave``. Returns the match that came of it."""
        with self.lock:
            self._writable()
            ask = self.find_ask(ask_key)
            who, reason = clean(who, 60), clean(reason, 300)
            if not who:
                raise Refused("Say who decides.")
            base = {"leg": ask.leg, "key": ask.key, "pivot": ask.pivot, "reason": reason}
            if choice == "leave":
                if not reason:
                    raise Refused("Say why it stays open.")
                it = self.result.legs[ask.leg].items[ask.pivot]
                self.log.append(who, "leave", {**base, "state": [f"{it.amount:f}", f"{it.base:f}"]})
                self.changed()
                return None
            cand = next((c for c in ask.candidates if c.key == choice), None)
            if cand is None:
                raise Refused("This answer is not one of the offered ones.")
            entry = self.log.append(who, "choose", {**base, "candidate": candidate_to(cand)})
            self.changed()
            if any(d.pivot == ask.pivot and d.leg == ask.leg for d in self.result.stale):
                self.log.append(who, "revoke", {"seq": entry.seq, "reason": "could not be applied"})
                self.changed()
                raise Refused("This answer cannot be applied any more: something it needs was used elsewhere.")
            mine = self.result.legs[ask.leg].by_item.get(ask.pivot, [])
            return next((m for m in mine if m.status == CONFIRMED and _is(candidate_to(cand), m)), None)

    def pairing(self, leg: str, pivot: str, docs: Collection[str]) -> Pairing:
        """What a person may do with a line and the documents they picked for it. Decides nothing."""
        lg = self.result.legs[leg]
        return pairing(lg, pivot, tuple(dict.fromkeys(docs)))

    def pair(self, leg: str, pivot: str, docs: Collection[str], how: str, who: str, reason: str) -> Match | None:
        """A person's own match: the line against documents no rule offered. Written to the log like any answer, and
        it has to tie like any match. The rules are not asked and not changed."""
        with self.lock:
            self._writable()
            if leg not in LEGS or pivot not in self.result.legs[leg].items:
                raise Refused("There is no line with this number.")
            lg = self.result.legs[leg]
            who, reason = clean(who, 60), clean(reason, 300)
            if not who:
                raise Refused("Say who decides.")
            p = pairing(lg, pivot, tuple(dict.fromkeys(docs)))
            if p.problem:
                raise Refused(p.problem)
            way = next((w for w in p.ways if w.code == how), None)
            if way is None:
                raise Refused("Choose what the difference is.")
            if way.needs_reason and not reason:
                raise Refused("Say why: with this answer the difference is closed for good.")
            cand = _candidate(lg, p, way)
            key = Ask(leg, pivot, "", "", ()).key
            prior = [d for d in self.log.live().values() if not (d.leg == leg and d.pivot == pivot and d.action != "undo")]
            fresh = Core(self.world, prior)
            fresh.apply_decisions()
            try:
                cand = fresh.legs[leg].offered(cand)
            except TieError as exc:
                raise Refused(f"This does not add up, so it was not recorded ({exc}).") from None
            payload = {"leg": leg, "key": key, "pivot": pivot, "reason": reason, "candidate": candidate_to(cand), "own": True}
            entry = self.log.append(who, "choose", payload)
            self.changed()
            if any(d.pivot == pivot and d.leg == leg for d in self.result.stale):
                self.log.append(who, "revoke", {"seq": entry.seq, "reason": "could not be applied"})
                self.changed()
                raise Refused("This cannot be applied: something it needs was used elsewhere.")
            mine = self.result.legs[leg].by_item.get(pivot, [])
            return next((m for m in mine if m.status == CONFIRMED and _is(candidate_to(cand), m)), None)

    def undo(self, match_key: str, who: str, reason: str) -> None:
        """An automatic match becomes a question; a person's answer is taken back."""
        with self.lock:
            self._writable()
            m = self.find_match(match_key)
            who, reason = clean(who, 60), clean(reason, 300)
            if not who or not reason:
                raise Refused("Say who undoes it and why.")
            if m.status != CONFIRMED:
                self.log.append(
                    who, "undo", {"leg": m.leg, "key": m.key, "kind": m.kind, "items": list(m.items), "reason": reason}
                )
                self.changed()
                return
            for seq, d in self.log.live().items():
                if d.action == "choose" and d.leg == m.leg and d.candidate and _is(candidate_to(d.candidate), m):
                    self.log.append(who, "revoke", {"seq": seq, "reason": reason})
                    self.changed()
                    return
            raise Refused("The answer behind this match was not found in the log.")

    def revoke(self, seq: int, who: str, reason: str) -> None:
        with self.lock:
            self._writable()
            if seq not in self.log.live():
                raise Refused("This entry is not in force.")
            who, reason = clean(who, 60), clean(reason, 300)
            if not who or not reason:
                raise Refused("Say who takes it back and why.")
            self.log.append(who, "revoke", {"seq": seq, "reason": reason})
            self.changed()

    def upload(self, source: str, name: str, data: bytes, who: str) -> dict[str, Any]:
        """A file added to these books. By key and content, like the pipeline: the same file twice adds nothing."""
        p = parse_csv(source, data)
        with self.lock:
            self._writable()
            before = self.summary()
            stored = ""
            if p.ok and self.store is not None:  # kept before it counts: the books must be the same after a restart
                # in the order they came: the pipeline loads them by name, and of two files the later one counts
                stored = f"{source}-{self.log.head()[0] + 1:08d}-{file_hash(source, data)[:20]}.csv"
                self.store.mkdir(parents=True, exist_ok=True)
                tmp = self.store / f".{stored}.tmp"
                tmp.write_bytes(data)
                os.replace(tmp, self.store / stored)
            counts = self._merge(source, p, clean(name, 80))
            seq = 0
            if p.ok:
                entry = {"source": source, "file": clean(name, 80), **counts}
                seq = self.log.append(who, "upload", {**entry, "stored": stored} if stored else entry).seq
                self._seen = self.log.head()
                for up in self.uploads:  # what this file added carries the number of its entry: it can be taken back
                    up.seq = up.seq or seq
                for x in self.outside["rejected"]:
                    if x.get("seq") == 0:  # rows this file lost; those of the files read at the start carry no number
                        x["seq"] = seq
            return {
                **counts,
                "ok": p.ok,
                "seq": seq,
                "rejects": [{"row": r.row, "reason": r.reason} for r in p.rejects[:20]],
                "events": p.events,
                "before": before,
                "after": self.summary(),
            }

    def look(self, source: str, name: str, data: bytes) -> dict[str, Any]:
        """What a file would add, change and lose, row by row. Nothing is written; the bytes wait under a ticket."""
        p = parse_csv(source, data)
        with self.lock:
            counts, _, rows = self._compare(source, p)
            ticket = file_hash(source, data)[:24]
            if p.ok:
                self.staged.pop(ticket, None)
                self.staged[ticket] = (source, clean(name, 80), data)
                while len(self.staged) > MAX_STAGED:
                    self.staged.pop(next(iter(self.staged)))
            src = SOURCES[source]
            days = sorted(r[src.event][:10] for _, r, _ in rows if r.get(src.event))
            return {
                **counts,
                "ok": p.ok,
                "ticket": ticket if p.ok else "",
                "source": source,
                "file": clean(name, 80),
                "rows": [{"state": st, "now": r, "was": old} for st, r, old in rows[:200]],
                "more": max(0, len(rows) - 200),
                "rejects": [{"row": r.row, "reason": r.reason, "raw": r.raw} for r in p.rejects[:50]],
                "events": p.events,
                "last_day": days[-1] if days else "",
            }

    def write_staged(self, ticket: str, who: str) -> dict[str, Any]:
        """Write a file that was looked at before."""
        with self.lock:
            held = self.staged.pop(ticket, None)
            if held is None:
                raise Refused("This file is not held any more. Choose it again.")
            source, name, data = held
            return {**self.upload(source, name, data, who), "file": name, "source": source}

    def unload(self, seq: int, who: str, reason: str) -> dict[str, Any]:
        """Take a whole uploaded file back: its rows leave the books, the log keeps both entries."""
        with self.lock:
            self._writable()
            entry = next((e for e in self.log.entries() if e.seq == seq and e.action == "upload"), None)
            if entry is None or seq in self.taken_back():
                raise Refused("This file is not in the books (any more).")
            who, reason = clean(who, 60), clean(reason, 300)
            if not who:
                raise Refused("Say who takes it back.")
            stored = str(entry.payload.get("stored", ""))
            path = self.store / Path(stored).name if stored and self.store is not None else None
            if path is not None and path.is_file():
                key = (tidy(path.name), file_hash(str(entry.payload["source"]), path.read_bytes()))
                if key in self.loaded:
                    raise Refused(
                        "A pipeline run has already put this file into the warehouse, so it cannot be taken back here. "
                        "Add a corrected file instead: the later row counts."
                    )
            self.log.append(who, "revoke", {"seq": seq, "reason": reason or "the file was taken back", "what": "upload"})
            if path is not None and path.is_file():  # kept, under a name the next pipeline run does not read
                os.replace(path, path.with_name(path.name + ".taken-back"))
            mine = [up for up in self.uploads if up.seq == seq]
            gone = sum(len(up.rows) for up in mine)
            self.uploads = [up for up in self.uploads if up.seq != seq]
            self.outside["rejected"] = [x for x in self.outside["rejected"] if x.get("seq") != seq]
            self.outside["rejected"] += [x for up in mine for x in up.fixed]  # unread again, as before this file
            self._seen = self.log.head()
            self.changed(data=True)
            return {"file": str(entry.payload.get("file", "")), "rows": gone}

    def dismiss(self, ident: str, who: str, reason: str) -> None:
        """A person says what became of a row that could not be read: it leaves the list, the log says why."""
        with self.lock:
            self._writable()
            who, reason = clean(who, 60), clean(reason, 300)
            if not who or not reason:
                raise Refused("Say who it is and what became of the row.")
            known = {w.get("id") for x in self.outside["rejected"] for w in x["what"]}
            known |= {x.get("id") for x in self.outside["refused"]}
            if not ident or ident not in known:
                raise Refused("Nothing outstanding has this number.")
            self.log.append(who, "resolve", {"id": ident, "reason": reason})
            self._seen = self.log.head()
            self._drop_outside({ident})
            self.changed()

    def _drop_outside(self, ids: Collection[str]) -> None:
        self.outside["refused"] = [x for x in self.outside["refused"] if x.get("id") not in ids]
        kept = []
        for x in self.outside["rejected"]:
            what = [w for w in x["what"] if w.get("id") not in ids]
            if what:
                kept.append({**x, "rows": len(what), "what": what})
        self.outside["rejected"] = kept

    def _compare(
        self, source: str, p: Parsed
    ) -> tuple[dict[str, int], dict[str, dict[str, str]], list[tuple[str, dict[str, str], dict[str, str] | None]]]:
        """A parsed file against the books: counts, the rows that are new or changed, and every row with its state."""
        have = dict(zip(natural_keys(source, self.rows[source]), self.rows[source], strict=True))
        new: dict[str, dict[str, str]] = {}
        seen: list[tuple[str, dict[str, str], dict[str, str] | None]] = []
        counts = {"read": p.read, "new": 0, "changed": 0, "unchanged": 0, "rejected": len(p.rejects)}
        for key, row in zip(natural_keys(source, p.rows), p.rows, strict=True):
            full = {**row, "line_id": row["line_id"] or key} if source == "bank_lines" else row
            old = have.get(key)
            same = old is not None and row_hash(old) == row_hash(full)
            state = "unchanged" if same else "changed" if old is not None else "new"
            counts[state] += 1
            seen.append((state, full, old))
            if state != "unchanged":
                new[key] = full
        return counts, new, seen

    def _merge(self, source: str, p: Parsed, origin: str, seq: int = 0) -> dict[str, int]:
        if p.ok and p.rejects:
            what = [{"id": reject_id(origin, r.row, r.raw), "row": r.row, "reason": r.reason, "key": r.key} for r in p.rejects]
            self.outside["rejected"].append({"source": source, "origin": origin, "rows": len(what), "what": what, "seq": seq})
            self.changed()
        counts, new, _ = self._compare(source, p)
        fixed = self._read_now(source, set(natural_keys(source, p.rows)))
        if new:
            self.uploads.append(Upload(source, new, seq, origin, fixed))
            self.changed(data=True)
        return counts

    def _read_now(self, source: str, keys: set[str]) -> list[dict[str, Any]]:
        """Rows that could not be read before and came readable in this file: they leave the outstanding list, as
        in a pipeline load. Returns what left, so that taking the file back can put it there again."""
        left = []
        for x in self.outside["rejected"]:
            hit = [w for w in x["what"] if x["source"] == source and w.get("key") and w["key"] in keys]
            if hit:
                left.append({**x, "rows": len(hit), "what": hit})
        if left:
            self._drop_outside({w["id"] for x in left for w in x["what"]})
            self.changed()
        return left

    # ── numbers ──────────────────────────────────────────────────────────────────────────────────

    def once(self, key: Any, make: Callable[[], Any]) -> Any:
        """Derived once per state of the books. At most 64 views are kept."""
        with self.lock:
            if key not in self.memo:
                if len(self.memo) >= 64:
                    self.memo.clear()
                self.memo[key] = make()
            return self.memo[key]

    def summary(self) -> dict[str, Any]:
        return dict(self.once("summary", self._summary))

    def bridge(self) -> Bridge:
        out: Bridge = self.once("bridge", self._bridge)
        return out

    def _summary(self) -> dict[str, Any]:
        r = self.result
        cash = r.legs[CASH]
        per_leg = {}
        for leg in LEGS:
            lg, p = r.legs[leg], r.proofs[leg]
            auto = sum(m.status != CONFIRMED for m in lg.matches)
            per_leg[leg] = {
                "matches": len(lg.matches),
                "auto": auto,
                "confirmed": len(lg.matches) - auto,
                "questions": len(lg.asks),
                "difference": p.difference,
                "leak": p.leak,
            }
        return {
            "as_of": r.world.as_of.isoformat(),
            "items": sum(len(r.legs[leg].items) for leg in LEGS),
            "items_settled": sum(1 for leg in LEGS for i in r.legs[leg].items if not r.legs[leg].open(i)),
            "matches": len(r.matches),
            "auto": sum(x["auto"] for x in per_leg.values()),
            "confirmed": sum(x["confirmed"] for x in per_leg.values()),
            "questions": len(r.asks),
            "question_base": total(abs(r.legs[a.leg].remb[a.pivot]) for a in r.asks),
            "bank_lines": len(cash.right),
            "bank_total": total(abs(b.base) for b in cash.right.values()),
            "bank_explained": total(abs(a.base) for m in cash.matches for a in m.right),
            "bank_asked": total(abs(cash.remb[a]) for a in cash.asks if a in cash.right),
            "bank_open": total(abs(cash.remb[b.id]) for b in r.open_items(CASH, "right")),
            "difference": total(abs(p.difference) + p.leak for p in r.proofs.values()),
            "ties": r.ties,
            "excluded": len(r.world.excluded),
            "excluded_totals": excluded_totals(r.world),
            "refused_files": len(self.outside["refused"]),
            "rejected_rows": sum(x["rows"] for x in self.outside["rejected"]),
            "log_problem": self.log_problem,
            "stale": len(r.stale),
            "legs": per_leg,
        }

    def _bridge(self) -> Bridge:
        """Where the shop's money went, from orders to the bank. Every total is summed on its own; the parts
        between two totals are taken from the matches, and the page is only right if they meet."""
        r = self.result
        s, p, c = r.legs[SALES], r.legs[PAYOUTS], r.legs[CASH]

        def left(kind: str) -> Decimal:
            return total(i.base for i in s.left.values() if i.kind == kind)

        orders, refunds = left("order"), left("shop_refund")
        comp = r.proofs[SALES].components
        invoiced = total(a.base for m in s.matches for a in m.right if s.items[a.item].kind in ("invoice", "credit_note"))
        txn_open = total(s.remb[i.id] for i in s.right.values() if i.kind not in ("invoice", "credit_note", "fee_adjustment"))
        left_open = total(s.remb[i.id] for i in s.left.values())
        # lines that move a payout and are no sale: adjustments, and lines that are nothing but a fee
        adjust = total(i.base for i in p.left.values() if i.kind == "fee_adjustment" or i.id not in s.items)
        gross = total(i.base for i in p.left.values())
        fees = r.proofs[PAYOUTS].components.get("processor_fee", ZERO)
        other = total(v for k, v in r.proofs[PAYOUTS].components.items() if k != "processor_fee")
        p_left = total(p.remb[i] for i in p.left)
        p_right = total(p.remb[i] for i in p.right)
        payouts = total(i.base for i in p.right.values())
        to_bank = total(a.base for m in c.matches for a in m.left if c.items[a.item].kind == "payout")
        missing = total(c.remb[i.id] for i in c.left.values() if i.kind == "payout")
        chargebacks = -total(comp.get(k, ZERO) for k in ("chargeback", "chargeback_reversal"))
        twice = -total(comp.get(k, ZERO) for k in ("duplicate", "duplicate_refund"))
        rest = -total(
            v
            for k, v in comp.items()
            if k not in ("chargeback", "chargeback_reversal", "duplicate", "duplicate_refund", "cancelled", "fee_adjustment")
        )
        steps = (
            Step("Orders", orders, "total", "All orders of the shop, in euro at the day's reference rate"),
            Step("Refunds", refunds, "part", "Recorded in the shop"),
            Step("Cancelled", -comp.get("cancelled", ZERO), "part"),
            Step("Invoiced to business customers", -invoiced, "part", "Paid by bank transfer, not through a processor"),
            Step("Orders without the money", -left_open, "part", "Open or in question"),
            Step("Charges without an order", txn_open, "part", "Open or in question"),
            Step("Chargebacks, less won back", chargebacks, "part"),
            Step("Charged twice, less returned", twice, "part", "Owed back to customers"),
            Step("Processor's exchange rate and edits", rest, "part", "Against the reference rate"),
            Step("Reserve and other adjustments", adjust, "part"),
            Step("Processor lines, gross", gross, "total"),
            Step("Processor fees", -fees, "part"),
            Step("Not in a payout yet, or in question", -p_left, "part"),
            Step("Payouts in question", p_right, "part"),
            Step("Other differences", -other, "part"),
            Step("Payouts", payouts, "total"),
            Step("On the way, missing or in question", -missing, "part"),
            Step("Payouts found in the bank", to_bank, "total"),
        )
        running, ok = ZERO, True
        for n, st in enumerate(steps):
            if st.kind == "total":
                ok = ok and (n == 0 or running == st.amount)
                running = st.amount
            else:
                running += st.amount
        return Bridge(tuple(st for st in steps if st.kind == "total" or st.amount), ok)


def clean(text: str, limit: int) -> str:
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())[:limit]


def pairing(lg: Leg, pivot: str, docs: tuple[str, ...]) -> Pairing:
    """A line and the documents a person picked for it: the two sums, and the ways the difference can be booked.
    Only what a person may decide is listed; whether it is right is theirs to say."""
    line = lg.items[pivot]
    on_left = pivot in lg.left
    other = lg.right if on_left else lg.left
    cur = line.currency
    left, right = ((pivot,), docs) if on_left else (docs, (pivot,))
    line_sum = lg.rem[pivot]
    docs_sum = total(lg.rem[d] for d in docs if d in lg.items)

    def no(told: str) -> Pairing:
        return Pairing(left, right, line_sum, docs_sum, cur, (), told)

    if not lg.open(pivot):
        return no("Nothing is left of this line: it is matched in full.")
    if not docs:
        return no("Pick at least one document.")
    if len(docs) > MAX_PICKED:
        return no(f"More than {MAX_PICKED} documents for one line cannot be picked by hand.")
    if any(d not in other for d in docs):
        return no("One of the picked documents is not on the other side of this line.")
    if any(not lg.open(d) for d in docs):
        return no("One of the picked documents is matched in full by now. Remove it and pick again.")
    if any(lg.items[d].currency != cur for d in docs):
        return no(f"A picked document is in another currency than the line ({cur}). That is not matched by hand here.")
    l_sum, r_sum = (line_sum, docs_sum) if on_left else (docs_sum, line_sum)
    gap = l_sum - r_sum
    if gap == 0:
        kind = "exact" if len(docs) == 1 else "grouped"
        return Pairing(left, right, line_sum, docs_sum, cur, (Way("exact", kind, "It adds up", "The sums are equal."),))
    if l_sum == 0 or r_sum == 0 or (l_sum > 0) != (r_sum > 0):
        return no("One is money in and the other money out: they do not go together.")
    ways = []
    more_left = abs(l_sum) > abs(r_sum)
    big = left if more_left else right
    if len(big) == 1:
        it = lg.items[big[0]]
        used, rest = (r_sum, gap) if more_left else (l_sum, -gap)
        says = f"{show(used, cur)} of {describe(it)} is settled now; {show(rest, cur)} of it stays open."
        ways.append(Way("part", "partial", "Part of it", says))
    if lg.name == CASH and l_sum > 0:
        if more_left:
            ways += [
                Way("charge", "fee", "Bank charge", f"The bank kept {show(gap, cur)} on the way. Nothing stays open."),
                Way("discount", "discount", "Discount", f"{show(gap, cur)} was taken off and accepted. Nothing stays open."),
                Way("write_off", "write_off", "Write off", f"{show(gap, cur)} will not come. It is closed for good.", True),
            ]
        else:
            ways.append(Way("overpaid", "overpayment", "Paid too much", f"{show(-gap, cur)} came too much and is owed back."))
    if not ways:
        return no("The sums differ and there is more than one document on the larger side: pick fewer, or the exact ones.")
    return Pairing(left, right, line_sum, docs_sum, cur, tuple(ways))


def _candidate(lg: Leg, p: Pairing, way: Way) -> Candidate:
    left: list[tuple[str, Decimal | None]] = [(i, None) for i in p.left]
    right: list[tuple[str, Decimal | None]] = [(i, None) for i in p.right]
    l_sum, r_sum = total(lg.rem[i] for i in p.left), total(lg.rem[i] for i in p.right)
    comps: tuple[Component, ...] = ()
    if way.code == "part" and abs(l_sum) > abs(r_sum):
        left = [(p.left[0], r_sum)]
    elif way.code == "part":
        right = [(p.right[0], l_sum)]
    elif way.code != "exact":
        component = {"charge": "bank_charge", "discount": "discount", "write_off": "write_off", "overpaid": "overpayment"}
        comps = (comp(component[way.code], lg.items[p.left[0]], l_sum - r_sum),)
    why = ("Picked by a person: none of the offered answers",)
    return Candidate(way.kind, tuple(left), tuple(right), comps, why)


def _is(candidate: dict[str, Any], m: Match) -> bool:
    return {i for i, _ in (*candidate["left"], *candidate["right"])} == set(m.items)


ITEM_NAMES = {
    "order": "Order",
    "shop_refund": "Shop refund",
    "charge": "Charge",
    "refund": "Processor refund",
    "chargeback": "Chargeback",
    "chargeback_reversal": "Chargeback won back",
    "fee_adjustment": "Processor adjustment",
    "payout": "Payout",
    "invoice": "Invoice",
    "credit_note": "Credit note",
    "ad_spend": "Ad spend",
    "bank": "Bank line",
}


def describe(item: Item) -> str:
    """One line about an item, for lists."""
    name = ITEM_NAMES.get(item.kind, item.kind)
    if item.kind == "ad_spend":
        return f"{name} {item.sender}, {item.day:%d %b %Y}"
    if item.kind == "shop_refund":
        return f"{name} {item.key} of order {item.ref}"
    if item.kind == "bank" and item.key.startswith("h:"):
        return f"{name} without a number"
    return f"{name} {item.key}"
