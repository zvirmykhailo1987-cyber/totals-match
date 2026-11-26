# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One test per rule of the sales and payouts legs, of the ledger and of the text reading."""

from dataclasses import replace
from decimal import Decimal

import pytest
from conftest import asked, kinds, run, settings, world

from totalsmatch.cash import reconcile
from totalsmatch.engine import Decision
from totalsmatch.ledger import Alloc, Candidate, Component, Leg, Match, TieError, prove
from totalsmatch.text import Named, Parties, References, alike, same_name, subsets


def order(i="R1", total="50.00", **kw):
    return {"order_id": i, "total": total} | kw


def txn(i="t1", amount="50.00", ref="R1", **kw):
    return {"txn_id": i, "amount": amount, "order_ref": ref} | kw


def inv(i="INV-2026-0001", amount="500.00", **kw):
    return {"invoice_id": i, "amount": amount} | kw


def bank(i="b1", amount="500.00", text="", who="TARN SUPPLY LTD", **kw):
    return {"line_id": i, "amount": amount, "text": text, "counterparty": who} | kw


# ── sales ────────────────────────────────────────────────────────────────────────────────────────


def test_order_number_and_amount():
    r = run(orders=[order()], processor_txns=[txn()])
    assert kinds(r, "sales") == ["exact"] and not asked(r, "sales")


def test_amount_alone_never_decides():
    r = run(orders=[order()], processor_txns=[txn(ref="", created_at="2026-06-02 10:00:00")])
    assert not r.legs["sales"].matches and asked(r, "sales") == {"txn:t1": "amount_only"}


def test_amount_and_customer_token():
    o, t = order(customer_ref="c1"), txn(ref="", customer_ref="c1", created_at="2026-06-02 10:00:00")
    assert kinds(run(orders=[o], processor_txns=[t]), "sales") == ["no_reference"]
    other = run(
        orders=[o, order("R5", "9.00", customer_ref="c2")],
        processor_txns=[t | {"customer_ref": "c2"}, txn("t9", "77.00", "", customer_ref="c1")],
    )
    assert not other.legs["sales"].matches and not other.asks
    twice = run(orders=[o, o | {"order_id": "R2"}], processor_txns=[t])  # one customer, two equal orders
    assert not twice.matches and asked(twice, "sales") == {"txn:t1": "several_orders"}
    far = run(orders=[o], processor_txns=[t | {"created_at": "2026-06-03 10:00:01"}])
    assert not far.matches and not far.asks  # more than two days apart


def test_amount_and_minute_only_when_nothing_else_fits():
    o = order()
    t = txn(ref="")
    assert kinds(run(orders=[o], processor_txns=[t]), "sales") == ["no_reference"]
    two = run(orders=[o, order("R2", created_at="2026-06-01 10:00:30")], processor_txns=[t])
    assert not two.legs["sales"].matches and asked(two, "sales") == {"txn:t1": "several_orders"}
    rival = run(orders=[o], processor_txns=[t, txn("t2", ref="", created_at="2026-06-01 10:02:00")])
    assert not rival.legs["sales"].matches and len(asked(rival, "sales")) == 2
    late = run(orders=[o], processor_txns=[txn(ref="", created_at="2026-06-01 10:05:01")])
    assert not late.legs["sales"].matches


def test_split_partial_grouped():
    assert kinds(run(orders=[order()], processor_txns=[txn(amount="20.00"), txn("t2", "30.00")]), "sales") == ["split"]
    r = run(orders=[order()], processor_txns=[txn(amount="20.00")])
    assert not r.matches and asked(r, "sales") == {"txn:t1": "amount_differs"}
    assert [c.kind for c in r.asks[0].candidates] == ["order_edited", "partial"]
    g = run(orders=[order(), order("R2", "7.00")], processor_txns=[txn(amount="57.00", ref="R1+R2")])
    assert kinds(g, "sales") == ["grouped"] and not g.asks
    off = run(orders=[order(), order("R2", "7.00")], processor_txns=[txn(amount="57.01", ref="R1+R2")])
    assert not off.matches and asked(off, "sales") == {"txn:t1": "group_differs"}


def test_duplicate_charge_is_owed_back_and_its_return_closes_it():
    two = [txn(), txn("t2", created_at="2026-06-01 11:00:00")]
    r = run(orders=[order()], processor_txns=two)
    assert kinds(r, "sales") == ["duplicate", "exact"]
    assert r.proofs["sales"].components["duplicate"] == Decimal("-50.00")
    back = txn("t3", "-50.00", type="refund", created_at="2026-06-02 11:00:00")
    assert kinds(run(orders=[order()], processor_txns=[*two, back]), "sales") == ["duplicate", "duplicate_refund", "exact"]
    once_more = run(orders=[order()], processor_txns=[*two, back, back | {"txn_id": "t4"}])
    assert asked(once_more, "sales") == {"txn:t4": "refund_not_in_shop"}
    later = run(orders=[order()], processor_txns=[txn(), txn("t2", created_at="2026-06-05 11:00:00")])
    assert asked(later, "sales") == {"txn:t2": "paid_already"}


def test_a_second_basket_is_not_called_a_duplicate():
    o = [order(customer_ref="c"), order("R2", customer_ref="c", created_at="2026-06-01 10:30:00")]
    r = run(orders=o, processor_txns=[txn(), txn("t2", created_at="2026-06-01 10:40:00")])
    assert kinds(r, "sales") == ["exact"] and asked(r, "sales") == {"txn:t2": "second_order"}
    assert {c.kind for c in r.asks[0].candidates} == {"exact", "duplicate"}


def test_charge_above_the_order_is_a_question_with_answers_that_tie():
    r = run(orders=[order()], processor_txns=[txn(amount="55.00")])
    assert asked(r, "sales") == {"txn:t1": "amount_differs"}
    assert [c.kind for c in r.asks[0].candidates] == ["order_edited"]
    assert r.asks[0].candidates[0].components[0].base == Decimal("-5.00")


def test_a_number_that_two_facts_contradict_is_taken_as_a_slip():
    o = [order(customer_ref="c1"), order("R2", "80.00", customer_ref="c2", created_at="2026-06-01 12:00:00")]
    t = txn(amount="80.00", customer_ref="c2", created_at="2026-06-01 12:01:00")  # names R1, belongs to R2
    r = run(orders=o, processor_txns=[t])
    assert not r.matches and asked(r, "sales") == {"txn:t1": "amount_only"}
    assert [c.left[0][0] for c in r.asks[0].candidates] == ["order:R2"], "a question, whatever else speaks for it"
    one = run(orders=o[:1], processor_txns=[txn(amount="80.00", customer_ref="c1")])  # only the amount speaks against it
    assert asked(one, "sales") == {"txn:t1": "amount_differs"}
    method = run(orders=[order(payment_method="paylink")], processor_txns=[txn(amount="20.00")])
    assert not method.matches  # other processor and other amount
    early = run(orders=[order()], processor_txns=[txn(amount="20.00", created_at="2026-06-01 09:00:00")])
    assert not early.matches  # before the order and another amount


def test_foreign_order_settled_in_euro():
    o = order(total="100.00", currency="USD")
    t = {"txn_id": "t1", "gross": "88.50", "order_ref": "R1", "created_at": "2026-06-01 10:01:00"}
    r = run(orders=[o], processor_txns=[t])
    assert kinds(r, "sales") == ["currency"] and r.proofs["sales"].components == {"fx_difference": Decimal("1.50")}
    far = run(orders=[o], processor_txns=[t | {"gross": "80.00"}])
    assert asked(far, "sales") == {"txn:t1": "amount_differs"}
    same = run(orders=[o], processor_txns=[t | {"amount": "100.00", "currency": "USD"}])
    assert kinds(same, "sales") == ["exact"]
    token = run(orders=[o | {"customer_ref": "c"}], processor_txns=[t | {"order_ref": "", "customer_ref": "c"}])
    assert kinds(token, "sales") == ["currency"]


def test_cancelled_orders_and_invoiced_orders():
    assert kinds(run(orders=[order(status="cancelled")]), "sales") == ["cancelled"]
    paid = run(orders=[order(status="cancelled")], processor_txns=[txn()])
    assert not paid.matches and asked(paid, "sales") == {"txn:t1": "cancelled_but_charged"}
    o = order(payment_method="invoice", total="500.00")
    assert kinds(run(orders=[o], invoices=[inv(order_ref="R1")]), "sales") == ["invoiced"]
    off = run(orders=[o], invoices=[inv(order_ref="R1", amount="510.00")])
    assert asked(off, "sales") == {"invoice:INV-2026-0001": "amount_differs"}


def test_refunds():
    base = {"orders": [order()], "processor_txns": [txn(), txn("t2", "-20.00", type="refund", created_at="2026-06-05 10:05:00")]}

    def shop(*amounts):
        return [{"refund_id": f"F{n}", "order_id": "R1", "amount": a} for n, a in enumerate(amounts)]

    assert kinds(run(**base, order_refunds=shop("20.00")), "sales") == ["exact", "refund"]
    assert asked(run(**base), "sales") == {"txn:t2": "refund_not_in_shop"}
    off = run(**base, order_refunds=shop("21.00"))
    assert asked(off, "sales") == {"txn:t2": "refund_not_in_shop"} and len(off.asks[0].candidates) == 2
    assert kinds(run(**base, order_refunds=shop("15.00", "5.00")), "sales") == ["exact", "refund"]
    by_txn = txn("t2", "-20.00", "", type="refund", related_txn="t1", created_at="2026-06-05 10:05:00")
    assert kinds(run(orders=[order()], processor_txns=[txn(), by_txn], order_refunds=shop("20.00")), "sales") == [
        "exact",
        "refund",
    ]
    lost = run(processor_txns=[txn("t9", "-20.00", "", type="refund")])
    assert asked(lost, "sales") == {"txn:t9": "refund_not_in_shop"}


def test_foreign_refund():
    o = order(total="100.00", currency="USD")
    ts = [
        {"txn_id": "t1", "gross": "90.00", "order_ref": "R1"},
        {"txn_id": "t2", "gross": "-90.50", "order_ref": "R1", "type": "refund", "created_at": "2026-06-05 11:00:00"},
    ]
    shop = [{"refund_id": "F1", "order_id": "R1", "amount": "100.00", "currency": "USD"}]
    assert kinds(run(orders=[o], processor_txns=ts, order_refunds=shop), "sales") == ["currency", "refund"]


def test_chargebacks():
    cb = txn("c1", "-50.00", type="chargeback", related_txn="t1", created_at="2026-06-10 10:00:00")
    won = txn("c2", "50.00", type="chargeback_reversal", related_txn="t1", created_at="2026-06-20 10:00:00")
    r = run(orders=[order()], processor_txns=[txn(), cb, won])
    assert kinds(r, "sales") == ["chargeback", "chargeback_reversal", "exact"]
    by_order = run(orders=[order()], processor_txns=[txn(), cb | {"related_txn": ""}])
    assert kinds(by_order, "sales") == ["chargeback", "exact"]
    again = cb | {"txn_id": "c9", "created_at": "2026-06-11 10:00:00"}
    twice = run(orders=[order()], processor_txns=[txn(), cb, again])
    assert asked(twice, "sales") == {"txn:c9": "chargeback_unknown"}  # more than was charged
    assert asked(run(processor_txns=[cb | {"related_txn": ""}]), "sales") == {"txn:c1": "chargeback_unknown"}


# ── payouts ──────────────────────────────────────────────────────────────────────────────────────


def pline(i, gross, fee="0.00", pid="P1", **kw):
    return {"txn_id": i, "gross": gross, "fee": fee, "payout_id": pid} | kw


def test_payout_is_gross_minus_fees_to_the_cent():
    ts = [pline("a", "50.00", "0.95"), pline("b", "20.00", "0.53")]
    r = run(processor_txns=ts, payouts=[{"payout_id": "P1", "amount": "68.52"}])
    assert kinds(r, "payouts") == ["payout"] and r.proofs["payouts"].components == {"processor_fee": Decimal("1.48")}
    off = run(processor_txns=ts[:1], payouts=[{"payout_id": "P1", "amount": "49.04"}])
    assert asked(off, "payouts") == {"payout:P1": "payout_does_not_add_up"}
    assert off.asks[0].candidates[0].components[-1] == Component("processor_difference", Decimal("0.01"), Decimal("0.01"))


def test_a_fee_line_without_gross_moves_the_payout():
    fee = pline("f", "0.00", "5.00", type="fee_adjustment")
    r = run(processor_txns=[pline("a", "50.00"), fee], payouts=[{"payout_id": "P1", "amount": "45.00"}])
    assert kinds(r, "payouts") == ["payout"] and r.proofs["payouts"].left_total == Decimal("45.00")


def test_a_late_line_fills_the_gap_only_when_one_can():
    payout = [{"payout_id": "P1", "amount": "70.00"}]
    r = run(processor_txns=[pline("a", "50.00"), pline("b", "20.00", pid="")], payouts=payout)
    assert kinds(r, "payouts") == ["late_line"]
    three = [pline("a", "50.00"), pline("b", "20.00", pid=""), pline("c", "20.00", pid="")]
    twins = run(processor_txns=three, payouts=payout)
    assert asked(twins, "payouts") == {"payout:P1": "lines_fill_twice"} and len(twins.asks[0].candidates) == 3
    late = [pline("a", "50.00"), pline("b", "20.00", pid="", created_at="2026-05-10 10:00:00")]
    assert asked(run(processor_txns=late, payouts=payout), "payouts") == {"payout:P1": "payout_does_not_add_up"}
    ts = [pline("a", "50.00"), pline("a2", "30.00", pid="P2"), pline("b", "20.00", pid="")]
    both = run(processor_txns=ts, payouts=[*payout, {"payout_id": "P2", "amount": "50.00"}])
    assert set(asked(both, "payouts")) == {"payout:P1", "payout:P2"}  # one line cannot be in two payouts


def test_payout_without_lines_or_with_foreign_lines():
    assert asked(run(payouts=[{"payout_id": "P1", "amount": "5.00"}]), "payouts") == {"payout:P1": "payout_without_lines"}
    r = run(processor_txns=[pline("a", "5.00", processor="paylink")], payouts=[{"payout_id": "P1", "amount": "5.00"}])
    assert asked(r, "payouts") == {"payout:P1": "payout_without_lines"}


def test_foreign_payout_keeps_its_fee_in_its_own_currency():
    ts = [pline("a", "100.00", "3.00", settle_currency="GBP")]
    r = run(processor_txns=ts, payouts=[{"payout_id": "P1", "amount": "97.00", "currency": "GBP"}])
    comps = {c.kind: c for c in r.matches[-1].components}
    assert comps["processor_fee"].amount == Decimal("3.00") and comps["processor_fee"].base == Decimal("3.45")
    assert r.proofs["payouts"].ties


# ── people ───────────────────────────────────────────────────────────────────────────────────────


def test_a_chosen_answer_is_made_first_and_ties():
    g = {"invoices": [inv(), inv("INV-2026-0002")], "bank_lines": [bank()]}
    a = run(**g).asks[0]
    d = Decision("choose", a.leg, a.key, a.pivot, a.candidates[1], "Ada", "she called")
    r = run([d], **g)
    m = r.matches[0]
    assert not r.asks and m.status == "confirmed" and m.by == "Ada" and "she called" in m.why[-1] and r.ties


def test_leave_open_and_undo():
    g = {"invoices": [inv(), inv("INV-2026-0002")], "bank_lines": [bank()]}
    a = run(**g).asks[0]
    r = run([Decision("leave", a.leg, a.key, a.pivot)], **g)
    assert not r.asks and not r.matches and r.legs["cash"].open("bank:b1")
    e = {"invoices": [inv()], "bank_lines": [bank(text="INV-2026-0001")]}
    m = run(**e).matches[0]
    r = run([Decision("undo", m.leg, m.key, reason="not ours", items=m.items)], **e)
    assert not r.matches and asked(r, "cash") == {"bank:b1": "undone"} and "not ours" in r.asks[0].question


def test_decisions_that_no_longer_apply_are_stale_not_fatal():
    c = Candidate("exact", (("invoice:GONE", None),), (("bank:b1", None),), (), ())
    ds = [
        Decision("choose", "cash", "k", "bank:b1", c),
        Decision("leave", "cash", "k", "bank:zz"),
        Decision("leave", "moon", "k", "x"),
    ]
    r = run(ds, invoices=[inv()], bank_lines=[bank()])
    assert len(r.stale) == 3 and kinds(r, "cash") == ["exact"]


def test_rows_without_a_rate_are_outside_and_said_so():
    w = world(bank_lines=[bank(currency="CHF"), bank("b2")])
    assert [x[:2] for x in w.excluded] == [("bank_lines", "b1")] and len(w.cash_right) == 1


def test_a_rate_older_than_a_week_is_not_used():
    rates = [{"day": "2026-06-01", "currency": "USD", "rate": "0.900000"}]
    w = world(
        bank_lines=[bank(currency="USD", booked_on="2026-06-08"), bank("b2", currency="USD", booked_on="2026-06-09")],
        fx_rates=rates,
    )
    assert [x[1] for x in w.excluded] == ["b2"] and w.cash_right[0].base == Decimal("450.00")


def test_unknown_settings_are_refused():
    with pytest.raises(ValueError, match="unknown keys"):
        settings(colour="blue")


# ── the ledger itself ────────────────────────────────────────────────────────────────────────────


def leg():
    w = world(invoices=[inv()], bank_lines=[bank(), bank("b2", "100.00"), bank("b3", "50.00", currency="USD")])
    return Leg("cash", w.cash_left, w.cash_right)


INV = ("invoice:INV-2026-0001", None)


def test_a_match_that_is_off_by_a_cent_cannot_be_made():
    lg = leg()
    one = Component("bank_charge", Decimal("0.01"), Decimal("0.01"))
    with pytest.raises(TieError, match="off by"):
        lg.build("exact", [INV], [("bank:b1", None)], [one])
    with pytest.raises(TieError, match="off by"):
        lg.build("exact", [INV], [("bank:b2", None)])
    with pytest.raises(TieError, match="off by"):  # the component's two numbers must agree too
        lg.build("fee", [INV], [("bank:b2", None)], [Component("bank_charge", Decimal("399.99"), Decimal("400.00"))])
    for amount in ("500.01", "-1.00", "0.00"):
        with pytest.raises(TieError, match="left"):
            lg.build("partial", [(INV[0], Decimal(amount))], [("bank:b1", None)])
    with pytest.raises(TieError, match="wrong side"):
        lg.build("exact", [("bank:b1", None)], [INV])
    with pytest.raises(TieError, match="each once"):
        lg.build("exact", [], [("bank:b1", None), ("bank:b1", None)])
    with pytest.raises(TieError, match="each once"):
        lg.build("exact", [], [])
    m = lg.commit(lg.build("exact", [INV], [("bank:b1", None)]))
    with pytest.raises(TieError, match="already"):
        lg.build("exact", [INV], [("bank:b2", None)])
    assert m.base == Decimal("500.00") and prove(lg).ties


def test_in_one_foreign_currency_a_cent_is_not_called_a_rate():
    w = world(invoices=[inv(amount="100.00", currency="USD")], bank_lines=[bank(amount="99.99", currency="USD")])
    lg = Leg("cash", w.cash_left, w.cash_right)
    with pytest.raises(TieError, match=r"off by 0.01 USD"):
        lg.build("exact", [INV], [("bank:b1", None)])
    with pytest.raises(TieError, match="off by"):  # a charge named in euro does not explain dollars
        lg.build("fee", [INV], [("bank:b1", None)], [Component("bank_charge", Decimal("0.01"), Decimal("0.01"), "EUR")])
    m = lg.build("fee", [INV], [("bank:b1", None)], [Component("bank_charge", Decimal("0.01"), Decimal("0.01"), "USD")])
    assert sum(c.base for c in m.components) == w.cash_left[0].base - w.cash_right[0].base


def test_parts_of_a_foreign_item_lose_nothing():
    w = world(
        invoices=[inv(amount="100.00", currency="USD")],
        bank_lines=[bank(f"b{n}", "33.33", currency="USD") for n in (1, 2)] + [bank("b3", "33.34", currency="USD")],
    )
    lg = Leg("cash", w.cash_left, w.cash_right)
    for n, a in ((1, "33.33"), (2, "33.33")):
        lg.commit(lg.build("partial", [(INV[0], Decimal(a))], [(f"bank:b{n}", None)]))
    lg.commit(lg.build("partial", [INV], [("bank:b3", None)]))
    assert lg.rem[INV[0]] == 0 and lg.remb[INV[0]] == 0 and prove(lg).ties


def test_the_proof_does_not_believe_the_running_balances():
    lg = leg()
    lg.commit(lg.build("exact", [INV], [("bank:b1", None)]))
    lg.rem["bank:b2"] = lg.remb["bank:b2"] = Decimal("0.00")  # a lie in the balances changes nothing
    assert prove(lg).right_open == Decimal("145.00")
    lg.matches.append(lg.matches[0])  # the same match twice: more than the item has
    with pytest.raises(TieError, match="was allocated"):
        prove(lg)


def test_the_proof_finds_a_forged_match():
    """A match that went round ``build``: the proof shows by how much it is off, with and without its components."""
    lg = leg()
    m = lg.build("exact", [INV], [("bank:b1", None)])
    short = Match("cash", "exact", "auto", m.left, (Alloc("bank:b2", Decimal("100.00"), Decimal("100.00")),), (), ())
    lg.matches = [short]
    p = prove(lg)
    assert p.difference == Decimal("400.00") and not p.ties and p.leak == 0
    lg.matches = [replace(short, components=(Component("write_off", Decimal("399.00"), Decimal("399.00")),))]
    assert prove(lg).difference == Decimal("1.00")
    lg.matches = [replace(short, components=(Component("write_off", Decimal("400.00"), Decimal("400.00")),))]
    assert prove(lg).ties


def test_the_proof_finds_a_match_of_unknown_items():
    lg, other = leg(), leg()
    m = other.commit(other.build("exact", [INV], [("bank:b1", None)]))
    del lg.left[INV[0]]
    lg.matches.append(m)
    with pytest.raises(TieError, match="not in the leg"):
        prove(lg)


def test_the_same_item_on_both_sides_is_refused():
    w = world(invoices=[inv()])
    with pytest.raises(TieError):
        Leg("cash", w.cash_left, w.cash_left)


# ── text ─────────────────────────────────────────────────────────────────────────────────────────


def test_names():
    assert same_name("TARN SUPPLY LTD", "Tarn Supply Ltd") and same_name("TARN SUPPLY", "Tarn Supply Ltd")
    for a, b in (("Marl Interio", "Marl Interiors AB"), ("MARN INTERIORS", "Marl Interiors"), ("Supply Tarn", "Tarn Supply")):
        assert alike(a, b) and not same_name(a, b)  # enough to ask, not enough to book
    assert not alike("Tarn Supply 2", "Tarn Supply 3") and not alike("", "x") and not alike("Tarn", "Lark")
    two = Parties(["Tarn Supply Ltd", "Tarn Supply GmbH", "Lark AB"])
    assert two.exact("TARN SUPPLY GMBH") == "Tarn Supply GmbH" and two.exact("TARN SUPPLY") is None and two.unclear("TARN SUPPLY")
    assert two.exact("Lark") == "Lark AB" and not two.unclear("Lark") and two.exact("Larks") is None
    assert two.like("Tarn Suply Ltd") and two.like("Nobody Else") == [] and two.exact("") is None
    assert two.mentioned("thanks from tarn supply") == ["Tarn Supply GmbH", "Tarn Supply Ltd"] and two.mentioned("lark") == []


def test_references():
    r = References(["INV-2026-0001", "INV-2026-00012", "AB1", "X-20260001"])
    assert r.find("INV-2026-00012") == ["INV-2026-00012"] and r.find("INV 2026 0001 x") == ["INV-2026-0001"]
    assert r.find("20260001") == []  # two documents share this number: no evidence
    assert r.find("INV-2026-000123") == []
    assert r.scan("INV-2026-0001 INV-777") == Named(["INV-2026-0001"], [], True)
    assert r.scan("INV-2026-0001 INV-77") == Named(["INV-2026-0001"], [], True)
    assert r.scan("INV-2026-0001 INV-7") == Named(["INV-2026-0001"], [], False)
    assert References([]).scan("INV-1") == Named()
    assert r.scan("for 00012") == Named([], ["INV-2026-00012"]) and r.scan("for 00012,50") == Named()
    order = References(["INV-2026-0001"], [("880334", "INV-2026-0001")])
    assert order.scan("Bestellung 880334").weak == ["INV-2026-0001"] and order.scan("1880334").weak == []


def test_subsets():
    pool = [(str(n), Decimal(n)) for n in range(1, 8)]
    assert ("1", "2", "4") in subsets(pool, Decimal(7), limit=10).found
    assert subsets(pool, Decimal(7), min_size=1).found[0] == ("7",) and subsets(pool, Decimal(28)).only == tuple("1234567")
    assert len(subsets(pool, Decimal(8), limit=2).found) == 2 and subsets(pool, Decimal(8)).only is None
    big = [(f"i{n}", Decimal(n)) for n in range(100)]
    many = subsets(big, Decimal(150), limit=3)
    assert len(many.found) == 3 and not many.complete
    assert subsets(big, Decimal(50), min_size=1).found[0] == ("i50",)
    lone = [*((f"i{n}", Decimal(n * 1000)) for n in range(1, 17)), ("x", Decimal(7))]
    assert (
        subsets(lone, Decimal(1007)).found == [("i1", "x")] and subsets(lone, Decimal(1007)).only is None
    )  # 17 items: not all seen
    assert subsets(lone[1:], Decimal(2007)).only == ("i2", "x")
    three = subsets([(f"i{n:02d}", Decimal(2**n)) for n in range(30)], Decimal(1 + 2 + 2**29))
    assert three.found == [("i00", "i01", "i29")] and not three.complete


def test_the_result_is_the_same_whatever_the_order_of_the_rows(month_rows):
    from totalsmatch.world import build

    a = reconcile(build(month_rows, settings()))
    b = reconcile(build({k: list(reversed(v)) for k, v in month_rows.items()}, settings()))
    assert sorted(m.key for m in a.matches) == sorted(m.key for m in b.matches)
    assert sorted(x.key for x in a.asks) == sorted(x.key for x in b.asks)
