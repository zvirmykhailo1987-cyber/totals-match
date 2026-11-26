# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from totalsmatch import money
from totalsmatch.money import MoneyError, allocate, exact, infer_separator, parse_amount

cents = st.integers(-(10**12), 10**12).map(lambda n: Decimal(n) / 100)


def spell(v: Decimal, sep: str, group: str, style: int) -> str:
    body = f"{abs(v):,.2f}".replace(",", "\0").replace(".", sep).replace("\0", group)
    if v >= 0:
        return ["", "+", "EUR "][style % 3] + body
    return [f"-{body}", f"({body})", f"{body}-", f"−{body}", f"{body} DR"][style % 5]


@given(
    cents,
    st.sampled_from([(".", ","), (",", "."), (".", ""), (",", ""), (".", "'"), (",", " "), (",", " "), (".", " ")]),
    st.integers(0, 9),
)
def test_every_spelling_reads_back_exactly(v, marks, style):
    sep, group = marks
    text = spell(v, sep, group, style)
    assert parse_amount(text, sep) == v
    assert money.separator_evidence(text) == sep


@given(st.lists(cents, min_size=1, max_size=20), st.sampled_from([".", ","]))
def test_a_column_shows_its_separator(values, sep):
    texts = [spell(v, sep, "," if sep == "." else ".", 0) for v in values]
    assert infer_separator(texts) == sep


def test_ambiguous_and_mixed_columns_are_refused():
    with pytest.raises(MoneyError, match="cannot tell"):
        infer_separator(["1,234", "12,500"])
    with pytest.raises(MoneyError, match="mixes"):
        infer_separator(["1,50", "1.50"])
    assert infer_separator(["1,234", "0,50"]) == ","
    assert infer_separator(["12", "7", ""]) is None
    assert infer_separator(["0,123"]) == ","
    assert infer_separator(["1.234.567"]) == ","  # two dots can only be thousands


@pytest.mark.parametrize(
    "bad", ["", "ten", "1.2.3,4.5", "12,34,56", "1 2 x", "--1", "1e5", "NaN", "inf", "=1+1", "€", "1.23.4", ",123,4"]
)
def test_not_an_amount(bad):
    with pytest.raises(MoneyError):
        parse_amount(bad, ".")


def test_floats_and_bools_are_refused():
    for bad in (1.5, True, float("nan")):
        with pytest.raises(MoneyError):
            money.D(bad)
    with pytest.raises(MoneyError):
        money.D("NaN")
    with pytest.raises(MoneyError):
        money.D("x")


def test_a_cent_never_appears_or_vanishes():
    assert exact(Decimal("1.50"), "EUR") == Decimal("1.50")
    with pytest.raises(MoneyError, match="more decimals"):
        exact(Decimal("1.505"), "EUR")
    with pytest.raises(MoneyError, match="more decimals"):
        exact(Decimal("1.5"), "JPY")
    with pytest.raises(MoneyError, match="range"):
        exact(Decimal("1e13"), "EUR")
    with pytest.raises(MoneyError, match="unsupported"):
        exact(Decimal(1), "XXX")


@given(st.integers(-(10**10), 10**10), st.lists(st.integers(0, 10**6), min_size=1, max_size=30))
def test_allocation_loses_nothing(n, weights):
    amount = Decimal(n) / 100
    parts = allocate(amount, [Decimal(w) for w in weights])
    assert sum(parts) == amount
    assert all(p == p.quantize(Decimal("0.01")) for p in parts)
    whole = sum(weights) or len(weights)
    for p, w in zip(parts, weights, strict=True):
        ideal = amount * Decimal(w if sum(weights) else 1) / whole
        assert abs(p - ideal) < Decimal("0.0101")


def test_allocation_refuses_nonsense():
    for bad in ((Decimal(1), []), (Decimal(1), [Decimal(-1)]), (Decimal("0.001"), [Decimal(1)])):
        with pytest.raises(MoneyError):
            allocate(*bad)


def test_rounding_is_half_up_both_ways():
    assert money.q(Decimal("0.125")) == Decimal("0.13")
    assert money.q(Decimal("-0.125")) == Decimal("-0.13")
    assert money.to_base(Decimal("10.00"), Decimal("0.123450")) == Decimal("1.23")


def test_for_people():
    assert money.show(Decimal("-1234567.80"), "EUR") == "−1 234 567.80 EUR"
    assert money.show(Decimal("5.00"), sign=True) == "+5.00"
    assert money.show(None) == "—"
    assert money.fmt(Decimal("1E+2"), "EUR") == "100.00"
    assert money.fmt(Decimal("100"), "JPY") == "100"
