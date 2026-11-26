# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Money is ``Decimal`` from the first character read to the last one written. Floats are refused.

Amounts in files come in many spellings (``1.234,56``, ``1,234.56``, ``(12.30)``, ``12,30-``). One
file uses one convention, so the decimal separator is inferred per column of a file; a column whose
only evidence is ambiguous (``1,234``) is refused instead of guessed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
BASE = "EUR"
#: minor units of the currencies the tool accepts; anything else is rejected at load, with a reason
MINOR: dict[str, int] = {"EUR": 2, "USD": 2, "GBP": 2, "CHF": 2, "PLN": 2, "SEK": 2, "DKK": 2, "NOK": 2, "CZK": 2, "JPY": 0}
#: the largest amount accepted from a file (the warehouse columns are DECIMAL(18,2))
MAX_AMOUNT = Decimal("999999999999.99")
_CTX = Context(prec=34, rounding=ROUND_HALF_EVEN)


class MoneyError(ValueError):
    """Text that is not an unambiguous amount of money."""


def D(value: str | int | Decimal) -> Decimal:
    """Decimal from text, int or Decimal; a float is a bug, not an input."""
    if isinstance(value, (float, bool)):
        raise MoneyError("floats are not money")
    try:
        out = Decimal(value)
    except InvalidOperation as exc:
        raise MoneyError(f"not a number: {str(value)[:40]!r}") from exc
    if not out.is_finite():
        raise MoneyError(f"not a finite number: {str(value)[:40]!r}")
    return out


def quantum(currency: str) -> Decimal:
    if currency not in MINOR:
        raise MoneyError(f"unsupported currency {currency[:8]!r}")
    return Decimal(1).scaleb(-MINOR[currency])


def q(value: Decimal, currency: str = BASE) -> Decimal:
    """Round half up to the currency's minor unit (how processors and banks round a single amount)."""
    with localcontext(_CTX):
        return value.quantize(quantum(currency), rounding=ROUND_HALF_UP)


def exact(value: Decimal, currency: str) -> Decimal:
    """The value as money; refuses more decimals than the currency has (a cent must not appear or vanish)."""
    out = q(value, currency)
    if out != value:
        raise MoneyError(f"{value} has more decimals than {currency} allows")
    if abs(out) > MAX_AMOUNT:
        raise MoneyError("amount out of range")
    return out


def total(values: Iterable[Decimal]) -> Decimal:
    return sum(values, ZERO)


def to_base(value: Decimal, rate: Decimal) -> Decimal:
    """An amount in the base currency: ``rate`` is base units per one unit of the amount's currency."""
    with localcontext(_CTX):
        return q(value * rate, BASE)


def allocate(amount: Decimal, weights: Sequence[Decimal], currency: str = BASE) -> list[Decimal]:
    """Split an amount over weights without losing a minor unit (largest remainder, ties by position)."""
    if not weights or any(w < 0 for w in weights):
        raise MoneyError("weights must be present and not negative")
    unit = quantum(currency)
    whole = total(weights)
    if whole == 0:
        weights, whole = [Decimal(1)] * len(weights), Decimal(len(weights))
    with localcontext(Context(prec=60)):
        units = int((amount / unit).to_integral_exact()) if amount == amount.quantize(unit) else None
        if units is None:
            raise MoneyError(f"{amount} is not a whole number of minor units")
        sign, n = (-1, -units) if units < 0 else (1, units)
        raw = [Decimal(n) * w / whole for w in weights]
        base = [int(r) for r in raw]
        order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - base[i]), i))
        for i in order[: n - sum(base)]:
            base[i] += 1
    return [unit * (sign * b) for b in base]


# One sign at most, in one of the usual places; digits grouped by three with one separator; one decimal separator.
_SIGNED = re.compile(
    r"^(?:(?P<cur>EUR|USD|GBP|CHF|PLN|SEK|DKK|NOK|CZK|JPY|[€$£])\s?)?"
    r"(?:\((?P<paren>[^()]+)\)|(?P<sign>[+-])?\s?(?:(?P<cur2>EUR|USD|GBP|CHF|PLN|SEK|DKK|NOK|CZK|JPY|[€$£])\s?)?(?P<body>[0-9.,'\s]+?)"
    r"(?P<tail>-|\s?(?:DR|CR))?)"
    r"(?:\s?(?P<cur3>EUR|USD|GBP|CHF|PLN|SEK|DKK|NOK|CZK|JPY|[€$£]))?$",
    re.I,
)
_BODY = re.compile(
    r"^(?:[0-9]+|[0-9]{1,3}(?:(?P<g>[.,'\s])[0-9]{3})(?:(?P=g)[0-9]{3})*)(?:(?!(?P=g))[.,][0-9]+)?$"
    r"|^[0-9]+(?:[.,][0-9]+)?$|^[.,][0-9]+$"
)


def clean(text: str) -> tuple[str, bool]:
    """The digits and separators of an amount, and whether it is negative. Anything but one plain amount with at
    most one sign is refused: (12.30), -12.30, 12.30-, 12.30 DR; never two of them."""
    t = re.sub(r"[   ]", " ", text.strip()).replace("−", "-")
    m = _SIGNED.match(t) if t.isascii() or any(c in t for c in "€£") else None
    if not m or sum(bool(m[c]) for c in ("cur", "cur2", "cur3")) > 1 or (m["sign"] and m["tail"]):
        raise MoneyError(f"not an amount: {text[:40]!r}")
    body = (m["paren"] if m["paren"] is not None else m["body"]).strip()
    if not _BODY.match(body):
        raise MoneyError(f"not an amount: {text[:40]!r}")
    negative = m["paren"] is not None or m["sign"] == "-" or (m["tail"] or "").strip().upper() in ("-", "DR")
    return re.sub(r"[\s']", "", body), negative


def currency_in(text: str) -> str:
    """The currency written next to an amount, or an empty text."""
    for sign, code in (("€", "EUR"), ("£", "GBP"), ("$", "USD")):
        if sign in text:
            return code
    return next((c for c in MINOR if c in text.upper()), "")


def separator_evidence(text: str) -> str | None:
    """``.`` or ``,`` when this one amount shows which is the decimal separator, else None."""
    t, _ = clean(text)
    dots, commas = t.count("."), t.count(",")
    if dots and commas:
        return "." if t.rfind(".") > t.rfind(",") else ","
    if dots + commas == 0:
        return None
    sep = "." if dots else ","
    if t.count(sep) > 1:
        return "," if sep == "." else "."
    after = len(t) - t.rfind(sep) - 1
    return None if after == 3 and t.rfind(sep) > 0 and not t.startswith("0") else sep


def infer_separator(values: Iterable[str]) -> str | None:
    """The decimal separator of a column. None: whole numbers only. Raises when the column does not say."""
    seen: set[str] = set()
    undecided = 0
    for v in values:
        if not v.strip():
            continue
        try:
            e = separator_evidence(v)
        except MoneyError:
            continue  # a bad cell is rejected with its row; it says nothing about the column
        if e:
            seen.add(e)
        elif "." in v or "," in v:
            undecided += 1
    if len(seen) > 1:
        raise MoneyError("the column mixes decimal commas and decimal points")
    if not seen and undecided:
        raise MoneyError("cannot tell thousands from decimals in this column (only amounts like 1,234)")
    return seen.pop() if seen else None


def parse_amount(text: str, separator: str | None = ".") -> Decimal:
    """An amount, given the column's decimal separator."""
    t, negative = clean(text)
    sep = separator or "."
    other = "," if sep == "." else "."
    head, _, tail = t.partition(sep)
    groups = head.split(other)
    thousands_off = len(groups) > 1 and (any(len(g) != 3 for g in groups[1:]) or not 1 <= len(groups[0]) <= 3)
    if sep in tail or other in tail or thousands_off:
        raise MoneyError(f"not an amount: {text[:40]!r}")
    out = D(("".join(groups) or "0") + ("." + tail if tail else ""))
    return -out if negative else out


def fmt(value: Decimal, currency: str = BASE) -> str:
    """Canonical text of an amount: plain digits, point, the currency's decimals. What the warehouse stores."""
    return f"{exact(value, currency):f}"


def show(value: Decimal | None, currency: str | None = None, sign: bool = False) -> str:
    """For people: no-break-space thousands, a real minus sign."""
    if value is None:
        return "—"
    body = f"{abs(value):,f}".replace(",", "\u00a0")
    mark = "−" if value < 0 else ("+" if sign and value > 0 else "")
    return f"{mark}{body}" + (f"\u00a0{currency}" if currency else "")
