# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
import csv
import io
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from totalsmatch import sources, synth
from totalsmatch.sources import SOURCES, natural_keys, parse_csv, parse_records

BANK = "line_id,account,booked_on,currency,amount,counterparty,text\n"


def test_round_trip_of_every_source(month):
    for s in SOURCES:
        rows = month.rows[s]
        for dialect in ("plain", "bank" if s == "bank_lines" else "renamed" if s == "ad_spend" else "plain"):
            p = parse_csv(s, synth.to_csv(s, rows, dialect).encode())
            assert p.ok and not p.rejects and p.read == len(rows)
            assert p.rows == [{c.name: r.get(c.name, "") for c in SOURCES[s].cols} for r in rows]


def test_renamed_columns_are_events_and_unknown_ones_too():
    p = parse_csv("ad_spend", "platform,day,campaign,currency,Cost,mood\nadnet,2026-06-01,c,EUR,1.00,good\n")
    assert p.rows[0]["spend"] == "1.00"
    assert p.events == ["column 'Cost' read as 'spend'", "unknown column 'mood' ignored"]


def test_a_missing_required_column_stops_the_file():
    p = parse_csv("bank_lines", "line_id,account,booked_on,currency\n1,A,2026-06-01,EUR\n")
    assert not p.ok and "amount" in p.rejects[0].reason and not p.rows
    assert parse_csv("bank_lines", "line_id,account,amount,amount\n").rejects[0].reason.startswith("column appears twice")


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("1,A,2026-06-31,EUR,1.00,x,y", "day"),
        ("1,A,2026-06-01,EUR,ten,x,y", "not an amount"),
        ("1,A,2026-06-01,XXX,1.00,x,y", "unsupported currency"),
        ("1,A,2026-06-01,EUR,1.005,x,y", "more decimals"),
        ("1,,2026-06-01,EUR,1.00,x,y", "'account' is empty"),
        ("1,A,2026-06-01,EUR,1.00,x,y,z", "more cells"),
        ("1,A,2026-06-01,EUR,1.00,x," + "y" * 501, "longer"),
        ("1,A,2026-06-01,EUR,99999999999999.00,x,y", "out of range"),
        ("1,A,2026-06-01,JPY,1.50,x,y", "more decimals"),
    ],
)
def test_bad_rows_are_kept_with_a_reason_and_the_good_ones_load(line, why):
    good = "2,A,2026-06-01,EUR,2.25,x,y"
    p = parse_csv("bank_lines", BANK + line + "\n" + good + "\n")
    assert p.ok and len(p.rows) == 1 and p.rows[0]["amount"] == "2.25"
    assert p.rejects[0].row == 1 and why in p.rejects[0].reason and p.rejects[0].raw


def test_dates_that_do_not_say_day_or_month_stop_the_file():
    text = BANK.replace(",", ";") + "1;A;{};EUR;1,50;x;y\n2;A;{};EUR;1,50;x;y\n"
    assert parse_csv("bank_lines", text.format("03/04/2026", "05/06/2026")).rejects[0].row == 0
    assert parse_csv("bank_lines", text.format("03/04/2026", "25/06/2026")).rows[1]["booked_on"] == "2026-06-25"
    assert parse_csv("bank_lines", text.format("03/04/2026", "06/25/2026")).rows[0]["booked_on"] == "2026-03-04"
    assert parse_csv("bank_lines", text.format("03.04.2026", "05.06.2026")).rows[0]["booked_on"] == "2026-04-03"
    for bad in (("25/04/2026", "04/25/2026"), ("2026-06-01", "25/06/2026")):
        assert "mixes" in parse_csv("bank_lines", text.format(*bad)).rejects[0].reason


def test_datetimes():
    assert sources.parse_datetime("2026-06-01T12:00:00Z") == "2026-06-01 12:00:00"
    assert sources.parse_datetime("2026-06-01T12:00:00+02:00") == "2026-06-01 10:00:00"
    assert sources.parse_datetime("01.06.2026 09:30:00", "dmy") == "2026-06-01 09:30:00"
    assert sources.parse_datetime("06/01/2026", "mdy") == "2026-06-01 00:00:00"
    with pytest.raises(ValueError):
        sources.parse_date("yesterday", "dmy")


def test_processor_lines_must_add_up():
    base = {"txn_id": "t1", "processor": "p", "type": "charge", "created_at": "2026-06-01 10:00:00", "settle_currency": "EUR"}

    def why(**kw):
        p = parse_records("processor_txns", [base | {"gross": "10.00", "fee": "0.50", "net": "9.50"} | kw])
        return p.rejects[0].reason if p.rejects else ""

    assert why() == ""
    assert "is not net" in why(net="9.51")
    assert "must be positive" in why(gross="-10.00", net="-10.50")
    assert "must not be positive" in why(type="refund")
    assert "must come together" in why(currency="USD")
    assert "expected one of" in why(type="gift")
    assert "without a currency" in why(amount="11.00")


def test_negative_orders_and_bad_numbers_are_refused():
    o = {"order_id": "1", "created_at": "2026-06-01 10:00:00", "currency": "EUR", "payment_method": "card", "status": "paid"}
    assert "negative" in parse_records("orders", [o | {"total": "-1.00"}]).rejects[0].reason
    assert "fraction" in parse_records("orders", [o | {"total": 1.5}]).rejects[0].reason
    a = {"platform": "x", "day": "2026-06-01", "campaign": "c", "currency": "EUR", "spend": "1.00"}
    assert "whole number" in parse_records("ad_spend", [a | {"clicks": "1.5"}]).rejects[0].reason
    f = {"day": "2026-06-01", "currency": "USD"}
    assert parse_records("fx_rates", [f | {"rate": "0.91"}]).rows[0]["rate"] == "0.910000"
    assert "range" in parse_records("fx_rates", [f | {"rate": "0.0000001"}]).rejects[0].reason


def test_an_api_page_may_mix_the_old_and_the_new_shape():
    o = {
        "order_id": "1",
        "created_at": "2026-06-01 10:00:00",
        "currency": "EUR",
        "payment_method": "card",
        "status": "paid",
        "total": "1.00",
    }
    n = {k: v for k, v in o.items() if k != "total"} | {"order_id": "2", "total_amount": "2.00", "tax_included": True}
    p = parse_records("orders", [o, n])
    assert [r["total"] for r in p.rows] == ["1.00", "2.00"]
    assert "column 'total_amount' read as 'total'" in p.events


def test_equal_lines_without_a_number_stay_two_and_overlaps_add_none():
    rows = parse_csv("bank_lines", BANK + ",A,2026-06-01,EUR,-2.00,BANK,FEE\n,A,2026-06-01,EUR,-2.00,BANK,FEE\n").rows
    k1 = natural_keys("bank_lines", rows)
    assert len(set(k1)) == 2 and natural_keys("bank_lines", rows) == k1


def test_files_that_are_not_text_or_too_big():
    assert "not text" in parse_csv("orders", b"PK\x03\x04\x00\x00").rejects[0].reason
    assert "larger" in parse_csv("orders", b"a" * (sources.MAX_FILE_BYTES + 1)).rejects[0].reason
    assert parse_csv("orders", b"").rejects[0].reason == "the file is empty"
    assert parse_csv("orders", b'"unclosed').rejects[0].row == 0
    assert "fr" in parse_csv("bank_lines", (BANK + "1,A,2026-06-01,EUR,1.00,x,fr\xfcher\n").encode("cp1252")).rows[0]["text"]
    with pytest.raises(KeyError):
        parse_csv("nothing", "")


def test_control_characters_never_reach_the_books():
    p = parse_csv("bank_lines", BANK + "1,A,2026-06-01,EUR,1.00,Evil\x1b[31m,\x07text\x00here\n")
    assert p.rows[0]["counterparty"] == "Evil [31m" and p.rows[0]["text"] == "text here"


def test_too_many_rows(monkeypatch):
    monkeypatch.setattr(sources, "MAX_ROWS", 1)
    assert "more than 1 rows" in parse_csv("bank_lines", BANK + "1,A,2026-06-01,EUR,1.00,x,y\n" * 2).rejects[0].reason


@settings(max_examples=150, deadline=None)
@given(st.binary(max_size=400) | st.text(max_size=400), st.sampled_from(sorted(SOURCES)))
def test_no_input_crashes_the_reader(data, source):
    p = parse_csv(source, data)
    assert p.read >= 0 and all(r.reason for r in p.rejects)


cell = st.text(st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=40)


@settings(max_examples=150, deadline=None)
@given(st.lists(st.tuples(st.integers(-(10**9), 10**9), cell, cell), min_size=1, max_size=15), st.sampled_from(["plain", "bank"]))
def test_the_sum_of_a_file_survives_reading(rows, dialect):
    given_rows = [
        {
            "line_id": f"L{n}",
            "account": "A",
            "booked_on": "2026-06-20",
            "currency": "EUR",
            "amount": f"{Decimal(c) / 100:.2f}",
            "counterparty": a,
            "text": b,
        }
        for n, (c, a, b) in enumerate(rows)
    ]
    p = parse_csv("bank_lines", synth.to_csv("bank_lines", given_rows, dialect))
    read = sum((Decimal(r["amount"]) for r in p.rows), Decimal(0))
    assert len(p.rows) + len(p.rejects) == len(rows) and (p.rejects or read == sum(Decimal(r["amount"]) for r in given_rows))
    assert not p.rejects


def test_the_synthetic_bank_file_is_really_european(month):
    text = synth.to_csv("bank_lines", month.rows["bank_lines"], "bank")
    head = next(csv.reader(io.StringIO(text), delimiter=";"))
    assert "Booking date" in head and "." in text.splitlines()[1].split(";")[2]
