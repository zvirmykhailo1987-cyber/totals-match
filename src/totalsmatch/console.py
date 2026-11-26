# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What the pages show: rows for lists and geometry for charts. No page computes an amount of its own."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import wraps
from typing import Any, Concatenate

from totalsmatch.alerts import Alert
from totalsmatch.ledger import CASH, CONFIRMED, LEGS, SALES, Ask, Item, Match
from totalsmatch.money import ZERO, q, total
from totalsmatch.service import Books, Step, describe

LEG_NAME = {"sales": "Sales", "payouts": "Payouts", "cash": "Bank"}
LEG_SAYS = {
    "sales": "Orders and shop refunds against processor lines and invoices",
    "payouts": "Processor lines, gross, against payouts after fees",
    "cash": "Payouts, invoices and ad spend against bank lines",
}
KIND_NAME = {
    "exact": "Exact",
    "no_reference": "Without a number",
    "currency": "Other currency",
    "grouped": "Grouped",
    "split": "Split",
    "partial": "Part payment",
    "fee": "Bank charge deducted",
    "discount": "Early discount",
    "invoiced": "Invoiced order",
    "cancelled": "Cancelled order",
    "refund": "Refund",
    "chargeback": "Chargeback",
    "chargeback_reversal": "Chargeback won back",
    "duplicate": "Duplicate",
    "duplicate_refund": "Duplicate returned",
    "payout": "Payout of its lines",
    "late_line": "Payout with a late line",
    "bank_fee": "Bank's own fee",
    "ad_difference": "Ad bill with a difference",
    "processor_difference": "Payout with a difference",
    "order_edited": "Edited order",
    "unrecorded_refund": "Unrecorded refund",
    "overpayment": "Overpaid",
    "write_off": "Short, written off",
    "instalments": "Paid in instalments",
    "reversed": "Taken back",
    "own_transfer": "Between own accounts",
    "cancelled_by_credit_note": "Cancelled by credit note",
    "run_of_lines": "Payout of lines in a row",
    "fee_adjustment": "Processor adjustment",
    "document_only": "Document of a paid order",
    "double_row": "One movement, exported twice",
}
REASON_NAME = {
    "several_orders": "More than one order fits",
    "amount_only": "Only the amount fits",
    "amount_differs": "Amounts differ",
    "second_order": "Second order or paid twice",
    "paid_already": "Already paid",
    "group_differs": "Group does not add up",
    "refund_not_in_shop": "Refund not in the shop",
    "chargeback_unknown": "Chargeback of nothing known",
    "payout_without_lines": "Payout without lines",
    "payout_does_not_add_up": "Payout does not add up",
    "lines_fill_twice": "Two lines fill the gap",
    "equal_payouts": "Equal payouts",
    "several_explanations": "Several explanations",
    "payout_unknown": "Unknown payout",
    "ad_bill_differs": "Ad bill differs",
    "several_customers": "More than one customer",
    "unknown_number": "Unknown document number",
    "two_payments_one_invoice": "Two payments, one invoice",
    "on_account": "Payment on account",
    "wrong_number": "Number and amount disagree",
    "short_payment": "Short, not said why",
    "late_discount": "Discount taken late",
    "overpaid": "Paid too much",
    "undone": "Undone by a person",
    "identical_rows": "Two equal rows",
    "maybe_transfer": "Transfer between own accounts?",
    "name_only_like": "Name only like a customer's",
    "discount_not_said": "Discount not said",
    "maybe_taken_back": "Maybe taken back",
    "maybe_one_movement": "One movement or two",
    "does_not_tie": "Does not add up",
    "other_customer": "Another customer's number",
    "unknown_payer": "Payer not known",
    "search_incomplete": "Too many open documents",
    "round_sum": "Round sum",
    "amount_only_near": "Amount only nearly fits",
    "ad_bill_late": "Ad debit comes late",
    "cancelled_but_charged": "Cancelled, but charged",
    "equal_refunds": "Two equal refunds",
    "order_contradicted": "Order number contradicted",
    "paid_order_invoiced": "Invoice of a paid order",
    "invoiced_twice": "Invoiced twice",
}
BANDS = (
    ("not due yet", -10_000, -1),
    ("0–7 days", 0, 7),
    ("8–30 days", 8, 30),
    ("31–60 days", 31, 60),
    ("over 60 days", 61, 100_000),
)


def per_state[T, **P](fn: Callable[Concatenate[Books, P], T]) -> Callable[Concatenate[Books, P], T]:
    """Computed once per state of the books; the pages only read it."""

    @wraps(fn)
    def inner(b: Books, /, *args: P.args, **kw: P.kwargs) -> T:
        out: T = b.once((fn.__name__, args, tuple(sorted(kw.items()))), lambda: fn(b, *args, **kw))
        return out

    return inner


@dataclass(frozen=True)
class MatchRow:
    m: Match
    day: date
    title: str
    base: Decimal
    diff: Decimal


@per_state
def match_rows(b: Books, leg: str = "", kind: str = "", status: str = "", q_: str = "") -> list[MatchRow]:
    out = []
    needle = q_.lower().strip()
    for m in b.result.matches:
        if (leg and m.leg != leg) or (kind and m.kind != kind) or (status and m.status != status):
            continue
        lg = b.result.legs[m.leg]
        items = [lg.items[i] for i in m.items]
        if needle and not any(needle in f"{i.key} {i.ref} {i.party} {i.text}".lower() for i in items) and needle != m.key:
            continue
        left = [lg.items[a.item] for a in m.left]
        head = left or [lg.items[a.item] for a in m.right]
        title = describe(head[0]) + (f" and {len(head) - 1} more" if len(head) > 1 else "")
        out.append(MatchRow(m, max(i.day for i in items), title, m.base, total(c.base for c in m.components)))
    out.sort(key=lambda r: (r.day, r.m.key), reverse=True)
    return out


@per_state
def ask_rows(b: Books, leg: str = "", reason: str = "", q_: str = "") -> list[tuple[Ask, Item, Decimal]]:
    out = []
    needle = q_.lower().strip()
    for a in b.result.asks:
        lg = b.result.legs[a.leg]
        i = lg.items[a.pivot]
        if (leg and a.leg != leg) or (reason and a.reason != reason):
            continue
        if needle and needle not in f"{i.key} {i.ref} {i.party} {i.text} {a.question}".lower():
            continue
        out.append((a, i, lg.remb[a.pivot]))
    out.sort(key=lambda x: (-abs(x[2]), x[0].key))
    return out


@dataclass(frozen=True)
class OpenRow:
    leg: str
    side: str
    item: Item
    rem: Decimal
    base: Decimal
    age: int
    band: str


@per_state
def open_rows(b: Books, leg: str = "", kind: str = "") -> list[OpenRow]:
    out = []
    as_of = b.world.as_of
    for name in LEGS:
        lg = b.result.legs[name]
        if leg and leg != name:
            continue
        for side in ("left", "right"):
            if name == "payouts" and side == "right":
                continue
            for i in b.result.open_items(name, side):
                if kind and i.kind != kind:
                    continue
                if name == SALES and side == "right" and i.kind in ("invoice", "credit_note"):
                    continue  # the same document is open on the bank side
                due = i.extra.get("due", i.day) if i.kind == "invoice" else i.day
                age = (as_of - due).days
                band = next(n for n, lo, hi in BANDS if lo <= age <= hi)
                out.append(OpenRow(name, side, i, lg.rem[i.id], lg.remb[i.id], age, band))
    out.sort(key=lambda r: (-abs(r.base), r.item.id))
    return out


def age_bands(rows: list[OpenRow]) -> list[dict[str, Any]]:
    out = []
    top = max((total(abs(r.base) for r in rows if r.band == n) for n, _, _ in BANDS), default=ZERO)
    for name, _, _ in BANDS:
        mine = [r for r in rows if r.band == name]
        amount = total(abs(r.base) for r in mine)
        out.append({"name": name, "n": len(mine), "amount": amount, "w": pct_of(amount, top)})
    return out


def pct_of(a: Decimal, b: Decimal) -> str:
    """A width for an SVG bar, 0 to 100 as text."""
    return f"{(100 * a / b):.2f}" if b else "0"


def axis(top: Decimal) -> tuple[Decimal, list[Decimal]]:
    """A round top of a scale and its ticks."""
    if top <= 0:
        return Decimal(1), [Decimal(0), Decimal(1)]
    mag = Decimal(10) ** math.floor(math.log10(float(top)))
    step = next(mag * f for f in (Decimal("0.2"), Decimal("0.5"), Decimal(1), Decimal(2)) if top / (mag * f) <= 5)
    n = math.ceil(top / step)
    return step * n, [step * i for i in range(n + 1)]


def waterfall(steps: tuple[Step, ...]) -> dict[str, Any]:
    """Each step as a bar from where the last one ended; totals start at zero."""
    hi, ticks = axis(max((s.amount for s in steps if s.kind == "total"), default=ZERO))
    running = ZERO
    rows = []
    for s in steps:
        start = ZERO if s.kind == "total" else running
        end = s.amount if s.kind == "total" else running + s.amount
        lo, up = sorted((start, end))
        rows.append(
            {
                "label": s.label,
                "note": s.note,
                "amount": s.amount,
                "kind": s.kind if s.kind == "total" else ("up" if s.amount > 0 else "down"),
                "x": f"{100 * lo / hi:.3f}",
                "w": f"{max(Decimal('0.35'), 100 * (up - lo) / hi):.3f}",
            }
        )
        running = end
    return {"rows": rows, "ticks": [{"x": f"{100 * t / hi:.2f}", "v": t} for t in ticks], "top": hi}


@per_state
def weeks(b: Books) -> list[dict[str, Any]]:
    """Per week: orders (not cancelled), refunds and ad spend per platform, in the base currency."""
    acc: dict[date, dict[str, Any]] = defaultdict(
        lambda: {"sales": ZERO, "orders": 0, "refunds": ZERO, "ads": defaultdict(lambda: ZERO)}
    )

    def monday(d: date) -> date:
        return d - timedelta(days=d.weekday())

    for i in b.world.sales_left:
        w = acc[monday(i.day)]
        if i.kind == "order" and i.extra["status"] != "cancelled":
            w["sales"] += i.base
            w["orders"] += 1
        elif i.kind == "shop_refund":
            w["refunds"] -= i.base
    for i in b.world.cash_left:
        if i.kind == "ad_spend":
            acc[monday(i.day)]["ads"][i.sender] -= i.base
    return [{"week": d, **acc[d]} for d in sorted(acc)]


def columns(values: list[tuple[str, list[Decimal], str]], width: int = 960, height: int = 240) -> dict[str, Any]:
    """Grouped columns with a scale. values = (label, one value per series, tooltip)."""
    left, right, top_pad, bottom = 64, 8, 12, 32
    hi, ticks = axis(max((v for _, vs, _ in values for v in vs), default=ZERO))
    plot = height - top_pad - bottom
    slot = (width - left - right) / max(1, len(values))
    bars, labels = [], []
    every = max(1, math.ceil(len(values) / 9))
    for n, (label, vs, tip) in enumerate(values):
        bw = slot * 0.74 / max(1, len(vs))
        for k, v in enumerate(vs):
            h = float(Decimal(plot) * max(v, ZERO) / hi)
            x = left + n * slot + slot * 0.13 + k * bw
            bars.append(
                {
                    "x": f"{x:.1f}",
                    "y": f"{top_pad + plot - h:.1f}",
                    "w": f"{max(1.5, bw - 1):.1f}",
                    "h": f"{h:.1f}",
                    "s": k,
                    "tip": tip,
                }
            )
        if n % every == 0:
            labels.append({"x": f"{left + n * slot + slot / 2:.1f}", "text": label})
    return {
        "w": width,
        "h": height,
        "bars": bars,
        "labels": labels,
        "ticks": [{"y": f"{top_pad + plot - float(Decimal(plot) * t / hi):.1f}", "v": t} for t in ticks],
        "x0": left,
        "x1": width - right,
        "base": top_pad + plot,
    }


@per_state
def channels(b: Books) -> list[dict[str, Any]]:
    acc: dict[str, dict[str, Any]] = defaultdict(lambda: {"orders": 0, "sales": ZERO, "refunds": ZERO, "ads": ZERO})
    of_order: dict[str, str] = {}
    for i in b.world.sales_left:
        if i.kind == "order":
            of_order[i.ref] = i.extra["channel"] or "unknown"
            if i.extra["status"] != "cancelled":
                c = acc[of_order[i.ref]]
                c["orders"] += 1
                c["sales"] += i.base
    for i in b.world.sales_left:
        if i.kind == "shop_refund":
            acc[of_order.get(i.ref, "unknown")]["refunds"] -= i.base
    for i in b.world.cash_left:
        if i.kind == "ad_spend":
            acc[i.sender]["ads"] -= i.base
    out = []
    for name, c in acc.items():
        net = c["sales"] - c["refunds"]
        per = q(net / c["ads"]) if c["ads"] else None
        out.append({"name": name, **c, "left": net - c["ads"], "per_euro": per})
    return sorted(out, key=lambda c: -c["sales"])


@per_state
def fees(b: Books) -> list[dict[str, Any]]:
    """Processor and card region: what it kept, as a share of what it took, against the contract."""
    acc: dict[tuple[str, str], list[Decimal]] = defaultdict(lambda: [ZERO, ZERO, ZERO])
    for t in b.world.payouts_left:
        if t.kind != "charge":
            continue
        row = acc[(t.sender, t.extra["region"] or "unknown")]
        fee = t.extra["fee"] if t.currency == "EUR" else q(t.extra["fee"] * t.base / t.amount)
        row[0] += t.base
        row[1] += fee
        c = b.settings.fees.get(f"{t.sender}/{t.extra['region']}")
        if c:
            agreed = q(t.amount * c.percent + c.fixed, t.currency)
            row[2] += agreed if t.currency == "EUR" else q(agreed * t.base / t.amount)
    out = []
    for (sender, region), (gross, fee, agreed) in sorted(acc.items()):
        out.append({"sender": sender, "region": region, "gross": gross, "fee": fee, "agreed": agreed, "over": fee - agreed})
    return out


@per_state
def kinds(b: Books) -> list[dict[str, Any]]:
    """Matches by kind, for the overview."""
    acc: dict[str, list[Any]] = defaultdict(lambda: [0, 0, ZERO])
    for m in b.result.matches:
        acc[m.kind][0] += 1
        acc[m.kind][1] += m.status == CONFIRMED
        acc[m.kind][2] += abs(m.base)
    rows = [{"kind": k, "n": n, "confirmed": c, "base": v} for k, (n, c, v) in acc.items()]
    return sorted(rows, key=lambda r: -r["n"])


@per_state
def bank_split(b: Books) -> list[dict[str, Any]]:
    """Every euro that moved at the bank: explained by what, in question, or open. The parts make the whole."""
    lg = b.result.legs[CASH]
    acc: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for m in lg.matches:
        kind = next((lg.items[a.item].kind for a in m.left), "bank_fee" if m.kind == "bank_fee" else "other")
        kind = {"credit_note": "invoice"}.get(kind, kind)
        for a in m.right:
            acc[kind] += abs(a.base)
    asked = total(abs(lg.remb[p]) for p in lg.asks if p in lg.right)
    rest = total(abs(lg.remb[i.id]) for i in b.result.open_items(CASH, "right"))
    whole = total(abs(i.base) for i in lg.right.values())
    names = {
        "payout": "Processor payouts",
        "invoice": "Invoices and credit notes",
        "ad_spend": "Ad platforms",
        "bank_fee": "Bank's own fees",
        "other": "Paid twice",
    }
    rows: list[dict[str, Any]]
    rows = [{"name": names.get(k, k), "amount": v, "cls": "ok"} for k, v in sorted(acc.items(), key=lambda x: -x[1])]
    rows.append({"name": "In question", "amount": asked, "cls": "ask"})
    rows.append({"name": "Open: rent, salaries, suppliers, unknown", "amount": rest, "cls": "open"})
    for r in rows:
        r["w"] = pct_of(r["amount"], whole)
    return rows


def alert_by_id(b: Books, alert_id: str) -> Alert | None:
    return next((a for a in b.alerts if a.id == alert_id), None)
