# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The property the product is named after: **matched + unmatched + fees = source totals**, to the cent.

Checked on worlds Hypothesis makes up (amounts from a small set, so that everything collides with
everything; references that are right, wrong or missing), on damaged synthetic worlds, and after random
answers of a person. The totals are summed here from the input rows, not by the code under test.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from conftest import make_rows, settings
from hypothesis import HealthCheck, given
from hypothesis import settings as hyp
from hypothesis import strategies as st

from totalsmatch import evals, synth
from totalsmatch.audit import AuditLog
from totalsmatch.cash import reconcile
from totalsmatch.engine import Decision, Result
from totalsmatch.ledger import LEGS
from totalsmatch.service import Books, Refused
from totalsmatch.world import build, source_totals

Z = Decimal("0.00")
AMOUNTS = ["10.00", "12.00", "15.00", "20.00", "22.00", "25.00", "30.00", "35.00", "0.01", "99.99"]
DAY = date(2026, 6, 1)


def check(res: Result) -> None:
    """Everything below is recomputed from the rows and the matches."""
    w = res.world
    rows = w.rows
    out = {(s, c) for s, _, _, c in w.excluded}
    excluded: dict[tuple[str, str], Decimal] = {}
    for s, _, amount, cur in w.excluded:
        excluded[(s, cur)] = excluded.get((s, cur), Z) + amount
    for leg in LEGS:
        lg, proof = res.legs[leg], res.proofs[leg]
        taken = dict.fromkeys(lg.items, Z)
        takenb = dict.fromkeys(lg.items, Z)
        left = right = comps = Z
        for m in lg.matches:
            for a in (*m.left, *m.right):
                taken[a.item] += a.amount
                takenb[a.item] += a.base
            ml = sum((a.base for a in m.left), Z)
            mr = sum((a.base for a in m.right), Z)
            mc = sum((c.base for c in m.components), Z)
            assert ml == mr + mc, m  # every single match ties
            left, right, comps = left + ml, right + mr, comps + mc
            assert all(v == v.quantize(Decimal("0.01")) for v in (ml, mr, mc))
        for i in lg.items.values():
            assert i.amount == taken[i.id] + lg.rem[i.id]  # matched + unmatched, line by line
            assert i.base == takenb[i.id] + lg.remb[i.id]
            assert abs(taken[i.id]) <= abs(i.amount)
        assert left == right + comps and proof.difference == 0 and proof.leak == 0
        unmatched_left = sum((lg.remb[i] for i in lg.left), Z)
        unmatched_right = sum((lg.remb[i] for i in lg.right), Z)
        # the sentence itself, per leg: matched right + fees and other named parts + unmatched = the left source total
        assert right + comps + unmatched_left == sum((i.base for i in lg.left.values()), Z)
        assert right + unmatched_right == sum((i.base for i in lg.right.values()), Z)
    # and the items are the rows: own currency, straight from the files
    items: dict[tuple[str, str], Decimal] = {}
    for source, pool in (
        ("orders", [i for i in w.sales_left if i.kind == "order"]),
        ("order_refunds", [i for i in w.sales_left if i.kind == "shop_refund"]),
        ("payouts", w.payouts_right),
        ("invoices", [i for i in w.cash_left if i.kind in ("invoice", "credit_note")]),
        ("ad_spend", [i for i in w.cash_left if i.kind == "ad_spend"]),
        ("bank_lines", w.cash_right),
    ):
        sign = -1 if source in ("order_refunds", "ad_spend") else 1
        for i in pool:
            items[(source, i.currency)] = items.get((source, i.currency), Z) + sign * i.amount
    for source, per in source_totals(w).items():
        if source == "processor_txns":
            continue
        for cur, total in per.items():
            lost = excluded.get((source, cur), Z) * (-1 if source in ("order_refunds", "ad_spend") else 1)
            assert items.get((source, cur), Z) + lost == total, (source, cur)
    net: dict[str, Decimal] = {}
    for r in rows["processor_txns"]:
        net[r["settle_currency"]] = net.get(r["settle_currency"], Z) + Decimal(r["net"])
    mine: dict[str, Decimal] = {}
    for i in w.payouts_left:
        mine[i.currency] = mine.get(i.currency, Z) + i.amount - i.extra["fee"]
    for cur, v in net.items():
        if ("processor_txns", cur) not in out:
            assert mine.get(cur, Z) == v


def d(n: int) -> str:
    return (DAY + timedelta(days=n)).isoformat()


amount = st.sampled_from(AMOUNTS)
cur = st.sampled_from(["EUR", "EUR", "EUR", "USD", "GBP", "CHF"])  # CHF has no rate: excluded, and counted
day = st.integers(0, 40)
orders = st.lists(
    st.tuples(
        amount,
        cur,
        day,
        st.sampled_from(["", "c1", "c2"]),
        st.sampled_from(["card", "paylink", "invoice"]),
        st.sampled_from(["paid", "paid", "cancelled"]),
    ),
    max_size=8,
)
charges = st.lists(
    st.tuples(
        amount,
        cur,
        day,
        st.sampled_from(["", "R0", "R1", "R2", "R9", "R0+R1"]),
        st.sampled_from(["", "P0", "P1", "P9"]),
        st.sampled_from(["charge", "charge", "refund", "chargeback", "chargeback_reversal", "fee_adjustment"]),
        st.sampled_from(["0.00", "0.35", "1.00"]),
        st.sampled_from(["cardway", "paylink"]),
    ),
    max_size=12,
)
payouts = st.lists(st.tuples(amount, cur, day, st.sampled_from(["cardway", "paylink"])), max_size=5)
invoices = st.lists(
    st.tuples(
        amount,
        cur,
        day,
        st.sampled_from(["Tarn Supply Ltd", "Tarn Supply GmbH", "Marl AB"]),
        st.booleans(),
        st.sampled_from(["", "R0", "R1"]),
    ),
    max_size=7,
)
texts = st.sampled_from(
    [
        "",
        "INV-2026-0000",
        "INV-2026-0001 INV-2026-0002",
        "CARDWAY",
        "CARDWAY P00000X0",
        "PAYLINK P00001X1",
        "ADNET",
        "ACCOUNT FEE",
        "INV-2026-0000 INV-9999",
        "SKONTO INV-2026-0001",
    ]
)
banks = st.lists(st.tuples(amount, cur, day, texts, st.sampled_from(["TARN SUPPLY", "MARL AB", "X"]), st.booleans()), max_size=12)
ads = st.lists(st.tuples(amount, st.integers(0, 12)), max_size=8, unique_by=lambda x: x[1])
refunds = st.lists(st.tuples(amount, cur, day, st.sampled_from(["R0", "R1", "R7"])), max_size=4)


def rows_of(os, cs, ps, ins, bs, ad, rf):
    return make_rows(
        orders=[
            {
                "order_id": f"R{n}",
                "total": a,
                "currency": c,
                "created_at": f"{d(x)} 10:00:00",
                "customer_ref": k,
                "payment_method": m,
                "status": s,
            }
            for n, (a, c, x, k, m, s) in enumerate(os)
        ],
        order_refunds=[
            {"refund_id": f"F{n}", "order_id": o, "amount": a, "currency": c, "created_at": f"{d(x)} 12:00:00"}
            for n, (a, c, x, o) in enumerate(rf)
        ],
        processor_txns=[
            {
                "txn_id": f"t{n}",
                "gross": a if k in ("charge", "chargeback_reversal", "fee_adjustment") else f"-{a}",
                "amount": (a if k in ("charge", "chargeback_reversal", "fee_adjustment") else f"-{a}") if n % 2 else "",
                "currency": c if n % 2 else "",
                "settle_currency": c if n % 3 else "EUR",
                "fee": f,
                "order_ref": o,
                "payout_id": {"P0": "P00000X0", "P1": "P00001X1"}.get(p, p),
                "type": k,
                "created_at": f"{d(x)} 10:02:00",
                "processor": pr,
                "related_txn": "t0" if n == 3 else "",
            }
            for n, (a, c, x, o, p, k, f, pr) in enumerate(cs)
        ],
        payouts=[
            {"payout_id": f"P{n:05d}X{n}", "amount": a, "currency": c, "arrival_date": d(x), "processor": p}
            for n, (a, c, x, p) in enumerate(ps)
        ],
        invoices=[
            {
                "invoice_id": f"INV-2026-{n:04d}",
                "amount": a if plus else f"-{a}",
                "currency": c,
                "issued_on": d(x),
                "due_on": d(x + 30),
                "customer_name": w,
                "order_ref": o,
            }
            for n, (a, c, x, w, plus, o) in enumerate(ins)
        ],
        bank_lines=[
            {"line_id": f"b{n}", "amount": a if plus else f"-{a}", "currency": c, "booked_on": d(x), "text": t, "counterparty": w}
            for n, (a, c, x, t, w, plus) in enumerate(bs)
        ],
        ad_spend=[{"platform": "adnet", "day": d(x), "spend": a} for a, x in ad],
    )


@hyp(max_examples=250, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(orders, charges, payouts, invoices, banks, ads, refunds)
def test_matched_plus_unmatched_plus_fees_is_the_source_total(os, cs, ps, ins, bs, ad, rf):
    check(reconcile(build(rows_of(os, cs, ps, ins, bs, ad, rf), settings())))


@hyp(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    orders,
    charges,
    payouts,
    invoices,
    banks,
    ads,
    refunds,
    st.lists(st.tuples(st.integers(0, 50), st.integers(0, 9), st.booleans()), max_size=6),
)
def test_it_holds_after_any_answers(os, cs, ps, ins, bs, ad, rf, moves):
    b = Books(rows_of(os, cs, ps, ins, bs, ad, rf), settings(), AuditLog())
    for n, k, undo in moves:
        asks, matches = b.result.asks, b.result.matches
        try:
            if undo and matches:
                b.undo(matches[n % len(matches)].key, "someone", "because")
            elif asks:
                a = asks[n % len(asks)]
                options = [c.key for c in a.candidates] + ["leave"]
                b.answer(a.key, options[k % len(options)], "someone", "because")
        except Refused:
            pass
        check(b.result)
        assert b.bridge().ties
    assert b.log.verify()[0]


@pytest.mark.parametrize("level", [0.0, 0.1, 0.4])
def test_it_holds_on_a_damaged_month(month, month_rows, level):
    rows, _ = evals.corrupt(month_rows, month.cases, level, 7)
    res = reconcile(build(rows, settings()))
    check(res)
    assert Books(rows, settings(), AuditLog()).bridge().ties


def test_it_holds_in_every_half_loaded_state():
    s = synth.make(9, days=31)
    for n in (0, 3, 10, 20, 31):
        rows = evals._latest(s.until(s.start + timedelta(days=n)))
        full = {k: rows.get(k, []) for k in make_rows()}
        check(reconcile(build(full, settings())))


def test_empty_books_tie():
    b = Books(make_rows(), settings(), AuditLog())
    check(b.result)
    assert b.bridge().ties and b.summary()["ties"] and not b.alerts


def test_a_damaged_total_is_noticed():
    """The check itself can fail: a cent lost between the rows and the items is found."""
    res = reconcile(build(make_rows(bank_lines=[{"line_id": "b", "amount": "5.00"}]), settings()))
    check(res)
    res.world.rows["bank_lines"][0]["amount"] = "5.01"
    with pytest.raises(AssertionError):
        check(res)


def test_decisions_pin_first():
    """A person's answer holds even when the rules would have used the line otherwise."""
    rows = make_rows(
        invoices=[{"invoice_id": f"INV-2026-000{n}", "amount": "20.00"} for n in (1, 2)],
        bank_lines=[{"line_id": "b1", "amount": "20.00", "text": "INV-2026-0001"}],
    )
    from totalsmatch.ledger import Candidate

    c = Candidate("exact", (("invoice:INV-2026-0002", None),), (("bank:b1", None),), (), ())
    res = reconcile(build(rows, settings()), [Decision("choose", "cash", "k", "bank:b1", c, "Ada")])
    assert res.matches[0].items == ("invoice:INV-2026-0002", "bank:b1")
    check(res)
