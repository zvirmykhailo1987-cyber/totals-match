# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One test per rule of the bank side: what is matched, and above all what is not."""

from decimal import Decimal

import pytest
from conftest import asked, kinds, run, settings


def cash(res):
    return kinds(res, "cash"), asked(res, "cash")


def inv(i="INV-2026-0001", amount="500.00", **kw):
    return {"invoice_id": i, "amount": amount} | kw


def bank(i="b1", amount="500.00", text="", who="TARN SUPPLY LTD", **kw):
    return {"line_id": i, "amount": amount, "text": text, "counterparty": who} | kw


def pay(i="PCW3000X11", amount="100.00", **kw):
    return {"payout_id": i, "amount": amount} | kw


def pbank(i="b1", amount="100.00", text="CARDWAY SETTLEMENT", day="2026-06-03"):
    return bank(i, amount, text, "CARDWAY PAYMENTS", booked_on=day)


def ask1(reason, i="b1"):
    return ([], {f"bank:{i}": reason})


# ── payouts ──────────────────────────────────────────────────────────────────────────────────────


def test_bank_payout_by_number_and_by_day():
    assert cash(run(payouts=[pay()], bank_lines=[pbank(text="CARDWAY PCW3000X11", day="2026-06-29")])) == (["exact"], {})
    assert cash(run(payouts=[pay()], bank_lines=[pbank()])) == (["exact"], {})
    assert cash(run(payouts=[pay()], bank_lines=[pbank(day="2026-06-08")])) == (["exact"], {})
    assert cash(run(payouts=[pay()], bank_lines=[pbank(day="2026-06-09")])) == ask1("payout_unknown")
    assert cash(run(payouts=[pay()], bank_lines=[pbank(day="2026-06-01")])) == ask1("payout_unknown")
    assert cash(run(payouts=[pay()], bank_lines=[pbank(text="x") | {"counterparty": "X"}])) == ([], {})


def test_a_descriptor_counts_at_the_start_of_a_word_only():
    assert cash(run(payouts=[pay()], bank_lines=[pbank(text="X", day="2026-06-03") | {"counterparty": "DISCARDWAY"}])) == ([], {})


def test_bank_payout_grouped_split_charged():
    two = [pay(), pay("PCW3001X11", "30.00", arrival_date="2026-06-04")]
    assert cash(run(payouts=two, bank_lines=[pbank(amount="130.00", day="2026-06-04")])) == (["grouped"], {})
    assert cash(run(payouts=two, bank_lines=[pbank(amount="130.00", text="CARDWAY PCW3000X11 PCW3001X11")])) == (["grouped"], {})
    off = run(payouts=two, bank_lines=[pbank(amount="131.00", text="CARDWAY PCW3000X11 PCW3001X11")])
    assert cash(off) == ask1("group_differs")
    assert cash(run(payouts=[pay()], bank_lines=[pbank(amount="40.00"), pbank("b2", "60.00")])) == (["split"], {})
    cited = [pbank(amount="40.00", text="PCW3000X11 CARDWAY"), pbank("b2", "60.00", "PCW3000X11 CARDWAY")]
    assert cash(run(payouts=[pay()], bank_lines=cited)) == (["split"], {})
    big = [pay(amount="300.00")]
    on = settings(book_listed_charges=True)
    r = run(payouts=big, bank_lines=[pbank(amount="285.00")], settings=on)
    assert cash(r) == (["fee"], {}) and r.proofs["cash"].components == {"bank_charge": Decimal("15.00")}
    assert cash(run(payouts=big, bank_lines=[pbank(amount="285.00")])) == ask1("amount_only_near")
    cited = [pbank(amount="288.00", text="CARDWAY PCW3000X11")]
    assert cash(run(payouts=big, bank_lines=cited, settings=on)) == (["fee"], {})
    assert cash(run(payouts=big, bank_lines=cited)) == ask1("amount_differs")
    assert cash(run(payouts=big, bank_lines=[pbank(amount="286.00", text="CARDWAY PCW3000X11")])) == ask1("amount_differs")
    small = [pbank(amount="85.00", text="CARDWAY PCW3000X11")]  # a charge of 15 is not small against 100
    assert cash(run(payouts=[pay()], bank_lines=small)) == ask1("amount_differs")


def test_equal_payouts_are_paired_only_when_all_are_there():
    two = [pay(), pay("PCW3001X11", arrival_date="2026-06-05")]
    r = run(payouts=two, bank_lines=[pbank(), pbank("b2", day="2026-06-05")])
    assert cash(r) == (["exact", "exact"], {})
    assert {m.items for m in r.legs["cash"].matches} == {("payout:PCW3000X11", "bank:b1"), ("payout:PCW3001X11", "bank:b2")}
    assert cash(run(payouts=two, bank_lines=[pbank(day="2026-06-05")])) == ask1("equal_payouts")
    near = [pay(), pay("PCW3001X11", arrival_date="2026-06-04")]  # a day apart: either line may be either payout
    assert cash(run(payouts=near, bank_lines=[pbank(), pbank("b2", day="2026-06-04")]))[0] == []
    late = run(payouts=two, bank_lines=[pbank(day="2026-06-06"), pbank("b2", day="2026-06-08")])
    assert late.legs["cash"].matches == []


def test_a_payout_that_arrives_twice():
    ls = [pbank(text="CARDWAY PCW3000X11"), pbank("b2", "70.00", "CARDWAY PCW3000X11")]
    assert cash(run(payouts=[pay()], bank_lines=ls)) == (["exact"], {"bank:b2": "paid_already"})


def test_foreign_payout_at_the_bank():
    p = pay(currency="GBP")
    assert cash(run(payouts=[p], bank_lines=[pbank(amount="114.20")])) == (["currency"], {})
    assert cash(run(payouts=[p], bank_lines=[pbank(amount="114.20", text="CARDWAY PCW3000X11")])) == (["currency"], {})
    assert cash(run(payouts=[p], bank_lines=[pbank(amount="109.00")])) == ask1("payout_unknown")


def test_two_explanations_are_a_question():
    ps = [
        pay(),
        pay("PCW3001X11", "30.00", arrival_date="2026-06-04"),
        pay("PCW3002X11", "330.00", arrival_date="2026-06-04"),
        pay("PCW3003X11", "285.00", arrival_date="2026-06-04"),
    ]
    r = run(payouts=ps, bank_lines=[pbank(amount="315.00", day="2026-06-04")])  # 30 + 285, or 330 less a charge of 15
    assert cash(r) == ask1("several_explanations") and len(r.asks[-1].candidates) == 2


def test_two_groups_in_a_row_that_both_add_up_are_a_question():
    ps = [
        pay(amount="300.00", arrival_date="2026-06-03"),
        pay("PCW3001X11", "200.00", arrival_date="2026-06-03"),
        pay("PCW3002X11", "250.00", arrival_date="2026-06-04"),
        pay("PCW3003X11", "250.00", arrival_date="2026-06-04"),
    ]
    r = run(payouts=ps, bank_lines=[pbank(amount="500.00", day="2026-06-04")])  # 300 + 200, or 250 + 250: both certain
    assert cash(r) == ask1("several_explanations") and [c.kind for c in r.asks[-1].candidates] == ["grouped", "grouped"]


def test_two_payouts_less_different_charges():
    ps = [pay(amount="330.00"), pay("PCW3001X11", "327.00")]  # 330 less 15, or 327 less 12
    r = run(payouts=ps, bank_lines=[pbank(amount="315.00")])
    assert cash(r) == ask1("several_explanations") and [c.kind for c in r.asks[-1].candidates] == ["fee", "fee"]


def test_a_payout_a_little_off_is_offered_not_taken():
    r = run(payouts=[pay()], bank_lines=[pbank(amount="97.00")])
    assert cash(r) == ask1("payout_unknown") and r.asks[-1].candidates[0].kind == "processor_difference"


# ── ads and fees ─────────────────────────────────────────────────────────────────────────────────


def ad(day, spend, **kw):
    return {"platform": "adnet", "day": f"2026-06-{day:02d}", "spend": spend} | kw


def adbank(amount, day, i="b1"):
    return bank(i, amount, "ADNET ADS", "ADNET", booked_on=f"2026-06-{day:02d}")


def test_ad_bill_is_days_in_a_row_from_the_first_unbilled():
    days = [ad(1, "10.00"), ad(2, "11.00"), ad(3, "12.00"), ad(4, "21.00")]
    r = run(ad_spend=days, bank_lines=[adbank("-33.00", 4)])
    assert cash(r) == (["grouped"], {}) and len(r.matches[0].left) == 3
    r = run(ad_spend=days, bank_lines=[adbank("-21.00", 5)])  # days 1 and 2, or day 4: the first unbilled day decides
    assert [a.item for a in r.matches[0].left] == ["ad:adnet|2026-06-01|EUR", "ad:adnet|2026-06-02|EUR"]
    r = run(ad_spend=days, bank_lines=[adbank("-34.00", 5)])
    assert cash(r) == ask1("ad_bill_differs") and r.asks[0].candidates[0].kind == "ad_difference"
    far = run(ad_spend=days, bank_lines=[adbank("-400.00", 5)])
    assert cash(far) == ask1("ad_bill_differs") and not far.asks[0].candidates
    many = run(ad_spend=[ad(1, "10.00"), ad(2, "7.00"), ad(3, "7.00")], bank_lines=[adbank("-7.00", 5)])
    assert cash(many) == ask1("several_explanations")
    assert cash(run(ad_spend=[ad(5, "10.00")], bank_lines=[adbank("-10.00", 4)])) == ask1("ad_bill_differs")  # not spent yet


def test_campaigns_of_one_day_are_one_line():
    r = run(ad_spend=[ad(1, "10.00"), ad(1, "5.00", campaign="d")], bank_lines=[adbank("-15.00", 2)])
    assert cash(r) == (["grouped"], {}) and len(r.matches[0].left) == 1


def test_the_days_of_a_bill_in_question_are_not_given_to_the_next():
    days = [ad(1, "10.00"), ad(2, "11.00"), ad(3, "12.00"), ad(4, "13.00")]
    r = run(ad_spend=days, bank_lines=[adbank("-20.50", 3), adbank("-25.00", 5, "b2")])
    assert cash(r) == (["grouped"], {"bank:b1": "ad_bill_differs"})
    days = [ad(1, "10.00"), ad(2, "15.00"), ad(3, "12.00"), ad(4, "13.00")]
    r = run(ad_spend=days, bank_lines=[adbank("-24.50", 3), adbank("-25.00", 5, "b2")])  # days 1 and 2 are 25.00 too
    assert [a.item for a in r.matches[0].left] == ["ad:adnet|2026-06-03|EUR", "ad:adnet|2026-06-04|EUR"]


def test_foreign_ad_bill():
    days = [{"platform": "socialads", "day": f"2026-06-0{d}", "spend": "100.00", "currency": "USD"} for d in (1, 2)]
    b = bank("b1", "-181.00", "SOCIALADS IRELAND", "SOCIALADS", booked_on="2026-06-03")
    assert cash(run(ad_spend=days, bank_lines=[b])) == (["currency"], {})
    assert cash(run(ad_spend=days, bank_lines=[b | {"amount": "-190.00"}])) == ask1("ad_bill_differs")


def test_bank_fees_are_small_debits_the_bank_names():
    assert cash(run(bank_lines=[bank(amount="-14.90", text="ACCOUNT FEE", who="BANK")])) == (["bank_fee"], {})
    assert cash(run(bank_lines=[bank(amount="-114.90", text="ACCOUNT FEE", who="BANK")])) == ([], {})
    assert cash(run(bank_lines=[bank(amount="14.90", text="ACCOUNT FEE", who="BANK")])) == ([], {})


# ── invoices ─────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["INV-2026-0001", "inv 2026 0001", "Invoice 20260001 thanks", "RE: 2026-0001", "INV2026/0001"])
def test_invoice_number_however_it_is_typed(text):
    assert cash(run(invoices=[inv()], bank_lines=[bank(text=text, who="ANY PAYER")])) == (["exact"], {})


def test_invoice_by_payer_and_amount():
    one = [inv()]
    assert cash(run(invoices=one, bank_lines=[bank()])) == (["exact"], {})
    assert cash(run(invoices=[inv(), inv("INV-2026-0002")], bank_lines=[bank()])) == ask1("several_explanations")
    both = cash(run(invoices=one, bank_lines=[bank(), bank("b2")]))
    assert both == ([], {"bank:b1": "two_payments_one_invoice", "bank:b2": "two_payments_one_invoice"})
    assert cash(run(invoices=one, bank_lines=[bank(who="SOMEBODY ELSE")])) == ask1("amount_only")
    assert cash(run(invoices=one, bank_lines=[bank(amount="123.45")])) == ask1("on_account")
    assert cash(run(invoices=one, bank_lines=[bank(amount="-123.45")])) == ask1("on_account")
    assert cash(run(invoices=[inv(issued_on="2026-06-25")], bank_lines=[bank()])) == ([], {})  # paid before it existed


def test_an_invoice_in_question_is_not_given_to_another_payment():
    r = run(invoices=[inv()], bank_lines=[bank(amount="495.00", text="INV-2026-0001"), bank("b2")])
    assert cash(r) == ([], {"bank:b1": "short_payment", "bank:b2": "two_payments_one_invoice"})


def test_sums_of_invoices_without_a_number():
    three = [inv(amount="100.00"), inv("INV-2026-0002", "251.00"), inv("INV-2026-0003", "40.00")]
    assert cash(run(invoices=three, bank_lines=[bank(amount="351.00")])) == (["grouped"], {})
    four = [*three, inv("INV-2026-0004", "311.00")]
    assert cash(run(invoices=four, bank_lines=[bank(amount="351.00")])) == ask1("several_explanations")


def test_a_slip_in_the_number_and_an_unknown_number():
    assert cash(run(invoices=[inv()], bank_lines=[bank(text="INV-2026-0011")])) == ask1("unknown_number")
    assert cash(run(invoices=[inv()], bank_lines=[bank(text="INV-2026-7788")])) == ask1("unknown_number")


def test_partial_then_the_rest_then_once_more():
    ls = [bank(amount="200.00", text="INV-2026-0001"), bank("b2", "300.00", "INV-2026-0001", booked_on="2026-06-25")]
    r = run(invoices=[inv()], bank_lines=ls)
    assert cash(r) == (["instalments"], {}) and not r.legs["cash"].open("invoice:INV-2026-0001")
    again = run(invoices=[inv()], bank_lines=[*ls, bank("b3", "300.00", "INV-2026-0001", booked_on="2026-06-28")])
    assert cash(again) == ([], dict.fromkeys(("bank:b1", "bank:b2", "bank:b3"), "short_payment"))  # 200 + 300 twice: which?
    said = [
        bank(amount="200.00", text="part payment INV-2026-0001"),
        bank("b2", "300.00", "rest of INV-2026-0001", booked_on="2026-06-25"),
    ]
    assert cash(run(invoices=[inv()], bank_lines=said)) == (["instalments"], {})


def test_paid_twice_is_owed_back():
    r = run(invoices=[inv()], bank_lines=[bank(text="INV-2026-0001"), bank("b2", text="INV-2026-0001", booked_on="2026-06-25")])
    assert cash(r) == (["duplicate", "exact"], {}) and r.proofs["cash"].components == {"duplicate": Decimal("-500.00")}


@pytest.mark.parametrize(
    ("amount", "want"),
    [
        ("485.00", ask1("short_payment")),  # a known bank charge: booked only when the settings say so
        ("495.00", ask1("short_payment")),
        ("475.00", ask1("short_payment")),  # exactly 5%
        ("474.99", ask1("short_payment")),
        ("100.00", ask1("short_payment")),
        ("510.00", ask1("overpaid")),
    ],
)
def test_amounts_around_the_invoice(amount, want):
    assert cash(run(invoices=[inv()], bank_lines=[bank(amount=amount, text="INV-2026-0001")])) == want


def test_every_offered_answer_ties_and_they_differ():
    for amount in ("495.00", "510.00"):
        a = run(invoices=[inv()], bank_lines=[bank(amount=amount, text="INV-2026-0001")]).asks[0]
        assert a.candidates and len({c.key for c in a.candidates}) == len(a.candidates)
    short = run(invoices=[inv()], bank_lines=[bank(amount="495.00", text="INV-2026-0001")]).asks[0]
    assert [c.kind for c in short.candidates] == ["partial", "fee", "write_off"]


def test_early_discount_only_in_time():
    ok = run(invoices=[inv()], bank_lines=[bank(amount="490.00", text="INV-2026-0001 skonto", booked_on="2026-06-11")])
    assert cash(ok) == (["discount"], {}) and ok.proofs["cash"].components == {"discount": Decimal("10.00")}
    late = run(invoices=[inv()], bank_lines=[bank(amount="490.00", text="INV-2026-0001 skonto", booked_on="2026-06-12")])
    assert cash(late) == ask1("late_discount") and "after 10 days" in late.asks[0].question


def test_number_and_amount_that_disagree():
    two = [inv(), inv("INV-2026-0002", "321.00")]
    r = run(invoices=two, bank_lines=[bank(amount="321.00", text="INV-2026-0001")])
    assert cash(r) == ask1("wrong_number") and [c.kind for c in r.asks[0].candidates] == ["exact", "partial"]


def test_an_answer_that_would_not_tie_is_not_offered():
    two = [inv(amount="100.00"), inv("INV-2026-0002", "321.00")]  # 321 cannot be a part of the 100 it names
    r = run(invoices=two, bank_lines=[bank(amount="321.00", text="INV-2026-0001")])
    assert cash(r) == ask1("wrong_number") and [c.kind for c in r.asks[0].candidates] == ["exact"]


def test_several_numbers():
    two = [inv(), inv("INV-2026-0002", "100.00")]
    t = "INV-2026-0001, INV-2026-0002"
    assert cash(run(invoices=two, bank_lines=[bank(amount="600.00", text=t)])) == (["grouped"], {})
    on = settings(book_listed_charges=True)
    assert cash(run(invoices=two, bank_lines=[bank(amount="585.00", text=t)], settings=on)) == ask1("group_differs")
    r = run(invoices=two, bank_lines=[bank(amount="500.00", text=t)])
    assert cash(r) == ask1("group_differs") and r.asks[0].candidates[0].kind == "exact"
    three = [*two, inv("INV-2026-0003", "77.00")]
    r = run(invoices=three, bank_lines=[bank(amount="677.00", text=t)])
    assert cash(r) == ask1("group_differs") and "INV-2026-0003" in r.asks[0].candidates[0].why[1]
    assert cash(run(invoices=two, bank_lines=[bank(amount="585.00", text=t + " INV-2026-9999")])) == ask1("group_differs")


def test_credit_notes():
    note = inv("CRN-2026-0009", "-50.00")
    assert cash(run(invoices=[inv(), note], bank_lines=[bank(amount="450.00", text="INV-2026-0001 CRN-2026-0009")])) == (
        ["grouped"],
        {},
    )
    assert cash(run(invoices=[note], bank_lines=[bank(amount="-50.00", text="refund CRN-2026-0009")])) == (["exact"], {})
    assert cash(run(invoices=[note], bank_lines=[bank(amount="-50.00")])) == (["exact"], {})
    assert cash(run(invoices=[note], bank_lines=[bank(amount="-40.00", text="CRN-2026-0009")])) == ask1("amount_differs")


def test_an_unknown_number_stops_a_part_payment():
    r = run(invoices=[inv()], bank_lines=[bank(amount="300.00", text="INV-2026-0001 INV-2026-99")])
    assert cash(r) == ask1("unknown_number")
    r = run(invoices=[inv()], bank_lines=[bank(amount="300.00", text="INV-2026-0001 part payment June")])
    assert cash(r) == ask1("short_payment")


def test_foreign_invoice():
    i = inv(amount="1000.00", currency="USD")
    r = run(invoices=[i], bank_lines=[bank(amount="905.00", text="INV-2026-0001")])
    assert cash(r) == (["currency"], {}) and r.proofs["cash"].components == {"fx_difference": Decimal("-5.00")}
    assert cash(run(invoices=[i], bank_lines=[bank(amount="905.00")])) == ask1("amount_only_near")
    assert cash(run(invoices=[i], bank_lines=[bank(amount="700.00", text="INV-2026-0001")])) == ask1("amount_differs")
    assert cash(run(invoices=[i], bank_lines=[bank(amount="950.00")])) == ask1("on_account")


def test_known_charge_without_a_number():
    assert cash(run(invoices=[inv()], bank_lines=[bank(amount="485.00")])) == ask1("amount_only_near")


def test_sister_companies():
    two = [inv(), inv("INV-2026-0002", "90.00", customer_name="Tarn Supply GmbH")]
    assert cash(run(invoices=two, bank_lines=[bank(who="TARN SUPPLY")])) == ask1("several_customers")
    assert cash(run(invoices=two, bank_lines=[bank(who="TARN SUPPLY LTD")])) == (["exact"], {})


def test_an_item_left_open_by_a_person_takes_no_second_payment():
    from totalsmatch.engine import Decision

    g = {"invoices": [inv()], "bank_lines": [bank(amount="495.00", text="INV-2026-0001")]}
    r = run([Decision("leave", "cash", "k", "invoice:INV-2026-0001")], **g)
    assert cash(r) == ([], {})
