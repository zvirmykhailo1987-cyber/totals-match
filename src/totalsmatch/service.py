# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One set of books: the rows, what people answered, and the result of both. The console, the MCP server,
the CLI and the pipeline all work through this, so they cannot show different numbers."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch import alerts as alerts_
from totalsmatch.audit import AuditLog, LogBroken, candidate_to
from totalsmatch.cash import reconcile
from totalsmatch.engine import Result
from totalsmatch.ledger import CASH, CONFIRMED, LEGS, PAYOUTS, SALES, Ask, Item, Match
from totalsmatch.money import ZERO, total
from totalsmatch.sources import SOURCES, Parsed, file_hash, natural_keys, parse_csv, row_hash, tidy
from totalsmatch.world import Rows, Settings, World, build, excluded_totals, with_keys


class Refused(ValueError):
    """The change is not possible; the message is for the person."""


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
        given = outside or {"refused": [], "rejected": []}
        self.outside: dict[str, Any] = {k: list(v) for k, v in given.items()}
        self.log_problem = ""
        self.base_rows = {k: list(v) for k, v in rows.items()}
        self.settings = settings
        self.log = log
        self.lock = threading.RLock()
        self.uploads: list[tuple[str, dict[str, dict[str, str]]]] = []
        self._rows: dict[str, list[dict[str, str]]] | None = None
        self._world: World | None = None
        self._result: Result | None = None
        self._alerts: list[alerts_.Alert] | None = None
        self.memo: dict[Any, Any] = {}  # what pages derived from the current result; emptied with it
        self._seen = log.head()
        if store is not None:
            self._replay(store, loaded)

    # ── reading ──────────────────────────────────────────────────────────────────────────────────

    @property
    def rows(self) -> dict[str, list[dict[str, str]]]:
        with self.lock:
            if self._rows is None:
                out = dict(self.base_rows)
                for source, new in self.uploads:
                    merged = dict(zip(natural_keys(source, out[source]), out[source], strict=True))
                    merged.update(new)
                    out[source] = with_keys(source, merged)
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
        for e in self.log.entries():
            name = str(e.payload.get("stored", "")) if e.action == "upload" else ""
            source = str(e.payload.get("source", ""))
            path = store / Path(name).name
            if not name or source not in SOURCES or not path.is_file():
                continue
            data = path.read_bytes()
            if (tidy(path.name), file_hash(source, data)) not in loaded:
                self._merge(source, parse_csv(source, data), str(e.payload.get("file", name)))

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
            if p.ok:
                entry = {"source": source, "file": clean(name, 80), **counts}
                self.log.append(who, "upload", {**entry, "stored": stored} if stored else entry)
                self._seen = self.log.head()
            return {
                **counts,
                "ok": p.ok,
                "rejects": [{"row": r.row, "reason": r.reason} for r in p.rejects[:20]],
                "events": p.events,
                "before": before,
                "after": self.summary(),
            }

    def _merge(self, source: str, p: Parsed, origin: str) -> dict[str, int]:
        if p.ok and p.rejects:
            what = [{"id": "", "row": r.row, "reason": r.reason} for r in p.rejects]
            self.outside["rejected"].append({"source": source, "origin": origin, "rows": len(what), "what": what})
            self.changed()
        have = {k: row_hash(r) for k, r in zip(natural_keys(source, self.rows[source]), self.rows[source], strict=True)}
        new: dict[str, dict[str, str]] = {}
        counts = {"read": p.read, "new": 0, "changed": 0, "unchanged": 0, "rejected": len(p.rejects)}
        for key, row in zip(natural_keys(source, p.rows), p.rows, strict=True):
            full = {**row, "line_id": row["line_id"] or key} if source == "bank_lines" else row
            if have.get(key) == row_hash(full):
                counts["unchanged"] += 1
            else:
                counts["changed" if key in have else "new"] += 1
                new[key] = full
        if new:
            self.uploads.append((source, new))
            self.changed(data=True)
        return counts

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
