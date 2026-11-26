# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The books: items on two sides of a leg, allocations, and the proof that nothing leaks.

A *leg* compares what should have happened (left) with what did (right):

* ``sales``    orders and shop refunds            against processor lines and invoices
* ``payouts``  processor lines, gross             against payouts (net of processor fees)
* ``cash``     payouts, invoices, ad spend        against bank lines

A match allocates amounts of items on both sides plus named components (fee, rate difference, ...),
and the constructor refuses a match that does not tie to the cent, in the base currency and, when all
items share one currency, in that currency too. Whatever is not allocated stays open. So for every
leg, always::

    left total  = left matched  + left open
    right total = right matched + right open
    left matched = right matched + components
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from totalsmatch.money import BASE, ZERO, q, total

SALES, PAYOUTS, CASH = "sales", "payouts", "cash"
LEGS = (SALES, PAYOUTS, CASH)
AUTO, CONFIRMED = "auto", "confirmed"


class TieError(ValueError):
    """A match that does not add up, or takes more than an item has left."""


@dataclass(frozen=True, slots=True)
class Item:
    id: str  # kind:natural key
    kind: str
    day: date
    amount: Decimal  # signed from the business's point of view, own currency
    currency: str
    base: Decimal  # the same in the base currency
    ref: str = ""
    text: str = ""
    party: str = ""
    customer: str = ""
    sender: str = ""  # processor, platform or bank account
    at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def key(self) -> str:
        return self.id.partition(":")[2]


@dataclass(frozen=True, slots=True)
class Alloc:
    item: str
    amount: Decimal
    base: Decimal


@dataclass(frozen=True, slots=True)
class Component:
    """A named part of the difference: left = right + components."""

    kind: str
    base: Decimal
    amount: Decimal
    currency: str = BASE


COMPONENTS = {
    "processor_fee": "Processor fees",
    "bank_charge": "Bank charge deducted",
    "bank_fee": "Bank's own fees",
    "fx_difference": "Exchange rate difference",
    "chargeback": "Chargebacks",
    "chargeback_reversal": "Chargebacks won back",
    "duplicate": "Duplicate, owed back",
    "duplicate_refund": "Duplicate, returned",
    "cancelled": "Cancelled orders",
    "discount": "Early payment discount",
    "overpayment": "Overpaid, owed back",
    "ad_difference": "Billed differently from reported spend",
    "processor_difference": "Payout differs from its lines",
    "unrecorded_refund": "Refund not recorded in the shop",
    "order_edited": "Order total differs from the charge",
    "write_off": "Written off by a person",
    "double_row": "One movement, exported twice",
    "fee_adjustment": "Processor adjustments, no sale",
    "document_only": "Invoice document of an order paid by card",
}


@dataclass(frozen=True, slots=True)
class Match:
    leg: str
    kind: str
    status: str
    left: tuple[Alloc, ...]
    right: tuple[Alloc, ...]
    components: tuple[Component, ...]
    why: tuple[str, ...]
    about: tuple[str, ...] = ()  # items it refers to without allocating them (the original of a duplicate)
    by: str = ""  # who confirmed it

    @property
    def key(self) -> str:
        return match_key(self.leg, self.kind, self.left, self.right)

    @property
    def items(self) -> tuple[str, ...]:
        return tuple(a.item for a in (*self.left, *self.right))

    @property
    def base(self) -> Decimal:
        return total(a.base for a in (self.left or self.right))


@dataclass(frozen=True, slots=True)
class Candidate:
    """A match that would tie, not allocated: one of the answers a person can choose."""

    kind: str
    left: tuple[tuple[str, Decimal | None], ...]
    right: tuple[tuple[str, Decimal | None], ...]
    components: tuple[Component, ...]
    why: tuple[str, ...]
    about: tuple[str, ...] = ()
    takes: tuple[Alloc, ...] = ()  # what it took when it was offered: an answer holds for these amounts only

    @property
    def key(self) -> str:
        raw = [self.kind, *(f"{i}={a}" for i, a in (*self.left, *self.right)), *(f"{c.kind}:{c.base}" for c in self.components)]
        return hashlib.sha256("|".join(raw).encode()).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class Ask:
    leg: str
    pivot: str  # the item that needs an answer
    reason: str  # machine name
    question: str
    candidates: tuple[Candidate, ...]

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.leg}|{self.pivot}".encode()).hexdigest()[:12]


def match_key(leg: str, kind: str, left: Iterable[Alloc], right: Iterable[Alloc]) -> str:
    parts = sorted(f"{a.item}={a.amount}" for a in (*left, *right))
    return hashlib.sha256("|".join([leg, kind, *parts]).encode()).hexdigest()[:12]


class Leg:
    """One leg: items of both sides, what is left of each, and the matches made so far."""

    def __init__(self, name: str, left: Iterable[Item], right: Iterable[Item]) -> None:
        self.name = name
        left, right = list(left), list(right)
        self.left: dict[str, Item] = {i.id: i for i in left}
        self.right: dict[str, Item] = {i.id: i for i in right}
        if len(self.left) != len(left) or len(self.right) != len(right):
            raise TieError("two items have one id: one of them would be in no total")
        if self.left.keys() & self.right.keys():
            raise TieError("an item cannot be on both sides of a leg")
        self.items = {**self.left, **self.right}
        self.rem: dict[str, Decimal] = {i.id: i.amount for i in self.items.values()}
        self.remb: dict[str, Decimal] = {i.id: i.base for i in self.items.values()}
        self.matches: list[Match] = []
        self.asks: dict[str, Ask] = {}
        self.by_item: dict[str, list[Match]] = {}
        self.by_item_about: dict[str, list[Match]] = {}  # matches that refer to an item without taking any of it

    def open(self, item_id: str) -> bool:
        return self.rem[item_id] != 0 or self.remb[item_id] != 0

    def _alloc(self, item_id: str, amount: Decimal | None) -> Alloc:
        have, haveb = self.rem[item_id], self.remb[item_id]
        if amount is None or amount == have:
            if have == 0 and haveb == 0:
                raise TieError(f"{item_id} is already fully matched")
            return Alloc(item_id, have, haveb)
        if amount == 0 or (amount > 0) != (have > 0) or abs(amount) > abs(have):
            raise TieError(f"{item_id} has {have} left, not {amount}")
        item = self.items[item_id]
        base = amount if item.currency == BASE else q(item.base * amount / item.amount)
        if abs(base) > abs(haveb):
            base = haveb
        return Alloc(item_id, amount, base)

    def build(
        self,
        kind: str,
        left: Sequence[tuple[str, Decimal | None]],
        right: Sequence[tuple[str, Decimal | None]],
        components: Sequence[Component] = (),
        why: Sequence[str] = (),
        about: Sequence[str] = (),
        status: str = AUTO,
        by: str = "",
    ) -> Match:
        """A match that ties, or TieError. Between currencies the base difference is a rate component."""
        ids = [i for i, _ in (*left, *right)]
        if not ids or len(set(ids)) != len(ids):
            raise TieError("a match needs items, each once")
        if any(i not in self.left for i, _ in left) or any(i not in self.right for i, _ in right):
            raise TieError("an item is on the wrong side or unknown")
        la = tuple(self._alloc(i, a) for i, a in left)
        ra = tuple(self._alloc(i, a) for i, a in right)
        comps = [c for c in components if c.kind != "fx_difference"]
        currencies = {self.items[i].currency for i in ids}
        if len(currencies) == 1:
            cur = next(iter(currencies))
            own = total(a.amount for a in la) - total(a.amount for a in ra)
            parts = total(c.amount for c in comps)
            if any(c.currency != cur for c in comps) or own != parts:
                raise TieError(f"{kind}: off by {own - parts} {cur}")
        gap = total(a.base for a in la) - total(a.base for a in ra) - total(c.base for c in comps)
        if gap:
            if currencies == {BASE}:
                raise TieError(f"{kind}: off by {gap} {BASE}")
            comps.append(Component("fx_difference", gap, ZERO, BASE))
        return Match(self.name, kind, status, la, ra, tuple(comps), tuple(why), tuple(about), by)

    def commit(self, m: Match) -> Match:
        for a in (*m.left, *m.right):
            self.rem[a.item] -= a.amount
            self.remb[a.item] -= a.base
            self.by_item.setdefault(a.item, []).append(m)
        for i in m.about:
            self.by_item_about.setdefault(i, []).append(m)
        self.matches.append(m)
        return m

    def ask(self, pivot: str, reason: str, question: str, candidates: Sequence[Candidate]) -> None:
        if pivot in self.items and pivot not in self.asks:
            uniq = {c.key: c for c in candidates}
            self.asks[pivot] = Ask(self.name, pivot, reason, question, tuple(list(uniq.values())[:8]))

    def build_candidate(self, c: Candidate, status: str, by: str, why: Sequence[str]) -> Match:
        m = self.build(c.kind, c.left, c.right, c.components, why, c.about, status, by)
        if c.takes and c.takes != (*m.left, *m.right):
            raise TieError("an amount or a rate changed since this answer was given")
        return m

    def offered(self, c: Candidate) -> Candidate:
        """The candidate with the amounts it takes now; TieError when it does not tie."""
        m = self.build_candidate(replace(c, takes=()), CONFIRMED, "", ())
        return replace(c, takes=(*m.left, *m.right))


# ── proof ────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Line:
    """One source in one currency: what came in, what is matched, in question, and open."""

    leg: str
    side: str
    kind: str
    currency: str
    count: int
    total: Decimal
    matched: Decimal
    asked: Decimal
    open: Decimal
    base_total: Decimal
    base_matched: Decimal
    base_asked: Decimal
    base_open: Decimal


@dataclass(frozen=True)
class LegProof:
    leg: str
    left_total: Decimal
    left_matched: Decimal
    left_asked: Decimal
    left_open: Decimal
    right_total: Decimal
    right_matched: Decimal
    right_asked: Decimal
    right_open: Decimal
    components: dict[str, Decimal]
    lines: tuple[Line, ...]

    @property
    def difference(self) -> Decimal:
        """Must be zero: matched left minus matched right minus components."""
        return self.left_matched - self.right_matched - total(self.components.values())

    @property
    def leak(self) -> Decimal:
        """Must be zero: what the sources sum to against what matched, asked and open sum to."""
        left = self.left_total - self.left_matched - self.left_asked - self.left_open
        right = self.right_total - self.right_matched - self.right_asked - self.right_open
        return abs(left) + abs(right) + total(abs(x.total - x.matched - x.asked - x.open) for x in self.lines)

    @property
    def ties(self) -> bool:
        return self.difference == 0 and self.leak == 0


def prove(leg: Leg) -> LegProof:
    """Recompute everything from the items and the matches; trusts none of the running balances."""
    taken: dict[str, Decimal] = {}
    takenb: dict[str, Decimal] = {}
    comps: dict[str, Decimal] = {}
    for m in leg.matches:
        for a in (*m.left, *m.right):
            taken[a.item] = taken.get(a.item, ZERO) + a.amount
            takenb[a.item] = takenb.get(a.item, ZERO) + a.base
        for c in m.components:
            comps[c.kind] = comps.get(c.kind, ZERO) + c.base
    acc: dict[tuple[str, str, str], list[Any]] = {}
    for side, pool in (("left", leg.left), ("right", leg.right)):
        for it in pool.values():
            got, gotb = taken.pop(it.id, ZERO), takenb.pop(it.id, ZERO)
            rest, restb = it.amount - got, it.base - gotb
            asked = it.id in leg.asks
            row = acc.setdefault((side, it.kind, it.currency), [0, *[ZERO] * 8])
            row[0] += 1
            for n, v in enumerate(
                (
                    it.amount,
                    got,
                    rest if asked else ZERO,
                    ZERO if asked else rest,
                    it.base,
                    gotb,
                    restb if asked else ZERO,
                    ZERO if asked else restb,
                ),
                1,
            ):
                row[n] += v
            if (got and (got > 0) != (it.amount > 0)) or abs(got) > abs(it.amount):
                raise TieError(f"{it.id} was allocated {got} of {it.amount}")
    if taken:
        raise TieError(f"allocated but not in the leg: {', '.join(sorted(taken)[:3])}")
    lines = tuple(Line(leg.name, side, kind, cur, *row) for (side, kind, cur), row in sorted(acc.items()))

    def s(side: str, attr: str) -> Decimal:
        return total(getattr(x, attr) for x in lines if x.side == side)

    return LegProof(
        leg.name,
        s("left", "base_total"),
        s("left", "base_matched"),
        s("left", "base_asked"),
        s("left", "base_open"),
        s("right", "base_total"),
        s("right", "base_matched"),
        s("right", "base_asked"),
        s("right", "base_open"),
        components=dict(sorted(comps.items())),
        lines=lines,
    )
