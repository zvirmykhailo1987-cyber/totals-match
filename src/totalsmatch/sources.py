# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What comes in: eight sources, their schema, and a strict reader for CSV text and API records.

Every row leaves as canonical text (``1234.56``, ``2026-05-01``) or as a reject with a reason. Columns
may be renamed by the sender: known aliases are accepted and the change is recorded as a schema
event. A missing required column stops the whole file, because half a file would not tie.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from totalsmatch.money import MINOR, MoneyError, currency_in, exact, fmt, infer_separator, parse_amount

MAX_FILE_BYTES = 8_000_000
MAX_ROWS = 400_000
MAX_CELL = 500

TEXT, MONEY, DATE, DATETIME, CURRENCY, RATE, INT = "text", "money", "date", "datetime", "currency", "rate", "int"


@dataclass(frozen=True)
class Col:
    name: str
    kind: str = TEXT
    required: bool = True  # the column must exist and the cell must not be empty
    aliases: tuple[str, ...] = ()
    allowed: tuple[str, ...] = ()
    currency: str = "currency"  # for MONEY: the column that says which currency it is in


@dataclass(frozen=True)
class Source:
    name: str
    title: str
    key: tuple[str, ...]
    cols: tuple[Col, ...]
    event: str  # the column that says when it happened (late-arrival checks, control totals per day)
    amount: str  # the column the control total is taken over
    partition: str = ""  # a column with more than one sender in it: each has its own watermark

    def col(self, name: str) -> Col:
        return next(c for c in self.cols if c.name == name)


def _o(name: str, kind: str = TEXT, *aliases: str, **kw: Any) -> Col:
    return Col(name, kind, required=False, aliases=aliases, **kw)


def _c(name: str, kind: str = TEXT, *aliases: str, **kw: Any) -> Col:
    return Col(name, kind, aliases=aliases, **kw)


SOURCES: dict[str, Source] = {
    s.name: s
    for s in (
        Source(
            "orders",
            "Shop orders",
            ("order_id",),
            (
                _c("order_id", TEXT, "order", "order_number", "order_no", "id"),
                _c("created_at", DATETIME, "created", "order_date", "placed_at"),
                _c("currency", CURRENCY, "cur", "currency_code"),
                _c("total", MONEY, "amount", "total_price", "grand_total", "total_amount"),
                _o("customer_ref", TEXT, "customer", "customer_id"),
                _c("payment_method", TEXT, "payment", allowed=("card", "paylink", "invoice")),
                _c("status", TEXT, "financial_status", allowed=("paid", "cancelled")),
                _o("channel", TEXT, "utm_source", "source"),
                _o("country", TEXT, "ship_country"),
            ),
            "created_at",
            "total",
        ),
        Source(
            "order_refunds",
            "Shop refunds",
            ("refund_id",),
            (
                _c("refund_id", TEXT, "id"),
                _c("order_id", TEXT, "order", "order_number"),
                _c("created_at", DATETIME, "created", "refunded_at"),
                _c("currency", CURRENCY, "cur", "currency_code"),
                _c("amount", MONEY, "refund_amount", "total"),
            ),
            "created_at",
            "amount",
        ),
        Source(
            "processor_txns",
            "Processor balance lines",
            ("processor", "txn_id"),
            (
                _c("txn_id", TEXT, "id", "transaction_id", "balance_txn"),
                _c("processor", TEXT, "provider"),
                _c(
                    "type",
                    TEXT,
                    "txn_type",
                    "category",
                    allowed=("charge", "refund", "chargeback", "chargeback_reversal", "fee_adjustment"),
                ),
                _c("created_at", DATETIME, "created"),
                _o("currency", CURRENCY, "presentment_currency"),
                _o("amount", MONEY, "presentment_amount"),
                _c("settle_currency", CURRENCY, "settlement_currency"),
                _c("gross", MONEY, "settle_gross", "settlement_amount", currency="settle_currency"),
                _c("fee", MONEY, "fees", "processing_fee", currency="settle_currency"),
                _c("net", MONEY, "settle_net", currency="settle_currency"),
                _o("order_ref", TEXT, "order_id", "metadata_order"),
                _o("payout_id", TEXT, "payout", "transfer_id"),
                _o("customer_ref", TEXT, "customer"),
                _o("card_region", TEXT, "region"),
                _o("related_txn", TEXT, "source_txn"),
            ),
            "created_at",
            "net",
            "processor",
        ),
        Source(
            "payouts",
            "Processor payouts",
            ("processor", "payout_id"),
            (
                _c("payout_id", TEXT, "id", "transfer_id"),
                _c("processor", TEXT, "provider"),
                _c("arrival_date", DATE, "arrival", "expected_on"),
                _c("currency", CURRENCY, "cur"),
                _c("amount", MONEY, "net", "total"),
                _o("status", TEXT),
            ),
            "arrival_date",
            "amount",
            "processor",
        ),
        Source(
            "invoices",
            "Invoices",
            ("invoice_id",),
            (
                _c("invoice_id", TEXT, "number", "invoice_no", "invoice"),
                _c("issued_on", DATE, "issue_date", "date"),
                _c("due_on", DATE, "due_date", "due"),
                _c("customer_name", TEXT, "customer"),
                _c("currency", CURRENCY, "cur"),
                _c("amount", MONEY, "total", "gross_total"),
                _o("order_ref", TEXT, "order_id"),
            ),
            "issued_on",
            "amount",
        ),
        Source(
            "bank_lines",
            "Bank lines",
            ("account", "line_id"),
            (
                _o("line_id", TEXT, "id", "entry_ref", "transaction_id"),
                _c("account", TEXT, "iban", "account_id"),
                _c("booked_on", DATE, "booking_date", "date", "buchungstag"),
                _c("currency", CURRENCY, "cur"),
                _c("amount", MONEY, "betrag", "value"),
                _o("counterparty", TEXT, "name", "payee"),
                _o("text", TEXT, "description", "remittance", "purpose", "details"),
            ),
            "booked_on",
            "amount",
            "account",
        ),
        Source(
            "ad_spend",
            "Ad spend",
            ("platform", "day", "campaign"),
            (
                _c("platform", TEXT, "network"),
                _c("day", DATE, "date"),
                _c("campaign", TEXT, "campaign_name"),
                _c("currency", CURRENCY, "cur"),
                _c("spend", MONEY, "cost", "amount_spent"),
                _o("clicks", INT),
                _o("impressions", INT),
            ),
            "day",
            "spend",
            "platform",
        ),
        Source(
            "fx_rates",
            "Reference rates",
            ("day", "currency"),
            (_c("day", DATE, "date"), _c("currency", CURRENCY, "cur"), _c("rate", RATE, "eur_per_unit")),
            "day",
            "rate",
        ),
    )
}


@dataclass
class Reject:
    row: int  # 1-based data row, 0 for the whole file
    reason: str
    raw: str
    key: str = ""  # its natural key, when that much could be read

    def __post_init__(self) -> None:
        self.reason, self.raw = tidy(self.reason)[:200], tidy(self.raw)[:400]


@dataclass
class Parsed:
    source: str
    rows: list[dict[str, str]] = field(default_factory=list)
    rejects: list[Reject] = field(default_factory=list)
    events: list[str] = field(default_factory=list)  # schema changes noticed
    read: int = 0
    lines: list[int] = field(default_factory=list)  # the data row each of ``rows`` came from
    origin: str = ""  # the file's name, when it came from a folder

    @property
    def ok(self) -> bool:
        return not any(r.row == 0 for r in self.rejects)


#: control characters, lone surrogates and code points that are no characters: none of them survives a load
_CONTROL = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f\\ud800-\\udfff\\ufdd0-\\ufdef\\ufffe\\uffff]")


def tidy(text: str) -> str:
    """Text that every store and every file format can hold."""
    return _CONTROL.sub("\ufffd", text)


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DMY = re.compile(r"^(\d{1,2})([./-])(\d{1,2})\2(\d{4})$")


def date_order(values: Iterable[str]) -> str:
    """``iso``, ``dmy`` or ``mdy`` for a column; raises when slashed dates do not say which."""
    first = second = slashed = dotted = iso = 0
    for v in values:
        v = v.strip()
        if _ISO.match(v[:10]):
            iso += 1
        elif m := _DMY.match(v.split(" ")[0]):
            slashed += 1
            dotted += m[2] == "."
            first = max(first, int(m[1]))
            second = max(second, int(m[3]))
    if not slashed:
        return "iso"
    if iso:
        raise ValueError("the column mixes ISO dates and day/month dates")
    if first > 12 and second > 12:
        raise ValueError("the column mixes day/month and month/day dates")
    if first > 12 or dotted == slashed:
        return "dmy"
    if second > 12:
        return "mdy"
    raise ValueError("cannot tell day/month from month/day in this column")


def parse_date(text: str, order: str = "iso") -> str:
    t = text.strip()
    if order == "iso":
        if len(t) > 10 and t[10] in "T ":  # a moment: its day is the day it has here, as for every other moment
            return parse_datetime(t)[:10]
        return date.fromisoformat(t).isoformat()
    m = _DMY.match(t.split(" ")[0])
    if not m:
        raise ValueError("not a date")
    a, b, y = int(m[1]), int(m[3]), int(m[4])
    return (date(y, b, a) if order == "dmy" else date(y, a, b)).isoformat()


def zone() -> tzinfo:
    """The business's time zone (``TM_TIME_ZONE``, default UTC). A time with an offset is read into it, a time without
    one is taken to be in it already; every day and every month in the tool is a day and a month there."""
    name = os.environ.get("TM_TIME_ZONE", "")
    return ZoneInfo(name) if name else UTC


def parse_datetime(text: str, order: str = "iso") -> str:
    t = text.strip()
    if order == "iso":
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(zone()).replace(tzinfo=None)
        return dt.isoformat(sep=" ", timespec="seconds")
    d, _, clock = t.partition(" ")
    return parse_date(d, order) + " " + datetime.strptime(clock or "00:00:00", "%H:%M:%S").strftime("%H:%M:%S")


def _map_columns(src: Source, header: Sequence[str]) -> tuple[dict[str, str], list[str], list[str]]:
    """canonical -> sent name, schema events, missing required columns."""
    norm = {re.sub(r"[\s\-]+", "_", h.strip().lower()): h for h in header if h is not None}
    out: dict[str, str] = {}
    events: list[str] = []
    for c in src.cols:
        if c.name in norm:
            out[c.name] = norm[c.name]
    used = set(out.values())
    for c in src.cols:
        if c.name in out:
            continue
        for a in c.aliases:
            if a in norm and norm[a] not in used:
                out[c.name] = norm[a]
                used.add(norm[a])
                events.append(f"column '{tidy(norm[a])}' read as '{c.name}'")
                break
    for h in header:
        if h not in used:
            events.append(f"unknown column '{tidy(str(h))[:60]}' ignored")
    missing = [c.name for c in src.cols if c.required and c.name not in out]
    return out, events, missing


def _by_shape(source: str, records: Sequence[dict[str, Any]]) -> Parsed:
    """API records carry their own column names, so one page may mix an old and a new shape: each is read as its
    own. The rows keep the order of the page, because of two versions of a row the later one counts."""
    out = Parsed(source, read=len(records))
    shapes: dict[tuple[str, ...], list[int]] = {}
    for n, r in enumerate(records):
        shapes.setdefault(tuple(sorted(map(str, r))), []).append(n)
    rows: dict[int, dict[str, str]] = {}
    for at in shapes.values():
        group = [records[n] for n in at]
        p = _parse(source, group, list(group[0]))
        for k, row in zip(p.lines, p.rows, strict=True):
            rows[at[k - 1]] = row
        out.rejects += [Reject(at[r.row - 1] + 1 if r.row else 0, r.reason, r.raw, r.key) for r in p.rejects]
        out.events += p.events
    out.lines = [n + 1 for n in sorted(rows)]
    out.rows = [rows[n] for n in sorted(rows)]
    return _one_row_per_key(out, versions=True)


def parse_records(source: str, records: Sequence[dict[str, Any]], header: Sequence[str] | None = None) -> Parsed:
    """Canonical rows from records with the sender's column names (a CSV's rows or an API page)."""
    if header is None:
        return _by_shape(source, records)
    p = _parse(source, records, header)
    return _one_row_per_key(p) if p.ok else p


def _parse(source: str, records: Sequence[dict[str, Any]], header: Sequence[str]) -> Parsed:
    src = SOURCES[source]
    out = Parsed(source, read=len(records))
    mapping, out.events, missing = _map_columns(src, header)
    if missing:
        out.rejects.append(Reject(0, f"required column missing: {', '.join(missing)}", ",".join(map(str, header))[:300]))
        return out

    def cell(rec: dict[str, Any], name: str) -> str:
        v = rec.get(mapping[name]) if name in mapping else None
        if v is None:
            return ""
        if isinstance(v, float):
            raise MoneyError("a JSON number with a fraction: the sender must send amounts as text")
        return str(v).strip()

    seps: dict[str, str | None] = {}
    orders: dict[str, str] = {}
    for c in src.cols:
        if c.name not in mapping:
            continue
        sent = [str(r.get(mapping[c.name]) or "") for r in records]
        try:
            if c.kind in (MONEY, RATE):
                seps[c.name] = infer_separator(sent)
            elif c.kind in (DATE, DATETIME):
                orders[c.name] = date_order(sent)
        except ValueError as exc:
            out.rejects.append(Reject(0, f"column '{mapping[c.name]}': {exc}", ""))
    if not out.ok:
        return out
    for n, rec in enumerate(records, 1):
        try:
            out.rows.append(_row(src, rec, cell, seps, orders))
            out.lines.append(n)
        except (MoneyError, ValueError) as exc:
            raw = "; ".join(f"{k}={v}" for k, v in rec.items())
            out.rejects.append(Reject(n, str(exc), raw, _key_of(src, rec, cell, orders)))
    return out


def _key_of(src: Source, rec: dict[str, Any], cell: Any, orders: dict[str, str]) -> str:
    """The natural key of a row that could not be read as a whole; empty when the key itself is what is wrong."""
    row = {c.name: "" for c in src.cols}
    try:
        for name in src.key:
            c = src.col(name)
            v = re.sub(r"\s+", " ", _CONTROL.sub(" ", cell(rec, name))).strip()
            if c.kind == DATE:
                v = parse_date(v, orders[name])
            elif c.kind == DATETIME:
                v = parse_datetime(v, orders[name])
            row[name] = v.lower() if c.allowed else v.upper() if c.kind == CURRENCY else v
    except (MoneyError, ValueError, KeyError):
        return ""
    return natural_keys(src.name, [row])[0] if all(row[k] for k in src.key) else ""


def _one_row_per_key(p: Parsed, versions: bool = False) -> Parsed:
    """The same row twice is loaded once; two different rows under one key are refused, all of them: whichever was
    kept, the other one's money would be gone without a trace. ``versions``: an API page lists the versions of a row
    in their order, so there the last one counts, as it does across pages."""
    keys = natural_keys(p.source, p.rows)
    groups: dict[str, list[int]] = {}
    for n, k in enumerate(keys):
        groups.setdefault(k, []).append(n)
    if len(groups) == len(keys):
        return p
    drop: set[int] = set()
    for key, at in groups.items():
        if len({row_hash(p.rows[n]) for n in at}) == 1:
            drop.update(at[1:])
            continue
        if versions:
            drop.update(at[:-1])
            p.events.append("an older version of a row on the same page")
            continue
        drop.update(at)
        for n in at:
            raw = "; ".join(f"{k}={v}" for k, v in p.rows[n].items() if v)
            p.rejects.append(Reject(p.lines[n], f"{len(at)} different rows with the key {key[:80]}", raw, key))
    if same := sum(len(at) - 1 for at in groups.values() if len({row_hash(p.rows[n]) for n in at}) == 1):
        p.events.append(f"{same} repeated row{'s' if same > 1 else ''} left out")
    keep = [n for n in range(len(p.rows)) if n not in drop]
    p.rows, p.lines = [p.rows[n] for n in keep], [p.lines[n] for n in keep]
    return p


def _row(src: Source, rec: dict[str, Any], cell: Any, seps: dict[str, str | None], orders: dict[str, str]) -> dict[str, str]:
    if any(k is None for k in rec):
        raise ValueError("more cells than columns")
    row: dict[str, str] = {}
    for c in src.cols:
        v = cell(rec, c.name)
        if not v:
            if c.required:
                raise ValueError(f"'{c.name}' is empty")
            row[c.name] = ""
            continue
        if len(v) > MAX_CELL:
            raise ValueError(f"'{c.name}' is longer than {MAX_CELL} characters")
        if c.kind == TEXT:
            v = re.sub(r"\s+", " ", _CONTROL.sub(" ", v)).strip()
            if c.allowed:
                v = v.lower()
                if v not in c.allowed:
                    raise ValueError(f"'{c.name}' is {v[:40]!r}, expected one of {', '.join(c.allowed)}")
        elif c.kind == CURRENCY:
            v = v.upper()
            if v not in MINOR:
                raise ValueError(f"unsupported currency {v[:8]!r}")
        elif c.kind == DATE:
            v = parse_date(v, orders[c.name])
        elif c.kind == DATETIME:
            v = parse_datetime(v, orders[c.name])
        elif c.kind == INT:
            if not v.isdigit():
                raise ValueError(f"'{c.name}' is not a whole number")
        elif c.kind == RATE:
            rate = parse_amount(v, seps[c.name])
            if not Decimal("0.000001") <= rate <= Decimal("1000000"):
                raise ValueError("rate out of range")
            if rate != rate.quantize(Decimal("0.000001")):
                raise ValueError("a rate with more than six decimals")
            v = f"{rate.quantize(Decimal('0.000001')):f}"
        row[c.name] = v
    for c in src.cols:  # money last: its currency is known by now
        if c.kind == MONEY and row[c.name]:
            cur = row.get(c.currency) or ""
            if not cur:
                raise ValueError(f"'{c.name}' without a currency")
            if (said := currency_in(row[c.name])) and said != cur:
                raise ValueError(f"'{c.name}' says {said}, the row says {cur}")
            row[c.name] = fmt(exact(parse_amount(row[c.name], seps[c.name]), cur), cur)
    if src.name == "processor_txns":
        _check_txn(row)
    if src.name in ("orders", "order_refunds", "ad_spend") and Decimal(row[src.amount]) < 0:
        raise ValueError(f"'{src.amount}' is negative")
    return row


def _check_txn(row: dict[str, str]) -> None:
    gross, fee, net = Decimal(row["gross"]), Decimal(row["fee"]), Decimal(row["net"])
    if gross - fee != net:
        raise ValueError(f"gross {gross} - fee {fee} is not net {net}")
    if bool(row["amount"]) != bool(row["currency"]):
        raise ValueError("presentment amount and currency must come together")
    if row["currency"] == row["settle_currency"] and row["amount"] and Decimal(row["amount"]) != gross:
        raise ValueError(f"amount {row['amount']} and gross {gross} differ, both in {row['currency']}")
    if row["amount"] and gross and (Decimal(row["amount"]) > 0) != (gross > 0):
        raise ValueError(f"amount {row['amount']} and gross {gross} have different signs")
    if row["type"] == "charge" and gross <= 0:
        raise ValueError("a charge must be positive")
    if row["type"] in ("refund", "chargeback") and gross > 0:
        raise ValueError(f"a {row['type']} must not be positive")
    if row["type"] == "chargeback_reversal" and gross < 0:
        raise ValueError("a chargeback reversal must not be negative")


def decode(data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"the file is larger than {MAX_FILE_BYTES // 1_000_000} MB")
    if b"\x00" in data[:4096]:
        raise ValueError("the file is not text")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def parse_csv(source: str, data: bytes | str) -> Parsed:
    if source not in SOURCES:
        raise KeyError(source)
    try:
        text = decode(data) if isinstance(data, bytes) else data
    except ValueError as exc:
        return Parsed(source, rejects=[Reject(0, str(exc), "")])
    head = text.split("\n", 1)[0]
    delim = max(",;\t|", key=head.count)
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delim, strict=True)
        header = reader.fieldnames or []
        dup = [h for h, n in Counter(h.strip().lower() for h in header if h).items() if n > 1]
        if dup:
            return Parsed(source, rejects=[Reject(0, f"column appears twice: {', '.join(dup)[:80]}", head[:300])])
        records: list[dict[str, Any]] = []
        for rec in reader:
            if len(records) >= MAX_ROWS:
                return Parsed(source, rejects=[Reject(0, f"more than {MAX_ROWS} rows", "")])
            records.append(rec)
    except csv.Error as exc:
        return Parsed(source, rejects=[Reject(0, f"not readable as CSV: {exc}", head[:300])])
    if not header:
        return Parsed(source, rejects=[Reject(0, "the file is empty", "")])
    mapping_missing = _map_columns(SOURCES[source], header)[2]
    if mapping_missing:
        return Parsed(
            source,
            read=len(records),
            rejects=[Reject(0, f"required column missing: {', '.join(mapping_missing)}", head[:300])],
        )
    return parse_records(source, records, header)


_ESC = re.compile(r"[|\\]")  # a part of a key may hold the separator
_CONTENT_KEY = re.compile(r"^h:[0-9a-f]{20}#[0-9]+$")


def natural_keys(source: str, rows: Sequence[dict[str, str]]) -> list[str]:
    """One key per row. Bank lines without the bank's own id get a content key plus an occurrence number,
    so two genuine equal lines of one day stay two, and an overlapping export does not add a third."""
    src = SOURCES[source]
    seen: Counter[str] = Counter()
    out = []
    for r in rows:
        if source == "bank_lines" and _CONTENT_KEY.match(r["line_id"]):
            out.append(r["line_id"])  # keyed before
            continue
        if all(r[k] for k in src.key):
            out.append("|".join(r[k] if len(src.key) == 1 else _ESC.sub(r"\\\g<0>", r[k]) for k in src.key))
            continue
        content = "\x1f".join(r[c.name] for c in src.cols if c.name != "line_id")
        digest = hashlib.sha256(content.encode()).hexdigest()[:20]
        seen[digest] += 1
        out.append(f"h:{digest}#{seen[digest]}")
    return out


def file_hash(source: str, data: bytes) -> str:
    """A file is known by its bytes and what it is read as."""
    return hashlib.sha256(source.encode() + b"\0" + data).hexdigest()


def row_hash(row: dict[str, str]) -> str:
    return hashlib.sha256("\x1f".join(f"{k}={row[k]}" for k in sorted(row)).encode()).hexdigest()[:24]
