# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The matching engine. Deterministic: the same rows, settings and decisions give the same result.

One principle: **an amount alone never decides.** A match is made automatically only on two
independent facts (a reference, a counterparty, a processor's descriptor, a customer token, a date in
the expected window, an amount) and only when no other explanation has the same facts. Everything
else goes to the accountant with the explanations that would tie. A search that was cut short decides
nothing, two equal rows of one day are never told apart, and a match a person undid stays undone.

This module runs the passes of the sales and payouts legs; ``cash.py`` has the bank side.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from totalsmatch.ledger import (
    CONFIRMED,
    LEGS,
    PAYOUTS,
    SALES,
    Ask,
    Candidate,
    Component,
    Item,
    Leg,
    LegProof,
    Match,
    TieError,
)
from totalsmatch.money import BASE, ZERO, q, show, total
from totalsmatch.text import Sums, subsets
from totalsmatch.world import World

Side = Sequence[tuple[str, Decimal | None]]
TWIN_FREE = ("bank_fee",)  # two equal bank fees on one day are ordinary
ZONE = timedelta(hours=14)  # the shop may write local time, the processor UTC


@dataclass(frozen=True)
class Decision:
    """What a person answered: ``choose`` a candidate, ``leave`` the item open, or ``undo`` a match."""

    action: str
    leg: str
    key: str  # ask key (choose, leave) or match key (undo)
    pivot: str = ""
    candidate: Candidate | None = None
    who: str = ""
    reason: str = ""
    items: tuple[str, ...] = ()  # undo: the lines of the match taken back
    state: tuple[Decimal, Decimal] | None = None  # leave: the item's amounts when it was left open


@dataclass
class Result:
    world: World
    legs: dict[str, Leg]
    proofs: dict[str, LegProof]
    stale: list[Decision] = field(default_factory=list)  # decisions that no longer apply

    @property
    def matches(self) -> list[Match]:
        return [m for leg in LEGS for m in self.legs[leg].matches]

    @property
    def asks(self) -> list[Ask]:
        return [a for leg in LEGS for a in self.legs[leg].asks.values()]

    @property
    def ties(self) -> bool:
        return all(p.ties for p in self.proofs.values())

    def item(self, item_id: str, leg: str | None = None) -> Item | None:
        for name in [leg] if leg else LEGS:
            if name in self.legs and item_id in self.legs[name].items:
                return self.legs[name].items[item_id]
        return None

    def open_items(self, leg: str, side: str) -> list[Item]:
        lg = self.legs[leg]
        pool = lg.left if side == "left" else lg.right
        return [i for i in pool.values() if lg.open(i.id) and i.id not in lg.asks]


def money(v: Decimal, cur: str) -> str:
    return show(v, cur)


def in_base(item: Item, amount: Decimal) -> Decimal:
    """Part of an item's amount at the rate the item itself was converted with."""
    return amount if item.currency == BASE else q(amount * item.base / item.amount)


def comp(kind: str, item: Item, amount: Decimal) -> Component:
    return Component(kind, in_base(item, amount), amount, item.currency)


class Core:
    """What every pass needs: commit or ask, honouring what people already decided."""

    def __init__(self, world: World, decisions: Sequence[Decision] = ()) -> None:
        self.w = world
        self.s = world.settings
        self.legs = world.legs()
        self.decisions = list(decisions)
        self.undone: dict[tuple[str, str], Decision] = {}  # lines a person took out of a match: never matched by rule again
        self.twins: set[str] = set()  # bank lines equal to another one of the same day in every field
        self.shaky: dict[str, str] = {}  # bank lines whose amount went back without a word: never matched by rule
        self.parked: dict[str, set[str]] = {leg: set() for leg in LEGS}  # left open by a person: not asked again
        self.reserved: set[str] = set()  # ad days that belong to a debit in question
        self.stale: list[Decision] = []

    def apply_decisions(self) -> None:
        for d in self.decisions:
            leg = self.legs.get(d.leg)
            if leg is None:
                self.stale.append(d)
            elif d.action == "leave":
                it = leg.items.get(d.pivot)
                if it is not None and d.state in (None, (it.amount, it.base)):
                    self.parked[d.leg].add(d.pivot)
                else:
                    self.stale.append(d)
            elif d.action == "undo":
                known = [i for i in d.items if i in leg.items]
                for i in [i for i in known if i in leg.right] or known:
                    self.undone[d.leg, i] = d
                if not known:
                    self.stale.append(d)
            elif d.action == "choose" and d.candidate is not None:
                try:
                    why = [*d.candidate.why, f"Confirmed by {d.who or 'a person'}" + (f": {d.reason}" if d.reason else "")]
                    leg.commit(leg.build_candidate(d.candidate, CONFIRMED, d.who, why))
                except TieError:
                    self.stale.append(d)

    def free(self, leg: Leg, item_id: str) -> bool:
        return leg.open(item_id) and item_id not in self.parked[leg.name]

    def do(
        self,
        leg: Leg,
        kind: str,
        left: Side,
        right: Side,
        comps: Sequence[Component] = (),
        why: Sequence[str] = (),
        about: Sequence[str] = (),
        pivot: str = "",
    ) -> Match | None:
        """Commit, or ask: when a person took one of the lines out of a match, when a line has a twin, when it does not tie."""
        ids = [i for i, _ in (*left, *right)]
        p = pivot or (right[0][0] if right else left[0][0])
        cand = Candidate(kind, tuple(left), tuple(right), tuple(comps), tuple(why), tuple(about))
        back = next((self.undone[leg.name, i] for i in ids if (leg.name, i) in self.undone), None)
        if back is not None:
            self.ask(
                leg, p, "undone", f"A person undid a match of this line ({back.reason or 'no reason given'}). What is it?", [cand]
            )
            return None
        if kind not in TWIN_FREE and (twin := next((i for i in ids if i in self.twins), None)):
            text = "Two rows of this day are equal in every field: paid twice, or exported twice?"
            self.ask(leg, twin if twin in leg.right else p, "identical_rows", text, [cand])
            return None
        if doubt := next((i for i in ids if i in self.shaky), None):
            self.ask(leg, doubt, "maybe_taken_back", self.shaky[doubt], [cand])
            return None
        try:
            return leg.commit(leg.build(kind, left, right, comps, why, about))
        except TieError as exc:
            self.ask(leg, p, "does_not_tie", f"What belongs together here does not add up ({exc}).", [])
            return None

    def ask(self, leg: Leg, pivot: str, reason: str, question: str, candidates: Sequence[Candidate]) -> None:
        """A question for a person, with only those answers that would tie."""
        good = []
        for c in candidates:
            try:
                good.append(leg.offered(c))
            except TieError:
                continue
        leg.ask(pivot, reason, question, good)

    def fx_close(self, a: Decimal, b: Decimal, tolerance: Decimal | None = None) -> bool:
        tol = self.s.fx_tolerance if tolerance is None else tolerance
        return a != 0 and b != 0 and (a > 0) == (b > 0) and abs(a - b) <= abs(a) * tol


class SalesPass(Core):
    """Orders and shop refunds against processor lines and invoices."""

    @property
    def card_fx(self) -> Decimal:
        return self.s.fx_tolerance + Decimal("0.01")  # a processor's own rate is worse than the reference rate

    def run_sales(self) -> None:
        leg = self.legs[SALES]
        orders = {i.ref: i for i in leg.left.values() if i.kind == "order"}
        named: dict[str, list[Item]] = defaultdict(list)
        loose: list[Item] = []
        charges = [i for i in leg.right.values() if i.kind == "charge"]
        self.tokens = self._shared_tokens(orders.values(), charges)
        for t in sorted(charges, key=lambda i: (i.at or i.day, i.id)):
            if not self.free(leg, t.id):
                continue
            refs = [r for r in re.split(r"[\s,;+]+", t.ref) if r]
            known = [r for r in refs if r in orders]
            if len(known) > 1 and len(known) == len(refs):
                self._grouped_charge(leg, t, [orders[r] for r in known])
            elif len(known) == 1:
                named[known[0]].append(t)
            else:
                loose.append(t)
        slips: dict[str, Item] = {}  # charges whose order number looks like a slip, and the order it names
        for ref, ts in named.items():
            o = orders[ref]
            whole = total(t.amount for t in ts if t.currency == o.currency) == o.amount and len(ts) > 1
            slips.update((t.id, o) for t in ts if self._contradicts(o, t, ignore_amount=whole))
        loose += [t for ts in named.values() for t in ts if t.id in slips]
        self.same_total: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        for o in orders.values():
            if o.extra["method"] != "invoice" and o.extra["status"] != "cancelled":
                self.same_total[o.currency, o.amount].append(o)
        self.unnumbered: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        for t in loose:
            self.unnumbered[t.currency, t.amount].append(t)
        self.baskets: dict[tuple[str, str, Decimal], list[Item]] = defaultdict(list)
        for o in orders.values():
            if o.customer and all(t.id in slips for t in named.get(o.ref, ())):
                self.baskets[o.customer, o.currency, o.amount].append(o)
        for ref, ts in named.items():
            self._order_charges(leg, orders[ref], [t for t in ts if t.id not in slips])
        self._loose_charges(leg, sorted(loose, key=lambda i: (i.at or i.day, i.id)), slips)
        self._documents(leg, orders, named)
        maybe = {i for a in leg.asks.values() for c in a.candidates for i, _ in c.left}
        for o in orders.values():
            if o.extra["status"] == "cancelled" and leg.rem[o.id] == o.amount and self.free(leg, o.id) and not named.get(o.ref):
                if o.id in maybe:
                    continue  # a charge in question may be its charge
                why = ["The shop says cancelled", "No charge found for it"]
                self.do(leg, "cancelled", [(o.id, None)], [], [comp("cancelled", o, o.amount)], why)
        for t in [i for i in leg.right.values() if i.kind == "fee_adjustment" and self.free(leg, i.id)]:
            why = ["The processor's own line: a fee or a reserve, no sale"]
            self.do(leg, "fee_adjustment", [], [(t.id, None)], [comp("fee_adjustment", t, -t.amount)], why)
        self._refunds(leg, orders)
        self._chargebacks(leg)

    def _shared_tokens(self, orders: Iterable[Item], charges: Sequence[Item]) -> set[str]:
        """The customer tokens of the shop and of the processor, when they are the same ones: at least half of the fewer are
        in both. One word both use, a "guest", makes no common name space; and a token on many orders names nobody."""
        ours, theirs = Counter(o.customer for o in orders if o.customer), Counter(t.customer for t in charges if t.customer)
        both = set(ours) & set(theirs)
        self.everybody: set[str] = set()
        if len(both) * 2 < min(len(ours), len(theirs)):
            return set()
        often = max(20, sum(ours.values()) // 10)
        self.everybody = {t for t in (*ours, *theirs) if max(ours[t], theirs[t]) > often}
        return {t for t in both if max(ours[t], theirs[t]) <= often}

    def _contradicts(self, o: Item, t: Item, ignore_amount: bool = False) -> bool:
        """The charge names this order, but two other facts speak against it: taken as a slip of the number."""
        expected = self.s.methods.get(o.extra["method"])
        comparable = self._differ(o, t)
        against = [
            t.currency == o.currency and t.amount != o.amount and not ignore_amount,
            comparable,
            bool(expected and t.sender != expected),
            o.at is not None and t.at is not None and not -ZONE <= t.at - o.at <= timedelta(days=10),
        ]
        return sum(against) >= 2

    def _differ(self, o: Item, t: Item) -> bool:
        """Two tokens of one name space, each of one customer, and not the same."""
        a, b = o.customer, t.customer
        return bool(self.tokens and a and b and a != b and not {a, b} & self.everybody)

    def _documents(self, leg: Leg, orders: dict[str, Item], named: dict[str, list[Item]]) -> None:
        """Invoices and credit notes that name an order. A paid order's invoice is a document, not a second claim."""
        docs: dict[str, list[Item]] = defaultdict(list)
        for i in leg.right.values():
            if i.kind in ("invoice", "credit_note") and i.extra["order"] in orders and self.free(leg, i.id):
                docs[i.extra["order"]].append(i)
        refunds: dict[tuple[str, str, Decimal], list[Item]] = defaultdict(list)
        for r in leg.left.values():
            if r.kind == "shop_refund" and self.free(leg, r.id):
                refunds[r.ref, r.currency, r.amount].append(r)
        for ref, found in docs.items():
            o = orders[ref]
            invoices = [i for i in found if i.amount > 0]
            for note in [i for i in found if i.amount < 0]:
                same = [x for x in found if (x.currency, x.amount) == (note.currency, note.amount)]
                back = refunds.get((ref, note.currency, note.amount), [])
                if len(same) == len(back) == 1:
                    why = [f"Credit note {note.ref} names order {ref}", "A shop refund of the same order and amount"]
                    self.do(leg, "refund", [(back[0].id, None)], [(note.id, None)], why=why)
            if not invoices:
                continue
            if leg.by_item.get(o.id) or (named.get(ref) and o.extra["method"] != "invoice"):
                for i in invoices:
                    text = f"Order {ref} was charged by {o.extra['method']}; invoice {i.ref} names it too. A second claim?"
                    part = (comp("document_only", i, -i.amount),)
                    note_ = "Taken as the document of an order already paid"
                    self.ask(
                        leg,
                        i.id,
                        "paid_order_invoiced",
                        text,
                        [Candidate("document_only", (), ((i.id, None),), part, (note_,), (o.id,))],
                    )
            elif self.free(leg, o.id):
                self._invoices_of(leg, o, invoices)

    def _invoices_of(self, leg: Leg, o: Item, invoices: list[Item]) -> None:
        fact = f"{', '.join(i.ref for i in invoices)} {'names' if len(invoices) == 1 else 'name'} order {o.ref}"
        same = all(i.currency == o.currency for i in invoices)
        if same and total(i.amount for i in invoices) == leg.rem[o.id]:
            why = [fact, "Same amount" if len(invoices) == 1 else "Together they make the order total"]
            self.do(leg, "invoiced", [(o.id, None)], [(i.id, None) for i in invoices], why=why)
            return
        for i in invoices:
            if i.currency == o.currency and i.amount == leg.rem[o.id]:
                cand = Candidate("invoiced", ((o.id, None),), ((i.id, None),), (), (fact, "Same amount"))
                text = f"{fact}: more than one invoice for one order."
                self.ask(leg, i.id, "invoiced_twice", text, [cand])
            else:
                self._order_difference(leg, i, o, f"Invoice {i.ref} names order {o.ref} but the amounts differ")

    def _grouped_charge(self, leg: Leg, t: Item, group: list[Item]) -> None:
        free = [o for o in group if self.free(leg, o.id)]
        same = all(o.currency == t.currency for o in group)
        if len(free) == len(group) and same and total(leg.rem[o.id] for o in group) == t.amount:
            why = [f"The charge names orders {', '.join(o.ref for o in group)}", "Their totals add up to it"]
            self.do(leg, "grouped", [(o.id, None) for o in group], [(t.id, None)], why=why)
            return
        self.ask(leg, t.id, "group_differs", "The charge names several orders, but their totals do not add up to it.", [])

    def _order_difference(self, leg: Leg, t: Item, o: Item, why: str) -> None:
        cands = []
        left = leg.rem[o.id]
        if o.currency == t.currency:
            gap = left - t.amount
            note = f"Difference {money(gap, o.currency)} taken as an edited order"
            edited = (comp("order_edited", o, gap),)
            cands.append(Candidate("order_edited", ((o.id, None),), ((t.id, None),), edited, (why, note)))
            if gap > 0:
                cands.append(Candidate("partial", ((o.id, t.amount),), ((t.id, None),), (), (why, "Taken as part payment")))
        else:
            note = "Taken as paid in full, the rest is the rate"
            cands.append(Candidate("currency", ((o.id, None),), ((t.id, None),), (), (why, note)))
        text = f"{why}: {money(left, o.currency)} against {money(t.amount, t.currency)}."
        self.ask(leg, t.id, "amount_differs", text, cands)

    def _order_charges(self, leg: Leg, o: Item, ts: list[Item]) -> None:
        ts = [t for t in ts if self.free(leg, t.id)]
        ref = f"The charge carries order number {o.ref}"
        if o.extra["status"] == "cancelled" and ts:
            back = total(
                r.amount for r in leg.left.values() if r.kind == "shop_refund" and r.ref == o.ref and r.currency == o.currency
            )
            if back != -o.amount:
                for t in ts:
                    cand = Candidate("exact", ((o.id, None),), ((t.id, None),), (), (ref, "Taken as paid although cancelled"))
                    text = (
                        f"Order {o.ref} is cancelled in the shop, but {money(t.amount, t.currency)} was charged and not refunded."
                    )
                    self.ask(leg, t.id, "cancelled_but_charged", text, [cand, self.as_duplicate(t, o.id)])
                return
        same = [t for t in ts if t.currency == o.currency]
        if same and self.free(leg, o.id):
            ts = self._same_currency_charges(leg, o, ts, same, ref)
        for t in list(ts):
            if t.currency == o.currency or not self.free(leg, o.id):
                continue
            if self.fx_close(leg.remb[o.id], leg.remb[t.id], self.card_fx):
                why = [ref, f"{money(leg.rem[o.id], o.currency)} at the reference rate is within {self.card_fx:.0%}"]
                if self.do(leg, "currency", [(o.id, None)], [(t.id, None)], why=why):
                    ts.remove(t)
        paid = [m for m in leg.by_item.get(o.id, []) if m.kind in ("exact", "split", "currency", "grouped")]
        for t in ts:
            if not leg.open(t.id) or t.id in leg.asks:
                continue
            if paid and not leg.open(o.id):
                self._paid_again(leg, o, t, paid)
            else:
                self._order_difference(leg, t, o, f"The charge names order {o.ref} but the amounts differ")

    def _same_currency_charges(self, leg: Leg, o: Item, ts: list[Item], same: list[Item], ref: str) -> list[Item]:
        """Exact, then all of them together. Returns the charges still unexplained: part of an order is for a person."""
        left = leg.rem[o.id]
        hit = next((t for t in same if t.amount == left), None)
        if hit is not None and self._differ(o, hit):
            own = [
                x
                for x in self.baskets.get((hit.customer, hit.currency, hit.amount), ())
                if self.near(x, hit, hours=72) and self.free(leg, x.id)
            ]
            cands = [
                Candidate("exact", ((x.id, None),), ((hit.id, None),), (), (f"Pays order {x.ref}", "Same amount"))
                for x in (o, *own)
            ]
            text = f"The charge names order {o.ref} and has its amount, but it is another customer's."
            self.ask(leg, hit.id, "order_contradicted", text, cands)
            return [t for t in ts if t is not hit]
        if hit is not None and self._rival_charge(o, hit):
            others = [x for x in self.baskets.get((o.customer, o.currency, o.amount), ()) if self.near(x, o, hours=72)]
            cands = [
                Candidate("exact", ((x.id, None),), ((hit.id, None),), (), (f"Pays order {x.ref}", "Same amount"))
                for x in (o, *others)
            ]
            text = f"The charge names order {o.ref}, but another charge of this amount, without a usable number, fits it as well."
            self.ask(leg, hit.id, "second_order", text, cands)
            return [t for t in ts if t is not hit]
        if hit is not None:
            done = self.do(leg, "exact", [(o.id, None)], [(hit.id, None)], why=[ref, "Same amount"])
            return [t for t in ts if t is not hit or done is None]
        whole = total(t.amount for t in same)
        if whole == left:
            why = [f"{len(same)} charges carry order number {o.ref}", "Together they make the order total"]
            done = self.do(leg, "split", [(o.id, None)], [(t.id, None) for t in same], why=why, pivot=same[0].id)
            return [t for t in ts if t not in same or done is None]
        return ts

    def _rival_charge(self, o: Item, t: Item) -> bool:
        """A charge without a usable number that fits the order too: the same amount, the same customer, the same days.
        Without a customer token on it, only when the customer has a second order of this amount."""
        bare = [x for x in self.unnumbered.get((t.currency, t.amount), ()) if self.near(x, t, hours=72)]
        twin = any(self.near(x, o, hours=72) for x in self.baskets.get((o.customer, o.currency, o.amount), ()))
        return any(x.customer == o.customer != "" or (not x.customer and twin) for x in bare)

    def _paid_again(self, leg: Leg, o: Item, t: Item, paid: list[Match]) -> None:
        firsts = [leg.items[a.item] for m in paid for a in m.right]
        first = next((f for f in firsts if f.amount == t.amount and f.currency == t.currency), None)
        twins = [x for x in self.same_total.get((t.currency, t.amount), ()) if x.id != o.id and not self._differ(x, t)]
        twins = [x for x in twins if leg.rem[x.id] == x.amount and self.free(leg, x.id) and self.near(x, t, hours=168)]
        if twins:
            cands = [
                Candidate("exact", ((x.id, None),), ((t.id, None),), (), (f"Pays order {x.ref}", "Same amount, unpaid"))
                for x in twins
            ]
            text = f"Order {o.ref} is already paid; another order of the same amount is not."
            self.ask(leg, t.id, "second_order", text, [*cands, self.as_duplicate(t, o.id)])
            return
        if first is not None and self.near(first, t, hours=72) and not self._differ(o, t):
            why = [f"Order {o.ref} was already paid by {first.key}", "Same order number and amount within three days"]
            self.do(leg, "duplicate", [], [(t.id, None)], [comp("duplicate", t, -t.amount)], why, about=[first.id, o.id])
            return
        text = f"Order {o.ref} is already paid, and this charge of {money(t.amount, t.currency)} names it too."
        self.ask(leg, t.id, "paid_already", text, [self.as_duplicate(t, o.id)])

    @staticmethod
    def as_duplicate(t: Item, about: str) -> Candidate:
        part = (comp("duplicate", t, -t.amount),)
        return Candidate("duplicate", (), ((t.id, None),), part, ("Taken as paid twice: owed back",), (about,))

    @staticmethod
    def near(a: Item, b: Item, hours: int) -> bool:
        if a.at is None or b.at is None:
            return abs((a.day - b.day).days) * 24 <= hours
        return abs(a.at - b.at) <= timedelta(hours=hours)

    def _loose_charges(self, leg: Leg, loose: list[Item], slips: dict[str, Item]) -> None:
        """Charges without a usable order number: amount plus a customer token, or amount plus the minute."""
        by_amount: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        by_customer: dict[str, list[Item]] = defaultdict(list)
        for o in leg.left.values():
            usable = o.kind == "order" and o.extra["method"] != "invoice"
            if usable and leg.rem[o.id] == o.amount and self.free(leg, o.id):
                by_amount[(o.currency, o.amount)].append(o)
                if o.customer:
                    by_customer[o.customer].append(o)

        def fits(t: Item) -> list[tuple[Item, int]]:
            out = []
            for o in by_amount.get((t.currency, t.amount), ()):
                if not self._differ(o, t) and self.near(o, t, hours=48):
                    token = t.customer == o.customer and t.customer in self.tokens
                    close = o.at is not None and t.at is not None and abs((o.at - t.at).total_seconds()) <= 300
                    out.append((o, 2 if token else 1 if close else 0))
            if not out and t.customer in self.tokens:
                for o in by_customer.get(t.customer, ()):
                    if o.currency != t.currency and self.near(o, t, hours=48) and self.fx_close(o.base, t.base, self.card_fx):
                        out.append((o, 2))
            return out

        wants = {t.id: dict((o.id, g) for o, g in fits(t)) for t in loose}
        claims: dict[str, list[str]] = defaultdict(list)
        for tid, fs in wants.items():
            for oid in fs:
                claims[oid].append(tid)
        for t in loose:
            fs = {o: g for o, g in wants[t.id].items() if leg.open(o)}
            if not fs:
                if t.id in slips and not leg.asks.get(t.id):
                    o = slips[t.id]
                    text = (
                        f"The charge names order {o.ref}, but the amount, the customer, the method or the time speaks against it."
                    )
                    cands = [Candidate("exact", ((o.id, None),), ((t.id, None),), (), ("Taken as paying the order it names",))]
                    self.ask(leg, t.id, "order_contradicted", text, cands)
                continue
            best = max(fs.values())
            top = [o for o, g in fs.items() if g == best]
            rivals = any(x != t.id and leg.open(x) and wants[x][o] >= best for o in top for x in claims[o])
            said = t.id in slips or t.ref != ""  # it names an order: another one, or one that is not here
            cancelled = any(leg.items[o].extra["status"] == "cancelled" for o in top)
            sure = not said and not cancelled
            if sure and len(top) == 1 and not rivals and (best == 2 or (best == 1 and len(fs) == 1)):
                o = leg.items[top[0]]
                fact = f"Same customer token {t.customer}" if best == 2 else "Within five minutes of the order, no other fits"
                kind = "no_reference" if o.currency == t.currency else "currency"
                amount = "Same amount" if o.currency == t.currency else "Amount within the rate tolerance"
                self.do(leg, kind, [(o.id, None)], [(t.id, None)], why=[amount, fact, "No usable order number on the charge"])
                continue
            cands = []
            for oid in fs:
                o = leg.items[oid]
                kind = "no_reference" if o.currency == t.currency else "currency"
                stamp = f" of {o.at:%d %b %H:%M}" if o.at else ""
                cands.append(Candidate(kind, ((oid, None),), ((t.id, None),), (), ("Same amount", f"Order {o.ref}{stamp}")))
            if t.id in slips:
                note = "Taken as paying the order it names"
                cands.append(Candidate("exact", ((slips[t.id].id, None),), ((t.id, None),), (), (note,)))
            several = len(fs) > 1 or rivals
            text = "more than one order or charge fits" if several else "only the amount points to this order"
            if said and not several:
                text = f"and what it names ({t.ref}) is not this order"
            self.ask(
                leg,
                t.id,
                "several_orders" if several else "amount_only",
                f"This charge has no usable order number, and {text}.",
                cands,
            )

    def _refunds(self, leg: Leg, orders: dict[str, Item]) -> None:
        shop: dict[str, list[Item]] = defaultdict(list)
        for r in leg.left.values():
            if r.kind == "shop_refund" and self.free(leg, r.id):
                shop[r.ref].append(r)
        proc: dict[str, list[Item]] = defaultdict(list)
        for t in sorted((i for i in leg.right.values() if i.kind == "refund"), key=lambda i: (i.at or i.day, i.id)):
            if self.free(leg, t.id):
                proc[self._refunded_order(leg, t, orders)].append(t)
        for ref, ts in proc.items():
            rs = sorted((r for r in shop.get(ref, []) if leg.open(r.id)), key=lambda r: (r.at or r.day, r.id)) if ref else []
            self._refunds_of(leg, ref, ts, rs)

    @staticmethod
    def _refunded_order(leg: Leg, t: Item, orders: dict[str, Item]) -> str:
        if t.ref in orders:
            return t.ref
        for m in leg.by_item.get(t.extra["related"], []):
            for a in m.left:
                if leg.items[a.item].kind == "order":
                    return leg.items[a.item].ref
        return ""

    def _refunds_of(self, leg: Leg, ref: str, ts: list[Item], rs: list[Item]) -> None:
        fact = f"Both name order {ref}"
        every = list(ts)
        for t in every:
            mine = [r for r in rs if r.currency == t.currency and r.amount == t.amount]
            also = [x for x in every if x is not t and (x.currency, x.amount) == (t.currency, t.amount)]
            if not mine:
                continue
            if len(mine) > 1 and any(abs((x.at or x.day) - (t.at or t.day)) < timedelta(minutes=10) for x in also):
                cands = [Candidate("refund", ((r.id, None),), ((t.id, None),), (), (fact, f"Shop refund {r.key}")) for r in mine]
                text = f"Two equal refunds of order {ref} within minutes: which is which, or the same one twice?"
                self.ask(leg, t.id, "equal_refunds", text, cands)
                ts.remove(t)
            elif self.do(leg, "refund", [(mine[0].id, None)], [(t.id, None)], why=[fact, "Same amount"]):
                rs.remove(mine[0])
                ts.remove(t)
        ts = [t for t in ts if t.id not in leg.asks]
        for t in list(ts):
            fx = [r for r in rs if r.currency != t.currency and self.fx_close(r.base, t.base, self.card_fx)]
            why = [fact, "Amount within the rate tolerance"]
            if len(fx) == 1 and self.do(leg, "refund", [(fx[0].id, None)], [(t.id, None)], why=why):
                rs.remove(fx[0])
                ts.remove(t)
        for t in list(ts):
            if len(rs) > 1 and all(r.currency == t.currency for r in rs) and total(r.amount for r in rs) == t.amount:
                why = [fact, f"{len(rs)} shop refunds add up to it"]
                if self.do(leg, "refund", [(r.id, None) for r in rs], [(t.id, None)], why=why):
                    rs = []
                    ts.remove(t)
        one_order = len(rs) == 1 and len(ts) > 1 and all(t.currency == rs[0].currency for t in ts)
        if one_order and total(t.amount for t in ts) == rs[0].amount:
            why = [fact, f"{len(ts)} processor refunds add up to the shop's"]
            if self.do(leg, "refund", [(rs[0].id, None)], [(t.id, None) for t in ts], why=why):
                return
        for t in ts:
            dup = self._open_duplicate(leg, ref, t) if ref else None
            if dup is not None:
                why = [f"Returns the duplicate charge {dup.key}", "Same order number and amount"]
                part = [comp("duplicate_refund", t, -t.amount)]
                self.do(leg, "duplicate_refund", [], [(t.id, None)], part, why, about=[dup.id])
                continue
            note = f"Taken as a refund of order {ref} the shop did not record" if ref else "Taken as an unrecorded refund"
            about = (f"order:{ref}",) if ref else ()
            part1 = (comp("unrecorded_refund", t, -t.amount),)
            cands = [Candidate("unrecorded_refund", (), ((t.id, None),), part1, (note,), about)]
            for r in rs:
                if r.currency == t.currency:
                    part2 = (comp("unrecorded_refund", r, r.amount - t.amount),)
                    note = f"Shop refund {r.key}, different amount"
                    cands.append(Candidate("refund", ((r.id, None),), ((t.id, None),), part2, (note,)))
            tail = f" on order {ref}; the shop has no refund of that amount." if ref else "; no order can be found for it."
            self.ask(leg, t.id, "refund_not_in_shop", f"The processor refunded {money(-t.amount, t.currency)}{tail}", cands)

    @staticmethod
    def _open_duplicate(leg: Leg, ref: str, t: Item) -> Item | None:
        for m in leg.by_item_about.get(f"order:{ref}", []):
            if m.kind == "duplicate":
                d = leg.items[m.right[0].item]
                back = any(x.kind == "duplicate_refund" for x in leg.by_item_about.get(d.id, []))
                if d.currency == t.currency and d.amount == -t.amount and not back:
                    return d
        return None

    def _chargebacks(self, leg: Leg) -> None:
        taken: dict[str, Decimal] = defaultdict(lambda: ZERO)
        done: dict[str, Decimal] = {}  # charged back and won back so far, per charge
        for r in leg.right.values():  # what was refunded of a charge cannot be charged back as well
            if r.kind == "refund" and (src := self._charge_of(leg, r)) and src.currency == r.currency:
                taken[src.id] += r.amount
        for t in sorted((i for i in leg.right.values() if i.kind.startswith("chargeback")), key=lambda i: (i.at or i.day, i.id)):
            if not self.free(leg, t.id):
                continue
            src = self._charge_of(leg, t)
            part = comp(t.kind, t, -t.amount)
            if src is not None and src.currency == t.currency:
                taken[src.id] += t.amount
                back = [x for x in (done.get(src.id, ZERO),) if t.kind == "chargeback_reversal"]
                won = not back or t.amount <= -back[0]  # no more can be won back than was charged back
                done[src.id] = done.get(src.id, ZERO) + t.amount
                if ZERO <= src.amount + taken[src.id] <= src.amount and won:
                    why = [f"Names the charge {src.key}", "With its refunds not more than was charged"]
                    self.do(leg, t.kind, [], [(t.id, None)], [part], why, about=[src.id])
                    continue
            text = f"A {t.kind.replace('_', ' ')} of {money(t.amount, t.currency)} without a charge it can belong to."
            if src is not None:
                text = f"{text.partition(' without')[0]}: with the refunds, more than charge {src.key}."
            cands = [Candidate(t.kind, (), ((t.id, None),), (part,), ("Taken as it is",))]
            self.ask(leg, t.id, "chargeback_unknown", text, cands)

    @staticmethod
    def _charge_of(leg: Leg, t: Item) -> Item | None:
        """The charge a refund or chargeback belongs to: the one it names, or the only one of its order."""
        src = leg.items.get(t.extra["related"]) if t.extra["related"] else None
        if src is None and t.ref:
            paid = leg.by_item.get(f"order:{t.ref}", [])
            hits = {a.item for m in paid for a in m.right if leg.items[a.item].kind == "charge"}
            src = leg.items[next(iter(hits))] if len(hits) == 1 else None
        return src if src is not None and src.kind == "charge" else None


class PayoutsPass(Core):
    """Processor lines, gross, against payouts: the difference is the processor's fees, to the cent."""

    def run_payouts(self) -> None:
        leg = self.legs[PAYOUTS]
        lines: dict[str, list[Item]] = defaultdict(list)
        loose: dict[tuple[str, str], list[Item]] = defaultdict(list)
        for t in leg.left.values():
            if not self.free(leg, t.id):
                continue
            pid = t.extra["payout"]  # the payout's item id
            if pid in leg.right:
                lines[pid].append(t)
            elif not pid:
                loose[t.sender, t.currency].append(t)
        open_payouts = [p for p in sorted(leg.right.values(), key=lambda i: (i.day, i.id)) if self.free(leg, p.id)]
        numbered = {(t.sender, t.currency) for t in leg.left.values() if t.extra["payout"]}
        bare: dict[tuple[str, str], list[Item]] = defaultdict(list)
        gaps: list[tuple[Item, list[Item], Decimal]] = []
        for p in open_payouts:
            ts = lines.get(p.id, [])
            net = total(t.extra["net"] for t in ts)
            clean = all(t.currency == p.currency and t.sender == p.sender for t in ts)
            if ts and clean and net == p.amount:
                why = [f"{len(ts)} lines carry payout {p.key}", "Gross minus fees is the payout amount"]
                self.do(leg, "payout", [(t.id, None) for t in ts], [(p.id, None)], self._fees(p, ts), why, pivot=p.id)
            elif ts and clean:
                gaps.append((p, ts, p.amount - net))
            elif not ts and loose[p.sender, p.currency] and (p.sender, p.currency) not in numbered:
                bare[p.sender, p.currency].append(p)
            else:
                text = f"Payout {p.key} of {money(p.amount, p.currency)} has no lines that can belong to it."
                self.ask(leg, p.id, "payout_without_lines", text, [])
        for key, ps in bare.items():
            self._in_order(leg, ps, sorted(loose[key], key=lambda t: (t.at or t.day, t.id)))
        self._fill(leg, gaps, loose)

    def _in_order(self, leg: Leg, ps: list[Item], ts: list[Item]) -> None:
        """A processor that never writes payout numbers: payouts are its lines in order, each run from where the last ended."""
        start = 0
        for n, p in enumerate(ps):
            runs = self._line_runs(ts, start, p)
            if len(runs) == 1 and runs[0][0] == start:
                end = runs[0][1]
                run = ts[start:end]
                why = [f"{len(run)} lines in a row, from where the last payout ended, make exactly this payout"]
                why.append("No other run of lines does; this processor writes no payout numbers")
                if self.do(leg, "run_of_lines", [(t.id, None) for t in run], [(p.id, None)], self._fees(p, run), why, pivot=p.id):
                    start = end
                    continue
            text = f"Payout {p.key} of {money(p.amount, p.currency)} has no lines that can belong to it."
            if runs:
                text = f"Payout {p.key} of {money(p.amount, p.currency)}: which run of lines makes it is not certain."
            cands = []
            for a, e in runs:
                run = ts[a:e]
                left = tuple((t.id, None) for t in run)
                cands.append(
                    Candidate("run_of_lines", left, ((p.id, None),), tuple(self._fees(p, run)), (f"{len(run)} lines in a row",))
                )
            self.ask(leg, p.id, "several_explanations" if runs else "payout_without_lines", text, cands)
            for x in ps[n + 1 :]:  # where the next one starts is not known any more
                text = f"Payout {x.key} of {money(x.amount, x.currency)}: an earlier payout without numbers is in question."
                self.ask(leg, x.id, "payout_without_lines", text, [])
            return

    @staticmethod
    def _line_runs(ts: list[Item], start: int, p: Item) -> list[tuple[int, int]]:
        """Runs of lines up to the payout's day that make it, starting where the last one ended or later: a payout may be
        missing in between, or the export may begin in the middle of one. At most six."""
        upto = [t.extra["net"] for t in ts[start:] if t.day <= p.day]
        ends: dict[Decimal, list[int]] = defaultdict(list)
        acc, out = ZERO, []
        sums = [ZERO]
        for k, v in enumerate(upto):
            acc += v
            sums.append(acc)
            ends[acc].append(k + 1)
        for a, s in enumerate(sums[:-1]):
            out += [(start + a, start + e) for e in ends.get(s + p.amount, ()) if e > a]
            if len(out) > 6:
                break
        return out[:6]

    def _fill(self, leg: Leg, gaps: list[tuple[Item, list[Item], Decimal]], loose: dict[tuple[str, str], list[Item]]) -> None:
        """Payouts whose lines do not add up: look for lines without a payout number that make the gap."""
        found: dict[str, Sums] = {}
        claims: dict[str, int] = defaultdict(int)
        for p, _, gap in gaps:
            pool = [
                (t.id, t.extra["net"])
                for t in loose[p.sender, p.currency]
                if leg.open(t.id) and p.day - timedelta(days=14) <= t.day <= p.day
            ]
            found[p.id] = subsets(pool, gap, limit=4, min_size=1)
            for i in {i for s in found[p.id] for i in s}:
                claims[i] += 1
        for p, ts, gap in gaps:
            options = [s for s in found[p.id] if len(s) <= 3]
            only = found[p.id].only
            if only and len(only) <= 3 and all(claims[i] == 1 for i in only):
                add = [leg.items[i] for i in only]
                why = [
                    f"{len(ts)} lines carry payout {p.key}, {money(gap, p.currency)} is missing",
                    f"{', '.join(t.key for t in add)} without a payout number, in the days before, makes exactly that",
                ]
                both = [*ts, *add]
                self.do(leg, "late_line", [(t.id, None) for t in both], [(p.id, None)], self._fees(p, both), why, pivot=p.id)
                continue
            cands = []
            for f in options:
                both = [*ts, *(leg.items[i] for i in f)]
                left = tuple((t.id, None) for t in both)
                note = f"With {', '.join(leg.items[i].key for i in f)}"
                cands.append(Candidate("late_line", left, ((p.id, None),), tuple(self._fees(p, both)), (note,)))
            parts = (*self._fees(p, ts), comp("processor_difference", p, -gap))
            todo = "to be explained by" if gap > 0 else "to be claimed from"
            note = f"Taken as it is, {money(abs(gap), p.currency)} {todo} the processor"
            left = tuple((t.id, None) for t in ts)
            cands.append(Candidate("processor_difference", left, ((p.id, None),), parts, (note,)))
            reason = "lines_fill_twice" if options else "payout_does_not_add_up"
            text = f"Payout {p.key} of {money(p.amount, p.currency)}: its lines make {money(p.amount - gap, p.currency)}."
            if options:
                text += " More than one line without a payout number would fill the gap."
            self.ask(leg, p.id, reason, text, cands)

    @staticmethod
    def _fees(p: Item, ts: Sequence[Item]) -> list[Component]:
        fee = total(t.extra["fee"] for t in ts)
        return [comp("processor_fee", p, fee)] if fee else []
