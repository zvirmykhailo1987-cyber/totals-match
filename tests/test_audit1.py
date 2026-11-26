# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What the first independent audit and the first blind run found, item by item. Run against the code they looked at,
96 of these 139 tests fail; the others are the other half of a rule: what must still work."""

from __future__ import annotations

import io
import json
import os
import random
import subprocess
import sys
import time
import zipfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import asked, kinds, make_rows, run, settings
from hypothesis import given
from hypothesis import settings as h_settings
from hypothesis import strategies as st

from totalsmatch import pipeline, report, synth
from totalsmatch.audit import AuditLog, candidate_from, candidate_to
from totalsmatch.cash import reconcile
from totalsmatch.engine import Decision
from totalsmatch.load import load_inbox, load_parsed
from totalsmatch.money import MoneyError, parse_amount, separator_evidence
from totalsmatch.service import Books, Refused
from totalsmatch.sources import parse_csv, parse_records
from totalsmatch.warehouse import connect, prepare
from totalsmatch.world import Settings, build, read_folder
from totalsmatch.xlsx import workbook

BS = chr(92)


def inv(i, amount, who="Tarn Supply Ltd", **kw):
    return {"invoice_id": i, "amount": amount, "customer_name": who} | kw


def line(i, amount, who="", text="", **kw):
    return {"line_id": i, "amount": amount, "counterparty": who, "text": text} | kw


def order(i="R1", total="100.00", **kw):
    return {"order_id": i, "total": total, "customer_ref": "cu_1"} | kw


def charge(i="t1", amount="100.00", ref="R1", **kw):
    return {"txn_id": i, "amount": amount, "gross": amount, "order_ref": ref, "customer_ref": "cu_1"} | kw


def cash(**kw):
    r = run(**kw)
    return kinds(r, "cash"), asked(r, "cash")


# ── C1: one currency, two amounts ────────────────────────────────────────────────────────────────

TXN = "txn_id,processor,type,created_at,currency,amount,settle_currency,gross,fee,net,order_ref,payout_id\n"
BAD_TXN = "t1,cardway,charge,2026-06-01 10:01:00,EUR,100.00,EUR,90.00,1.00,89.00,R1,\n"


def test_c1_a_charge_with_two_amounts_in_one_currency_is_refused():
    p = parse_csv("processor_txns", TXN + BAD_TXN)
    assert not p.rows and "differ, both in EUR" in p.rejects[0].reason
    other = parse_csv("processor_txns", TXN + BAD_TXN.replace("EUR,100.00", "USD,-100.00"))
    assert not other.rows and "different signs" in other.rejects[0].reason


def test_c1_the_engine_never_raises_on_such_a_row():
    r = run(orders=[order()], processor_txns=[charge() | {"gross": "90.00"}])
    assert r.ties and asked(r, "sales") == {"txn:t1": "amount_differs"}


def test_c1_a_match_that_does_not_tie_becomes_a_question():
    from totalsmatch.cash import Engine

    e = Engine(build(make_rows(orders=[order()], processor_txns=[charge(amount="90.00")]), settings()))
    leg = e.legs["sales"]
    assert e.do(leg, "exact", [("order:R1", None)], [("txn:t1", None)]) is None
    assert leg.asks["txn:t1"].reason == "does_not_tie" and not leg.matches


# ── C2: amounts that were read although they say nothing clear ───────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "(-500.00)",
        "-12.30 DR",
        "-12.30-",
        "1234,567",
        "12 34.00",
        "1.2 3",
        "-(12.30)",
        "(12.30)-",
        "(12.30) CR",
        "12,34,567.00",
        "1,2.00",
        "--5",
        "1.234.56",
        "1 2345",
        "+12.30-",
        "12.30 DR-",
        "١٢.٣٠",
        "１２.30",
        "5.",
        "1,234.567,8",
        "EUR 5 EUR",
        "1'23",
    ],
)
def test_c2_amounts_with_two_signs_or_odd_groups_are_refused(text):
    with pytest.raises(MoneyError):
        separator_evidence(text)
        parse_amount(text)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("(500.00)", "-500.00"),
        ("-12.30", "-12.30"),
        ("12.30-", "-12.30"),
        ("12.30 DR", "-12.30"),
        ("12.30 CR", "12.30"),
        ("1,234,567.89", "1234567.89"),
        ("1 234.56", "1234.56"),
        ("1'234.56", "1234.56"),
        ("EUR -5.00", "-5.00"),
        ("5.00 €", "5.00"),
        ("−5.00", "-5.00"),
    ],
)
def test_c2_one_sign_in_any_usual_place_is_read(text, want):
    assert parse_amount(text) == Decimal(want)


def test_c2_an_amount_that_names_another_currency_than_its_row_is_refused():
    head = "line_id,account,booked_on,currency,amount\n"
    p = parse_csv("bank_lines", head + "1,A,2026-06-01,EUR,5.00 USD\n2,A,2026-06-01,EUR,5.00 EUR\n")
    assert [r["line_id"] for r in p.rows] == ["2"] and "says USD, the row says EUR" in p.rejects[0].reason


# ── C3: keys ─────────────────────────────────────────────────────────────────────────────────────

BANK = "line_id,account,booked_on,currency,amount,counterparty,text\n"


def loaded(tmp_path, **files):
    inbox = tmp_path / "in"
    inbox.mkdir(exist_ok=True)
    for name, text in files.items():
        (inbox / f"{name}.csv").write_text(text, encoding="utf-8", newline="\n")
    wh = connect(f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}")
    prepare(wh)
    return wh, load_inbox(wh, inbox, "run")


def test_c3_two_accounts_may_use_one_line_number(tmp_path):
    rows = "1,ACC-1,2026-06-01,EUR,100.00,x,y\n2,ACC-1,2026-06-01,EUR,70.00,x,y\n1,ACC-2,2026-06-01,EUR,250.00,z,w\n"
    wh, (res,) = loaded(tmp_path, bank_lines=BANK + rows)
    assert res.new == 3
    assert wh.query("SELECT sum(CAST(amount AS DECIMAL(18,2))) FROM raw.bank_lines")[0][0] == Decimal("420.00")
    wh.close()
    (tmp_path / "in" / "settings.json").write_text("{}", encoding="utf-8")
    got, _ = read_folder(tmp_path / "in")
    items = {i.id: i.amount for i in build(got, Settings()).cash_right}
    assert items == {"bank:ACC-1/1": 100, "bank:2": 70, "bank:ACC-2/1": 250}


def test_c3_two_processors_may_use_one_number():
    ts = [charge("t1", "100.00", "R1", payout_id="P1"), charge("t1", "30.00", "R2", payout_id="P1", processor="paylink")]
    ps = [{"payout_id": "P1", "amount": "100.00"}, {"payout_id": "P1", "amount": "30.00", "processor": "paylink"}]
    r = run(orders=[order(), order("R2", "30.00", payment_method="paylink")], processor_txns=ts, payouts=ps)
    assert kinds(r, "sales") == ["exact", "exact"] and kinds(r, "payouts") == ["payout", "payout"]
    assert {m.items[-1] for m in r.legs["payouts"].matches} == {"payout:cardway/P1", "payout:paylink/P1"}


def test_c3_different_rows_under_one_key_are_all_refused():
    head = "order_id,created_at,currency,total,payment_method,status\n"
    one = "R1,2026-06-01 10:00:00,EUR,100.00,card,paid\n"
    p = parse_csv("orders", head + one + one.replace("100.00", "250.00") + one.replace("R1", "R2"))
    assert [r["order_id"] for r in p.rows] == ["R2"] and [x.row for x in p.rejects] == [1, 2]
    same = parse_csv("orders", head + one + one)
    assert len(same.rows) == 1 and not same.rejects and "1 repeated row left out" in same.events


def test_c3_the_batch_is_compared_with_what_the_warehouse_holds(tmp_path, monkeypatch):
    from totalsmatch import load

    wh, _ = loaded(tmp_path)
    p = parse_csv("bank_lines", BANK + "1,A,2026-06-01,EUR,100.00,x,y\n2,A,2026-06-01,EUR,70.00,x,y\n")
    real = wh.bulk

    def lossy(table, columns, rows):
        return real(table, columns, list(rows)[:1] if table == "raw.bank_lines" else rows)

    monkeypatch.setattr(wh, "bulk", lossy)
    with pytest.raises(load.LoadError, match="sums to"):
        load_parsed(wh, p, "f.csv", "b1")
    assert wh.query("SELECT count(*) FROM raw.bank_lines")[0][0] == 0
    wh.close()


# ── C4: confident wrong matches ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("customers", "payer", "want"),
    [
        (["Müller GmbH", "Möller GmbH"], "MOELLER GMBH", "Möller GmbH"),
        (["Müller GmbH", "Möller GmbH"], "MULLER GMBH", "Müller GmbH"),
        (["Bäcker AG"], "Böcker AG", None),
        (["Фірма 1"], "Завод 1", None),
        (["Ковальчук ТОВ"], "КОВАЛЬЧУК ТОВ", "Ковальчук ТОВ"),
        (["Nordlys AS"], "Nordlys AB", None),
        (["Nordlys AS"], "NORDLYS", "Nordlys AS"),
        (["Ελληνικά Έγχορδα"], "ΕΛΛΗΝΙΚΑ ΕΓΧΟΡΔΑ", "Ελληνικά Έγχορδα"),
    ],
)
def test_c4a_names_in_any_script(customers, payer, want):
    docs = [inv(f"INV-2026-09{n:02d}", "500.00", c) for n, c in enumerate(customers)]
    r = run(invoices=docs, bank_lines=[line("B1", "500.00", payer, "thank you")])
    paid = [r.legs["cash"].items[m.items[0]].party for m in r.legs["cash"].matches]
    assert paid == ([want] if want else [])


def test_c4a_numbers_and_rows_in_any_script():
    from totalsmatch.text import References

    r = References(["РАХ-20269901", "АКТ-20269901"])
    assert r.find("оплата АКТ 20269901") == ["АКТ-20269901"] and r.find("20269901") == []
    two = [line("B1", "5.00", "Фірма", "оренда"), line("B2", "5.00", "Завод", "оренда")]
    docs = [inv("INV-2026-0900", "5.00", "Фірма"), inv("INV-2026-0901", "5.00", "Завод")]
    assert cash(invoices=docs, bank_lines=two) == (["exact", "exact"], {})


@pytest.mark.parametrize("text", ["refund of purchase 2026-05-01", "Gutschrift 20260501 Vertrag 7", "vom 01.05.2026"])
def test_c4b_a_date_is_not_an_invoice_number(text):
    got = cash(invoices=[inv("INV-2026-0501", "500.00")], bank_lines=[line("B1", "90.00", "Deutsche Versicherung", text)])
    assert got == ([], {})


def test_c4b_a_number_that_could_be_a_date_counts_with_its_payer():
    docs = [inv("INV-2026-0501", "500.00")]
    assert cash(invoices=docs, bank_lines=[line("B1", "500.00", "TARN SUPPLY", "20260501")]) == (["exact"], {})


def test_c4c_a_part_payment_is_for_a_person():
    docs = [inv("INV-2026-0501", "5000.00")]
    stranger = [line("B1", "3.00", "Unrelated Person", "INV-2026-0501")]
    assert cash(invoices=docs, bank_lines=stranger) == ([], {"bank:B1": "unknown_payer"})
    own = [line("B1", "3.00", "TARN SUPPLY LTD", "INV-2026-0501")]
    assert cash(invoices=docs, bank_lines=own) == ([], {"bank:B1": "short_payment"})
    said = [line("B1", "2000.00", "TARN SUPPLY LTD", "part payment 1 of 2 INV-2026-0501")]
    assert cash(invoices=docs, bank_lines=said) == ([], {"bank:B1": "short_payment"}), "a word decides nothing"


def test_c4c_the_same_in_sales():
    r = run(orders=[order()], processor_txns=[charge(amount="1.00", customer_ref="")])
    assert not r.matches and asked(r, "sales") == {"txn:t1": "amount_differs"}


def test_c4d_an_old_number_is_no_duplicate_while_another_invoice_fits():
    docs = [inv("INV-2026-0901", "500.00"), inv("INV-2026-0902", "500.00", issued_on="2026-06-10")]
    two = [
        line("B1", "500.00", "Tarn Supply Ltd", "INV-2026-0901", booked_on="2026-06-12"),
        line("B2", "500.00", "Tarn Supply Ltd", "INV-2026-0901", booked_on="2026-07-12"),
    ]
    assert cash(invoices=docs, bank_lines=two) == (["exact"], {"bank:B2": "paid_already"})


def test_c4d_another_customers_number():
    docs = [inv("INV-2026-0901", "500.00"), inv("INV-2026-0902", "500.00", "Osier BV")]
    r = run(invoices=docs, bank_lines=[line("B2", "500.00", "Osier BV", "INV-2026-0901")])
    assert not r.matches and asked(r, "cash") == {"bank:B2": "other_customer"}
    assert {c.left[0][0] for c in r.asks[0].candidates} == {"invoice:INV-2026-0901", "invoice:INV-2026-0902"}
    first = line("B1", "500.00", "Tarn Supply Ltd", "INV-2026-0901", booked_on="2026-06-12")
    again = line("B2", "500.00", "Osier BV", "INV-2026-0901", booked_on="2026-07-12")
    assert cash(invoices=docs, bank_lines=[first, again]) == (["exact"], {"bank:B2": "other_customer"})


def test_c4e_a_search_that_was_cut_short_decides_nothing():
    amounts = ["700.00", "300.00", *(f"{150 + i * 37}.13" for i in range(14)), "610.50", "389.60"]
    docs = [inv(f"INV-2026-{100 + i:04d}", a, issued_on=f"2026-05-{i + 1:02d}") for i, a in enumerate(amounts)]
    r = run(invoices=docs, bank_lines=[line("B1", "1000.10", "Tarn Supply Ltd", "thanks")])
    assert not r.matches and asked(r, "cash") == {"bank:B1": "search_incomplete"}


def test_c4e_payouts_that_are_not_in_a_row_are_rivals_too():
    amounts = (("PCW1", "100.00"), ("PCW2", "30.00"), ("PCW3", "330.00"), ("PCW4", "285.00"))
    ps = [{"payout_id": i, "amount": a, "arrival_date": "2026-06-04"} for i, a in amounts]
    got = cash(payouts=ps, bank_lines=[line("B1", "315.00", "CARDWAY PAYMENTS", "CARDWAY", booked_on="2026-06-04")])
    assert got == ([], {"bank:B1": "several_explanations"})  # 330 less a charge of 15, or 30 + 285


def test_c4e_payout_lines_the_same():
    few = [{"txn_id": f"x{i}", "gross": f"{20 + i}.11", "created_at": "2026-06-01 10:00:00"} for i in range(45)]
    more = [
        {"txn_id": "p1", "gross": "500.00", "payout_id": "PZ1"},
        *({"txn_id": n, "gross": g} for n, g in (("a", "33.33"), ("b", "33.33"), ("c", "33.34"), ("d", "40.00"), ("e", "60.00"))),
    ]
    r = run(processor_txns=[*few, *more], payouts=[{"payout_id": "PZ1", "amount": "600.00"}])
    assert not r.legs["payouts"].matches and asked(r, "payouts") == {"payout:PZ1": "lines_fill_twice"}


def test_c4f_the_invoice_of_a_card_order_does_not_take_its_charge():
    r = run(orders=[order()], processor_txns=[charge()], invoices=[inv("INV-2026-0900", "100.00", order_ref="R1")])
    assert kinds(r, "sales") == ["exact"] and asked(r, "sales") == {"invoice:INV-2026-0900": "paid_order_invoiced"}
    assert [c.kind for c in r.asks[0].candidates] == ["document_only"]


def test_c4h_a_charge_is_small_and_the_payer_is_the_customer():
    assert cash(
        invoices=[inv("INV-2026-0900", "40.00")], bank_lines=[line("B1", "28.00", "Tarn Supply Ltd", "INV-2026-0900")]
    ) == (
        [],
        {"bank:B1": "short_payment"},
    )
    strange = [line("B1", "385.00", "Unrelated Ltd", "INV-2026-0900")]
    assert cash(invoices=[inv("INV-2026-0900", "400.00")], bank_lines=strange) == ([], {"bank:B1": "unknown_payer"})
    own = [line("B1", "385.00", "TARN SUPPLY LTD", "INV-2026-0900")]
    assert cash(invoices=[inv("INV-2026-0900", "400.00")], bank_lines=own) == ([], {"bank:B1": "short_payment"})
    booked = settings(book_listed_charges=True)
    assert cash(invoices=[inv("INV-2026-0900", "400.00")], bank_lines=own, settings=booked) == (["fee"], {})
    assert cash(invoices=[inv("INV-2026-0900", "400.00")], bank_lines=strange, settings=booked)[0] == []


def test_c4_round_sums_and_on_account():
    docs = [inv(f"INV-2026-09{n:02d}", a) for n, a in enumerate(["310.00", "690.00", "455.00", "120.00"])]
    assert cash(invoices=docs, bank_lines=[line("B1", "1000.00", "Tarn Supply Ltd", "x")]) == ([], {"bank:B1": "round_sum"})
    said = [line("B1", "455.00", "Tarn Supply Ltd", "payment on account")]
    assert cash(invoices=docs, bank_lines=said) == ([], {"bank:B1": "on_account"})


# ── C5: an answer holds for the amounts it was given for ─────────────────────────────────────────


def test_c5_an_answer_between_currencies_goes_stale_when_an_amount_changes():
    docs = [inv("INV-2026-0900", "1000.00", currency="USD")]
    paid = [line("B1", "850.00", "Tarn Supply Ltd", "INV-2026-0900")]
    r = run(invoices=docs, bank_lines=paid)
    ask = r.asks[0]
    cand = candidate_from(json.loads(json.dumps(candidate_to(ask.candidates[0]))))
    d = Decision("choose", "cash", ask.key, ask.pivot, cand, "Ada")
    ok = run([d], invoices=docs, bank_lines=paid)
    assert not ok.stale and ok.legs["cash"].matches[0].status == "confirmed"
    changed = run([d], invoices=[inv("INV-2026-0900", "9000.00", currency="USD")], bank_lines=paid)
    assert changed.stale == [d] and not changed.legs["cash"].matches
    assert "fx_difference" not in changed.proofs["cash"].components


def test_c5_left_open_holds_for_the_amount_too():
    docs = [inv("INV-2026-0900", "500.00")]
    books = Books(
        make_rows(invoices=docs, bank_lines=[line("B1", "450.00", "Tarn Supply Ltd", "INV-2026-0900")]), settings(), AuditLog()
    )
    books.answer(books.result.asks[0].key, "leave", "Ada", "calling them")
    (d,) = books.log.decisions()
    again = make_rows(invoices=docs, bank_lines=[line("B1", "460.00", "Tarn Supply Ltd", "INV-2026-0900")])
    r = reconcile(build(again, settings()), [d])
    assert r.stale == [d] and asked(r, "cash") == {"bank:B1": "short_payment"}


# ── H2, H3: money that is not in the numbers is said ─────────────────────────────────────────────


def test_h2_money_without_a_rate_is_in_the_report_and_the_exit_code(tmp_path, monkeypatch, capsys):
    from totalsmatch import cli

    folder = tmp_path / "in"
    folder.mkdir()
    head = "order_id,created_at,currency,total,payment_method,status\n"
    (folder / "orders.csv").write_text(head + "R1,2026-06-01 10:00:00,JPY,100,card,paid\n", encoding="utf-8")
    (folder / "settings.json").write_text("{}", encoding="utf-8")
    assert cli.main(["match", str(folder)]) == 2
    assert "NOT CONVERTED: orders 100 JPY" in capsys.readouterr().out
    rows, _ = read_folder(folder)
    b = Books(rows, Settings(), AuditLog())
    assert b.summary()["excluded_totals"] == {"orders": {"JPY": Decimal(100)}}
    assert "without a reference rate" in report.markdown(b) and "without a reference rate" in report.html(b)
    book = zipfile.ZipFile(io.BytesIO(workbook(b)))
    assert "reference rate" in book.read("xl/worksheets/sheet1.xml").decode() + _strings(book)


def _strings(book):
    return book.read("xl/sharedStrings.xml").decode() if "xl/sharedStrings.xml" in book.namelist() else ""


def test_h3_a_refused_file_is_in_the_report_and_the_exit_code(tmp_path, monkeypatch, capsys):
    from totalsmatch import cli

    monkeypatch.setattr(pipeline, "dbt", lambda *a: None)
    monkeypatch.setattr(pipeline, "latest_rows", lambda wh: make_rows())
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "bank_lines.csv").write_text("line_id,account,booked_on,currency\n1,A,2026-06-01,EUR\n", encoding="utf-8")
    (folder / "settings.json").write_text("{}", encoding="utf-8")
    base = ["--warehouse", f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}", "--out", str(tmp_path / "out")]
    assert cli.main([*base, "run", "--inbox", str(folder)]) == 2
    assert "NOT LOADED: bank_lines.csv" in capsys.readouterr().out
    md = next((tmp_path / "out" / "reports").glob("*.md")).read_text(encoding="utf-8")
    assert "refused whole" in md and "required column missing" in md
    assert cli.main([*base, "run", "--inbox", str(folder)]) == 2, "still refused, still said"
    (folder / "bank_lines.csv").write_text(BANK + "1,A,2026-06-01,EUR,5.00,x,y\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main([*base, "run", "--inbox", str(folder)]) == 2, "another file of that name does not make up for the first"
    ident = capsys.readouterr().out.split("[")[1].split("]")[0]
    assert cli.main([*base, "resolve", ident, "--who", "Ada", "--why", "sent again, complete"]) == 0
    assert cli.main([*base, "run", "--inbox", str(folder)]) == 0


# ── H4: time ─────────────────────────────────────────────────────────────────────────────────────


def test_h4_a_day_of_payouts_and_a_list_of_customers_stay_fast():
    n = 160
    ps = [
        {"payout_id": f"PCW{i:05d}", "amount": f"{1000 + i * 7.31:.2f}", "arrival_date": f"2026-06-{10 + i % 3:02d}"}
        for i in range(n)
    ]
    bs = [
        line(
            f"B{i}",
            f"{1000 + i * 7.31 - 0.5 - i * 0.013:.2f}",
            "CARDWAY PAYMENTS",
            "CARDWAY",
            booked_on=f"2026-06-{11 + i % 3:02d}",
        )
        for i in range(n)
    ]
    t0 = time.process_time()
    assert run(payouts=ps, bank_lines=bs).ties
    assert time.process_time() - t0 < 20
    r = random.Random(1)
    syl = ["ba", "ke", "li", "mo", "nu", "ra", "se", "ti", "vo", "xy", "du", "fe", "go", "hi", "ja"]
    names = ["".join(r.choice(syl) for _ in range(5)) + " " + "".join(r.choice(syl) for _ in range(4)) for _ in range(600)]
    docs = [inv(f"INV-2026-{i:05d}", f"{100 + i * 0.37:.2f}", f"{x} Ltd") for i, x in enumerate(names)]
    lines = [line(f"B{i}", f"{100 + i * 0.37:.2f}", f"{x} LTD".upper(), f"INV-2026-{i:05d}") for i, x in enumerate(names)]
    t0 = time.process_time()
    assert len(run(invoices=docs, bank_lines=lines).legs["cash"].matches) == 600
    assert time.process_time() - t0 < 20


# ── H5: one set of books ─────────────────────────────────────────────────────────────────────────


def test_h5_the_mcp_server_reads_the_decisions_of_the_log(tmp_path, monkeypatch):
    from totalsmatch import mcp_server, snapshot

    world = synth.make(3, days=20)
    synth.write(world, tmp_path / "f")
    monkeypatch.setenv("TM_FOLDER", str(tmp_path / "f"))
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    for name in ("_live", "_books"):
        if hasattr(mcp_server, name):
            monkeypatch.setattr(mcp_server, name, None)
    before = mcp_server.summary()
    assert before["questions"] > 0 and before["confirmed"] == 0
    rows, _ = read_folder(tmp_path / "f")
    console = Books(rows, Settings.load(tmp_path / "f" / "settings.json"), AuditLog(tmp_path / "audit.db"))
    ask = next(a for a in console.result.asks if a.candidates)
    console.answer(ask.key, ask.candidates[0].key, "Ada", "looked it up")
    assert mcp_server.summary()["confirmed"] == 1, "an answer given while the server runs is seen"
    assert snapshot.Live().books().summary()["confirmed"] == 1


def test_h5_the_cli_reads_the_log_it_is_told(tmp_path, monkeypatch):
    from totalsmatch import cli

    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "elsewhere.db"))
    log = AuditLog(tmp_path / "elsewhere.db")
    log.append("Ada", "note", {})
    log.close()
    assert cli.main(["--out", str(tmp_path / "out"), "audit"]) == 0
    assert not (tmp_path / "out" / "audit.db").exists()


def test_h5_a_warehouse_brings_its_own_settings(tmp_path, monkeypatch):
    from totalsmatch import snapshot

    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    monkeypatch.setattr(pipeline, "dbt", lambda *a: None)
    monkeypatch.setattr(pipeline, "latest_rows", lambda wh: make_rows())
    monkeypatch.setattr(snapshot, "latest_rows", lambda wh: make_rows())
    monkeypatch.setenv("TM_WAREHOUSE", url)
    monkeypatch.delenv("TM_FOLDER", raising=False)
    wh = connect(url)
    prepare(wh)
    wh.close()
    with pytest.raises(RuntimeError, match="no settings"):
        snapshot.load()
    mine = settings(name="Somebody else's shop", bank_fee_words=["KONTO"])
    pipeline.run(url, tmp_path / "in", tmp_path / "out", mine)
    assert snapshot.load().settings == mine


def test_h5_a_running_console_sees_the_next_run(tmp_path, monkeypatch):
    from totalsmatch import snapshot

    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    rows = {"now": make_rows()}
    monkeypatch.setattr(pipeline, "dbt", lambda *a: None)
    monkeypatch.setattr(pipeline, "latest_rows", lambda wh: rows["now"])
    monkeypatch.setattr(snapshot, "latest_rows", lambda wh: rows["now"])
    monkeypatch.setenv("TM_WAREHOUSE", url)
    monkeypatch.setenv("TM_AUDIT", str(tmp_path / "audit.db"))
    pipeline.run(url, tmp_path / "in", tmp_path / "out", settings())
    live = snapshot.Live(every_s=0)
    assert live.books().summary()["bank_lines"] == 0
    rows["now"] = make_rows(bank_lines=[line("B1", "5.00")])
    pipeline.run(url, tmp_path / "in", tmp_path / "out", settings())
    assert live.books().summary()["bank_lines"] == 1


def test_h5_uploads_to_the_real_books_survive_a_restart_and_reach_the_warehouse(tmp_path):
    rows = make_rows(invoices=[inv("INV-2026-0900", "500.00")])
    log = AuditLog(tmp_path / "audit.db")
    b = Books(rows, settings(), log, tmp_path / "up")
    data = (BANK + "1,MAIN,2026-06-20,EUR,500.00,TARN SUPPLY LTD,INV-2026-0900\n").encode()
    b.upload("bank_lines", "late.csv", data, "Ada")
    assert kinds(b.result, "cash") == ["exact"]
    again = Books(rows, settings(), AuditLog(tmp_path / "audit.db"), tmp_path / "up")
    assert kinds(again.result, "cash") == ["exact"], "after a restart"
    wh, _ = loaded(tmp_path)
    load_inbox(wh, tmp_path / "up", "run")
    hashes = [(str(o), str(h)) for o, h in wh.query("SELECT origin, file_hash FROM ctl.batches")]
    assert wh.query("SELECT amount FROM raw.bank_lines") == [("500.00",)]
    wh.close()
    newer = make_rows(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=[line("1", "499.00", "TARN SUPPLY LTD", "x")])
    third = Books(newer, settings(), AuditLog(tmp_path / "audit.db"), tmp_path / "up", hashes)
    assert third.result.legs["cash"].items["bank:1"].amount == Decimal("499.00"), (
        "what the warehouse has is not laid over it again"
    )


# ── H6: the order of the rows ────────────────────────────────────────────────────────────────────


def signature(r):
    return (
        sorted((m.leg, m.kind, tuple(sorted(m.items))) for m in r.matches),
        sorted((a.leg, a.pivot, a.reason, tuple(sorted(c.key for c in a.candidates))) for a in r.asks),
    )


def test_h6_two_invoices_of_one_order():
    docs = [inv("INV-A1", "100.00", order_ref="R1"), inv("INV-B1", "100.00", order_ref="R1")]
    o = [order(payment_method="invoice")]
    a, b = run(orders=o, invoices=docs), run(orders=o, invoices=docs[::-1])
    assert signature(a) == signature(b) and asked(a, "sales") == {f"invoice:INV-{x}1": "invoiced_twice" for x in "AB"}
    halves = [inv("INV-A1", "60.00", order_ref="R1"), inv("INV-B1", "40.00", order_ref="R1")]
    assert kinds(run(orders=o, invoices=halves), "sales") == ["invoiced"]


AMOUNT = st.sampled_from(["10.00", "20.00", "30.00", "10.00", "12.00"])


@h_settings(max_examples=60, deadline=None)
@given(st.data())
def test_h6_the_result_does_not_depend_on_the_order_of_the_rows(data):
    draw = data.draw
    n = draw(st.integers(1, 5))
    orders = [order(f"R{i}", draw(AMOUNT), payment_method=draw(st.sampled_from(["card", "invoice"]))) for i in range(n)]
    ref = st.sampled_from(["", *(f"R{i}" for i in range(n))])
    txns = [
        charge(f"t{i}", draw(AMOUNT), draw(ref), payout_id=draw(st.sampled_from(["", "P1"])), created_at="2026-06-01 10:01:00")
        for i in range(draw(st.integers(0, 5)))
    ]
    docs = [inv(f"INV-2026-090{i}", draw(AMOUNT), order_ref=draw(ref)) for i in range(draw(st.integers(0, 4)))]
    texts = st.sampled_from(
        ["", "INV-2026-0900", "INV-2026-0901 INV-2026-0900", "part payment INV-2026-0900", "recalled INV-2026-0900"]
    )
    lines = [
        line(f"B{i}", draw(st.sampled_from(["", "-"])) + draw(AMOUNT), draw(st.sampled_from(["TARN SUPPLY LTD", "X"])), draw(texts),
             booked_on=draw(st.sampled_from(["2026-06-20", "2026-06-25"])))
        for i in range(draw(st.integers(0, 5)))
    ]  # fmt: skip
    pays = [{"payout_id": "P1", "amount": draw(AMOUNT)}]
    given_ = {"orders": orders, "processor_txns": txns, "invoices": docs, "bank_lines": lines, "payouts": pays}
    shuffled = {k: draw(st.permutations(v)) for k, v in given_.items()}
    assert signature(run(**given_)) == signature(run(**shuffled))


# ── H7: a line without a number, first pending, then booked ──────────────────────────────────────


def test_h7_a_line_without_a_number_under_two_texts_is_asked_about():
    bare = [
        {"line_id": "", "amount": "100.00", "counterparty": "ACME", "text": t, "booked_on": "2026-06-01"}
        for t in ("SEPA pending", "SEPA booked")
    ]
    r = run(bank_lines=bare)
    assert sorted(asked(r, "cash").values()) == ["maybe_one_movement"] * 2
    ask = r.asks[0]
    once = next(c for c in ask.candidates if c.kind == "double_row")
    done = run([Decision("choose", "cash", ask.key, ask.pivot, once, "Ada")], bank_lines=bare)
    assert done.proofs["cash"].components == {"double_row": Decimal("-100.00")} and done.ties
    paid = run(invoices=[inv("INV-2026-0900", "100.00", "ACME")], bank_lines=bare)
    assert not paid.matches, "neither of the two pays an invoice by itself"


# ── H8: local time and other tokens ──────────────────────────────────────────────────────────────


def test_h8_local_time_and_another_token_namespace_do_not_hide_an_exact_order():
    o = [order(created_at="2026-06-01 12:00:00", customer_ref="shop-77")]
    t = [charge(created_at="2026-06-01 10:00:30", customer_ref="cus_9f3")]
    assert kinds(run(orders=o, processor_txns=t), "sales") == ["exact"]


def test_h8_neither_local_time_nor_other_tokens_count_as_a_contradiction():
    """Each comes with one real one, the processor: one fact against the number is not two."""
    early = charge(created_at="2026-06-01 08:00:30", processor="paylink", customer_ref="")
    assert kinds(run(orders=[order()], processor_txns=[early]), "sales") == ["exact"]
    other = charge(processor="paylink", customer_ref="cus_9f3")
    assert kinds(run(orders=[order(customer_ref="shop-77")], processor_txns=[other]), "sales") == ["exact"]
    day = charge(created_at="2026-05-31 10:00:00", processor="paylink", customer_ref="")
    assert kinds(run(orders=[order()], processor_txns=[day]), "sales") == [], "a day before its order is another matter"


def test_two_equal_refunds_within_minutes_are_not_told_apart():
    def go(minute):
        back = [{"refund_id": f"f{n}", "order_id": "R1", "amount": "5.00"} for n in (1, 2)]
        ts = [charge(f"t{n}", "-5.00", type="refund", created_at=f"2026-06-05 10:{m}:00") for n, m in ((2, "00"), (3, minute))]
        r = run(orders=[order()], order_refunds=back, processor_txns=[charge(), *ts])
        return kinds(r, "sales"), list(asked(r, "sales").values())

    assert go("09") == (["exact"], ["equal_refunds"] * 2) and go("10") == (["exact", "refund", "refund"], [])


def test_h8_a_contradicted_number_is_asked_about_not_dropped():
    o = [order(), order("R9", "55.00", customer_ref="cu_2", created_at="2026-06-01 09:00:00")]
    ts = [
        charge(processor="paylink", customer_ref="cu_2"),
        charge("t9", "55.00", "R9", customer_ref="cu_2", created_at="2026-06-01 09:01:00"),
    ]
    r = run(orders=o, processor_txns=ts)
    assert kinds(r, "sales") == ["exact"] and asked(r, "sales") == {"txn:t1": "order_contradicted"}


def test_h8_another_customers_charge_is_asked_about():
    o = [order(), order("R2", customer_ref="cu_2")]
    ts = [charge(customer_ref="cu_2")]
    r = run(orders=o, processor_txns=ts)
    assert not r.matches and asked(r, "sales") == {"txn:t1": "order_contradicted"}
    assert [c.left[0][0] for c in r.asks[0].candidates] == ["order:R1", "order:R2"]


# ── M1, M5, M7: odd text ─────────────────────────────────────────────────────────────────────────


def test_m1_a_backslash_n_is_text(tmp_path):
    null = BS + "N"
    wh, _ = loaded(
        tmp_path,
        invoices=f"invoice_id,issued_on,due_on,customer_name,currency,amount\nINV-1,2026-06-01,2026-07-01,{null},EUR,5.00\n",
        bank_lines=BANK + f"{null},A,2026-06-01,EUR,5.00,{null},\n",
    )
    assert wh.query("SELECT customer_name FROM raw.invoices") == [(null,)]
    assert wh.query("SELECT line_id, counterparty, text FROM raw.bank_lines") == [(null, null, "")]
    wh.close()


def test_m5_the_workbook_opens_with_any_text():
    bad = f"bad{chr(0xFFFF)}name{chr(0xFFFE)}{chr(0xD800)}{chr(8)}"
    rows = make_rows(bank_lines=[line("B1", "5.00", bad, bad)])
    data = workbook(Books(rows, settings(name=bad), AuditLog()))
    from defusedxml import ElementTree  # type: ignore[import-untyped]

    book = zipfile.ZipFile(io.BytesIO(data))
    for name in book.namelist():
        if name.endswith(".xml"):
            ElementTree.fromstring(book.read(name))


def test_m6_the_markdown_report_holds_no_markup_of_others():
    evil = "![p](http://x/a.png)|<b>*x*"
    rows = make_rows(
        processor_txns=[{"txn_id": evil, "gross": "-40.00", "type": "chargeback"}],
        invoices=[inv("INV-2026-0900", "50.00", evil)],
        bank_lines=[line(evil, "5.00", evil, evil)],
    )
    assert any(evil in a.question for a in Books(rows, settings(), AuditLog()).result.asks)
    md = report.markdown(Books(rows, settings(name=evil), AuditLog()))
    assert "![p](" not in md and "<b>" not in md and "*x*" not in md.replace(BS + "*", "")


def test_m7_a_lone_surrogate_and_mixed_pages(tmp_path):
    rec = {"line_id": "1", "account": "A", "booked_on": "2026-06-01", "currency": "EUR", "amount": "5.00"}
    p = parse_records(
        "bank_lines", [rec | {"counterparty": "x\ud800y", "extra\udfff": "1"}, rec | {"line_id": "2", "amount": "te\ud800n"}]
    )
    wh, _ = loaded(tmp_path)
    load_parsed(wh, p, "api", "b1")
    assert wh.query("SELECT counterparty FROM raw.bank_lines") == [("x y",)]
    wh.close()
    old = {
        "order_id": "R1",
        "created_at": "2026-06-01 10:00:00",
        "currency": "EUR",
        "total": "5.00",
        "payment_method": "card",
        "status": "paid",
    }
    new = {("total_price" if k == "total" else k): v for k, v in old.items()}
    page = [new | {"order_id": "R1"}, old | {"order_id": "R2"}, new | {"order_id": "R3"}]
    assert [r["order_id"] for r in parse_records("orders", page).rows] == ["R1", "R2", "R3"], "in the order of the page"


def test_m7_a_page_is_given_up_before_it_is_unpacked():
    import gzip
    import tracemalloc

    import httpx

    from totalsmatch.apiclient import ApiClient, ApiError

    blob = gzip.compress(b'"' + b" " * 60_000_000 + b'"')
    answer = httpx.MockTransport(
        lambda r: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(blob))
    )
    tracemalloc.start()
    with pytest.raises(ApiError):
        ApiClient(httpx.Client(base_url="http://x", transport=answer)).get("/v1/orders", {})
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 10_000_000
    long = httpx.MockTransport(lambda r: httpx.Response(200, stream=httpx.ByteStream(b" " * 21_000_000)))
    with pytest.raises(ApiError, match="too large"):
        ApiClient(httpx.Client(base_url="http://x", transport=long)).get("/v1/orders", {})


# ── M2: the lock ─────────────────────────────────────────────────────────────────────────────────


def test_m2_one_run_per_warehouse_whatever_the_output_folder(tmp_path):
    url = f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}"
    with pipeline.warehouse_lock(url), pytest.raises(pipeline.Busy):
        pipeline.run(url, tmp_path, tmp_path / "other", settings())


def test_m2_a_lock_is_never_taken_from_a_live_owner(tmp_path):
    path = tmp_path / "run.lock"
    code = f"import sys,time;sys.path.insert(0,{str(Path(pipeline.__file__).parents[1])!r})\nfrom pathlib import Path\nfrom totalsmatch.pipeline import lock\nwith lock(Path({str(path)!r})):\n print('held',flush=True);time.sleep(60)\n"
    exe = getattr(sys, "_base_executable", sys.executable)  # a virtual environment's python on Windows only starts another
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    p = subprocess.Popen([exe, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert p.stdout is not None and p.stdout.readline().strip() == "held"
        os.utime(path, (time.time() - 90_000,) * 2)
        with pytest.raises(pipeline.Busy), pipeline.lock(path):
            pass
    finally:
        p.kill()
        p.wait()
    with pipeline.lock(path):
        pass  # gone with its owner
    path.write_text("", encoding="utf-8")
    with pipeline.lock(path), pytest.raises(pipeline.Busy), pipeline.lock(path):
        pass


# ── M3, M4: the log ──────────────────────────────────────────────────────────────────────────────


def broken_log(path):
    log = AuditLog(path)
    log.append("Ada", "leave", {"leg": "cash", "key": "k", "pivot": "bank:B1", "reason": "x"})
    log.db.execute("DROP TRIGGER log_no_update")
    log.db.execute("UPDATE log SET who = 'Eve'")
    return log


def test_m3_a_broken_log_decides_nothing_and_takes_nothing(tmp_path):
    rows = make_rows(bank_lines=[line("B1", "-5.00", "Tarn Supply Ltd", "x")], invoices=[inv("INV-2026-0900", "5.00")])
    b = Books(rows, settings(), broken_log(tmp_path / "a.db"))
    assert "broken" in b.summary()["log_problem"] and asked(b.result, "cash") == {"bank:B1": "on_account"}
    with pytest.raises(Refused, match="broken"):
        b.answer(b.result.asks[0].key, "leave", "Ada", "no")
    with pytest.raises(Exception, match="audit log is broken"):
        pipeline.run(
            f"duckdb:///{(tmp_path / 'w.duckdb').as_posix()}", tmp_path, tmp_path / "out", settings(), log=b.log, with_dbt=False
        )


def test_m3_insert_or_replace_is_refused(tmp_path):
    import sqlite3

    log = AuditLog(tmp_path / "a.db")
    log.append("Ada", "note", {})
    for seq in (1, 7):
        with pytest.raises(sqlite3.IntegrityError):
            log.db.execute("INSERT OR REPLACE INTO log VALUES (?, 'now', 'Eve', 'x', '{}', 'p', 'h')", (seq,))
    assert log.verify()[0] and log.entries()[0].who == "Ada"


def test_m3_the_kept_head_finds_a_log_that_was_cut_off(tmp_path):
    log = AuditLog(tmp_path / "a.db")
    log.append("Ada", "note", {})
    head = log.append("Ada", "note", {"n": 2}).hash
    assert log.problem(head) == ""
    other = AuditLog(tmp_path / "b.db")
    other.append("Ada", "note", {})
    assert other.verify()[0] and "cut off" in other.problem(head)
    b = Books(make_rows(), settings(), other, kept=head)
    assert b.summary()["log_problem"]


def test_m4_what_a_person_undid_is_not_matched_again_as_something_else():
    rows = make_rows(
        invoices=[inv("CN-2026-0900", "-10.00")], bank_lines=[line("B1", "-10.00", "BANK", "ACCOUNT FEE CN-2026-0900")]
    )
    b = Books(rows, settings(), AuditLog())
    m = next(m for m in b.result.matches if "bank:B1" in m.items)
    b.undo(m.key, "Ada", "not a fee")
    assert not b.result.legs["cash"].matches and asked(b.result, "cash") == {"bank:B1": "undone"}


# ── M8, M9 ───────────────────────────────────────────────────────────────────────────────────────


def test_m8_refunded_and_charged_back_is_more_than_was_charged():
    ts = [
        charge(),
        charge("t2", "-100.00", type="refund", created_at="2026-06-05 10:00:00"),
        charge("t3", "-100.00", type="chargeback", related_txn="t1", created_at="2026-06-09 10:00:00"),
    ]
    back = [{"refund_id": "f1", "order_id": "R1", "amount": "100.00"}]
    r = run(orders=[order()], processor_txns=ts, order_refunds=back)
    assert kinds(r, "sales") == ["exact", "refund"] and asked(r, "sales") == {"txn:t3": "chargeback_unknown"}


def test_m8_a_charge_on_a_cancelled_order_is_a_question():
    r = run(orders=[order(status="cancelled")], processor_txns=[charge()])
    assert not r.matches and asked(r, "sales") == {"txn:t1": "cancelled_but_charged"}
    back = [{"refund_id": "f1", "order_id": "R1", "amount": "100.00"}]
    refunded = [charge(), charge("t2", "-100.00", type="refund", created_at="2026-06-05 10:00:00")]
    r = run(orders=[order(status="cancelled")], processor_txns=refunded, order_refunds=back)
    assert kinds(r, "sales") == ["exact", "refund"]


@pytest.mark.parametrize(
    ("who", "text", "amount", "fee"),
    [
        ("SaaSCo Ltd", "SUBSCRIPTION ACCOUNT FEE-FREE TRIAL CONVERTED", "-99.00", False),
        ("SaaSCo Ltd", "ACCOUNT FEE", "-9.00", False),
        ("", "ACCOUNT FEE", "-9.00", True),
        ("FIRST BANK", "ACCOUNT FEE MAY", "-9.00", True),
        ("", "ACCOUNT FEE", "-100.01", False),
        ("", "ACCOUNT FEE", "-100.00", True),
        ("", "ACCOUNT FEE REFUND", "9.00", False),
    ],
)
def test_m9_the_banks_fee_is_the_banks(who, text, amount, fee):
    assert cash(bank_lines=[line("B1", amount, who, text)]) == (["bank_fee"] if fee else [], {})


def test_m13_files_are_read_in_the_order_of_their_numbers(tmp_path):
    head = "invoice_id,issued_on,due_on,customer_name,currency,amount\n"
    for n, amount in (("2", "100.00"), ("10", "999.00")):
        (tmp_path / f"invoices-{n}.csv").write_text(head + f"INV-1,2026-06-01,2026-07-01,X,EUR,{amount}\n", encoding="utf-8")
    assert read_folder(tmp_path)[0]["invoices"][0]["amount"] == "999.00"
    wh, _ = loaded(tmp_path)
    load_inbox(wh, tmp_path, "run2")
    assert wh.query("SELECT amount FROM raw.invoices WHERE version = 2") == [("999.00",)]
    wh.close()


def test_m12_one_time_zone_for_days_and_months(monkeypatch):
    from totalsmatch.sources import parse_datetime

    assert parse_datetime("2026-06-01T00:30:00+02:00") == "2026-05-31 22:30:00"
    monkeypatch.setenv("TM_TIME_ZONE", "Europe/Rome")
    assert parse_datetime("2026-06-01T00:30:00+02:00") == "2026-06-01 00:30:00"
    assert parse_datetime("2026-05-31T22:30:00Z") == "2026-06-01 00:30:00"
    assert parse_datetime("2026-06-01 00:30:00") == "2026-06-01 00:30:00"


# ── bank lines that cancel each other, instalments, equal rows (first blind run) ─────────────────


def test_a_recalled_payment_leaves_its_invoice_open():
    two = [
        line("B1", "500.00", "Tarn Supply Ltd", "RE INV-2026-0900", booked_on="2026-06-10"),
        line("B2", "-500.00", "Tarn Supply Ltd", "RECALLED BY SENDER RE INV-2026-0900", booked_on="2026-06-11"),
    ]
    r = run(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=two)
    both = {"bank:B1": "maybe_taken_back", "bank:B2": "maybe_taken_back"}
    assert kinds(r, "cash") == [] and asked(r, "cash") == both and r.legs["cash"].open("invoice:INV-2026-0900") and r.ties
    assert [c.kind for c in r.legs["cash"].asks["bank:B2"].candidates] == ["reversed"]
    for text in ("REFUND INV-2026-0900", "Rueckzahlung INV-2026-0900", "INV-2026-0900"):  # whatever the words are
        assert cash(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=[two[0], two[1] | {"text": text}]) == ([], both)


def test_money_that_went_back_without_a_word_is_asked_about():
    two = [
        line("B1", "500.00", "Tarn Supply Ltd", "INV-2026-0900", booked_on="2026-06-10"),
        line("B2", "-500.00", "Tarn Supply Ltd", "INV-2026-0900", booked_on="2026-06-11"),
    ]
    got = cash(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=two)
    assert got == ([], {"bank:B1": "maybe_taken_back", "bank:B2": "maybe_taken_back"})
    paid_out = [two[0], two[1] | {"text": "CRN-2026-0001"}]
    docs = [inv("INV-2026-0900", "500.00"), inv("CRN-2026-0001", "-500.00")]
    assert cash(invoices=docs, bank_lines=paid_out) == (["exact", "exact"], {})


def test_money_between_own_accounts():
    two = [
        line("B1", "-800.00", "ME", "TRANSFER TO SAVINGS", account="A"),
        line("B2", "800.00", "ME", "TRANSFER FROM CURRENT", account="B", booked_on="2026-06-21"),
    ]
    both = {"bank:B1": "maybe_transfer", "bank:B2": "maybe_transfer"}
    assert cash(bank_lines=two) == ([], both), "a name that is not the business's own proves nothing"
    me = settings(name="ME")
    assert cash(bank_lines=two, settings=me) == (["own_transfer"], {})
    third = line("B3", "800.00", "ME", "TRANSFER", account="B")
    assert cash(bank_lines=[*two, third], settings=me)[0] == []
    assert "own_transfer" not in cash(bank_lines=[two[0], two[1] | {"account": "A"}], settings=me)[0]
    assert cash(bank_lines=[two[0], two[1] | {"counterparty": "YOU"}], settings=me) == ([], {})


def test_instalments_are_one_match():
    docs = [inv("INV-2026-0900", "900.00")]
    parts = [
        line(f"B{n}", "300.00", "Tarn Supply Ltd", f"instalment {n} INV-2026-0900", booked_on=f"2026-06-{20 + n}")
        for n in (1, 2, 3)
    ]
    r = run(invoices=docs, bank_lines=parts)
    assert kinds(r, "cash") == ["instalments"] and len(r.legs["cash"].matches[0].right) == 3
    r = run(invoices=docs, bank_lines=parts[:2])
    assert kinds(r, "cash") == [] and asked(r, "cash") == {"bank:B1": "short_payment", "bank:B2": "short_payment"}
    stranger = [*parts[:2], parts[2] | {"counterparty": "Somebody else"}]
    assert "instalments" not in kinds(run(invoices=docs, bank_lines=stranger), "cash")


def test_two_equal_rows_of_one_day_are_never_told_apart():
    two = [line(i, "500.00", "Tarn Supply Ltd", "INV-2026-0900") for i in ("B1", "B2")]
    want = ([], {"bank:B1": "two_payments_one_invoice", "bank:B2": "two_payments_one_invoice"})
    assert cash(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=two) == want
    ps = [{"payout_id": "PCW1", "amount": "50.00"}]
    ls = [line(i, "50.00", "CARDWAY PAYMENTS", "CARDWAY PCW1", booked_on="2026-06-03") for i in ("B1", "B2")]
    got = cash(payouts=ps, bank_lines=ls)
    assert got[0] == [] and set(got[1]) == {"bank:B1", "bank:B2"}


def test_two_equal_debits_of_one_day_are_not_billed_one_after_the_other():
    ads = [{"platform": "adnet", "day": f"2026-06-0{n}", "spend": "3.00"} for n in (1, 2, 3, 4)]
    two = [line(i, "-6.00", "ADNET", "ADNET 0626", booked_on="2026-06-06") for i in ("B1", "B2")]
    got = cash(ad_spend=ads, bank_lines=two)
    assert got == ([], {"bank:B1": "identical_rows", "bank:B2": "identical_rows"})
    apart = [two[0], two[1] | {"booked_on": "2026-06-07"}]
    assert cash(ad_spend=ads, bank_lines=apart) == (["grouped", "grouped"], {})


def test_equal_retainers_are_paid_in_the_order_of_the_months():
    docs = [inv(f"INV-2026-09{m:02d}", "2500.00", issued_on=f"2026-{m:02d}-10") for m in (5, 6, 7)]
    paid = [line(f"B{m}", "2500.00", "Tarn Supply Ltd", "Retainer", booked_on=f"2026-{m:02d}-24") for m in (5, 6, 7)]
    r = run(invoices=docs, bank_lines=paid)
    assert {m.items for m in r.legs["cash"].matches} == {(f"invoice:INV-2026-09{m:02d}", f"bank:B{m}") for m in (5, 6, 7)}
    late = [paid[0] | {"booked_on": "2026-06-20"}, *paid[1:]]
    assert cash(invoices=docs, bank_lines=late)[0] == [], "two were open when the first came: from there on nothing is clear"


def test_payouts_of_a_processor_that_writes_no_numbers():
    ts = [charge(f"t{n}", a, "", created_at=f"2026-06-0{n} 10:00:00") for n, a in ((1, "10.00"), (2, "20.00"), (3, "35.00"))]
    ps = [
        {"payout_id": "P1", "amount": "30.00", "arrival_date": "2026-06-03"},
        {"payout_id": "P2", "amount": "35.00", "arrival_date": "2026-06-05"},
    ]
    r = run(processor_txns=ts, payouts=ps)
    assert [len(m.left) for m in r.legs["payouts"].matches] == [2, 1]
    off = run(processor_txns=ts, payouts=[ps[0] | {"amount": "29.00"}, ps[1]])
    assert not off.legs["payouts"].matches and len(asked(off, "payouts")) == 2
    back = charge("t4", "-35.00", "", type="refund", created_at="2026-06-03 11:00:00")
    two_ends = run(processor_txns=[*ts, back], payouts=[ps[0] | {"arrival_date": "2026-06-05"}])  # 10 + 20, or that + 35 - 35
    assert (
        asked(two_ends, "payouts") == {"payout:P1": "several_explanations"}
        and len(two_ends.legs["payouts"].asks["payout:P1"].candidates) == 2
    )


def test_credit_notes_and_several_documents():
    docs = [inv("INV-2026-0900", "400.00"), inv("INV-2026-0901", "519.00")]
    own = "Tarn Supply Ltd"
    two_percent = [line("B1", "900.62", own, "INV-2026-0900 INV-2026-0901 less 2% skonto", booked_on="2026-06-08")]
    assert cash(invoices=docs, bank_lines=two_percent) == (["discount"], {})
    unsaid = [two_percent[0] | {"text": "INV-2026-0900 INV-2026-0901"}]
    assert cash(invoices=docs, bank_lines=unsaid) == ([], {"bank:B1": "group_differs"})
    note = inv("CRN-2026-0001", "-19.00", issued_on="2026-06-25")
    quoted = [line("B1", "900.00", own, "INV-2026-0900 INV-2026-0901 less 19.00 damaged", booked_on="2026-06-20")]
    assert cash(invoices=[*docs, note], bank_lines=quoted) == ([], {"bank:B1": "group_differs"})
    silent = [quoted[0] | {"text": "INV-2026-0900 INV-2026-0901"}]
    assert cash(invoices=[*docs, note], bank_lines=silent) == ([], {"bank:B1": "group_differs"})
    cancelled = [inv("INV-2026-0900", "400.00", order_ref="R1"), inv("CRN-2026-0001", "-400.00", order_ref="R1")]
    assert kinds(run(invoices=cancelled, bank_lines=[]), "cash") == ["cancelled_by_credit_note"]
    weak = [line("B1", "400.00", own, "payment 0900"), line("B2", "519.00", "Somebody", "payment 0901")]
    assert cash(invoices=docs, bank_lines=weak) == (["exact"], {"bank:B2": "amount_only"}), "a part of a number needs the name"
    dollars = [inv("INV-2026-0900", "100.00", currency="USD"), inv("INV-2026-0901", "200.00", currency="USD")]
    assert cash(invoices=dollars, bank_lines=[line("B1", "269.00", own, "INV-2026-0900 INV-2026-0901")]) == (["currency"], {})


def test_a_returned_duplicate_and_a_returned_overpayment():
    docs = [inv("INV-2026-0900", "500.00")]
    own = "Tarn Supply Ltd"
    three = [
        line("B1", "500.00", own, "INV-2026-0900", booked_on="2026-06-10"),
        line("B2", "500.00", own, "INV-2026-0900", booked_on="2026-06-12"),
        line("B3", "-500.00", own, "Return of double payment INV-2026-0900", booked_on="2026-06-14"),
    ]
    assert cash(invoices=docs, bank_lines=three) == (["duplicate", "duplicate_refund", "exact"], {})
    over = [
        line("B1", "600.00", own, "INV-2026-0900", booked_on="2026-06-10"),
        line("B2", "-100.00", own, "Return overpayment INV-2026-0900", booked_on="2026-06-14"),
    ]
    assert cash(invoices=docs, bank_lines=over) == (["instalments"], {})


def test_candidates_remember_what_they_took():
    r = run(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=[line("B1", "450.00", "Tarn Supply Ltd", "INV-2026-0900")])
    c = r.asks[0].candidates[0]
    assert c.takes and candidate_from(candidate_to(c)) == c
    assert candidate_from({k: v for k, v in candidate_to(c).items() if k != "takes"}) == replace(c, takes=())


def test_low_no_account_number_goes_to_a_model():
    from totalsmatch.suggest import facts, without_accounts

    for text in ("IBAN DE89370400440532013000 REF 1", "from NL91 ABNA 0417 1643 00 x", "card 4111 1111 1111 1111"):
        assert "[account]" in without_accounts(text) and not any(len(w) > 11 for w in without_accounts(text).split())
    assert without_accounts("INV-2026-0900 of 12.06.2026, 1234.56") == "INV-2026-0900 of 12.06.2026, 1234.56"
    paid = [line("B1", "450.00", "Tarn Supply Ltd", "INV-2026-0900 DE89370400440532013000")]
    r = run(invoices=[inv("INV-2026-0900", "500.00")], bank_lines=paid)
    told, answers = facts(r, r.asks[0])
    assert "DE89" not in told + " ".join(answers.values())


def test_low_a_rate_with_more_than_six_decimals_is_refused():
    p = parse_csv("fx_rates", "day,currency,rate\n2026-06-01,USD,0.9000001\n2026-06-02,USD,0.900001\n")
    assert [r["day"] for r in p.rows] == ["2026-06-02"] and "six decimals" in p.rejects[0].reason


# ── M14: what could be broken without a test noticing ────────────────────────────────────────────


def test_a_presentment_amount_of_the_other_sign_is_not_believed():
    """Rows can come from a warehouse that was filled before the check at load."""
    t = charge(amount="40.00", currency="USD", settle_currency="EUR", gross="-36.00", type="refund", order_ref="")
    (item,) = (i for i in build(make_rows(processor_txns=[t]), settings()).sales_right)
    assert (item.amount, item.currency) == (Decimal("-36.00"), "EUR")


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Harbour Lights Ltd", "HARBOUR LIGTHS", True),  # two neighbours swapped
        ("Harbour Lights Ltd", "HARBORLIGHT", True),  # no word in common, 0.92
        ("Harbour Lights Ltd", "HARBOUR FLEETS", True),  # a word in common is enough to ask
        ("Harbour Lights Ltd", "HARBOURL", True),  # cut off
        ("Harbour Lights Ltd", "HARBO", True),
        ("Harbour Lights Ltd", "HARB", False),  # four letters could be anybody
        ("Harbour Lights Ltd", "BARLOW NIGHTS", False),  # 0.64
        ("Nord 1 Ltd", "Nord 2 Ltd", False),
    ],
)
def test_how_alike_two_names_must_be_to_ask(a, b, same):
    from totalsmatch.text import Parties, alike, same_name

    assert alike(a, b) is alike(b, a) is same
    assert bool(Parties([a]).like(b)) is same
    assert not same_name(a, b) and Parties([a]).exact(b) is None, "none of it is a match"


def test_a_payment_before_the_one_that_settled_the_invoice_is_no_duplicate():
    """A person took the later of two payments as the payment: the earlier one is for a person too."""
    from totalsmatch.ledger import Candidate

    doc = [inv("INV-2026-0900", "500.00")]
    two = [
        line("B1", "500.00", "Tarn Supply Ltd", "INV-2026-0900", booked_on="2026-06-25"),
        line("B0", "500.00", "Tarn Supply Ltd", "INV-2026-0900", booked_on="2026-06-18"),
    ]
    later = Candidate("exact", (("invoice:INV-2026-0900", None),), (("bank:B1", None),), (), ())
    r = run([Decision("choose", "cash", "k", "bank:B1", later, "Ada")], invoices=doc, bank_lines=two)
    assert kinds(r, "cash") == ["exact"] and asked(r, "cash") == {"bank:B0": "paid_already"}


def test_an_ad_bill_reaches_back_two_months():
    def bill(day):
        ads = [{"platform": "adnet", "day": "2026-06-01", "spend": "7.00"}]
        return cash(ad_spend=ads, bank_lines=[line("B1", "-7.00", "ADNET", "x", booked_on=day)])

    assert bill("2026-08-02") == (["grouped"], {}) and bill("2026-08-03") == ([], {"bank:B1": "ad_bill_differs"})


def test_payouts_in_a_row_must_be_near_the_line():
    def two(first):
        ps = [
            {"payout_id": "PCW1", "amount": "100.00", "arrival_date": first},
            {"payout_id": "PCW2", "amount": "30.00", "arrival_date": "2026-06-20"},
        ]
        return cash(payouts=ps, bank_lines=[line("B1", "130.00", "CARDWAY PAYMENTS", "CARDWAY", booked_on="2026-06-20")])

    assert two("2026-06-11") == (["grouped"], {}) and two("2026-06-10") == ([], {"bank:B1": "payout_unknown"})


def test_a_cards_rate_is_a_percent_worse_at_most():
    def paid(amount):
        r = run(orders=[order(currency="GBP")], processor_txns=[charge(amount=amount)])
        return kinds(r, "sales")

    assert paid("111.55") == ["currency"] and paid("111.54") == []  # 115.00 at the reference rate, less 3%


def test_a_charge_ten_days_after_its_order_is_odd():
    def late(day):
        o = [order(created_at="2026-06-01 10:00:00")]
        r = run(orders=o, processor_txns=[charge(processor="paylink", created_at=f"2026-06-{day} 10:00:00")])
        return kinds(r, "sales"), asked(r, "sales")

    assert late("11") == (["exact"], {}) and late("12") == ([], {"txn:t1": "order_contradicted"})


def test_three_lines_may_be_missing_from_a_payout_and_four_are_asked_about():
    def missing(n):
        ts = [{"txn_id": "p", "gross": "500.00", "payout_id": "PZ1"}]
        ts += [{"txn_id": f"x{k}", "gross": g} for k, g in enumerate(["1.01", "2.02", "4.04", "8.08"][:n])]
        gap = sum(Decimal(t["gross"]) for t in ts)
        r = run(processor_txns=ts, payouts=[{"payout_id": "PZ1", "amount": f"{gap:f}"}])
        return kinds(r, "payouts"), list(asked(r, "payouts").values())

    assert missing(3) == (["late_line"], []) and missing(4) == ([], ["payout_does_not_add_up"])


def test_a_chargeback_in_another_currency_is_not_counted_against_its_charge():
    ts = [charge(), charge("t2", "-30.00", type="chargeback", related_txn="t1", currency="USD", settle_currency="USD")]
    r = run(orders=[order()], processor_txns=ts)
    assert asked(r, "sales") == {"txn:t2": "chargeback_unknown"}


def test_the_api_is_asked_again_for_two_days_back(tmp_path):
    from datetime import date

    from totalsmatch.load import load_api

    asked_for = []

    class Client:
        def pages(self, source, since, cursor=""):
            asked_for.append(since)
            yield [], ""

    wh, _ = loaded(tmp_path)
    for day in (10, 11):
        load_api(wh, Client(), date(2026, 6, day), f"run{day}", ("orders",))  # type: ignore[arg-type]
    assert asked_for == ["1970-01-01", "2026-06-08"]
    wh.close()


def test_the_chain_is_checked_entry_by_entry(tmp_path):
    from totalsmatch.audit import _hash

    log = AuditLog(tmp_path / "a.db")
    for n in range(3):
        log.append("Ada", "note", {"n": n})
    seq, at, _, action, payload, _, _ = log._rows()[1]
    log.db.execute("DROP TRIGGER log_no_update")
    forged = _hash(seq, at, "Eve", action, payload, "f" * 64)  # an entry that is right in itself, on another chain
    log.db.execute("UPDATE log SET who = 'Eve', prev = ?, hash = ? WHERE seq = 2", ("f" * 64, forged))
    third = log._rows()[2]
    log.db.execute("UPDATE log SET prev = ?, hash = ? WHERE seq = 3", (forged, _hash(*third[:5], forged)))
    assert log.verify() == (False, "entry 2 does not fit the chain")


def test_signs_of_chargebacks_are_checked_at_load():
    row = "t1,cardway,{},2026-06-01 10:01:00,,,EUR,{},0.00,{},R1,\n"
    for kind, gross, ok in (
        ("chargeback", "5.00", False),
        ("chargeback", "-5.00", True),
        ("refund", "5.00", False),
        ("chargeback_reversal", "-5.00", False),
        ("chargeback_reversal", "5.00", True),
        ("charge", "-5.00", False),
    ):
        assert bool(parse_csv("processor_txns", TXN + row.format(kind, gross, gross)).rows) is ok, (kind, gross)


def test_a_fee_a_cent_over_the_contract_is_rounding_two_cents_are_not():
    from totalsmatch import alerts

    def over(fee):
        found = alerts.find(run(processor_txns=[charge(fee=fee, card_region="eu", order_ref="")]))
        return any(a.kind == "fee_above_contract" for a in found)

    agreed = settings().fees["cardway/eu"]
    fee = Decimal(100) * agreed.percent + agreed.fixed
    assert not over(f"{fee + Decimal('0.01'):.2f}") and over(f"{fee + Decimal('0.02'):.2f}")


def test_the_rate_tolerance_is_what_the_settings_say():
    def paid(amount):
        return cash(
            invoices=[inv("INV-2026-0900", "1000.00", currency="USD")],
            bank_lines=[line("B1", amount, "Tarn Supply", "INV-2026-0900")],
        )

    assert paid("882.00") == (["currency"], {}) and paid("881.99") == ([], {"bank:B1": "amount_differs"})  # 900 less 2%


def test_a_refund_in_another_currency_must_be_near():
    def back(amount):
        refund = [{"refund_id": "f", "order_id": "R1", "amount": "50.00", "currency": "GBP"}]
        ts = [charge(amount="115.00"), charge("t2", amount, type="refund", related_txn="t1")]
        return kinds(run(orders=[order(currency="GBP")], order_refunds=refund, processor_txns=ts), "sales")

    assert back("-57.00") == ["currency", "refund"] and back("-40.00") == ["currency"]


def test_parts_of_an_item_never_take_more_than_its_euros():
    from totalsmatch.ledger import Item, Leg

    it = Item("order:R", "order", date_(1), Decimal("0.03"), "USD", Decimal("0.01"))
    leg = Leg("sales", [it], [Item(f"txn:{n}", "charge", date_(1), Decimal("0.01"), "USD", Decimal("0.01")) for n in range(3)])
    for n in range(3):
        leg.commit(leg.build("partial", [("order:R", Decimal("0.01"))], [(f"txn:{n}", None)]))
    assert leg.rem["order:R"] == leg.remb["order:R"] == 0
    more = Item("order:S", "order", date_(1), Decimal("0.04"), "USD", Decimal("0.02"))  # half a cent each, rounded up
    leg = Leg("sales", [more], [Item(f"txn:{n}", "charge", date_(1), Decimal("0.01"), "USD", Decimal("0.01")) for n in range(4)])
    took = [leg.commit(leg.build("partial", [("order:S", Decimal("0.01"))], [(f"txn:{n}", None)])).left[0].base for n in range(4)]
    assert took == [Decimal("0.01"), Decimal("0.01"), 0, 0] and leg.remb["order:S"] == 0, "a third cent is not there to be given"


def date_(day):
    from datetime import date

    return date(2026, 6, day)
