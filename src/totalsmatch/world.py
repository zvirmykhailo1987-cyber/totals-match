# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Canonical rows (from the warehouse, a folder of CSV files or an upload) turned into the items of the legs."""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from totalsmatch.ledger import CASH, PAYOUTS, SALES, Item, Leg
from totalsmatch.money import BASE, ZERO, D, to_base
from totalsmatch.sources import SOURCES, Parsed, natural_keys, parse_csv, tidy

Rows = Mapping[str, list[dict[str, str]]]


@dataclass(frozen=True)
class FeeContract:
    percent: Decimal
    fixed: Decimal


@dataclass(frozen=True)
class Settings:
    """What the business knows about its own contracts. A JSON file next to the data (``settings.json``)."""

    name: str = "Example shop"
    processors: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # processor -> words in the bank text
    methods: Mapping[str, str] = field(default_factory=dict)  # the shop's payment method -> the processor that takes it
    platforms: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # ad platform -> words in the bank text
    bank_fee_words: tuple[str, ...] = ()
    incoming_charges: tuple[Decimal, ...] = ()  # what banks are known to deduct from an incoming transfer
    book_listed_charges: bool = False  # True: an invoice or payout short by exactly such a charge is booked, not asked
    fx_tolerance: Decimal = Decimal("0.02")
    discount_percent: Decimal = ZERO
    discount_days: int = 0
    discount_words: tuple[str, ...] = ()
    fees: Mapping[str, FeeContract] = field(default_factory=dict)  # "processor/region" -> contract
    chargeback_fee: Mapping[str, Decimal] = field(default_factory=dict)
    payout_days: int = 5

    @classmethod
    def load(cls, path: Path) -> Settings:
        return cls.parse(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else cls()

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Settings:
        known = set(cls.__dataclass_fields__)
        if extra := sorted(set(raw) - known):
            raise ValueError(f"settings: unknown keys {', '.join(extra)}")
        out: dict[str, Any] = dict(raw)
        for k in ("processors", "platforms"):
            if k in out:
                out[k] = {name: tuple(str(w).upper() for w in words) for name, words in out[k].items()}
        for k in ("bank_fee_words", "discount_words"):
            if k in out:
                out[k] = tuple(str(w).upper() for w in out[k])
        if "incoming_charges" in out:
            out["incoming_charges"] = tuple(D(v) for v in out["incoming_charges"])
        for k in ("fx_tolerance", "discount_percent"):
            if k in out:
                out[k] = D(out[k])
        if "fees" in out:
            out["fees"] = {k: FeeContract(D(v["percent"]), D(v["fixed"])) for k, v in out["fees"].items()}
        if "chargeback_fee" in out:
            out["chargeback_fee"] = {k: D(v) for k, v in out["chargeback_fee"].items()}
        return cls(**out)


def settings_json(s: Settings) -> str:
    """The settings as ``Settings.parse`` reads them: kept in the warehouse with the run that used them."""

    def plain(v: Any) -> Any:
        if isinstance(v, Decimal):
            return f"{v:f}"
        if isinstance(v, FeeContract):
            return {"percent": f"{v.percent:f}", "fixed": f"{v.fixed:f}"}
        if isinstance(v, Mapping):
            return {k: plain(x) for k, x in v.items()}
        return [plain(x) for x in v] if isinstance(v, tuple) else v

    return json.dumps({k: plain(getattr(s, k)) for k in Settings.__dataclass_fields__}, ensure_ascii=False, sort_keys=True)


class Rates:
    """Reference rates by day; a day without one uses the last one before it, at most 7 days old."""

    def __init__(self, rows: Iterable[dict[str, str]]) -> None:
        self.by: dict[str, tuple[list[date], list[Decimal]]] = {}
        table: dict[str, dict[date, Decimal]] = {}
        for r in rows:
            table.setdefault(r["currency"], {})[date.fromisoformat(r["day"])] = D(r["rate"])
        for cur, days in table.items():
            order = sorted(days)
            self.by[cur] = (order, [days[d] for d in order])

    def get(self, currency: str, day: date) -> Decimal | None:
        if currency == BASE:
            return Decimal(1)
        days, rates = self.by.get(currency, ([], []))
        i = bisect_right(days, day) - 1
        return rates[i] if i >= 0 and (day - days[i]).days <= 7 else None


@dataclass
class World:
    """All rows of one period, canonical, the settings, and the items of every leg."""

    rows: Rows
    settings: Settings
    excluded: list[tuple[str, str, Decimal, str]] = field(default_factory=list)  # (source, id, amount, currency): no rate
    sales_left: list[Item] = field(default_factory=list)
    sales_right: list[Item] = field(default_factory=list)
    payouts_left: list[Item] = field(default_factory=list)
    payouts_right: list[Item] = field(default_factory=list)
    cash_left: list[Item] = field(default_factory=list)
    cash_right: list[Item] = field(default_factory=list)
    as_of: date = date(1970, 1, 1)

    def legs(self) -> dict[str, Leg]:
        """Items in the order of their ids: the result must not depend on the order of the rows."""

        def by_id(items: list[Item]) -> list[Item]:
            return sorted(items, key=lambda i: i.id)

        return {
            SALES: Leg(SALES, by_id(self.sales_left), by_id(self.sales_right)),
            PAYOUTS: Leg(PAYOUTS, by_id(self.payouts_left), by_id(self.payouts_right)),
            CASH: Leg(CASH, by_id(self.cash_left), by_id(self.cash_right)),
        }


def item_ids(prefix: str, rows: Iterable[dict[str, str]], number: str, sender: str) -> dict[tuple[str, str], str]:
    """(sender, number) -> item id, one each. Two processors (or two accounts) may use one number: then the sender is part
    of the id; where that reads like another one's number, both are written out in full."""
    senders: dict[str, set[str]] = {}
    for r in rows:
        senders.setdefault(r[number], set()).add(r[sender])
    out = {(s, n): f"{prefix}:{n}" if len(ss) == 1 else f"{prefix}:{s}/{n}" for n, ss in senders.items() for s in ss}
    if len(set(out.values())) == len(out):
        return out
    full = {k: f"{prefix}:{json.dumps(k, ensure_ascii=False)}" for k in out}
    clash = {i for i, n in Counter(out.values()).items() if n > 1}
    some = {k: full[k] if i in clash else i for k, i in out.items()}
    return some if len(set(some.values())) == len(some) else full


def build(rows: Rows, settings: Settings) -> World:
    w = World({s: list(rows.get(s, [])) for s in SOURCES}, settings)
    rates = Rates(w.rows["fx_rates"])
    txn_id = item_ids("txn", w.rows["processor_txns"], "txn_id", "processor")
    payout_id = item_ids("payout", w.rows["payouts"], "payout_id", "processor")
    bank_id = item_ids("bank", (r for r in w.rows["bank_lines"] if r["line_id"]), "line_id", "account")

    def base(source: str, key: str, amount: Decimal, cur: str, day: date) -> Decimal | None:
        r = rates.get(cur, day)
        if r is None:
            w.excluded.append((source, key, amount, cur))
            return None
        return to_base(amount, r)

    for r in w.rows["orders"]:
        at = datetime.fromisoformat(r["created_at"])
        amount = D(r["total"])
        if amount == 0:
            continue
        b = base("orders", r["order_id"], amount, r["currency"], at.date())
        if b is not None:
            meta = {"method": r["payment_method"], "status": r["status"], "channel": r["channel"], "country": r["country"]}
            w.sales_left.append(
                Item(
                    f"order:{r['order_id']}",
                    "order",
                    at.date(),
                    amount,
                    r["currency"],
                    b,
                    ref=r["order_id"],
                    customer=r["customer_ref"],
                    at=at,
                    extra=meta,
                )
            )
    for r in w.rows["order_refunds"]:
        at = datetime.fromisoformat(r["created_at"])
        amount = -D(r["amount"])
        if amount == 0:
            continue
        b = base("order_refunds", r["refund_id"], amount, r["currency"], at.date())
        if b is not None:
            w.sales_left.append(
                Item(
                    f"shop_refund:{r['refund_id']}",
                    "shop_refund",
                    at.date(),
                    amount,
                    r["currency"],
                    b,
                    ref=r["order_id"],
                    at=at,
                )
            )
    for r in w.rows["processor_txns"]:
        at = datetime.fromisoformat(r["created_at"])
        gross, fee, net = D(r["gross"]), D(r["fee"]), D(r["net"])
        rate = rates.get(r["settle_currency"], at.date())
        if rate is None:
            if gross or fee:
                w.excluded.append(("processor_txns", r["txn_id"], gross or -fee, r["settle_currency"]))
            continue
        gb, b_fee = to_base(gross, rate), to_base(fee, rate)
        extra: dict[str, Any] = {
            "fee": fee,
            "net": net,
            "gross": gross,
            "settle_currency": r["settle_currency"],
            "region": r["card_region"],
            "payout": payout_id.get((r["processor"], r["payout_id"]), f"payout:{r['payout_id']}") if r["payout_id"] else "",
            "related": txn_id.get((r["processor"], r["related_txn"]), f"txn?{r['related_txn']}") if r["related_txn"] else "",
        }
        tid = txn_id[r["processor"], r["txn_id"]]
        common: dict[str, Any] = {"ref": r["order_ref"], "customer": r["customer_ref"], "sender": r["processor"], "at": at}
        if r["type"] != "fee_adjustment" and gross:
            shown = (D(r["amount"]), r["currency"]) if r["amount"] else (gross, r["settle_currency"])
            if shown[0] == 0 or (shown[0] > 0) != (gross > 0) or shown[1] == r["settle_currency"]:
                shown = (gross, r["settle_currency"])  # one currency: what was settled is what was charged
            w.sales_right.append(Item(tid, r["type"], at.date(), *shown, gb, extra=extra, **common))
        if not gross and fee:  # a pure fee line: the fee itself is what moves the payout
            gross, gb, extra = -fee, -b_fee, {**extra, "fee": ZERO}
        if gross:
            it = Item(tid, r["type"], at.date(), gross, r["settle_currency"], gb, extra=extra, **common)
            w.payouts_left.append(it)
            if r["type"] == "fee_adjustment":
                w.sales_right.append(it)
    for r in w.rows["payouts"]:
        day = date.fromisoformat(r["arrival_date"])
        amount = D(r["amount"])
        if amount == 0:
            continue
        b = base("payouts", r["payout_id"], amount, r["currency"], day)
        if b is not None:
            it = Item(
                payout_id[r["processor"], r["payout_id"]],
                "payout",
                day,
                amount,
                r["currency"],
                b,
                ref=r["payout_id"],
                sender=r["processor"],
                extra={"status": r["status"]},
            )
            w.payouts_right.append(it)
            w.cash_left.append(it)
    for r in w.rows["invoices"]:
        day = date.fromisoformat(r["issued_on"])
        amount = D(r["amount"])
        if amount == 0:
            continue
        b = base("invoices", r["invoice_id"], amount, r["currency"], day)
        if b is not None:
            kind = "invoice" if amount > 0 else "credit_note"
            it = Item(
                f"invoice:{r['invoice_id']}",
                kind,
                day,
                amount,
                r["currency"],
                b,
                ref=r["invoice_id"],
                party=r["customer_name"],
                extra={"due": date.fromisoformat(r["due_on"]), "order": r["order_ref"]},
            )
            w.cash_left.append(it)
            if r["order_ref"]:
                w.sales_right.append(it)
    days: dict[tuple[str, str, str], Decimal] = {}
    for r in w.rows["ad_spend"]:
        k = (r["platform"], r["day"], r["currency"])
        days[k] = days.get(k, ZERO) + D(r["spend"])
    for (platform, d, cur), spend in sorted(days.items()):
        if spend:
            day = date.fromisoformat(d)
            b = base("ad_spend", f"{platform}|{d}", -spend, cur, day)
            if b is not None:
                w.cash_left.append(Item(f"ad:{platform}|{d}|{cur}", "ad_spend", day, -spend, cur, b, sender=platform))
    for key, r in zip(natural_keys("bank_lines", w.rows["bank_lines"]), w.rows["bank_lines"], strict=True):
        day = date.fromisoformat(r["booked_on"])
        amount = D(r["amount"])
        if amount == 0:
            continue
        b = base("bank_lines", r["line_id"] or key, amount, r["currency"], day)
        if b is not None:
            w.cash_right.append(
                Item(
                    bank_id[r["account"], r["line_id"]] if r["line_id"] else f"bank:{key}",
                    "bank",
                    day,
                    amount,
                    r["currency"],
                    b,
                    text=r["text"],
                    party=r["counterparty"],
                    sender=r["account"],
                )
            )
    seen = [*w.sales_left, *w.sales_right, *w.payouts_left, *w.cash_right]
    w.as_of = max((i.day for i in seen or w.cash_left), default=w.as_of)  # payouts and invoices may lie in the future
    return w


def source_totals(w: World) -> dict[str, dict[str, Decimal]]:
    """Straight from the rows, independent of the items: what every source sums to, per currency."""
    out: dict[str, dict[str, Decimal]] = {}
    for name, src in SOURCES.items():
        if name == "fx_rates":
            continue
        cur_col = src.col(src.amount).currency
        per: dict[str, Decimal] = {}
        for r in w.rows[name]:
            per[r[cur_col]] = per.get(r[cur_col], ZERO) + D(r[src.amount])
        out[name] = per
    return out


def excluded_totals(w: World) -> dict[str, dict[str, Decimal]]:
    """Money that could not be converted to euro and is in no leg, per source and currency."""
    out: dict[str, dict[str, Decimal]] = {}
    for source, _, amount, cur in w.excluded:
        per = out.setdefault(source, {})
        per[cur] = per.get(cur, Decimal(0)) + (-amount if source in ("order_refunds", "ad_spend") else amount)
    return out


def file_order(path: Path) -> tuple[object, ...]:
    """invoices-2 before invoices-10: numbers in a name count as numbers."""
    return tuple((1, int(p), "") if p.isdigit() else (0, 0, p) for p in re.split(r"([0-9]+)", path.name))


def read_folder(folder: Path) -> tuple[dict[str, list[dict[str, str]]], dict[str, list[Parsed]]]:
    """Every ``<source>*.csv`` of a folder, later files winning for the same key."""
    rows: dict[str, list[dict[str, str]]] = {}
    reports: dict[str, list[Parsed]] = {}
    for name in SOURCES:
        latest: dict[str, dict[str, str]] = {}
        for path in sorted(folder.glob(f"{name}*.csv"), key=file_order):
            p = parse_csv(name, path.read_bytes())
            p.origin = tidy(path.name)
            reports.setdefault(name, []).append(p)
            latest.update(zip(natural_keys(name, p.rows), p.rows, strict=True))
        rows[name] = with_keys(name, latest)
    return rows, reports


def with_keys(source: str, latest: Mapping[str, dict[str, str]]) -> list[dict[str, str]]:
    """Rows of a source; bank lines without the bank's id carry their content key from here on."""
    if source != "bank_lines":
        return list(latest.values())
    return [{**r, "line_id": r["line_id"] or k} for k, r in latest.items()]
