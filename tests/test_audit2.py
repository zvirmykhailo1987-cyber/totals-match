# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What the second independent audit and the second blind run found, item by item, with variations of each case."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from conftest import asked, kinds, make_rows, run, settings, world

from totalsmatch import cli, evals, load, pipeline, snapshot
from totalsmatch.apiclient import ApiClient
from totalsmatch.audit import AuditLog
from totalsmatch.engine import Result
from totalsmatch.ledger import Item, Leg, TieError
from totalsmatch.lookup import lookup_matches
from totalsmatch.service import Books
from totalsmatch.sources import parse_csv, parse_date, parse_records
from totalsmatch.text import Parties, References, says_qualified, subsets
from totalsmatch.warehouse import connect, prepare
from totalsmatch.world import build, item_ids, read_folder

BANK = "line_id,account,booked_on,currency,amount,counterparty,text\n"
TARN = "Tarn Supply Ltd"
BACK = {"bank:B1": "maybe_taken_back", "bank:B2": "maybe_taken_back"}
ON = settings(book_listed_charges=True)


def inv(i="INV-2026-0901", amount="500.00", who=TARN, **kw):
    return {"invoice_id": i, "amount": amount, "customer_name": who} | kw


def line(i="B1", amount="500.00", who=TARN, text="", **kw):
    return {"line_id": i, "amount": amount, "counterparty": who, "text": text} | kw


def order(i="R1", total="100.00", **kw):
    return {"order_id": i, "total": total} | kw


def charge(i="t1", amount="100.00", ref="R1", **kw):
    return {"txn_id": i, "amount": amount, "gross": amount, "order_ref": ref} | kw


def cash(**kw):
    r = run(**kw)
    assert r.ties
    return kinds(r, "cash"), asked(r, "cash")


def matched(r: Result, leg="cash"):
    return [tuple(sorted(i.split(":", 1)[1] for i in m.items)) for m in r.legs[leg].matches]


def ask(reason, b="bank:B1"):
    return [], {b: reason}


# ── the official scoring command crashed ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("bare", [0, 1])
def test_the_baseline_sorts_documents_that_have_a_time_and_ones_that_do_not(bare, tmp_path):
    """An order paid by a charge (with a time) and named by an invoice (a day only), both with its amount."""
    rows = make_rows(
        orders=[order()],
        processor_txns=[charge()],
        invoices=[inv("INV-1", "100.00", order_ref="R1", issued_on="2026-06-01" if bare else "2026-05-30")],
    )
    assert len(lookup_matches(build(rows, settings()))) == 1
    from totalsmatch import synth

    folder = tmp_path / "set" / "w1"
    folder.mkdir(parents=True)
    for source, rs in rows.items():
        (folder / f"{source}.csv").write_text(synth.to_csv(source, rs, "plain"), encoding="utf-8", newline="\n")
    (folder / "settings.json").write_text("{}", encoding="utf-8")
    (folder / "truth.json").write_text('{"cases": []}', encoding="utf-8")
    assert evals.main(["--blind", str(tmp_path / "set"), "--out", str(tmp_path / "r.json")]) == 0


# ── C-1: an exactly named number is never taken for its neighbour ────────────────────────────────


@pytest.mark.parametrize(
    ("have", "named"),
    [
        (["A-101"], "A-102"),
        (["RE-2026-06-12"], "RE-2026-06-13"),
        (["INV-2026-0901"], "INV-2026-0902"),
        (["INV-2026-0901"], "INV-2026-0911"),
        (["INV-2026-0901"], "INV-2026-9001"),  # two neighbours swapped
        (["INV-2026-0901"], "INV 2026 901"),  # a digit missing
        (["INV-2026-0901"], "INV-2026-09011"),  # one too many
        (["F-12"], "F-13"),
        (["20460"], "20461"),
    ],
)
def test_c1_a_number_we_do_not_know_is_asked_about_even_when_it_is_one_digit_off(have, named):
    docs = [inv(i) for i in have]
    assert cash(invoices=docs, bank_lines=[line(text=f"Invoice {named}")]) == ask("unknown_number")


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("A-101", "A-102"),
        ("F-12", "F-13"),
        ("RE-2026-06-12", "RE-2026-06-13"),
        ("2026-06-12", "2026-06-22"),
        ("12/06/2026", "13/06/2026"),
        ("INV-2026-0901", "INV-2026-0902"),
        ("1217/26", "1218/26"),
    ],
)
def test_c1_the_number_that_is_written_decides(a, b):
    r = run(invoices=[inv(a), inv(b, issued_on="2026-06-02")], bank_lines=[line(text=f"payment {b} thanks")])
    assert matched(r) == [tuple(sorted(("B1", b)))] and not r.asks


def test_c1_a_date_as_a_number_needs_the_payer():
    docs = [inv("12.06.2026"), inv("13.06.2026", "700.00")]
    assert cash(invoices=docs, bank_lines=[line(who="Somebody Else", text="13.06.2026", amount="700.00")]) == ask("amount_only")
    r = run(invoices=docs, bank_lines=[line(text="13.06.2026", amount="700.00")])
    assert matched(r) == [("13.06.2026", "B1")]


def test_c1_numbers_are_found_as_typed_before_anything_else_is_tried():
    r = References(["A-1", "A-10", "2026-101", "X 2026-101 B"])
    assert r.find("A-10") == [] and r.scan("A-10").weak == ["A-10"]
    assert r.find("X 2026-101 B") == ["X 2026-101 B"] and r.find("2026-101") == ["2026-101"]


# ── C-2: money between own accounts ──────────────────────────────────────────────────────────────


def transfer(who="", a="SEPA TRANSFER", b="SEPA CREDIT TRANSFER"):
    return [
        line("B1", "-1000.00", who, a, account="A"),
        line("B2", "1000.00", who, b, account="B", booked_on="2026-06-21"),
    ]


def test_c2_a_customers_payment_is_not_the_other_end_of_our_rent():
    named = transfer(a="SEPA TRANSFER rent", b="SEPA CREDIT TRANSFER Tarn Supply Ltd INV-2026-0901")
    r = run(invoices=[inv(amount="1000.00")], bank_lines=named)
    assert matched(r) == [("B2", "INV-2026-0901")] and not r.asks
    mentioned = transfer(a="SEPA TRANSFER rent", b="SEPA CREDIT TRANSFER Tarn Supply Ltd")
    r = run(invoices=[inv(amount="1000.00")], bank_lines=mentioned)
    assert not r.matches and asked(r, "cash")["bank:B2"] == "name_only_like"


def test_c2_only_the_businesss_own_name_on_both_lines_books_a_transfer():
    me = settings(name="Fernhill Goods")
    for name in ("Fernhill Goods", "FERNHILL GOODS", "fernhill goods"):
        assert cash(bank_lines=transfer(name), settings=me) == (["own_transfer"], {})
    for name in ("", "SEPA", "Fernhill", "Goods Fernhill"):  # none, the same on both, half of it, another order: ask
        assert "own_transfer" not in cash(bank_lines=transfer(name), settings=me)[0]
    said = cash(bank_lines=transfer("SEPA", "Bank transfer salary", "Bank transfer loan"), settings=me)
    assert said == ([], {"bank:B1": "maybe_transfer", "bank:B2": "maybe_transfer"})
    quiet = cash(bank_lines=transfer("", "rent", "sundry"), settings=me)
    assert quiet == ([], {}), "nothing speaks of a transfer: both stay open"


def test_c2_a_transfer_that_could_be_two_is_asked_about():
    me = settings(name="Fernhill Goods")
    three = [*transfer("Fernhill Goods"), line("B3", "1000.00", "Fernhill Goods", "x", account="B", booked_on="2026-06-22")]
    r = run(bank_lines=three, settings=me)
    assert not r.matches and {c.kind for a in r.asks for c in a.candidates} == {"own_transfer"}
    twice = [*transfer("Fernhill Goods"), line("B4", "-1000.00", "Fernhill Goods", "x", account="A", booked_on="2026-06-21")]
    assert not run(bank_lines=twice, settings=me).matches
    one_account = [line("B1", "-1000.00", "Fernhill Goods"), line("B2", "1000.00", "Fernhill Goods", booked_on="2026-06-21")]
    assert "own_transfer" not in cash(bank_lines=one_account, settings=me)[0]
    nameless = [line("B1", "-1000.00", "", "TRANSFER"), line("B2", "1000.00", "", "TRANSFER", booked_on="2026-06-21")]
    assert cash(bank_lines=nameless, settings=me) == ([], {}), "in one account nothing is transferred"
    late = transfer("Fernhill Goods")
    late[1]["booked_on"] = "2026-06-29"
    assert "own_transfer" not in cash(bank_lines=late, settings=me)[0]


def test_c2_a_customer_with_our_own_name_is_still_a_customer():
    me = settings(name="Fernhill Goods")
    r = run(invoices=[inv(amount="1000.00", who="Fernhill Goods")], bank_lines=transfer("Fernhill Goods"), settings=me)
    assert "own_transfer" not in kinds(r, "cash")


# ── C-3: money that went back ────────────────────────────────────────────────────────────────────


def went_back(**kw):
    return [
        line(text="INV-2026-0901", booked_on="2026-06-05"),
        line("B2", "-500.00", TARN, "INV-2026-0901", booked_on="2026-06-10") | kw,
    ]


@pytest.mark.parametrize(
    "back",
    [
        {},
        {"text": "REVERSAL INV-2026-0901"},
        {"text": "RUECKLASTSCHRIFT INV-2026-0901", "counterparty": "Sparkasse Nord"},
        {"text": "Rückbuchung", "counterparty": "TARN SUPPLY LTD"},
        {"text": "R-TRANSACTION", "counterparty": ""},
        {"text": "unpaid", "counterparty": "TARN SUPPLY LTD"},
        {"text": "RETURNED DIRECT DEBIT", "counterparty": "Sparkasse Nord"},
        {"text": "ZWROT INV-2026-0901", "counterparty": "bank"},
        {"text": "no word at all", "counterparty": "tarn supply ltd"},
        {"booked_on": "2026-07-15"},  # 40 days: a direct debit has eight weeks
        {"amount": "-507.50", "text": "RETURNED UNPAID INV-2026-0901"},  # with the bank's charge
        {"amount": "-507.50", "text": "RETURNED UNPAID"},
    ],
)
def test_c3_what_went_back_leaves_the_invoice_to_a_person(back):
    r = run(invoices=[inv()], bank_lines=went_back(**back))
    assert not r.matches and asked(r, "cash") == BACK and r.legs["cash"].open("invoice:INV-2026-0901") and r.ties


@pytest.mark.parametrize(
    "text",
    [
        "INV-2026-0901 reverse charge",
        "INV-2026-0901 returned goods credited",
        "Recall Ltd INV-2026-0901",
        "Rückert INV-2026-0901",
    ],
)
def test_c3_a_word_in_a_payment_takes_nothing_back(text):
    assert cash(invoices=[inv()], bank_lines=[line(text=text)]) == (["exact"], {})


def test_c3_a_supplier_we_paid_the_same_amount_is_not_in_the_way():
    other = line("B2", "-500.00", "Some Supplier", "reverse charge invoice 77", booked_on="2026-06-10")
    assert cash(invoices=[inv()], bank_lines=[line(text="INV-2026-0901", booked_on="2026-06-05"), other]) == (["exact"], {})
    far = went_back(booked_on="2026-09-20")  # more than 90 days
    assert kinds(run(invoices=[inv()], bank_lines=far), "cash") == ["exact"]


def test_c3_what_the_numbers_decide_needs_no_question():
    too_much = [line(amount="530.00", text="INV-2026-0901"), line("B2", "-30.00", text="INV-2026-0901", booked_on="2026-06-24")]
    assert cash(invoices=[inv()], bank_lines=too_much) == (["instalments"], {})
    twice = [
        line(text="INV-2026-0901", booked_on="2026-06-10"),
        line("B2", text="INV-2026-0901", booked_on="2026-06-12"),
        line("B3", "-500.00", text="INV-2026-0901", booked_on="2026-06-15"),
    ]
    assert cash(invoices=[inv()], bank_lines=twice) == (["duplicate", "duplicate_refund", "exact"], {})
    note = [inv(), inv("CN-2026-0007", "-500.00")]
    refund = [line(text="INV-2026-0901"), line("B2", "-500.00", text="CN-2026-0007", booked_on="2026-06-24")]
    assert cash(invoices=note, bank_lines=refund) == (["exact", "exact"], {})
    by_another = [x | {"counterparty": "Unrelated"} for x in refund]
    assert cash(invoices=note, bank_lines=by_another) == (["exact", "exact"], {}), "its number and its amount are enough"


def test_c3_two_payments_and_a_return_by_somebody_else_are_a_question():
    twice = [
        line(text="INV-2026-0901", booked_on="2026-06-10"),
        line("B2", text="INV-2026-0901", booked_on="2026-06-12"),
        line("B3", "-500.00", "Somebody", "INV-2026-0901", booked_on="2026-06-15"),
    ]
    assert kinds(run(invoices=[inv()], bank_lines=twice), "cash") == []


def test_c3_money_that_went_out_and_came_in_again():
    two = [
        line("B1", "-80.00", "Waterworks", "posted in error"),
        line("B2", "80.00", "WATERWORKS", "correction", booked_on="2026-06-23"),
    ]
    assert cash(bank_lines=two) == ([], BACK)
    assert cash(bank_lines=[two[0], two[1] | {"counterparty": "Other"}]) == ([], {})
    assert cash(bank_lines=[two[0], two[1] | {"booked_on": "2026-06-19"}]) == ([], {"bank:B1": "maybe_taken_back"}), (
        "in before out as well"
    )
    paid = [line("B1", "-80.00", TARN, "goods"), line("B2", "80.00", TARN, "INV-2026-0901", booked_on="2026-06-23")]
    assert kinds(run(invoices=[inv(amount="80.00")], bank_lines=paid), "cash") == ["exact"]


def test_c3_a_payout_that_came_back_is_a_question():
    pay = [{"payout_id": "PCW3000", "amount": "100.00", "arrival_date": "2026-06-03"}]
    sent = [
        line("B1", "100.00", "CARDWAY", "PCW3000", booked_on="2026-06-03"),
        line("B2", "-100.00", "CARDWAY", "PCW3000", booked_on="2026-06-05"),
        line("B3", "100.00", "CARDWAY", "PCW3000", booked_on="2026-06-08"),
    ]
    r = run(payouts=pay, bank_lines=sent)
    assert not r.legs["cash"].matches and set(asked(r, "cash").values()) == {"maybe_taken_back"} and len(r.asks) >= 3
    assert any(c.kind == "exact" for a in r.asks for c in a.candidates), "the right answer is offered"
    silent = [x | {"text": "settlement"} for x in sent[:2]]
    assert not run(payouts=pay, bank_lines=silent).legs["cash"].matches


# ── C-4: customer tokens ─────────────────────────────────────────────────────────────────────────


def shops(guests=0, n=60, ours="shop-", theirs="cus_"):
    os_ = [order(f"R{k}", f"{20 + k}.00", customer_ref=f"{ours}{k}") for k in range(n)]
    ts = [charge(f"t{k}", f"{20 + k}.00", f"R{k}", customer_ref=f"{theirs}{k}") for k in range(n)]
    for g in range(guests):
        os_.append(order(f"G{g}", "9.00", customer_ref="guest"))
        ts.append(charge(f"g{g}", "9.00", f"G{g}", customer_ref="guest"))
    return {"orders": os_, "processor_txns": ts}


@pytest.mark.parametrize("guests", [0, 1, 5, 30])
def test_c4_a_token_both_sides_happen_to_use_makes_no_common_names(guests):
    r = run(**shops(guests))
    assert kinds(r, "sales") == ["exact"] * (60 + guests) and not r.asks


def test_c4_tokens_of_one_name_space_still_contradict():
    data = shops(ours="c", theirs="c")
    data["processor_txns"][3]["customer_ref"] = "c4"
    assert asked(run(**data), "sales") == {"txn:t3": "order_contradicted"}
    data["processor_txns"][3]["customer_ref"] = "guest"
    data["orders"] += [order(f"G{g}", "9.00", customer_ref="guest") for g in range(21)]
    assert asked(run(**data), "sales") == {}, "a token of everybody is nobody's"


def test_c4_a_shared_token_is_no_evidence_either():
    data = shops(0)
    data["orders"].append(order("R90", "7.00", customer_ref="guest"))
    data["processor_txns"].append(charge("t90", "7.00", "", customer_ref="guest", created_at="2026-06-01 15:00:00"))
    r = run(**data)
    assert asked(r, "sales") == {"txn:t90": "amount_only"}


# ── C-5: every item is in the totals ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "lines",
    [
        [("A", "1"), ("B", "1"), ("X", "A/1")],
        [("A", "1"), ("B", "1"), ("X", "A/1"), ("Y", "B/1")],
        [("A", "1"), ("B", "1"), ("X", "A/1"), ("Y", '["A", "1"]'), ("Z", '["X", "A/1"]')],
        [("A/1", "2"), ("A", "1/2"), ("B", "2"), ("B", "1/2")],
    ],
)
def test_c5_no_two_lines_share_an_id(lines):
    rows = [line(n, "100.00", account=a) for a, n in lines]
    r = run(bank_lines=rows)
    assert len(r.legs["cash"].right) == len(rows) and r.proofs["cash"].right_open == 100 * len(rows)
    ids = item_ids("bank", make_rows(bank_lines=rows)["bank_lines"], "line_id", "account")
    assert len(set(ids.values())) == len(lines)


def test_c5_plain_numbers_keep_their_plain_ids():
    rows = make_rows(bank_lines=[line("7", account="A"), line("8", account="B"), line("9", account="A"), line("9", account="B")])
    ids = item_ids("bank", rows["bank_lines"], "line_id", "account")
    assert sorted(ids.values()) == ["bank:7", "bank:8", "bank:A/9", "bank:B/9"]


def test_c5_a_leg_refuses_two_items_with_one_id():
    i = Item("bank:1", "bank", date(2026, 6, 1), Decimal(5), "EUR", Decimal(5))
    for left, right in (([i, replace(i, amount=Decimal(7))], []), ([], [i, i])):
        with pytest.raises(TieError, match="one id"):
            Leg("cash", left, right)


def test_c5_a_payout_number_that_is_not_there_is_nobody_elses():
    r = run(
        processor_txns=[charge("t1", "50.00", "", payout_id="P1", processor="paylink")],
        payouts=[{"payout_id": "P1", "amount": "50.00", "processor": "cardway"}],
    )
    assert not r.legs["payouts"].matches, "paylink's line is not in cardway's payout"


# ── H-1: listed bank charges ─────────────────────────────────────────────────────────────────────


def test_h1_the_setting_is_off_unless_told():
    from totalsmatch.world import Settings

    assert Settings().book_listed_charges is False and Settings.parse({}).book_listed_charges is False


SHORT = {"amount": "485.00", "text": "INV-2026-0901"}


def test_h1_off_means_asked_for_invoices_and_payouts():
    assert cash(invoices=[inv()], bank_lines=[line(**SHORT)]) == ask("short_payment")
    assert cash(invoices=[inv()], bank_lines=[line(**SHORT)], settings=ON) == (["fee"], {})
    pay = [{"payout_id": "PCW3000", "amount": "500.00", "arrival_date": "2026-06-19"}]
    for text in ("PCW3000", "settlement"):
        b = [line("B1", "485.00", "CARDWAY", text)]
        assert run(payouts=pay, bank_lines=b).legs["cash"].matches == []
        assert kinds(run(payouts=pay, bank_lines=b, settings=ON), "cash") == ["fee"]


@pytest.mark.parametrize(
    "text",
    [
        "INV-2026-0901 part payment, 15.00 follows",
        "INV-2026-0901 less 15.00 damaged box",
        "INV-2026-0901 Teilzahlung",
        "INV-2026-0901 withheld",
        "INV-2026-0901 gekürzt um Bruch",  # no word of any list: anything beside number and name is a reason to ask
        "INV-2026-0901 skonto",
    ],
)
def test_h1_words_stop_it(text):
    assert cash(invoices=[inv()], bank_lines=[line(amount="485.00", text=text)], settings=ON) == ask("short_payment")


@pytest.mark.parametrize("text", ["INV-2026-0901", "payment INV-2026-0901 TARN SUPPLY", "Rechnung Nr. INV-2026-0901, danke"])
def test_h1_number_name_and_the_usual_words_do_not(text):
    assert cash(invoices=[inv()], bank_lines=[line(amount="485.00", text=text)], settings=ON) == (["fee"], {})


def test_h1_credit_notes_discounts_and_currencies_stop_it():
    note = inv("CN-2026-0007", "-15.00")
    assert cash(invoices=[inv(), note], bank_lines=[line(**SHORT)], settings=ON) == ask("short_payment")
    other_note = inv("CN-2026-0007", "-40.00")
    assert cash(invoices=[inv(), other_note], bank_lines=[line(**SHORT)], settings=ON) == ask("short_payment")
    discount = [line(amount="735.00", text="INV-2026-0901", booked_on="2026-06-30")]  # 750 less 2% is 15 too
    assert cash(invoices=[inv(amount="750.00")], bank_lines=discount, settings=ON) == ask("late_discount")
    dollars = [line(currency="USD", **SHORT)]
    assert cash(invoices=[inv(currency="USD")], bank_lines=dollars, settings=ON) == ask("short_payment")
    pay = [{"payout_id": "PCW3000", "amount": "500.00", "arrival_date": "2026-06-19", "currency": "USD"}]
    b = [line("B1", "485.00", "CARDWAY", "PCW3000", currency="USD")]
    assert run(payouts=pay, bank_lines=b, settings=ON).legs["cash"].matches == []
    worded = [line("B1", "485.00", "CARDWAY", "PCW3000 less dispute")]
    pay[0]["currency"] = "EUR"
    assert run(payouts=pay, bank_lines=worded, settings=ON).legs["cash"].matches == []


def test_h1_a_charge_is_small():
    small = [line(amount="28.00", text="INV-2026-0901")]
    assert cash(invoices=[inv(amount="40.00")], bank_lines=small, settings=ON) == ask("short_payment")
    pay = [{"payout_id": "PCW3000", "amount": "100.00", "arrival_date": "2026-06-19"}]
    for text in ("PCW3000", "settlement"):
        b = [line("B1", "85.00", "CARDWAY", text)]
        assert run(payouts=pay, bank_lines=b, settings=ON).legs["cash"].matches == []


def test_h1_the_rest_of_an_invoice_less_a_charge_is_asked():
    two = [line(amount="200.00", text="INV-2026-0901"), line("B2", "285.00", text="INV-2026-0901", booked_on="2026-06-25")]
    b = Books(make_rows(invoices=[inv()], bank_lines=two), ON, AuditLog())
    part = next(a for a in b.result.asks if a.pivot == "bank:B1")
    b.answer(part.key, next(c.key for c in part.candidates if c.kind == "partial"), "Ada", "a part")
    assert asked(b.result, "cash") == {"bank:B2": "short_payment"} and "fee" not in kinds(b.result, "cash")


def test_h1_only_the_first_payment_of_an_invoice():
    two = [line(amount="200.00", text="INV-2026-0901"), line("B2", "285.00", text="INV-2026-0901", booked_on="2026-06-25")]
    r = run(invoices=[inv()], bank_lines=two, settings=ON)
    assert not r.matches and len(r.asks) == 2


# ── H-2: words never book a part ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "words",
    [
        "spare part returned",
        "fx rate 1.0812",
        "less deposit paid in May",
        "NOT a part payment, rest disputed",
        "final instalment, balance credited",
        "less 10% ritenuta d'acconto",
        "part payment 1 of 2",
        "Teilzahlung",
        "acconto",
    ],
)
def test_h2_less_than_due_is_asked_whatever_the_words(words):
    b = [line(amount="4100.00", text=f"INV-2026-0901 {words}")]
    assert cash(invoices=[inv(amount="5000.00")], bank_lines=b) == ask("short_payment")


def test_h2_parts_that_make_the_invoice_need_no_words():
    two = [line(amount="300.00", text="INV-2026-0901"), line("B2", "200.00", text="INV-2026-0901", booked_on="2026-06-25")]
    assert cash(invoices=[inv()], bank_lines=two) == (["instalments"], {})
    rival = [inv(), inv("INV-2026-0902", "200.00")]
    r = run(invoices=rival, bank_lines=two)
    assert not r.matches and asked(r, "cash")["bank:B2"] == "wrong_number", "200 is also exactly what another invoice asks"
    stranger = [two[0], two[1] | {"counterparty": "Somebody Else"}]
    assert "instalments" not in kinds(run(invoices=[inv()], bank_lines=stranger), "cash")
    unknown = [two[0], two[1] | {"text": "INV-2026-0901 INV-2026-7777"}]
    assert "instalments" not in kinds(run(invoices=[inv()], bank_lines=unknown), "cash")


# ── H-3: paid twice ──────────────────────────────────────────────────────────────────────────────


def twice(**kw):
    return [line(text="INV-2026-0901", booked_on="2026-06-05"), line("B2", text="INV-2026-0901", booked_on="2026-06-12") | kw]


def test_h3_a_duplicate_is_booked_only_when_nothing_else_can_be_meant():
    assert cash(invoices=[inv()], bank_lines=twice()) == (["duplicate", "exact"], {})
    for other in (
        [inv("INV-2026-0902", issued_on="2026-06-10")],  # the next of the same amount, open
        [inv("INV-2026-0902", "200.00", issued_on="2026-06-10"), inv("INV-2026-0903", "300.00", issued_on="2026-06-10")],
        [inv("INV-2026-0902", "512.00", issued_on="2026-06-10")],  # less a listed charge
        [inv("INV-2026-0902", "900.00", issued_on="2026-06-10")],  # on account
        [inv("INV-2026-0902", issued_on="2026-06-20")],  # issued a few days later
        [inv("INV-2026-0902", who="Tarn Supply GmbH", issued_on="2026-06-10")],  # of a sister company
    ):
        b = twice(counterparty="TARN SUPPLY LTD")
        assert "duplicate" not in kinds(run(invoices=[inv(), *other], bank_lines=b), "cash"), other


@pytest.mark.parametrize(
    "second",
    [
        {"counterparty": "Somebody Else"},
        {"counterparty": "TARN SUPLY LTD"},
        {"counterparty": ""},
        {"booked_on": "2026-06-20"},  # fifteen days
        {"booked_on": "2026-07-05"},  # a month: a standing order with an old number
        {"line_id": ""},  # without the bank's number it may be the pending line of the booked one
    ],
)
def test_h3_otherwise_it_is_a_question(second):
    r = run(invoices=[inv()], bank_lines=twice(**second))
    assert kinds(r, "cash") == ["exact"] and list(asked(r, "cash").values()) == ["paid_already"]


def test_h3_fourteen_days_are_still_days_later():
    assert kinds(run(invoices=[inv()], bank_lines=twice(booked_on="2026-06-19")), "cash") == ["duplicate", "exact"]


def test_h3_a_second_charge_and_another_order_of_the_amount():
    two = [charge(), charge("t2", created_at="2026-06-01 11:00:00")]
    assert kinds(run(orders=[order()], processor_txns=two), "sales") == ["duplicate", "exact"]
    for other in (
        order("R7", created_at="2026-05-29 10:00:00"),  # three days before, nobody's token
        order("R7", payment_method="paylink"),
        order("R7", customer_ref="c9"),
    ):
        r = run(orders=[order(), other], processor_txns=two)
        assert kinds(r, "sales") == ["exact"] and asked(r, "sales") == {"txn:t2": "second_order"}, other
    old = run(orders=[order(), order("R7", created_at="2026-05-20 10:00:00")], processor_txns=two)
    assert kinds(old, "sales") == ["duplicate", "exact"], "an unpaid order of twelve days ago is not in the way"
    tokens = shops(ours="c", theirs="c")
    tokens["orders"].append(order("R90", "300.00", customer_ref="c1"))
    tokens["processor_txns"] += [
        charge("t90", "300.00", "R90", customer_ref="c1"),
        charge("t91", "300.00", "R90", customer_ref="c2", created_at="2026-06-01 11:00:00"),
    ]
    assert "duplicate" not in kinds(run(**tokens), "sales"), "another customer's token"


# ── H-4: similar is not equal ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("customer", "payer"),
    [
        ("Meyer Bau GmbH", "Meier Bau GmbH"),
        ("Hotel Adler", "Hotel Adlerhof Betriebs AG"),
        ("Baker Smith Ltd", "Smith Baker Ltd"),
        ("Nordlys Marine AS", "Nordlys Marine AB"),
        ("Autohaus Nord GmbH", "Autohaus Sued GmbH"),
        ("Huber Anton", "Huber Antonia"),
        ("Lakeview Catering Ltd", "Lakeview"),
        ("Studio Conti Srl", "Conti"),
    ],
)
def test_h4_a_name_that_is_only_alike_books_nothing(customer, payer):
    docs = [inv(who=customer)]
    assert run(invoices=docs, bank_lines=[line(who=payer, text="thanks")]).matches == []
    short = [line(amount="490.00", who=payer, text="INV-2026-0901 skonto", booked_on="2026-06-05")]
    assert run(invoices=docs, bank_lines=short).matches == []
    parts = [
        line(amount="300.00", who=payer, text="INV-2026-0901"),
        line("B2", "200.00", who=payer, text="INV-2026-0901", booked_on="2026-06-25"),
    ]
    assert run(invoices=docs, bank_lines=parts).matches == []
    r = run(invoices=docs, bank_lines=[line(who=payer, text="INV-2026-0901")])
    assert kinds(r, "cash") == ["exact"], "the number and the amount are exact, and no other customer has that name"
    r = run(invoices=[*docs, inv("INV-2026-0905", "77.00", payer)], bank_lines=[line(who=payer, text="INV-2026-0901")])
    assert asked(r, "cash") == {"bank:B1": "other_customer"}


@pytest.mark.parametrize(
    ("customer", "payer"),
    [
        ("Müller & Söhne GmbH", "MUELLER + SOEHNE GMBH"),
        ("Müller & Söhne GmbH", "MULLER SOHNE"),
        ("Tarn Supply Ltd", "tarn  supply, LTD."),
        ("Pizzeria S.p.A.", "PIZZERIA SPA"),
        ("ТОВ Рукавичка", "Рукавичка"),
        ("Łódź Trade Sp. z o.o.", "LODZ TRADE SP. Z O.O."),
    ],
)
def test_h4_the_same_name_in_another_spelling_is_the_same_name(customer, payer):
    assert kinds(run(invoices=[inv(who=customer)], bank_lines=[line(who=payer, text="thanks")]), "cash") == ["exact"]


def test_h4_money_out_to_a_name_that_is_only_alike_stays_open():
    out = line(amount="-80.00", who="Furniture Supply", text="goods")
    assert cash(invoices=[inv()], bank_lines=[out]) == ([], {})
    assert cash(invoices=[inv()], bank_lines=[out | {"counterparty": TARN}]) == ask("on_account")
    assert cash(invoices=[inv()], bank_lines=[out | {"amount": "80.00"}]) == ask("on_account")


def test_h4_two_customers_of_one_name_are_not_told_apart_by_luck():
    docs = [inv(who="Tarn Supply Ltd"), inv("INV-2026-0902", "77.00", who="Tarn Supply GmbH")]
    assert cash(invoices=docs, bank_lines=[line(who="TARN SUPPLY", text="x")]) == ask("several_customers")
    assert cash(invoices=docs, bank_lines=[line(who="TARN SUPPLY GMBH", text="x")]) == ask("on_account")
    assert cash(invoices=docs, bank_lines=[line(who="TARN SUPPLY LTD", text="x")]) == (["exact"], {})


def test_h4_a_name_in_the_text_only_asks():
    for party in ("", "Sparkasse Nord", "PayPal Europe"):
        b = [line(who=party, text="Tarn Supply Ltd thank you")]
        assert cash(invoices=[inv()], bank_lines=b) == ask("name_only_like"), party


def test_h4_a_foreign_amount_is_near_only_for_its_own_customer():
    doc = [inv(amount="1000.00", currency="USD")]
    b = {"amount": "905.00", "text": "INV-2026-0901"}
    assert kinds(run(invoices=doc, bank_lines=[line(**b)]), "cash") == ["currency"]
    assert cash(invoices=doc, bank_lines=[line(who="Unrelated", **b)]) == ask("amount_differs")
    assert cash(invoices=doc, bank_lines=[line(amount="895.00", text="INV-2026-0901 part payment")]) == ask("amount_differs")
    assert cash(invoices=doc, bank_lines=[line(amount="905.00", text="thanks")]) == ask("amount_only_near")


def test_h4_a_discount_needs_the_agreement_the_customer_and_the_word():
    b = {"amount": "490.00", "booked_on": "2026-06-08"}
    assert cash(invoices=[inv()], bank_lines=[line(text="INV-2026-0901 2% skonto", **b)]) == (["discount"], {})
    assert cash(invoices=[inv()], bank_lines=[line(text="INV-2026-0901", **b)]) == ask("discount_not_said")
    assert cash(invoices=[inv()], bank_lines=[line(who="Other", text="INV-2026-0901 skonto", **b)]) == ask("unknown_payer")
    note = inv("CN-2026-0007", "-10.00")
    r = run(invoices=[inv(), note], bank_lines=[line(text="INV-2026-0901 skonto", **b)])
    assert not r.matches, "an open credit note of that amount explains it as well"


# ── H-5, H-7: which version counts ───────────────────────────────────────────────────────────────


def store(tmp_path, name="w"):
    wh = connect(f"duckdb:///{(tmp_path / f'{name}.duckdb').as_posix()}")
    prepare(wh)
    return wh


def amounts(wh):
    return [a for (a,) in wh.query("SELECT amount FROM raw.bank_lines ORDER BY version")]


ROW = "{},A,2026-06-01,EUR,{},x,y\n"


def test_h5_a_corrected_upload_counts_in_the_warehouse_too(tmp_path):
    for n in range(8):  # whichever way the hashes of the two files sort
        folder = tmp_path / str(n)
        b = Books(make_rows(), settings(), AuditLog(folder / "a.db"), folder / "up")
        b.upload("bank_lines", "first.csv", (BANK + ROW.format(n, "100.00")).encode(), "Ada")
        b.upload("bank_lines", "right.csv", (BANK + ROW.format(n, "10.00")).encode(), "Ada")
        wh = store(folder)
        load.load_inbox(wh, folder / "up", "run")
        assert amounts(wh) == ["100.00", "10.00"]
        wh.close()


def test_h5_the_first_version_uploaded_once_more_counts_again(tmp_path):
    log = AuditLog(tmp_path / "a.db")
    b = Books(make_rows(), settings(), log, tmp_path / "up")
    wh = store(tmp_path)
    for n, amount in enumerate(("100.00", "10.00", "100.00")):
        b.upload("bank_lines", "x.csv", (BANK + ROW.format(1, amount)).encode(), "Ada")
        if n == 1:
            load.load_inbox(wh, tmp_path / "up", "run1")
            assert amounts(wh) == ["100.00", "10.00"]
            files = [(str(o), str(h)) for o, h in wh.query("SELECT origin, file_hash FROM ctl.batches")]
    now = make_rows(bank_lines=[line("1", "10.00", "x", "y", account="A", booked_on="2026-06-01")])
    again = Books(now, settings(), AuditLog(tmp_path / "a.db"), tmp_path / "up", files)
    assert again.rows["bank_lines"][0]["amount"] == "100.00", "not loaded yet, so it lies over the rows"
    load.load_inbox(wh, tmp_path / "up", "run2")
    assert amounts(wh)[-1] == "100.00"
    wh.close()


def test_h5_the_real_books_keep_uploads_and_the_shared_ones_read_them(tmp_path):
    snap = snapshot.Snapshot(make_rows(), settings(), {"outside": None}, "x")
    log = AuditLog(tmp_path / "a.db")
    snap.shared(log, tmp_path / "up").upload("bank_lines", "x.csv", (BANK + ROW.format(1, "5.00")).encode(), "Ada")
    assert len(list((tmp_path / "up").glob("*.csv"))) == 1
    assert len(snap.shared(log, tmp_path / "up").rows["bank_lines"]) == 1 and snap.books.rows["bank_lines"] == []


def test_h7_a_file_put_back_is_loaded_again(tmp_path):
    inbox = tmp_path / "in"
    inbox.mkdir()
    wh = store(tmp_path)
    for n, amount in enumerate(("1.00", "2.00", "1.00", "1.00")):
        (inbox / "bank_lines.csv").write_text(BANK + ROW.format(1, amount), encoding="utf-8")
        loaded = load.load_inbox(wh, inbox, f"run{n}")
        assert len(loaded) == (n < 3)
    assert amounts(wh) == ["1.00", "2.00", "1.00"]
    (inbox / "bank_lines-copy.csv").write_text(BANK + ROW.format(1, "1.00"), encoding="utf-8")
    (copy,) = load.load_inbox(wh, inbox, "run5")
    assert (copy.unchanged, copy.new, copy.changed) == (1, 0, 0)
    assert load.load_inbox(wh, inbox, "run6") == []
    wh.close()


# ── H-6: what was rejected stays outstanding ─────────────────────────────────────────────────────


def put(wh, name, text, run_id="r", source="bank_lines"):
    return load.load_parsed(wh, parse_csv(source, text), name, f"{run_id}-{name}", run_id, f"{run_id}{name}")


def gone(wh):
    o = load.outstanding(wh)
    return len(o["refused"]), sum(x["rows"] for x in o["rejected"])


def test_h6_a_rejected_row_is_outstanding_until_it_is_read(tmp_path):
    wh = store(tmp_path)
    put(wh, "a.csv", BANK + ROW.format(1, "ten") + ROW.format(2, "5.00"))
    assert gone(wh) == (0, 1)
    put(wh, "a.csv", BANK + ROW.format(3, "7.00"), "r2")  # the same name with other content
    put(wh, "b.csv", BANK + ROW.format(4, "7.00"), "r3")
    assert gone(wh) == (0, 1), "another file does not make up for it"
    put(wh, "c.csv", BANK + ROW.format(1, "10.00"), "r4")
    assert gone(wh) == (0, 0), "now it was read"
    assert wh.query("SELECT resolved FROM ctl.rejects") == [("read in c.csv",)]
    wh.close()


def test_h6_the_same_row_twice_counts_once_and_a_row_already_known_is_not_forgiven(tmp_path):
    wh = store(tmp_path)
    put(wh, "a.csv", BANK + ROW.format(1, "5.00"))
    put(wh, "b.csv", BANK + ROW.format(1, "six"), "r2")  # a change nobody could read
    put(wh, "c.csv", BANK + ROW.format(1, "six") + ROW.format(2, "1.00"), "r3")
    assert gone(wh) == (0, 1)
    put(wh, "d.csv", BANK + ROW.format(7, "1.00") + "8,A,31.06.2026,EUR,1.00,x,y\n" + ROW.format(8, "2.00"), "r4")
    assert gone(wh)[1] >= 1
    put(wh, "e.csv", BANK + ROW.format(1, "6.00"), "r5")
    ids = [w["reason"] for x in load.outstanding(wh)["rejected"] for w in x["what"]]
    assert not any("six" in r for r in ids)
    wh.close()


def test_h6_two_different_rows_under_one_key_stay_until_one_is_read(tmp_path):
    wh = store(tmp_path)
    put(wh, "a.csv", BANK + ROW.format(1, "5.00") + ROW.format(1, "6.00"))
    assert gone(wh) == (0, 1) and wh.query("SELECT count(*) FROM ctl.rejects") == [(2,)]
    put(wh, "b.csv", BANK + ROW.format(1, "6.00"), "r2")
    assert gone(wh) == (0, 0)
    wh.close()


def test_h6_a_row_without_a_readable_key_waits_for_a_person(tmp_path):
    wh = store(tmp_path)
    put(wh, "a.csv", BANK + ",A,2026-06-01,EUR,ten,x,y\n")
    put(wh, "b.csv", BANK + ",A,2026-06-01,EUR,10.00,x,y\n", "r2")
    assert gone(wh) == (0, 1)
    ident = load.outstanding(wh)["rejected"][0]["what"][0]["id"]
    assert load.resolve(wh, "nothing", "x") == 0 and load.resolve(wh, ident, "Ada: read in b.csv") == 1
    assert gone(wh) == (0, 0) and wh.query("SELECT resolved FROM ctl.rejects") == [("Ada: read in b.csv",)]
    wh.close()


def test_h6_a_refused_file_is_not_made_up_for_by_the_next_one_of_that_name(tmp_path):
    wh = store(tmp_path)
    bad = "line_id,account,booked_on,currency\n1,A,2026-06-01,EUR\n"
    put(wh, "bank_lines.csv", bad)
    put(wh, "bank_lines.csv", BANK + ROW.format(9, "5.00"), "r2")
    assert gone(wh) == (1, 0)
    (x,) = load.outstanding(wh)["refused"]
    assert load.resolve(wh, x["id"], "Ada") == 1 and gone(wh) == (0, 0)
    wh.close()


def api(pages):
    def answer(req: httpx.Request) -> httpx.Response:
        rows = pages.get(req.url.path.rsplit("/", 1)[1], [])
        return httpx.Response(200, json={"data": rows, "next_cursor": None})

    return ApiClient(httpx.Client(transport=httpx.MockTransport(answer), base_url="http://x"), sleep=lambda s: None)


ORDER = {
    "order_id": "R1",
    "created_at": "2026-06-01 10:00:00",
    "currency": "EUR",
    "total": "5.00",
    "payment_method": "card",
    "status": "paid",
    "customer_ref": "",
    "channel": "web",
    "country": "IT",
}


def test_h6_what_the_api_sent_and_nobody_could_read_is_outstanding(tmp_path):
    wh = store(tmp_path)
    bad = {**ORDER, "total": "five"}
    for n in range(3):  # asked for again every day because of the lookback: still one row
        load.load_api(wh, api({"orders": [bad, {**ORDER, "order_id": "R2"}]}), date(2026, 6, 1) + timedelta(days=n), f"r{n}")
    o = load.outstanding(wh)
    assert gone(wh) == (0, 1) and o["rejected"][0]["origin"] == "api orders" and "five" in o["rejected"][0]["what"][0]["reason"]
    load.load_api(wh, api({"orders": [ORDER]}), date(2026, 6, 4), "r9")
    assert gone(wh) == (0, 0)
    wh.close()


def test_h6_a_refused_page_is_outstanding_until_it_is_read_when_asked_again(tmp_path):
    wh = store(tmp_path)
    strange = {k: v for k, v in ORDER.items() if k != "total"}
    load.load_api(wh, api({"orders": [strange]}), date(2026, 6, 1), "r1")
    load.load_api(wh, api({"orders": [strange]}), date(2026, 6, 2), "r2")
    assert gone(wh) == (1, 0)
    load.load_api(wh, api({"orders": [ORDER]}), date(2026, 6, 3), "r3")
    assert gone(wh) == (0, 0)
    wh.close()


def test_h6_of_two_versions_on_one_page_the_later_one_counts():
    later = {**ORDER, "total": "7.00"}
    p = parse_records("orders", [ORDER, {**ORDER, "order_id": "R2"}, later])
    assert [(r["order_id"], r["total"]) for r in p.rows] == [("R2", "5.00"), ("R1", "7.00")] and not p.rejects
    renamed = {("id" if k == "order_id" else k): v for k, v in later.items()}
    assert [r["total"] for r in parse_records("orders", [ORDER, renamed]).rows][-1] == "7.00"
    csv = BANK + ROW.format(1, "5.00") + ROW.format(1, "6.00")
    assert len(parse_csv("bank_lines", csv).rejects) == 2, "a file has no order of versions: refused"


@pytest.fixture
def quick(monkeypatch):
    """Runs without dbt: what is tested is what is said about the load."""
    rows = {"now": make_rows()}
    monkeypatch.setattr(pipeline, "dbt", lambda *a: None)
    for where in (pipeline, snapshot, cli):
        monkeypatch.setattr(where, "latest_rows", lambda wh: rows["now"])
    return rows


def base(tmp_path):
    return ["--warehouse", f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}", "--out", str(tmp_path / "out")]


def inbox(tmp_path, text):
    folder = tmp_path / "in"
    folder.mkdir(exist_ok=True)
    (folder / "settings.json").write_text("{}", encoding="utf-8")
    (folder / "bank_lines.csv").write_text(text, encoding="utf-8")
    return folder


def test_h6_status_report_exit_code_and_schedule_all_say_it(tmp_path, quick, capsys):
    folder = inbox(tmp_path, BANK + ROW.format(1, "ten"))
    b = base(tmp_path)
    assert cli.main([*b, "run", "--inbox", str(folder)]) == 2
    said = capsys.readouterr().out
    assert "REJECTED: 1 rows of bank_lines.csv" in said and "not an amount: 'ten'" in said
    ident = said.split("[")[-1].split("]")[0]
    (folder / "bank_lines.csv").unlink()
    assert cli.main([*b, "schedule", "--inbox", str(folder), "--max-runs", "2", "--every-minutes", "0"]) == 2
    said = capsys.readouterr().out
    assert said.count("REJECTED") == 2 and ident in said
    reports = tmp_path / "out" / "reports"
    for pattern in ("*.md", "*.html"):
        text = next(reports.glob(pattern)).read_text(encoding="utf-8")
        assert "not an amount" in text and "bank" in text
    assert cli.main([*b, "status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["outside"]["rejected"][0]["what"][0]["id"] == ident and st["rejects"][0]["id"] == ident
    assert cli.main([*b, "resolve", "00000000", "--who", "Ada", "--why", "x"]) == 1
    assert cli.main([*b, "resolve", ident, "--who", "Ada"]) == 1, "not without a reason"
    assert cli.main([*b, "resolve", ident, "--who", "Ada", "--why", "a test row"]) == 0
    log = AuditLog(tmp_path / "out" / "audit.db")
    e = log.entries()[-1]
    assert (e.action, e.who, e.payload) == ("resolve", "Ada", {"id": ident, "reason": "a test row"}) and log.decisions() == []
    log.close()
    assert cli.main([*b, "run", "--inbox", str(folder)]) == 0
    assert cli.main([*b, "schedule", "--inbox", str(folder), "--max-runs", "1"]) == 0


def test_h6_money_without_a_rate_is_in_the_exit_code(tmp_path, quick, capsys):
    folder = inbox(tmp_path, BANK + ROW.format(1, "10.00"))
    quick["now"] = make_rows(bank_lines=[line(currency="CHF")])
    assert cli.main([*base(tmp_path), "run", "--inbox", str(folder)]) == 2
    assert "NOT CONVERTED: bank_lines 500.00 CHF" in capsys.readouterr().out


def test_h6_a_folder_says_it_too(tmp_path, capsys, monkeypatch):
    folder = inbox(tmp_path, BANK + ROW.format(1, "ten") + ROW.format(2, "5.00"))
    assert cli.main(["match", str(folder)]) == 2 and "REJECTED: 1 rows of bank_lines.csv" in capsys.readouterr().out
    monkeypatch.setenv("TM_FOLDER", str(folder))
    assert snapshot.load().books.summary()["rejected_rows"] == 1
    inbox(tmp_path, BANK + ROW.format(2, "5.00"))
    assert cli.main(["match", str(folder)]) == 0


def test_h6_an_upload_with_bad_rows_says_so_in_the_books(tmp_path):
    b = Books(make_rows(), settings(), AuditLog(tmp_path / "a.db"), tmp_path / "up")
    b.upload("bank_lines", "x.csv", (BANK + ROW.format(1, "ten") + ROW.format(2, "5.00")).encode(), "Ada")
    assert b.summary()["rejected_rows"] == 1 and b.outside["rejected"][0]["origin"] == "x.csv"
    again = Books(make_rows(), settings(), AuditLog(tmp_path / "a.db"), tmp_path / "up")
    assert again.summary()["rejected_rows"] == 1, "after a restart"
    shared = snapshot.Snapshot(make_rows(), settings(), {"outside": {"refused": [], "rejected": []}}, "x")
    shared.books.upload("bank_lines", "x.csv", (BANK + ROW.format(1, "ten")).encode(), "visitor")
    assert shared.books.summary()["rejected_rows"] == 0, "one visitor's file is not another's"


def test_h6_an_old_warehouse_gets_the_new_columns(tmp_path):
    wh = connect(f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}")
    wh.execute("CREATE SCHEMA ctl")
    wh.execute(
        "CREATE TABLE ctl.rejects (batch_id TEXT NOT NULL, source TEXT NOT NULL, row_number BIGINT NOT NULL, reason TEXT NOT NULL, raw TEXT)"
    )
    wh.execute(
        "CREATE TABLE ctl.batches (batch_id TEXT PRIMARY KEY, run_id TEXT, source TEXT NOT NULL, origin TEXT NOT NULL, file_hash TEXT, "
        "loaded_at TIMESTAMP NOT NULL, rows_read BIGINT, rows_new BIGINT, rows_changed BIGINT, rows_unchanged BIGINT, rows_rejected BIGINT, "
        "rows_late BIGINT, control_total TEXT, status TEXT NOT NULL)"
    )
    wh.execute(
        "INSERT INTO ctl.batches VALUES ('b', 'r', 'bank_lines', 'a.csv', 'h', now()::TIMESTAMP, 1, 0, 0, 0, 1, 0, '{}', 'loaded')"
    )
    wh.execute("INSERT INTO ctl.rejects VALUES ('b', 'bank_lines', 1, 'x', 'y')")
    prepare(wh)
    prepare(wh)
    assert gone(wh) == (0, 1)
    put(wh, "c.csv", BANK + ROW.format(1, "10.00"))
    assert wh.query("SELECT seq FROM ctl.batches WHERE origin = 'c.csv'") == [(1,)]
    wh.close()


# ── H-8: a console that polls is never in a run's way ────────────────────────────────────────────


def test_h8_polling_opens_nothing_while_the_warehouse_is_as_it_was(tmp_path, quick, monkeypatch):
    url = base(tmp_path)[1]
    monkeypatch.setenv("TM_WAREHOUSE", url)
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    pipeline.run(url, tmp_path / "in", tmp_path / "out", settings())
    live = snapshot.Live(every_s=0)
    live.books()
    opened = []
    real = pipeline.connect
    monkeypatch.setattr(pipeline, "connect", lambda *a, **k: opened.append(a) or real(*a, **k))
    for _ in range(20):
        live.books()
    assert opened == [], "its size and time are looked at, nothing else"
    quick["now"] = make_rows(bank_lines=[line("B1", "5.00")])
    with pipeline.warehouse_lock(url):  # a run is under way
        os.utime(url.removeprefix("duckdb:///"))
        t0 = time.perf_counter()
        assert live.books().summary()["bank_lines"] == 0 and opened == []
        assert time.perf_counter() - t0 < 20, "a page does not wait for a run"
    pipeline.run(url, tmp_path / "in", tmp_path / "out", settings())
    assert live.books().summary()["bank_lines"] == 1


def test_h8_runs_and_a_polling_console_side_by_side(tmp_path, quick, monkeypatch):
    """The scenario that broke: runs one after another while several readers look all the time."""
    url = base(tmp_path)[1]
    monkeypatch.setenv("TM_WAREHOUSE", url)
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    monkeypatch.setenv("TM_LOCK_WAIT_S", "30")
    pipeline.run(url, tmp_path / "in", tmp_path / "out", settings())
    held = threading.Event()

    def read_slowly():
        with pipeline.reading(url):
            held.set()
            time.sleep(0.5)

    reader = threading.Thread(target=read_slowly)
    reader.start()
    held.wait()
    with pipeline.warehouse_lock(url):  # a run that meets a reader waits for it, every time, not only when the timing allows
        pass
    reader.join()
    live = snapshot.Live(every_s=0)
    stop, broken = threading.Event(), []

    def look():
        while not stop.is_set():
            try:
                live.books().summary()
                with pipeline.reading(url) as wh:
                    load.get_state(wh, "last_good_run")
            except Exception as exc:
                broken.append(exc)

    threads = [threading.Thread(target=look) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        done = [pipeline.run(url, tmp_path / "in", tmp_path / "out", settings()).status for _ in range(4)]
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert done == ["ok"] * 4 and broken == []


def test_h8_a_reader_waits_for_a_run_and_says_so_when_it_takes_too_long(tmp_path, quick, monkeypatch, capsys):
    b = base(tmp_path)
    pipeline.run(b[1], tmp_path / "in", tmp_path / "out", settings())
    with pipeline.warehouse_lock(b[1]):
        assert cli.main([*b, "status"]) == 3 and "holds" in capsys.readouterr().err
    held = threading.Event()

    def hold():
        with pipeline.warehouse_lock(b[1]):
            held.set()
            time.sleep(0.5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait()
    monkeypatch.setenv("TM_LOCK_WAIT_S", "20")
    assert cli.main([*b, "status"]) == 0
    t.join()


def test_h8_a_warehouse_that_cannot_be_written_is_read_without_a_lock(tmp_path, quick, monkeypatch):
    b = base(tmp_path)
    pipeline.run(b[1], tmp_path / "in", tmp_path / "out", settings())
    monkeypatch.setattr(pipeline, "_writable", lambda p: False)
    with pipeline.warehouse_lock(b[1]), pipeline.reading(b[1]) as wh:
        assert load.get_state(wh, "last_good_run")
    with pytest.raises(FileNotFoundError), pipeline.reading("duckdb:///" + (tmp_path / "none.duckdb").as_posix()):
        pass
    assert not (tmp_path / "none.duckdb").exists()


ALIKE = [f"Kundenberatung und Immobilien Nummer {chr(97 + i % 26)}{chr(97 + i // 26)} Ltd" for i in range(500)]


# ── H-9: many similar names ──────────────────────────────────────────────────────────────────────


def test_h9_similar_names_stay_fast():
    p = Parties(ALIKE)
    t0 = time.process_time()
    for n in ALIKE:
        p.like(n.upper()[:-4] + "X")
    assert time.process_time() - t0 < 6


def test_h9_few_of_many_similar_names_are_offered():
    found = [Parties(ALIKE).like(n.upper()[:-4] + "X") for n in ALIKE[:3]]
    assert all(0 < len(f) <= 20 for f in found)


def test_h4_the_search_for_a_split_stops_when_it_is_not_certain():
    from totalsmatch.cash import Engine

    pay = [{"payout_id": "P1", "amount": "1000.00", "arrival_date": "2026-06-19"}]
    lines = [line(f"B{n:03d}", "500.00" if n == 0 else f"{n}.00", "CARDWAY", "x", booked_on="2026-06-19") for n in range(500)]
    e = Engine(world(payouts=pay, bank_lines=lines))
    leg = e.legs["cash"]
    first, *rest = leg.right.values()
    found = e._split_lines(leg, leg.items["payout:P1"], first, Decimal(500), rest, "x")
    assert 2 <= len(found) <= 6, "a few pairs are enough to see that it is not certain"


# ── H-10: the readers' rights ────────────────────────────────────────────────────────────────────


class Rights:
    """A warehouse as far as rights go: what dbt replaces has none until somebody gives them back."""

    dialect = "postgres"

    def __init__(self):
        self.given = {("bi", "bi_sales", "reader", "SELECT"), ("mart", "fct_matches", "PUBLIC", "SELECT")}
        self.tables = {("bi", "bi_sales"), ("mart", "fct_matches")}
        self.state: dict[str, str] = {}
        self.closed = 0

    def query(self, sql, params=()):
        if "role_table_grants" in sql:
            return sorted(self.given)
        if "information_schema.tables" in sql:
            return sorted(self.tables)
        return [(self.state[params[0]],)] if params[0] in self.state else []

    def execute(self, sql, params=()):
        if sql.startswith("GRANT"):
            right, _, rest = sql.removeprefix("GRANT ").partition(" ON ")
            table, _, who = rest.partition(" TO ")
            schema, name = table.replace('"', "").split(".")
            self.given.add((schema, name, who.strip('"'), right))
        elif sql.startswith("INSERT"):
            self.state[params[0]] = params[1]

    def transaction(self):
        from contextlib import nullcontext

        return nullcontext()

    def close(self):
        self.closed += 1


def test_h10_a_failed_build_takes_nobodys_rights(monkeypatch, tmp_path):
    wh = Rights()
    before = set(wh.given)
    monkeypatch.setattr(pipeline, "connect", lambda url, read_only=False: wh)

    def fails(*a):
        wh.given.clear()
        raise pipeline.DbtFailed("a test of the marts failed")

    monkeypatch.setattr(pipeline, "dbt", fails)
    with pytest.raises(pipeline.DbtFailed):
        pipeline.dbt_keeping_rights(wh, "postgresql://x", "tag:marts", tmp_path)
    assert wh.given == before and wh.closed == 2, "given back although the build failed"


def test_h10_a_run_that_died_in_the_build_is_made_good_by_the_next(monkeypatch, tmp_path):
    wh = Rights()
    before = set(wh.given)
    monkeypatch.setattr(pipeline, "connect", lambda url, read_only=False: wh)

    def dies(*a):
        wh.given.clear()
        raise KeyboardInterrupt

    real = pipeline.grant
    monkeypatch.setattr(pipeline, "grant", lambda *a: None)  # a power cut: nothing after it happens
    monkeypatch.setattr(pipeline, "dbt", dies)
    with pytest.raises(KeyboardInterrupt):
        pipeline.dbt_keeping_rights(wh, "postgresql://x", "tag:staging", tmp_path)
    assert wh.given == set() and json.loads(wh.state["grants"])
    monkeypatch.setattr(pipeline, "grant", real)
    wh.tables.discard(("bi", "bi_sales"))  # not built yet: its rights stay noted
    monkeypatch.setattr(pipeline, "dbt", lambda *a: None)
    pipeline.dbt_keeping_rights(wh, "postgresql://x", "tag:staging", tmp_path)
    assert wh.given == {("mart", "fct_matches", "PUBLIC", "SELECT")} and json.loads(wh.state["grants"])
    wh.tables.add(("bi", "bi_sales"))
    pipeline.dbt_keeping_rights(wh, "postgresql://x", "tag:marts", tmp_path)
    assert wh.given == before and json.loads(wh.state["grants"]) == []


def test_a_dbt_that_hangs_ends_the_run(tmp_path, monkeypatch):
    def hangs(*a, timeout, **k):
        assert timeout == 7
        raise subprocess.TimeoutExpired("dbt", timeout)

    monkeypatch.setattr(pipeline.subprocess, "run", hangs)
    monkeypatch.setenv("TM_DBT_TIMEOUT_S", "7")
    monkeypatch.delenv("TM_DBT_WORK", raising=False)
    with pytest.raises(pipeline.DbtFailed, match="no end after 7 seconds"):
        pipeline.dbt(base(tmp_path)[1], "tag:staging", tmp_path / "dbt")


# ── medium ───────────────────────────────────────────────────────────────────────────────────────


def test_m1_no_more_is_won_back_than_was_charged_back():
    cb = charge("c1", "-100.00", "", type="chargeback", related_txn="t1", created_at="2026-06-05 10:00:00")
    won = charge("w1", "50.00", "", type="chargeback_reversal", related_txn="t1", created_at="2026-06-09 10:00:00")
    refund = charge("f1", "-40.00", "R1", type="refund", created_at="2026-06-03 10:00:00")
    shop = [{"order_id": "R1", "refund_id": "f", "amount": "40.00"}]
    base_ = {"orders": [order()]}
    r = run(**base_, processor_txns=[charge(), cb, won, won | {"txn_id": "w2", "created_at": "2026-06-10 10:00:00"}])
    assert kinds(r, "sales").count("chargeback_reversal") == 2
    r = run(**base_, order_refunds=shop, processor_txns=[charge(), refund, won | {"amount": "40.00", "gross": "40.00"}])
    assert asked(r, "sales") == {"txn:w1": "chargeback_unknown"}, "nothing was charged back"
    three = [won | {"txn_id": f"w{n}", "created_at": f"2026-06-1{n} 10:00:00"} for n in (1, 2, 3)]
    assert asked(run(**base_, processor_txns=[charge(), cb, *three]), "sales") == {"txn:w3": "chargeback_unknown"}


def test_m2_a_cancelled_order_is_not_closed_while_a_charge_may_be_its_own():
    o = order(status="cancelled")
    r = run(orders=[o], processor_txns=[charge(ref="")])
    assert not r.matches and asked(r, "sales") == {"txn:t1": "amount_only"} and r.legs["sales"].open("order:R1")
    assert kinds(run(orders=[o]), "sales") == ["cancelled"]
    far = charge(ref="", created_at="2026-06-20 10:00:00")
    assert kinds(run(orders=[o], processor_txns=[far]), "sales") == ["cancelled"]


def test_m3_the_way_to_the_bank_ties_with_a_line_that_is_only_a_fee():
    fee = {"txn_id": "t2", "type": "charge", "gross": "0.00", "fee": "0.30", "created_at": "2026-06-02 10:00:00"}
    b = Books(make_rows(orders=[order()], processor_txns=[charge(fee="1.00"), fee]), settings(), AuditLog())
    assert b.summary()["ties"] and b.bridge().ties


def test_m5_a_run_of_lines_that_could_start_elsewhere_is_a_question():
    ts = [charge(f"t{n}", "9.00", "", created_at=f"2026-06-{n:02d} 10:00:00") for n in range(1, 9)]
    first = [{"payout_id": "P0", "amount": "18.00", "arrival_date": "2026-06-03"}]  # may be May's lines, which are not here
    r = run(processor_txns=ts, payouts=first)
    assert not r.legs["payouts"].matches and len(r.legs["payouts"].asks["payout:P0"].candidates) == 2
    differ = [t | {"amount": f"{9 + n}.00", "gross": f"{9 + n}.00"} for n, t in enumerate(ts)]
    two = [first[0] | {"amount": "19.00"}, {"payout_id": "P1", "amount": "36.00", "arrival_date": "2026-06-06"}]
    r = run(processor_txns=differ, payouts=two)  # 9+10, 11+12+13
    assert kinds(r, "payouts") == ["run_of_lines", "run_of_lines"]
    missing = run(processor_txns=differ, payouts=two[1:])
    assert not missing.legs["payouts"].matches, "the lines before it belong to a payout that is not here: a person says"
    assert [c.kind for c in missing.legs["payouts"].asks["payout:P1"].candidates] == ["run_of_lines"]


def test_m7_the_audit_command_compares_with_what_the_warehouse_saw(tmp_path, quick, capsys):
    b = base(tmp_path)
    assert cli.main([*b, "audit"]) == 0 and "not compared" in capsys.readouterr().out
    log = AuditLog(tmp_path / "out" / "audit.db")
    for n in range(2):
        log.append("Ada", "leave", {"leg": "cash", "key": "k", "pivot": f"bank:{n}", "reason": "x"})
    pipeline.run(b[1], tmp_path / "in", tmp_path / "out", settings(), log=log)
    log.close()
    assert cli.main([*b, "audit"]) == 0 and "holds the last entry" in capsys.readouterr().out
    for f in (tmp_path / "out").glob("audit.db*"):
        f.unlink()
    short = AuditLog(tmp_path / "out" / "audit.db")
    short.append("Ada", "leave", {"leg": "cash", "key": "k", "pivot": "bank:0", "reason": "another"})
    short.close()
    assert cli.main([*b, "audit"]) == 2 and "BROKEN" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("2026-05-31T23:30:00+00:00", "2026-06-01"),
        ("2026-05-31T23:30:00Z", "2026-06-01"),
        ("2026-06-01 00:30:00+02:00", "2026-06-01"),
        ("2026-06-01 00:30:00", "2026-06-01"),
        ("2026-06-01", "2026-06-01"),
    ],
)
def test_m8_a_day_with_an_offset_is_the_day_it_has_here(text, day, monkeypatch):
    monkeypatch.setenv("TM_TIME_ZONE", "Europe/Rome")
    assert parse_date(text) == day
    with pytest.raises(ValueError):
        parse_date("2026-06-01 garbage")


def test_m9_a_bank_is_a_word():
    for party, fee in (
        ("Poste Italiane", True),
        ("Sparkasse Nord", True),
        ("Volksbank", True),
        ("POSTER KING", False),
        ("Banksia Ltd", False),
    ):
        r = run(bank_lines=[line(amount="-4.50", who=party, text="ACCOUNT FEE JUNE")])
        assert (kinds(r, "cash") == ["bank_fee"]) is fee, party


# ── rules that were there for one row ────────────────────────────────────────────────────────────


def test_a_credit_note_issued_after_the_payment_is_a_question():
    docs = [inv(amount="342.02"), inv("INV-2026-0902", "743.86"), inv("CN-2026-0001", "-50.00", issued_on="2026-06-24")]
    for words in ("less 50,00 damaged", "Skonto 50.00", ""):
        b = [line(amount="1035.88", text=f"INV-2026-0901 INV-2026-0902 {words}")]
        assert cash(invoices=docs, bank_lines=b) == ask("group_differs")


def test_documents_that_cancel_each_other_name_one_order_and_are_only_two():
    docs = [inv(order_ref="R1"), inv("CN-1", "-500.00", order_ref="R1")]
    assert kinds(run(invoices=docs), "cash") == ["cancelled_by_credit_note"]
    for third in (inv("INV-2", order_ref="R1"), inv("CN-2", "-500.00", order_ref="R1")):
        assert kinds(run(invoices=[*docs, third]), "cash") == []
    assert kinds(run(invoices=[docs[0], docs[1] | {"order_ref": "R2"}]), "cash") == []
    assert kinds(run(invoices=[docs[0], docs[1] | {"customer_name": "Other"}]), "cash") == []


# ── reverts no test caught before ────────────────────────────────────────────────────────────────


def test_payouts_that_are_not_in_a_row_do_not_add_up_by_rule():
    ps = [
        {"payout_id": f"P{n}", "amount": a, "arrival_date": f"2026-06-0{n}"}
        for n, a in ((2, "50.00"), (3, "33.00"), (4, "30.00"))
    ]
    apart = run(payouts=ps, bank_lines=[line("B1", "80.00", "CARDWAY", "x", booked_on="2026-06-04")])
    assert not apart.legs["cash"].matches and asked(apart, "cash")["bank:B1"] == "several_explanations"
    row = run(payouts=ps, bank_lines=[line("B1", "63.00", "CARDWAY", "x", booked_on="2026-06-04")])
    assert kinds(row, "cash") == ["grouped"]


def test_the_sums_found_do_not_depend_on_the_order_of_the_pool():
    pool = [(f"i{n:02d}", Decimal(n)) for n in range(1, 31)]
    for size in (12, 30):
        assert subsets(pool[:size], Decimal(15)).found == subsets(pool[:size][::-1], Decimal(15)).found


def test_an_order_paid_in_part_is_a_question_and_its_documents_come_after_its_charges():
    r = run(orders=[order()], processor_txns=[charge(amount="40.00")])
    assert not r.matches and asked(r, "sales") == {"txn:t1": "amount_differs"} and r.legs["sales"].rem["order:R1"] == 100
    both = run(orders=[order()], processor_txns=[charge()], invoices=[inv("INV-1", "100.00", order_ref="R1")])
    assert matched(both, "sales") == [("R1", "t1")] and asked(both, "sales") == {"invoice:INV-1": "paid_order_invoiced"}


def test_words_of_a_list_are_words():
    assert says_qualified("INV part payment") and says_qualified("ohne TEILZAHLUNG") and not says_qualified("Partner Party")


def test_the_second_blind_set_is_read_whole():
    """It is training data now; its first result is kept beside it and is not touched."""
    root = Path(__file__).resolve().parents[1] / "evals" / "blind-2"
    worlds = sorted(p for p in (root / "worlds").iterdir() if (p / "truth.json").exists())
    assert len(worlds) == 10
    for w in worlds[:2]:
        rows, reports = read_folder(w)
        assert rows["bank_lines"] and all(p.ok for ps in reports.values() for p in ps)
        out = evals.score_folder(w)
        assert out["ties"] and out["engine"]["wrong_auto_matches"]["k"] == 0


def test_the_lock_of_a_killed_reader_is_gone(tmp_path):
    path = tmp_path / "w.duckdb"
    wh = connect(f"duckdb:///{path.as_posix()}")
    prepare(wh)
    wh.close()
    code = (
        "import time\nfrom totalsmatch.pipeline import reading\n"
        f"with reading('duckdb:///{path.as_posix()}') as wh:\n print('in', flush=True); time.sleep(60)\n"
    )
    exe = getattr(sys, "_base_executable", sys.executable)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(pipeline.__file__).parents[1]), *sys.path])}
    p = subprocess.Popen([exe, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert p.stdout is not None and p.stdout.readline().strip() == "in"
        with pytest.raises(pipeline.Busy), pipeline.warehouse_lock(f"duckdb:///{path.as_posix()}"):
            pass
    finally:
        p.kill()
        p.wait()
    with pipeline.warehouse_lock(f"duckdb:///{path.as_posix()}", 10):
        pass
