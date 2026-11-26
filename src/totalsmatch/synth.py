# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""A synthetic small business with known truth: a home-goods shop that sells in EUR, GBP and USD, two
payment processors, wholesale invoices, two ad platforms and a bank. No person and no real company is
in it. Every case is written down as it is created (which lines belong together, and whether a careful
accountant would want to be asked), so the engine can be scored.

Written by the author of the engine, so it is circular evidence: see "Limits" in the README.
"""

from __future__ import annotations

import csv
import io
import json
import math
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations
from pathlib import Path
from typing import Any

from totalsmatch.sources import SOURCES, natural_keys

CENT = Decimal("0.01")
Z = Decimal("0.00")

SETTINGS: dict[str, Any] = {
    "name": "Fernhill Home (synthetic)",
    "processors": {"cardway": ["CARDWAY"], "paylink": ["PAYLINK"]},
    "methods": {"card": "cardway", "paylink": "paylink"},
    "platforms": {"adnet": ["ADNET"], "socialads": ["SOCIALADS"]},
    "bank_fee_words": ["ACCOUNT FEE", "CARD FEE", "TRANSFER FEE", "STATEMENT FEE"],
    "incoming_charges": ["12.00", "15.00", "18.50"],
    "fx_tolerance": "0.02",
    "discount_percent": "0.02",
    "discount_days": 10,
    "discount_words": ["DISCOUNT", "SKONTO"],
    "fees": {
        "cardway/eu": {"percent": "0.014", "fixed": "0.25"},
        "cardway/intl": {"percent": "0.029", "fixed": "0.25"},
        "paylink/eu": {"percent": "0.022", "fixed": "0.30"},
        "paylink/intl": {"percent": "0.022", "fixed": "0.30"},
    },
    "chargeback_fee": {"cardway": "15.00", "paylink": "20.00"},
    "payout_days": 5,
}

PRICES = [
    Decimal(p) / 100 for p in (990, 1250, 1490, 1900, 1990, 2490, 2900, 3450, 3990, 4500, 4990, 5900, 6990, 8900, 11900, 14900)
]
HEADS = ["Quill", "Brindle", "Tarn", "Osier", "Vellum", "Marl", "Fathom", "Lark", "Cobble", "Juniper"]
HEADS += ["Sable", "Wren", "Thistle", "Gable", "Pommel", "Slate", "Ember", "Hollow", "Linden", "Moss"]
TAILS = ["Interiors", "Trading", "Living", "Supply", "Studio", "Collective", "Stores", "Works"]
SUFFIX = ["Ltd", "GmbH", "Srl", "BV", "SAS", "AB"]


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_HALF_UP)


@dataclass
class Case:
    id: str
    leg: str
    type: str
    expect: str  # auto: exactly these belong together; ask: a person must be asked; open: nothing to find
    left: list[str] = field(default_factory=list)
    right: list[str] = field(default_factory=list)
    pivot: list[str] = field(default_factory=list)  # for ask/open: what must not be matched automatically
    amount: str = "0.00"

    def items(self) -> frozenset[str]:
        return frozenset((*self.left, *self.right))


@dataclass
class Synth:
    seed: int
    start: date
    end: date
    rows: dict[str, list[dict[str, str]]]
    visible: dict[str, list[date]]  # when each row first appears in the sender's export
    cases: list[Case]
    settings: dict[str, Any]

    def until(self, day: date) -> dict[str, list[dict[str, str]]]:
        """Rows that had been exported by the end of that day; later versions of a key win."""
        out = {}
        for s, rows in self.rows.items():
            vis = self.visible[s]
            out[s] = [r for r, v in zip(rows, vis, strict=True) if v <= day]
        return out


class Maker:
    def __init__(self, seed: int, start: date, days: int, per_day: float, mess: float, invoices_per_month: int) -> None:
        self.r = random.Random(seed)  # noqa: S311  # nosec B311 - synthetic data, not a secret
        self.seed, self.start, self.end = seed, start, start + timedelta(days=days - 1)
        self.per_day, self.mess, self.inv_month = per_day, mess, invoices_per_month
        self.rows: dict[str, list[dict[str, str]]] = defaultdict(list)
        self.visible: dict[str, list[date]] = defaultdict(list)
        self.cases: list[Case] = []
        self.n: dict[str, int] = defaultdict(int)
        self.rates: dict[tuple[str, date], Decimal] = {}
        self.txns: list[dict[str, Any]] = []

    # ── helpers ──────────────────────────────────────────────────────────────────────────────────

    def seq(self, kind: str, start: int = 0) -> int:
        self.n[kind] += 1
        return start + self.n[kind]

    def p(self, chance: float) -> bool:
        return self.r.random() < min(0.9, chance * self.mess)

    def add(self, source: str, row: dict[str, Any], day: date, late: int = 0) -> None:
        self.rows[source].append({k: "" if v is None else str(v) for k, v in row.items()})
        self.visible[source].append(day + timedelta(days=1 + late))

    def case(
        self, leg: str, kind: str, expect: str, left: list[str], right: list[str], amount: Decimal, pivot: Any = None
    ) -> Case:
        c = Case(f"{leg[0]}{len(self.cases) + 1:05d}", leg, kind, expect, left, right, pivot or list(right), f"{amount:f}")
        self.cases.append(c)
        return c

    def rate(self, cur: str, d: date) -> Decimal:
        return Decimal(1) if cur == "EUR" else self.rates[(cur, d)]

    def to_eur(self, amount: Decimal, cur: str, d: date) -> Decimal:
        return money(amount * self.rate(cur, d))

    def near(self, low: float, high: float) -> Decimal:
        return Decimal(str(round(self.r.uniform(low, high), 5)))

    def workday(self, d: date) -> date:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d

    def late(self) -> int:
        return self.r.randint(2, 9) if self.p(0.015) else 0

    # ── the world ────────────────────────────────────────────────────────────────────────────────

    def _numberless_fees(self) -> None:
        """Bank lines without the bank's own number: their id is the key the loader gives them."""
        rows = self.rows["bank_lines"]
        for key, row in zip(natural_keys("bank_lines", rows), rows, strict=True):
            if not row["line_id"]:
                self.case("cash", "bank_fee", "auto", [], [f"bank:{key}"], abs(Decimal(row["amount"])))

    def make(self) -> Synth:
        self._rates()
        self._orders()
        self._payouts()
        self._invoices()
        self._ads()
        self._bank_other()
        self._numberless_fees()
        for s in list(self.rows):
            order = sorted(range(len(self.rows[s])), key=lambda i: (self.visible[s][i], i))
            self.rows[s] = [self.rows[s][i] for i in order]
            self.visible[s] = [self.visible[s][i] for i in order]
        return Synth(self.seed, self.start, self.end, dict(self.rows), dict(self.visible), self.cases, dict(SETTINGS))

    def _rates(self) -> None:
        for cur, level in (("GBP", 1.162), ("USD", 0.918)):
            x = level
            d = self.start - timedelta(days=75)
            while d <= self.end + timedelta(days=10):
                x *= 1 + self.r.gauss(0, 0.0025)
                x += (level - x) * 0.02
                v = Decimal(str(round(x, 6))).quantize(Decimal("0.000001"))
                self.rates[(cur, d)] = v
                if d.weekday() < 5 or d == self.start - timedelta(days=75):
                    self.add("fx_rates", {"day": d, "currency": cur, "rate": f"{v:f}"}, d - timedelta(days=1))
                else:
                    last = next(
                        self.rates[(cur, d - timedelta(days=k))] for k in range(1, 4) if (d - timedelta(days=k)).weekday() < 5
                    )
                    self.rates[(cur, d)] = last
                d += timedelta(days=1)

    # ── shop and processors ──────────────────────────────────────────────────────────────────────

    def _order(self, at: datetime, total: Decimal, cur: str, customer: str, method: str, status: str = "paid") -> str:
        oid = f"R{self.seq('order', 20000)}"
        country = {"GBP": "GB", "USD": "US"}.get(cur) or self.r.choice(["DE", "IT", "FR", "ES", "NL", "AT"])
        channel = self.r.choices(["adnet", "socialads", "organic", "email", "direct"], [26, 18, 28, 12, 16])[0]
        row = {
            "order_id": oid,
            "created_at": at.isoformat(sep=" "),
            "currency": cur,
            "total": f"{total:f}",
            "customer_ref": customer,
            "payment_method": method,
            "status": status,
            "channel": channel,
            "country": country,
        }
        self.add("orders", row, at.date(), self.late())
        return oid

    def _txn(self, kind: str, at: datetime, amount: Decimal, cur: str, proc: str, ref: str, customer: str, **kw: Any) -> str:
        """One balance line. The processor converts at its own, worse, rate and takes its fee."""
        tid = f"{'cw' if proc == 'cardway' else 'pl'}_{self.seq('txn', 700000)}"
        region = "eu" if cur == "EUR" else "intl"
        settle = cur if proc == "paylink" and cur == "GBP" else "EUR"
        if settle == cur:
            gross = amount
        else:
            margin = self.near(0.975, 0.992) if amount > 0 else self.near(0.992, 1.006)
            gross = money(amount * self.rate(cur, at.date()) * margin)
        fee = kw.get("fee", Z)
        if kind == "charge":
            c = SETTINGS["fees"][f"{proc}/{region}"]
            pct = Decimal(c["percent"])
            if proc == "cardway" and region == "intl" and self.fee_bug[0] <= at.date() <= self.fee_bug[1]:
                pct = Decimal("0.034")  # overcharged for two weeks: an alert should find it
            fee = money(gross * pct + Decimal(c["fixed"]))
        shown = proc == "cardway" or settle == cur
        t = {
            "txn_id": tid,
            "processor": proc,
            "type": kind,
            "created_at": at.isoformat(sep=" "),
            "currency": cur if shown else "",
            "amount": f"{amount:f}" if shown else "",
            "settle_currency": settle,
            "gross": f"{gross:f}",
            "fee": f"{fee:f}",
            "net": f"{gross - fee:f}",
            "order_ref": ref,
            "payout_id": "",
            "customer_ref": customer,
            "card_region": region,
            "related_txn": kw.get("related", ""),
        }
        self.txns.append(t)
        return f"txn:{tid}"

    def _orders(self) -> None:
        span = (self.end - self.start).days
        bug = self.start + timedelta(days=int(span * 0.55))
        self.fee_bug = (bug, bug + timedelta(days=13))
        d = self.start
        while d <= self.end:
            busy = 1.25 if d.weekday() in (6, 0) else 1.0
            for _ in range(max(0, round(self.r.gauss(self.per_day * busy, math.sqrt(self.per_day))))):
                at = datetime(d.year, d.month, d.day, self.r.randint(7, 22), self.r.randint(0, 59), self.r.randint(0, 59))
                self._one_sale(at)
            d += timedelta(days=1)

    def _basket(self) -> Decimal:
        t = sum((self.r.choice(PRICES) * self.r.choice([1, 1, 1, 2]) for _ in range(self.r.choice([1, 1, 2, 3]))), Z)
        return t + (Z if t >= 60 else Decimal("4.90"))

    def _one_sale(self, at: datetime) -> None:
        r = self.r
        cur = r.choices(["EUR", "GBP", "USD"], [76, 14, 10])[0]
        method = r.choices(["card", "paylink"], [80, 20])[0]
        proc = "cardway" if method == "card" else "paylink"
        customer = f"cu_{r.randint(0, 9_999):04d}"
        total = self._basket()
        when = at + timedelta(seconds=r.randint(8, 150))
        roll = r.random() / self.mess
        edges = [
            ("cancelled", 0.015),
            ("no_charge", 0.006),
            ("split", 0.012),
            ("partial", 0.008),
            ("duplicate", 0.007),
            ("grouped", 0.006),
            ("edited", 0.006),
            ("collision", 0.006),
            ("no_ref_token", 0.018),
            ("no_ref_time", 0.007),
            ("typo_ref", 0.005),
            ("charge_only", 0.004),
            ("refund_unrecorded", 0.004),
            ("refund_missing", 0.003),
            ("chargeback", 0.005),
            ("second_basket", 0.004),
        ]
        kind = "plain"
        for name, share in edges:
            if roll < share:
                kind = name
                break
            roll -= share
        if kind == "charge_only":
            t = self._txn("charge", when, total, cur, proc, "", customer)
            self.case("sales", "charge_without_order", "open", [], [t], total)
            return
        if kind == "cancelled":
            o = self._order(at, total, cur, customer, method, "cancelled")
            self.case("sales", "cancelled", "auto", [f"order:{o}"], [], total)
            return
        if kind == "collision":
            return self._collision(at, total, cur, method, proc)
        o = self._order(at, total, cur, customer, method)
        oid = f"order:{o}"
        base_type = "currency" if proc == "paylink" and cur == "USD" else "exact"
        if kind == "no_charge":
            self.case("sales", "order_without_charge", "open", [oid], [], total, [oid])
        elif kind == "split" and base_type == "exact":
            first = money(total * self.near(0.2, 0.6))
            a = self._txn("charge", when, first, cur, proc, o, customer)
            b = self._txn("charge", when + timedelta(hours=r.randint(1, 60)), total - first, cur, proc, o, customer)
            self.case("sales", "split", "auto", [oid], [a, b], total)
        elif kind == "partial" and base_type == "exact":
            a = self._txn("charge", when, money(total * self.near(0.2, 0.7)), cur, proc, o, customer)
            self.case("sales", "part_of_an_order", "ask", [oid], [a], total, [a])
        elif kind == "duplicate" and base_type == "exact":
            a = self._txn("charge", when, total, cur, proc, o, customer)
            b = self._txn("charge", when + timedelta(seconds=r.randint(20, 4000)), total, cur, proc, o, customer)
            self.case("sales", "exact", "auto", [oid], [a], total)
            self.case("sales", "duplicate", "auto", [], [b], total)
            if r.random() < 0.5:
                back = when + timedelta(days=r.randint(1, 6), seconds=r.randint(0, 20_000))
                c = self._txn("refund", back, -total, cur, proc, o, customer, related=b.partition(":")[2])
                self.case("sales", "duplicate_refund", "auto", [], [c], total)
        elif kind == "grouped" and base_type == "exact":
            t2 = self._basket()
            o2 = self._order(at + timedelta(seconds=90), t2, cur, customer, method)
            a = self._txn("charge", when + timedelta(seconds=120), total + t2, cur, proc, f"{o}+{o2}", customer)
            self.case("sales", "grouped", "auto", [oid, f"order:{o2}"], [a], total + t2)
        elif kind == "edited" and base_type == "exact":
            a = self._txn(
                "charge", when, total + r.choice([Decimal("5.00"), Decimal("10.00"), Decimal("4.90")]), cur, proc, o, customer
            )
            self.case("sales", "order_edited", "ask", [oid], [a], total, [a])
        elif kind == "no_ref_token":
            a = self._txn("charge", when, total, cur, proc, "", customer)
            self.case("sales", "no_reference", "auto", [oid], [a], total)
        elif kind == "no_ref_time" and base_type == "exact":
            a = self._txn("charge", when, total, cur, proc, "", "")
            self.case("sales", "no_reference", "auto", [oid], [a], total)
        elif kind == "second_basket" and base_type == "exact":
            # the same basket twice, and the shop put the first order number on both charges
            o2 = self._order(at + timedelta(minutes=r.randint(6, 50)), total, cur, customer, method)
            a = self._txn("charge", when, total, cur, proc, o, customer)
            b = self._txn("charge", when + timedelta(minutes=r.randint(51, 90)), total, cur, proc, o, customer)
            self.case("sales", "exact", "auto", [oid], [a], total)
            self.case("sales", "second_basket", "ask", [f"order:{o2}"], [b], total, [b])
        elif kind == "typo_ref":
            i = r.randint(1, len(o) - 1)
            bad = o[:i] + str((int(o[i]) + r.randint(1, 9)) % 10) + o[i + 1 :]
            a = self._txn("charge", when, total, cur, proc, bad, customer)
            self.case("sales", "wrong_reference", "auto", [oid], [a], total)
        else:
            a = self._txn("charge", when, total, cur, proc, o, customer)
            self.case("sales", base_type, "auto", [oid], [a], total)
            self._after_sale(kind, a, o, when, total, cur, proc, customer)

    def _after_sale(self, kind: str, a: str, o: str, when: datetime, total: Decimal, cur: str, proc: str, customer: str) -> None:
        r = self.r
        back = when + timedelta(days=r.randint(1, 18), seconds=r.randint(0, 40_000))
        if back.date() > self.end:
            return
        rel = a.partition(":")[2]
        part = total if r.random() < 0.6 else money(total * self.near(0.2, 0.8))
        if kind == "refund_unrecorded":
            t = self._txn("refund", back, -part, cur, proc, o, customer, related=rel)
            self.case("sales", "refund_unrecorded", "ask", [], [t], part, [t])
        elif kind == "refund_missing":
            s = self._shop_refund(o, back, part, cur)
            self.case("sales", "refund_not_paid", "open", [s], [], part, [s])
        elif kind == "chargeback":
            fee = Decimal(SETTINGS["chargeback_fee"][proc])
            t = self._txn("chargeback", back, -total, cur, proc, o, customer, related=rel, fee=fee)
            self.case("sales", "chargeback", "auto", [], [t], total)
            won = back + timedelta(days=r.randint(8, 25))
            if r.random() < 0.35 and won.date() <= self.end:
                t = self._txn("chargeback_reversal", won, total, cur, proc, o, customer, related=rel)
                self.case("sales", "chargeback_reversal", "auto", [], [t], total)
        elif r.random() < 0.05:
            s = self._shop_refund(o, back - timedelta(minutes=r.randint(1, 600)), part, cur)
            ref = "" if self.p(0.1) else o
            t = self._txn("refund", back, -part, cur, proc, ref, customer, related=rel)
            self.case("sales", "refund", "auto", [s], [t], part)

    def _shop_refund(self, o: str, at: datetime, amount: Decimal, cur: str) -> str:
        rid = f"RF{self.seq('refund', 4000)}"
        row = {"refund_id": rid, "order_id": o, "created_at": at.isoformat(sep=" "), "currency": cur, "amount": f"{amount:f}"}
        self.add("order_refunds", row, at.date(), self.late())
        return f"shop_refund:{rid}"

    def _collision(self, at: datetime, total: Decimal, cur: str, method: str, proc: str) -> None:
        """Two equal baskets within minutes, and charges with neither order number nor customer token."""
        a = self._order(at, total, cur, f"cu_{self.r.randint(0, 9_999):04d}", method)
        b = self._order(at + timedelta(seconds=self.r.randint(5, 100)), total, cur, f"cu_{self.r.randint(0, 9_999):04d}", method)
        ts = [self._txn("charge", at + timedelta(seconds=self.r.randint(110, 200)), total, cur, proc, "", "") for _ in (a, b)]
        if proc == "paylink" and cur == "USD":
            for o in (a, b):
                self.case("sales", "order_without_charge", "open", [f"order:{o}"], [], total, [f"order:{o}"])
            for t in ts:
                self.case("sales", "charge_without_order", "open", [], [t], total)
            return
        for t in ts:
            self.case("sales", "two_orders_fit", "ask", [f"order:{a}", f"order:{b}"], [t], total, [t])

    def _payouts(self) -> None:
        """Daily for one processor (working days), weekly per currency for the other."""
        groups: dict[tuple[str, str, date], list[dict[str, Any]]] = defaultdict(list)
        for t in self.txns:
            d = datetime.fromisoformat(t["created_at"]).date()
            if t["processor"] == "cardway":
                arrive = self.workday(d + timedelta(days=2))
            else:
                arrive = d + timedelta(days=(7 - d.weekday()) % 7 + 1)
            groups[(t["processor"], t["settle_currency"], arrive)].append(t)
        keys = sorted(groups)
        missing: list[tuple[str, str, date, str, str]] = []
        payouts: list[dict[str, Any]] = []
        for proc, cur, arrive in keys:
            ts = groups[(proc, cur, arrive)]
            net = sum((Decimal(t["net"]) for t in ts), Z)
            if arrive > self.end + timedelta(days=2) or net <= 0:
                for t in ts:
                    self.case(
                        "payouts",
                        "not_paid_out_yet",
                        "open",
                        [f"txn:{t['txn_id']}"],
                        [],
                        Decimal(t["net"]),
                        [f"txn:{t['txn_id']}"],
                    )
                continue
            pid = f"{'PCW' if proc == 'cardway' else 'PPL'}{self.seq('payout', 3000)}X{self.r.randint(10, 99)}"
            kind, expect = "payout", "auto"
            held = Z
            for t in ts:
                t["payout_id"] = pid
            if self.p(0.012) and net > 300:
                held = Decimal(self.r.choice(["25.00", "50.00", "80.00"]))
                kind, expect = "reserve_held", "ask"
            elif self.p(0.06) and len(ts) > 3:
                lost = self.r.choice(ts)
                lost["payout_id"] = ""
                missing.append((proc, cur, arrive, pid, lost["txn_id"]))
                kind = "late_line"
            p = {
                "payout_id": pid,
                "processor": proc,
                "arrival_date": arrive,
                "currency": cur,
                "amount": net - held,
                "status": "paid",
            }
            payouts.append(p)
            self.add("payouts", {**p, "amount": f"{net - held:f}"}, min(arrive - timedelta(days=2), self.end - timedelta(days=1)))
            self.case(
                "payouts", kind, expect, [f"txn:{t['txn_id']}" for t in ts], [f"payout:{pid}"], net - held, [f"payout:{pid}"]
            )
        self._mark_ambiguous(missing)
        self._reserve_release(payouts)
        for t in self.txns:
            self.add("processor_txns", t, datetime.fromisoformat(t["created_at"]).date(), self.late())
        for proc, cur in sorted({(p["processor"], p["currency"]) for p in payouts}):
            self._bank_payouts([p for p in payouts if p["processor"] == proc and p["currency"] == cur])

    def _mark_ambiguous(self, missing: list[tuple[str, str, date, str, str]]) -> None:
        """A payout whose missing line has a twin among the missing lines of the days before cannot be decided."""
        nets = {t["txn_id"]: Decimal(t["net"]) for t in self.txns}
        day = {t["txn_id"]: datetime.fromisoformat(t["created_at"]).date() for t in self.txns}
        loose: dict[tuple[str, str], list[str]] = defaultdict(list)
        for t in self.txns:
            if not t["payout_id"]:
                loose[(t["processor"], t["settle_currency"])].append(t["txn_id"])
        by_payout = {c.right[0]: c for c in self.cases if c.leg == "payouts" and c.right}
        for proc, cur, arrive, pid, lost in missing:
            pool = [x for x in loose[(proc, cur)] if arrive - timedelta(days=14) <= day[x] <= arrive]
            n = sum(sum((nets[i] for i in s), Z) == nets[lost] for size in (1, 2, 3) for s in combinations(pool, size))
            rival = any(x != lost and nets[x] == nets[lost] for x in pool)
            if n > 1 or rival:
                by_payout[f"payout:{pid}"].type, by_payout[f"payout:{pid}"].expect = "late_line_twins", "ask"

    def _reserve_release(self, payouts: list[dict[str, Any]]) -> None:
        """Two equal payouts of released reserve, one bank line: which one arrived?"""
        base = self.start + timedelta(days=max(6, (self.end - self.start).days // 2))
        for k in range(max(1, (self.end - self.start).days // 60)):
            d = self.workday(base + timedelta(days=17 * k))
            if d + timedelta(days=9) > self.end:
                return
            pair = []
            for shift in (0, 1):
                day = self.workday(d + timedelta(days=shift))
                at = datetime(day.year, day.month, day.day, 6, 0, 0)
                tid = self._txn("fee_adjustment", at, Decimal("250.00"), "EUR", "cardway", "", "").partition(":")[2]
                pid = f"PCW{self.seq('payout', 3000)}X{self.r.randint(10, 99)}"
                self.txns[-1]["payout_id"] = pid
                self.txns[-1]["currency"] = self.txns[-1]["amount"] = ""
                p = {
                    "payout_id": pid,
                    "processor": "cardway",
                    "arrival_date": day,
                    "currency": "EUR",
                    "amount": "250.00",
                    "status": "paid",
                }
                self.add("payouts", p, day - timedelta(days=2))
                self.case("payouts", "payout", "auto", [f"txn:{tid}"], [f"payout:{pid}"], Decimal(250))
                self.case("sales", "fee_adjustment", "auto", [], [f"txn:{tid}"], Decimal(250))
                pair.append(f"payout:{pid}")
            b = self._bank(self.workday(d + timedelta(days=1)), Decimal("250.00"), "CARDWAY PAYMENTS", "CARDWAY SETTLEMENT")
            self.case("cash", "equal_payouts", "ask", pair, [b], Decimal(250), [b])

    # ── bank ─────────────────────────────────────────────────────────────────────────────────────

    def _bank(self, day: date, amount: Decimal, party: str, text: str, account: str = "MAIN-EUR") -> str:
        lid = f"B{self.seq('bank', 90000)}"
        row = {
            "line_id": lid,
            "account": account,
            "booked_on": day,
            "currency": "EUR",
            "amount": f"{amount:f}",
            "counterparty": party,
            "text": text,
        }
        self.add("bank_lines", row, day, self.late() // 3)
        return f"bank:{lid}"

    def _bank_payouts(self, ps: list[dict[str, Any]]) -> None:
        r = self.r
        i = 0
        while i < len(ps):
            p = ps[i]
            i += 1
            name = "CARDWAY" if p["processor"] == "cardway" else "PAYLINK"
            party = f"{name} PAYMENTS"
            amount, pid, arrive = p["amount"], p["payout_id"], p["arrival_date"]
            day = self.workday(arrive + timedelta(days=r.choice([0, 0, 0, 1])))
            ref = f"payout:{pid}"
            with_id = r.random() < 0.68
            text = f"{name} {pid}" if with_id else f"{name} SETTLEMENT {day:%d%m%y}"
            if day > self.end:
                self.case("cash", "payout_in_transit", "open", [ref], [], amount, [ref])
            elif p["currency"] != "EUR":
                b = self._bank(day, money(self.to_eur(amount, p["currency"], day) * self.near(0.986, 0.996)), party, text)
                self.case("cash", "payout_currency", "auto", [ref], [b], amount)
            elif self.p(0.006):
                self.case("cash", "payout_never_arrived", "open", [ref], [], amount, [ref])
            elif self.p(0.05) and i < len(ps) and (ps[i]["arrival_date"] - arrive).days <= 4:
                p2 = ps[i]
                i += 1
                day = self.workday(p2["arrival_date"])
                if day > self.end:
                    for x in (p, p2):
                        self.case(
                            "cash",
                            "payout_in_transit",
                            "open",
                            [f"payout:{x['payout_id']}"],
                            [],
                            x["amount"],
                            [f"payout:{x['payout_id']}"],
                        )
                    continue
                text = f"{name} {pid} {p2['payout_id']}" if with_id else f"{name} SETTLEMENT {day:%d%m%y}"
                b = self._bank(day, amount + p2["amount"], party, text)
                self.case("cash", "payout_grouped", "auto", [ref, f"payout:{p2['payout_id']}"], [b], amount + p2["amount"])
            elif self.p(0.04) and amount > 100:
                first = money(amount * self.near(0.3, 0.7))
                b1 = self._bank(day, first, party, text)
                b2 = self._bank(day, amount - first, party, text)
                self.case("cash", "payout_split", "auto", [ref], [b1, b2], amount)
            elif self.p(0.02) and amount > 100:
                b = self._bank(day, amount - Decimal(r.choice(SETTINGS["incoming_charges"])), party, text)
                self.case("cash", "payout_bank_charge", "auto", [ref], [b], amount)
            else:
                b = self._bank(day, amount, party, text)
                self.case("cash", "payout_exact" if with_id else "payout_no_number", "auto", [ref], [b], amount)

    def _customers(self) -> list[dict[str, Any]]:
        out = []
        heads = HEADS
        for k in range(26):
            name = f"{heads[k % len(heads)]} {TAILS[(k * 3 + 1) % len(TAILS)]} {SUFFIX[k % len(SUFFIX)]}"
            if k in (20, 21):  # sister companies: one name, two legal forms
                name = f"{heads[0]} {TAILS[1]} {SUFFIX[k - 18]}"
            cur = "USD" if k in (3, 11) else "GBP" if k in (7, 19) else "EUR"
            retainer = Decimal(self.r.choice(["480.00", "360.00", "725.00"])) if k % 5 == 0 else None
            out.append({"name": name, "currency": cur, "retainer": retainer, "refs": self.r.random() < 0.8})
        return out

    def _inv_text(self, ids: list[str]) -> str:
        out = []
        for i in ids:
            _, year, num = i.split("-")
            out.append(
                self.r.choice(
                    [
                        i,
                        i,
                        f"{year}-{num}",
                        f"INV {year}{num}",
                        f"INV{year}/{num}",
                        f"Invoice {year} {num}",
                        f"inv {i.lower()}",
                        f"{year}{num}",
                    ]
                )
            )
        lead = self.r.choice(["", "", "PAYMENT ", "SEPA CREDIT TRANSFER ", "Thank you ", "RE "])
        return (lead + self.r.choice([" + ", ", ", " "]).join(out))[:140]

    def _bank_name(self, name: str) -> str:
        n = name.upper() if self.r.random() < 0.6 else name
        if self.r.random() < 0.12:
            n = n.rsplit(" ", 1)[0]  # banks drop the legal form
        if self.r.random() < 0.15:
            n = n[:20].strip()
        if self.p(0.04) and len(n) > 12:
            i = self.r.randint(3, len(n) - 4)
            n = n[:i] + n[i + 1 :]
        return n

    def _invoice(self, d: date, c: dict[str, Any], amount: Decimal, order: str = "") -> dict[str, Any]:
        iid = f"INV-{d.year}-{self.seq('invoice', 140):04d}"
        if amount < 0:
            iid = f"CRN-{d.year}-{self.seq('credit', 40):04d}"
        inv = {"id": iid, "c": c, "cur": c["currency"], "amount": amount, "day": d, "item": f"invoice:{iid}", "paid": False}
        row = {
            "invoice_id": iid,
            "issued_on": d,
            "due_on": d + timedelta(days=30),
            "customer_name": c["name"],
            "currency": c["currency"],
            "amount": f"{amount:f}",
            "order_ref": order,
        }
        self.add("invoices", row, d)
        return inv

    def _invoices(self) -> None:
        r = self.r
        customers = self._customers()
        invs: list[dict[str, Any]] = []
        d = self.start - timedelta(days=45)
        while d <= self.end:
            if d.weekday() < 5:
                for _ in range(r.choices([0, 1, 2, 3, 4], [30, 30, 22, 12, 6])[0] * self.inv_month // 30):
                    c = r.choice(customers)
                    if d >= self.start and r.random() < 0.18:
                        t = self._basket() * 3
                        at = datetime(d.year, d.month, d.day, r.randint(8, 17), r.randint(0, 59), 0)
                        o = self._order(at, t, c["currency"], "", "invoice")
                        inv = self._invoice(d, c, t, o)
                        self.case("sales", "invoiced", "auto", [f"order:{o}"], [inv["item"]], t)
                    elif c["retainer"] and r.random() < 0.6:
                        inv = self._invoice(d, c, c["retainer"])
                    else:
                        inv = self._invoice(d, c, money(Decimal(str(round(r.lognormvariate(6.6, 0.8), 2)))) + Decimal("60.00"))
                    invs.append(inv)
            d += timedelta(days=1)
        self._pay_invoices(invs, customers)

    def _pay_invoices(self, invs: list[dict[str, Any]], customers: list[dict[str, Any]]) -> None:
        r = self.r
        noref: list[tuple[Case, dict[str, Any], date, Decimal]] = []
        for inv in invs:
            if inv["paid"]:
                continue
            day = self.workday(inv["day"] + timedelta(days=max(2, round(r.gauss(29, 9)))))
            c = inv["c"]
            if day > self.end or self.p(0.03):
                self.case("cash", "invoice_unpaid", "open", [inv["item"]], [], inv["amount"], [inv["item"]])
                continue
            inv["paid"] = True
            kinds = {
                "exact": 60,
                "no_number": 10,
                "typo": 4 * self.mess,
                "partial_one": 3 * self.mess,
                "installments": 3 * self.mess,
                "grouped": 8,
                "grouped_no_number": 3 * self.mess,
                "bank_charge": 4 * self.mess,
                "short": 4 * self.mess,
                "discount": 3,
                "late_discount": 2 * self.mess,
                "duplicate": 1.5 * self.mess,
                "over": 2.5 * self.mess,
                "wrong_number": 2.5 * self.mess,
                "credit_netted": 1.5 * self.mess,
                "parent_pays": 2 * self.mess,
                "on_account": 1.5 * self.mess,
                "misleading_number": 1 * self.mess,
                "disputed_charge": 1 * self.mess,
                "early_for_next": 1 * self.mess,
            }
            kind = r.choices(list(kinds), list(kinds.values()))[0]
            if c["currency"] != "EUR":
                kind = "currency"
            noref += self._pay(kind, inv, day, invs)
        self._label_noref(noref, invs)
        self._credit_refunds(customers)

    def _open_of(self, c: dict[str, Any], inv: dict[str, Any], invs: list[dict[str, Any]], day: date) -> list[dict[str, Any]]:
        return [x for x in invs if x["c"] is c and x is not inv and not x["paid"] and x["day"] < day - timedelta(days=3)]

    def _pay(
        self, kind: str, inv: dict[str, Any], day: date, invs: list[dict[str, Any]]
    ) -> list[tuple[Case, dict[str, Any], date, Decimal]]:
        r, c, a, item = self.r, inv["c"], inv["amount"], inv["item"]
        who = self._bank_name(c["name"])
        text = self._inv_text([inv["id"]])
        others = self._open_of(c, inv, invs, day)

        def line(amount: Decimal, d: date = day, t: str = text, w: str = who) -> str:
            return self._bank(d, amount, w, t)

        if kind == "currency":
            b = line(money(self.to_eur(a, inv["cur"], inv["day"]) * self.near(0.991, 1.009)))
            self.case("cash", "invoice_currency", "auto", [item], [b], a)
        elif kind == "no_number":
            b = line(a, t=r.choice(["Payment", "Thank you", "TRANSFER", "your invoice", "goods"]))
            return [(self.case("cash", "invoice_no_number", "auto", [item], [b], a), inv, day, a)]
        elif kind == "typo":
            num = inv["id"].split("-")[2]
            i = r.randint(0, 3)
            bad = num[:i] + str((int(num[i]) + r.randint(1, 9)) % 10) + num[i + 1 :]
            fake = f"INV-{inv['day'].year}-{bad}"
            clash = any(x["id"] == fake for x in invs)
            b = line(a, t=fake)
            # the mistyped number is another invoice's number: a person has to look
            self.case("cash", "wrong_number" if clash else "invoice_typo", "ask" if clash else "auto", [item], [b], a, [b])
        elif kind == "partial_one":
            says = int(inv["id"][-1]) % 2 == 0  # half of the payers say that it is a part
            b = line(money(a * self.near(0.3, 0.7)), t=text + (" part payment" if says else ""))
            self.case("cash", "invoice_partial" if says else "short_by_much", "auto" if says else "ask", [item], [b], a, [b])
        elif kind == "installments":
            first = money(a * self.near(0.3, 0.6))
            later = self.workday(day + timedelta(days=r.randint(8, 20)))
            says = int(inv["id"][-1]) % 2 == 0
            lines = [line(first, t=text + (" instalment 1/2" if says else ""))]
            if later <= self.end:
                lines.append(line(a - first, later, text + (" instalment 2/2" if says else "")))
                self.case("cash", "invoice_instalments", "auto", [item], lines, a)
            else:
                kind = "invoice_partial" if says else "short_by_much"
                self.case("cash", kind, "auto" if says else "ask", [item], lines, first, lines)
        elif kind in ("grouped", "grouped_no_number") and others:
            more = r.sample(others, min(len(others), r.choice([1, 1, 2])))
            for x in more:
                x["paid"] = True
            whole = a + sum((x["amount"] for x in more), Z)
            ids = [inv["id"], *(x["id"] for x in more)]
            items = [item, *(x["item"] for x in more)]
            if kind == "grouped":
                self.case("cash", "invoice_grouped", "auto", items, [line(whole, t=self._inv_text(ids))], whole)
            else:
                cs = self.case("cash", "invoice_grouped_no_number", "auto", items, [line(whole, t="open invoices")], whole)
                return [(cs, inv, day, whole)]
        elif kind == "bank_charge" and a > 60:
            b = line(a - Decimal(r.choice(SETTINGS["incoming_charges"])))
            self.case("cash", "invoice_bank_charge", "auto", [item], [b], a)
        elif kind == "short" and a > 100:
            b = line(a - Decimal(r.choice(["3.17", "0.50", "7.40", "9.99", "5.00"])))
            self.case("cash", "short_payment", "ask", [item], [b], a, [b])
        elif kind in ("discount", "late_discount"):
            d = self.workday(inv["day"] + timedelta(days=r.randint(3, 7) if kind == "discount" else r.randint(14, 30)))
            if d > self.end:
                d = day
            early = d <= inv["day"] + timedelta(days=10)
            b = line(a - money(a * Decimal("0.02")), d, text + " less 2% discount")
            self.case("cash", "invoice_discount" if early else "late_discount", "auto" if early else "ask", [item], [b], a, [b])
        elif kind == "duplicate":
            b1 = line(a)
            self.case("cash", "invoice_exact", "auto", [item], [b1], a)
            d2 = self.workday(day + timedelta(days=r.randint(1, 12)))
            if d2 <= self.end:
                b2 = line(a, d2)
                self.case("cash", "invoice_paid_twice", "auto", [], [b2], a)
        elif kind == "over":
            b = line(a + Decimal(r.choice(["10.00", "50.00", "100.00", "0.90"])))
            self.case("cash", "overpaid", "ask", [item], [b], a, [b])
        elif kind == "wrong_number" and [x for x in others if x["amount"] != a]:
            x = r.choice([x for x in others if x["amount"] != a])
            b = line(a, t=self._inv_text([x["id"]]))
            self.case("cash", "wrong_number", "ask", [item], [b], a, [b])
        elif kind == "credit_netted" and a > 150:
            part = money(a * self.near(0.05, 0.3))
            note = self._invoice(max(inv["day"], day - timedelta(days=6)), c, -part)
            note["paid"] = True
            b = line(a - part, t=self._inv_text([inv["id"]]) + " " + note["id"])
            self.case("cash", "credit_note_netted", "auto", [item, note["item"]], [b], a - part)
        elif kind == "parent_pays":
            b = line(a, w=r.choice(["ORION HOLDING SA", "MERIDIAN GROUP BV", "ATLAS TREASURY LTD"]))
            self.case("cash", "invoice_exact", "auto", [item], [b], a)
        elif kind == "misleading_number" and [x for x in others if x["amount"] < a]:
            # the payer quotes another invoice of his and pays less than it, without saying why
            x = r.choice(others)
            part = money(x["amount"] * self.near(0.4, 0.7))
            b = line(part, t=self._inv_text([x["id"]]))
            self.case("cash", "misleading_number", "ask", [item], [b], part, [b])
        elif kind == "disputed_charge" and a > 100:
            # short by exactly a known bank charge, but the payer withheld it: nothing in the data says so
            b = line(a - Decimal("15.00"))
            self.case("cash", "disputed_charge", "ask", [item], [b], a, [b])
        elif kind == "early_for_next" and c["retainer"] and a == c["retainer"]:
            # a retainer paid for a month whose invoice does not exist yet, while an old one is open
            b = line(a, t="retainer")
            self.case("cash", "early_for_next", "ask", [item], [b], a, [b])
        elif kind == "on_account":
            b = line(Decimal(r.choice(["100.00", "150.00"])) + Decimal("0.37"), t="on account")
            self.case("cash", "on_account", "ask", [item], [b], a, [b])
        else:
            b = line(a)
            self.case("cash", "invoice_exact", "auto", [item], [b], a)
        return []

    def _label_noref(self, noref: list[tuple[Case, dict[str, Any], date, Decimal]], invs: list[dict[str, Any]]) -> None:
        """Without a number the payer's open invoices must allow exactly one sum, and no second payment may want it."""
        by_number = {i for x in self.cases if x.leg == "cash" and x.expect == "auto" for i in x.left if "no_number" not in x.type}
        left_over = {i for c in self.cases if c.type in ("invoice_partial", "short_by_much") for i in c.left}
        for case, inv, day, amount in noref:
            mine = [
                x
                for x in invs
                if x["c"] is inv["c"]
                and x["day"] <= day + timedelta(days=3)
                and (x["item"] not in by_number)
                and x["item"] not in left_over
            ]
            mine = sorted(mine, key=lambda x: (x["day"], x["id"]))[-14:]
            stem = inv["c"]["name"].rsplit(" ", 1)[0]
            full = any(
                inv["c"]["name"].lower() == row["counterparty"].lower()
                for row in self.rows["bank_lines"]
                if f"bank:{row['line_id']}" == case.right[0]
            )
            sisters = [x for x in invs if x["c"] is not inv["c"] and x["c"]["name"].rsplit(" ", 1)[0] == stem]
            n = sum(sum((x["amount"] for x in s), Z) == amount for k in (1, 2, 3, 4) for s in combinations(mine, k))
            if sisters and not full:
                n = 0
            rival = any(c is not case and c.left == case.left for c, *_ in noref)
            twin = any(c is not case and abs((d - day).days) <= 60 and a == amount and i["c"] is inv["c"] for c, i, d, a in noref)
            if n != 1 or rival or twin:
                case.expect, case.type = "ask", case.type + "_ambiguous"

    def _credit_refunds(self, customers: list[dict[str, Any]]) -> None:
        """Credit notes paid out, and a loan that happens to equal an open invoice."""
        for _ in range(max(1, (self.end - self.start).days // 45)):
            c = self.r.choice([c for c in customers if c["currency"] == "EUR"])
            d = self.start + timedelta(days=self.r.randint(5, max(6, (self.end - self.start).days - 25)))
            note = self._invoice(d, c, -money(Decimal(str(round(self.r.uniform(40, 400), 2)))))
            pay = self.workday(d + timedelta(days=self.r.randint(2, 12)))
            b = self._bank(pay, note["amount"], self._bank_name(c["name"]), f"Refund {note['id']}")
            self.case("cash", "credit_note_paid_out", "auto", [note["item"]], [b], -note["amount"])
        unpaid = [c for c in self.cases if c.type == "invoice_unpaid" and c.left[0].startswith("invoice:INV")]
        amounts = {f"invoice:{r['invoice_id']}": (r["amount"], r["currency"], r["issued_on"]) for r in self.rows["invoices"]}
        for u in unpaid[: max(1, len(unpaid) // 25)]:
            amount, cur, issued = amounts[u.left[0]]
            day = self.workday(date.fromisoformat(issued) + timedelta(days=4))
            if cur == "EUR" and day <= self.end:
                b = self._bank(day, Decimal(amount), "NORTHGATE FINANCE", "LOAN TRANCHE")
                self.case("cash", "amount_coincidence", "open", [], [b], Decimal(amount), [b])

    # ── ads ──────────────────────────────────────────────────────────────────────────────────────

    def _ads(self) -> None:
        for platform, cur, words in (("adnet", "EUR", "ADNET ADS"), ("socialads", "USD", "SOCIALADS IRELAND")):
            run: list[tuple[date, Decimal]] = []
            d = self.start
            while d <= self.end:
                spend = Z
                names = ["search", "shopping", "brand"] if platform == "adnet" else ["prospecting", "retargeting"]
                spike = (
                    Decimal(4)
                    if platform == "adnet" and d == self.start + timedelta(days=int((self.end - self.start).days * 0.7))
                    else Decimal(1)
                )
                day_rows = []
                for c in names:
                    v = money(Decimal(str(round(self.r.uniform(9, 42), 2))) * spike)
                    clicks = self.r.randint(10, 160)
                    day_rows.append(
                        {
                            "platform": platform,
                            "day": d,
                            "campaign": c,
                            "currency": cur,
                            "spend": f"{v:f}",
                            "clicks": clicks,
                            "impressions": clicks * 40,
                        }
                    )
                    spend += v
                for row in day_rows:
                    self.add("ad_spend", row, d, self.late() // 4)
                run.append((d, spend))
                total = sum((s for _, s in run), Z)
                if (platform == "adnet" and total >= 500) or (platform == "socialads" and len(run) == 7):
                    self._ad_bill(platform, cur, words, run, total, day_rows)
                    run = []
                d += timedelta(days=1)
            for x, s in run:
                self.case("cash", "ad_not_billed_yet", "open", [f"ad:{platform}|{x}|{cur}"], [], s, [f"ad:{platform}|{x}|{cur}"])

    def _ad_bill(
        self, platform: str, cur: str, words: str, run: list[tuple[date, Decimal]], total: Decimal, last: list[dict[str, Any]]
    ) -> None:
        day = self.workday(run[-1][0] + timedelta(days=1))
        items = [f"ad:{platform}|{x}|{cur}" for x, _ in run]
        if day > self.end:
            for i, (_, s) in zip(items, run, strict=True):
                self.case("cash", "ad_not_billed_yet", "open", [i], [], s, [i])
            return
        text = f"{words} {day:%d%m%y}"
        if cur != "EUR":
            eur = sum((self.to_eur(s, cur, x) for x, s in run), Z)
            b = self._bank(day, -money(eur * self.near(1.004, 1.015)), words, text)
            self.case("cash", "ad_currency", "auto", items, [b], total)
        elif self.p(0.05):
            b = self._bank(day, -(total - Decimal(self.r.choice(["20.00", "30.00"]))), words, text)
            self.case("cash", "ad_credit", "ask", items, [b], total, [b])
        elif self.p(0.06):
            b = self._bank(day, -total, words, text)
            row = dict(last[0])
            row["spend"] = f"{money(Decimal(row['spend']) * self.near(0.85, 0.96)):f}"
            self.add("ad_spend", row, run[-1][0], 3)  # restated after billing
            self.case("cash", "ad_restated", "ask", items, [b], total, [b])
        else:
            b = self._bank(day, -total, words, text)
            self.case("cash", "ad_run", "auto", items, [b], total)

    def _bank_other(self) -> None:
        d = self.start.replace(day=1)
        while d <= self.end:
            for day, amount, party, text, known in (
                (d + timedelta(days=2), "-14.90", "BANK", "ACCOUNT FEE", True),
                (d + timedelta(days=4), "-3.50", "BANK", "CARD FEE", True),
                (d + timedelta(days=1), "-1850.00", "HARBOUR YARD PROPERTIES", "RENT", False),
                (d + timedelta(days=24), "-6240.00", "PAYROLL", "SALARIES", False),
                (
                    d + timedelta(days=15),
                    f"-{self.r.randint(900, 2600)}.{self.r.randint(10, 99)}",
                    "OAKLINE FURNITURE SUPPLY",
                    "ORDER",
                    False,
                ),
                (
                    d + timedelta(days=19),
                    f"-{self.r.randint(300, 1900)}.{self.r.randint(10, 99)}",
                    "TAX OFFICE",
                    "VAT PREPAYMENT",
                    False,
                ),
            ):
                if self.start <= day <= self.end:
                    b = self._bank(day, Decimal(amount), party, text)
                    kind = "bank_fee" if known else "other_payment"
                    self.case("cash", kind, "auto" if known else "open", [], [b], abs(Decimal(amount)), [b])
            day = d + timedelta(days=27)
            if self.start <= day <= self.end:  # a second account whose export has no line numbers: equal lines stay two
                for _ in range(2):
                    row = {
                        "line_id": "",
                        "account": "SAVINGS-EUR",
                        "booked_on": day,
                        "currency": "EUR",
                        "amount": "-2.00",
                        "counterparty": "BANK",
                        "text": "STATEMENT FEE",
                    }
                    self.add("bank_lines", row, day)
            d = (d.replace(day=28) + timedelta(days=5)).replace(day=1)


def make(
    seed: int = 1,
    start: date = date(2026, 5, 1),
    days: int = 184,
    per_day: float = 12,
    mess: float = 1.0,
    invoices_per_month: int = 48,
) -> Synth:
    return Maker(seed, start, days, per_day, mess, invoices_per_month).make()


# ── writing it the way senders write it ──────────────────────────────────────────────────────────

HEADERS: dict[str, list[str]] = {name: [c.name for c in src.cols] for name, src in SOURCES.items()}


def to_csv(source: str, rows: list[dict[str, str]], dialect: str = "plain") -> str:
    """``bank``: semicolons, decimal commas, 31.12.2026, other headers. ``renamed``: spend is called cost."""
    buf = io.StringIO(newline="")
    cols = HEADERS[source]
    delim = ";" if dialect == "bank" else ","
    w = csv.writer(buf, delimiter=delim, lineterminator="\n")
    names = (
        {"booked_on": "Booking date", "text": "Remittance", "counterparty": "Name", "account": "Account"}
        if dialect == "bank"
        else {}
    )
    if dialect == "renamed":
        names = {"spend": "Cost"}
    w.writerow([names.get(c, c) for c in cols])
    for r in rows:
        row = [r.get(c, "") for c in cols]
        if dialect == "bank":
            row[cols.index("booked_on")] = date.fromisoformat(r["booked_on"]).strftime("%d.%m.%Y")
            row[cols.index("amount")] = f"{Decimal(r['amount']):,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")
        w.writerow(row)
    return buf.getvalue()


def versions(source: str, rows: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """The rows as a sender exports them first, and the ones he restated later: in another file, one row per key in each."""
    first: dict[str, dict[str, str]] = {}
    later: dict[str, dict[str, str]] = {}
    for k, r in zip(natural_keys(source, rows), rows, strict=True):
        (later if k in first else first)[k] = r
    return list(first.values()), list(later.values())


def write(s: Synth, folder: Path, until: date | None = None) -> None:
    """The folder the evals read: CSV files, settings.json and (apart from the inputs) truth.json."""
    folder.mkdir(parents=True, exist_ok=True)
    rows = s.until(until) if until else s.rows
    for source in HEADERS:
        dialect = "bank" if source == "bank_lines" else "plain"
        first, later = versions(source, rows.get(source, []))
        (folder / f"{source}.csv").write_text(to_csv(source, first, dialect), encoding="utf-8", newline="\n")
        if later:
            (folder / f"{source}-restated.csv").write_text(to_csv(source, later, dialect), encoding="utf-8", newline="\n")
    (folder / "settings.json").write_text(json.dumps(s.settings, indent=1) + "\n", encoding="utf-8", newline="\n")
    truth = {
        "what": "synthetic, generated by totalsmatch.synth",
        "seed": s.seed,
        "cases": [
            {
                "id": c.id,
                "leg": c.leg,
                "type": c.type,
                "expect": c.expect,
                "left": c.left,
                "right": c.right,
                "pivot": c.pivot,
                "amount": c.amount,
            }
            for c in s.cases
        ],
    }
    (folder / "truth.json").write_text(json.dumps(truth, indent=0) + "\n", encoding="utf-8", newline="\n")
