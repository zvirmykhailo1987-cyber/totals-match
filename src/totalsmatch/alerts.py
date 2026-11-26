# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Anomaly alerts, each with what it costs in euro and what that number means. Computed from a result
by fixed rules; nothing here decides or sends anything."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from totalsmatch.engine import Result
from totalsmatch.ledger import CASH, PAYOUTS, SALES, Item
from totalsmatch.money import BASE, CENT, ZERO, q, total

LOST, OWED_TO_US, WE_OWE, CHECK = "lost", "owed to us", "we owe", "to check"
ORDER = {"high": 0, "medium": 1, "low": 2}


@dataclass(frozen=True)
class Row:
    item: str
    leg: str
    day: date
    label: str
    cost: Decimal


@dataclass(frozen=True)
class Alert:
    kind: str
    severity: str
    title: str
    why: str
    cost: Decimal
    cost_means: str
    rows: tuple[Row, ...] = field(default=())

    @property
    def id(self) -> str:
        return hashlib.sha256(self.kind.encode()).hexdigest()[:10]

    @property
    def day(self) -> date | None:
        return max((r.day for r in self.rows), default=None)


def _alert(kind: str, severity: str, title: str, why: str, means: str, rows: list[Row]) -> list[Alert]:
    if not rows:
        return []
    rows = sorted(rows, key=lambda r: (-abs(r.cost), r.item))
    return [Alert(kind, severity, title, why, total(r.cost for r in rows), means, tuple(rows))]


def find(res: Result) -> list[Alert]:
    checks = (
        _fees,
        _payouts_missing,
        _never_paid_out,
        _held,
        _charged_twice,
        _paid_twice,
        _overdue,
        _chargebacks,
        _refunds,
        _ad_spikes,
        _ad_bills,
        _unpaid_orders,
        _orphan_charges,
    )
    out = [a for check in checks for a in check(res)]
    return sorted(out, key=lambda a: (ORDER[a.severity], -a.cost, a.kind))


def cost_by_meaning(alerts: list[Alert]) -> dict[str, Decimal]:
    """Cost by what the number means; the four are never added up."""
    out = {LOST: ZERO, OWED_TO_US: ZERO, WE_OWE: ZERO, CHECK: ZERO}
    for a in alerts:
        out[a.cost_means] += a.cost
    return out


def _base(t: Item, amount: Decimal) -> Decimal:
    return amount if t.currency == BASE else q(amount * t.base / t.amount)


def _in_questions(res: Result, leg: str) -> set[str]:
    return {i for a in res.legs[leg].asks.values() for c in a.candidates for i, _ in c.left}


def _fees(res: Result) -> list[Alert]:
    rows: list[Row] = []
    for t in res.legs[PAYOUTS].left.values():
        c = res.world.settings.fees.get(f"{t.sender}/{t.extra['region']}")
        if t.kind != "charge" or c is None:
            continue
        agreed = q(t.amount * c.percent + c.fixed, t.currency)
        over = t.extra["fee"] - agreed
        if over > CENT:
            label = f"{t.sender}, {t.extra['region']} card, {t.amount:,} {t.currency}: fee {t.extra['fee']}, agreed {agreed}"
            rows.append(Row(t.id, PAYOUTS, t.day, label, _base(t, over)))
    if not rows:
        return []
    days = [r.day for r in rows]
    why = f"{len(rows)} charges from {min(days):%d %b} to {max(days):%d %b} cost more than the contract in the settings says."
    return _alert("fee_above_contract", "high", "Processor fees above the contract", why, OWED_TO_US, rows)


def _payouts_missing(res: Result) -> list[Alert]:
    leg = res.legs[CASH]
    limit = timedelta(days=res.world.settings.payout_days + 2)
    asked = _in_questions(res, CASH)
    rows = [
        Row(p.id, CASH, p.day, f"Payout {p.ref} of {p.sender}, expected {p.day:%d %b}", leg.remb[p.id])
        for p in leg.left.values()
        if p.kind == "payout" and leg.open(p.id) and p.day + limit < res.world.as_of and p.id not in asked
    ]
    why = "The processor says paid; no bank line can be it."
    return _alert("payout_missing", "high", "Payouts that never reached the bank", why, OWED_TO_US, rows)


def _never_paid_out(res: Result) -> list[Alert]:
    leg = res.legs[PAYOUTS]
    asked = _in_questions(res, PAYOUTS)
    rows = [
        Row(t.id, PAYOUTS, t.day, f"{t.sender} {t.kind} {t.key}", leg.remb[t.id])
        for t in leg.left.values()
        if leg.remb[t.id] > 0 and not t.extra["payout"] and t.day + timedelta(days=21) < res.world.as_of and t.id not in asked
    ]
    why = "Older than three weeks and in no payout."
    return _alert("not_paid_out", "medium", "Processor lines never paid out", why, OWED_TO_US, rows)


def _held(res: Result) -> list[Alert]:
    leg = res.legs[PAYOUTS]
    rows = []
    for a in leg.asks.values():
        for c in a.candidates:
            gap = total(x.base for x in c.components if x.kind == "processor_difference")
            if gap > 0 and a.reason == "payout_does_not_add_up":
                p = leg.items[a.pivot]
                rows.append(Row(a.pivot, PAYOUTS, p.day, f"Payout {p.key} is less than its lines", gap))
    why = "Held back or miscounted by the processor; the lines say more than arrived."
    return _alert("payout_short", "high", "Payouts smaller than their lines", why, OWED_TO_US, rows)


def _duplicates(res: Result, leg: str) -> list[Row]:
    returned = {a for m in res.matches if m.kind == "duplicate_refund" for a in m.about}
    rows = []
    for m in res.legs[leg].matches:
        owed = -total(c.base for c in m.components if c.kind in ("duplicate", "overpayment"))
        for x in m.right:
            if owed > 0 and x.item not in returned:
                rows.append(Row(x.item, leg, res.legs[leg].items[x.item].day, m.why[0], owed))
    return rows


def _charged_twice(res: Result) -> list[Alert]:
    why = "Same order, same amount, not refunded yet: the next step is a chargeback."
    return _alert("charged_twice", "high", "Customers charged twice", why, WE_OWE, _duplicates(res, SALES))


def _paid_twice(res: Result) -> list[Alert]:
    why = "Money of customers that has to go back or be credited."
    return _alert("paid_twice", "medium", "Invoices paid twice or too much", why, WE_OWE, _duplicates(res, CASH))


def _overdue(res: Result) -> list[Alert]:
    leg = res.legs[CASH]
    asked = _in_questions(res, CASH)  # a payment in question may be its payment
    rows = []
    for i in leg.left.values():
        if i.kind == "invoice" and leg.open(i.id) and i.extra["due"] < res.world.as_of and i.id not in asked:
            days = (res.world.as_of - i.extra["due"]).days
            rows.append(Row(i.id, CASH, i.extra["due"], f"{i.ref}, {i.party}, {days} days late", leg.remb[i.id]))
    why = "Due before the last day of the data and open, in full or in part."
    return _alert("overdue", "medium", "Overdue invoices", why, OWED_TO_US, rows)


def _chargebacks(res: Result) -> list[Alert]:
    rows: dict[str, Row] = {}
    lines = sorted(res.legs[PAYOUTS].left.values(), key=lambda t: (t.day, t.id))
    for t in lines:
        if t.kind == "chargeback":
            cost = -t.base + abs(_base(t, t.extra["fee"]))
            rows[t.extra["related"] or t.id] = Row(t.id, SALES, t.day, f"{t.sender}, order {t.ref or 'unknown'}", cost)
        elif t.kind == "chargeback_reversal" and t.extra["related"] in rows:
            r = rows[t.extra["related"]]
            rows[t.extra["related"]] = Row(
                r.item, r.leg, r.day, f"{r.label}, won back on {t.day:%d %b}, the fee stays", r.cost - t.base
            )
    why = "The amount plus the processor's fee, less what was won back."
    return _alert("chargebacks", "medium", "Chargebacks", why, LOST, list(rows.values()))


def _refunds(res: Result) -> list[Alert]:
    leg = res.legs[SALES]
    rows = [
        Row(
            a.pivot,
            SALES,
            leg.items[a.pivot].day,
            f"Order {leg.items[a.pivot].ref or 'unknown'}: no such refund in the shop",
            -leg.remb[a.pivot],
        )
        for a in leg.asks.values()
        if a.reason == "refund_not_in_shop"
    ]
    why = "Paid out by the processor, not recorded in the shop."
    return _alert("refund_unrecorded", "medium", "Refunds the shop does not know", why, CHECK, rows)


def _ad_spikes(res: Result) -> list[Alert]:
    days: dict[str, list[Item]] = defaultdict(list)
    for i in res.legs[CASH].left.values():
        if i.kind == "ad_spend":
            days[i.sender].append(i)
    rows = []
    for sender, items in days.items():
        items.sort(key=lambda i: i.day)
        for n, i in enumerate(items):
            before = [-x.base for x in items[max(0, n - 14) : n]]
            usual = q(median(before)) if len(before) >= 7 else ZERO
            if usual and -i.base > usual * Decimal("2.5"):
                rows.append(Row(i.id, CASH, i.day, f"{sender}: {-i.base} against a usual {usual}", -i.base - usual))
    why = "A day above 2.5 times the median of the 14 days before; the cost is the part above the median."
    return _alert("ad_spike", "medium", "Ad spend spikes", why, CHECK, rows)


def _ad_bills(res: Result) -> list[Alert]:
    leg = res.legs[CASH]
    rows = []
    for a in leg.asks.values():
        if a.reason == "ad_bill_differs":
            diff = total(abs(c.base) for x in a.candidates for c in x.components if c.kind == "ad_difference")
            rows.append(Row(a.pivot, CASH, leg.items[a.pivot].day, leg.items[a.pivot].text, diff))
    why = "A credit, or spend the platform restated after billing."
    return _alert("ad_bill", "low", "Ad bills that differ from reported spend", why, CHECK, rows)


def _unpaid_orders(res: Result) -> list[Alert]:
    leg = res.legs[SALES]
    asked = _in_questions(res, SALES)
    rows = []
    for o in leg.left.values():
        if o.kind == "order" and leg.open(o.id) and o.id not in asked and o.day + timedelta(days=3) < res.world.as_of:
            part = "" if leg.rem[o.id] == o.amount else f", {leg.rem[o.id]} of {o.amount} {o.currency} missing"
            rows.append(Row(o.id, SALES, o.day, f"Order {o.ref}{part}", leg.remb[o.id]))
    why = "Marked paid in the shop, but after three days there is no charge, or only part of one."
    return _alert("order_unpaid", "high", "Orders without the money", why, OWED_TO_US, rows)


def _orphan_charges(res: Result) -> list[Alert]:
    leg = res.legs[SALES]
    rows = [
        Row(t.id, SALES, t.day, f"{t.sender} {t.key}, order number {t.ref or 'missing'}", leg.remb[t.id])
        for t in leg.right.values()
        if t.kind == "charge" and leg.open(t.id) and t.id not in leg.asks
    ]
    why = "Money taken that no order explains: a sale outside the shop, or an order that is not exported."
    return _alert("charge_without_order", "low", "Charges without an order", why, CHECK, rows)
