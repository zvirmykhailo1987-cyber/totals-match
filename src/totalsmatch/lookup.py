# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The baseline the engine has to beat: what a careful spreadsheet user does with lookups and a running sum.

It uses the same settings as the engine and every key the files carry, it never matches when two
documents fit, and it never uses a line twice. It asks nothing: what it cannot look up stays open.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from itertools import accumulate
from typing import TYPE_CHECKING

from totalsmatch.ledger import CASH, PAYOUTS, SALES, Item
from totalsmatch.money import ZERO, total
from totalsmatch.world import World

if TYPE_CHECKING:
    from totalsmatch.evals import Found


def _squeeze(text: str) -> str:
    return "".join(ch for ch in text.upper() if ch.isalnum())


def _name(text: str) -> str:
    """A company name without its last word when that is a legal form."""
    words = re.findall(r"\w+", text.casefold())
    return " ".join(words[:-1] if len(words) > 1 and len(words[-1]) <= 4 else words)


class Lookup:
    def __init__(self, w: World) -> None:
        self.w = w
        self.out: list[Found] = []
        self.used: set[tuple[str, str]] = set()

    def put(self, leg: str, kind: str, items: list[Item]) -> None:
        from totalsmatch.evals import Found

        self.out.append(Found(leg, kind, frozenset(i.id for i in items), items[-1].base))
        self.used.update((leg, i.id) for i in items)

    def free(self, leg: str, items: list[Item]) -> list[Item]:
        return [i for i in items if (leg, i.id) not in self.used]

    def run(self) -> list[Found]:
        self.sales()
        self.payouts()
        self.bank()
        self.ads()
        return self.out

    def sales(self) -> None:
        w = self.w
        orders = {i.ref: i for i in w.sales_left if i.kind == "order"}
        charges: dict[str, list[Item]] = defaultdict(list)
        for t in w.sales_right:
            key = t.ref if t.kind == "charge" else t.extra["order"] if t.kind == "invoice" else ""
            if key in orders:
                charges[key].append(t)
        for ref, ts in charges.items():
            o = orders[ref]
            same = sorted(
                (t for t in ts if (t.currency, t.amount) == (o.currency, o.amount)),
                key=lambda t: (t.day, t.at or datetime.min, t.id),
            )
            if same and o.extra["status"] != "cancelled":
                self.put(SALES, "order number", [o, same[0]])
            elif len(ts) > 1 and all(t.currency == o.currency for t in ts) and total(t.amount for t in ts) == o.amount:
                self.put(SALES, "order number", [o, *ts])
            elif len(ts) == 1 and ts[0].currency != o.currency and abs(ts[0].base - o.base) <= o.base * w.settings.fx_tolerance:
                self.put(SALES, "order number", [o, ts[0]])
        refunds: dict[tuple[str, str, Decimal], list[Item]] = defaultdict(list)
        for r in w.sales_left:
            if r.kind == "shop_refund":
                refunds[r.ref, r.currency, r.amount].append(r)
        for t in w.sales_right:
            if t.kind == "refund":
                c = self.free(SALES, refunds[t.ref, t.currency, t.amount])
                if len(c) == 1:
                    self.put(SALES, "order number", [c[0], t])
            elif t.kind.startswith("chargeback") and t.extra["related"]:
                self.put(SALES, "names its charge", [t])
            elif t.kind == "fee_adjustment":
                self.put(SALES, "type", [t])
        tokens: dict[tuple[str, str, Decimal], list[Item]] = defaultdict(list)
        for o in orders.values():
            if o.extra["status"] == "cancelled" and o.ref not in charges:
                self.put(SALES, "cancelled", [o])
            elif o.customer and (SALES, o.id) not in self.used:
                tokens[o.customer, o.currency, o.amount].append(o)
        loose = [t for t in w.sales_right if t.kind == "charge" and t.ref not in orders and t.customer]
        want = Counter((t.customer, t.currency, t.amount) for t in loose)
        for t in loose:
            fit = tokens[t.customer, t.currency, t.amount]
            if len(fit) == 1 == want[t.customer, t.currency, t.amount]:
                self.put(SALES, "customer and amount", [fit[0], t])

    def payouts(self) -> None:
        lines: dict[str, list[Item]] = defaultdict(list)
        for t in self.w.payouts_left:
            lines[t.extra["payout"]].append(t)
        for p in self.w.payouts_right:
            ts = lines.get(p.id, [])
            if ts and total(t.extra["net"] for t in ts) == p.amount:
                self.put(PAYOUTS, "payout number", [*ts, p])

    def bank(self) -> None:
        w = self.w
        docs = [i for i in w.cash_left if i.kind != "ad_spend"]
        forms: dict[str, list[Item]] = defaultdict(list)
        for i in docs:
            c = _squeeze(i.ref)
            tail = re.sub(r"^[^0-9]+", "", c)
            for f in {c, tail} if len(tail) >= 6 else {c}:
                forms[f].append(i)
        sizes = sorted({len(f) for f in forms if len(f) >= 4})
        by_amount: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        for i in docs:
            by_amount[i.currency, i.amount].append(i)
        rest = []
        for b in sorted(w.cash_right, key=lambda b: (b.day, b.id)):
            text = _squeeze(b.text)
            named = {i.id: i for n in sizes for k in range(len(text) - n + 1) for i in forms.get(text[k : k + n], ())}
            found = self.free(CASH, list(named.values()))
            same = [i for i in found if i.currency == b.currency]
            if len(same) == len(found) == len(named) > 0 and total(i.amount for i in found) == b.amount:
                self.put(CASH, "number and amount", [*found, b])
            elif (
                len(named) == len(found) == 1
                and not same
                and abs(found[0].base - b.base) <= abs(found[0].base) * w.settings.fx_tolerance
            ):
                self.put(CASH, "number and rate", [found[0], b])
            elif not named:
                rest.append(b)
        rivals = Counter((b.currency, b.amount, _name(b.party)) for b in rest)
        for b in rest:
            hay = f"{b.party} {b.text}".upper()
            proc = next((n for n, ws in w.settings.processors.items() if any(x in hay for x in ws)), None)
            open_docs = self.free(CASH, by_amount[b.currency, b.amount])
            if proc:
                hits = [i for i in open_docs if i.sender == proc and -1 <= (b.day - i.day).days <= w.settings.payout_days]
            elif any(x in hay for x in w.settings.bank_fee_words):
                if -100 <= b.amount < 0 and not any(i.party and _name(i.party) == _name(b.party) for i in docs):
                    self.put(CASH, "fee word", [b])
                continue
            else:
                hits = [
                    i for i in open_docs if i.kind != "payout" and _name(i.party) == _name(b.party) and (b.day - i.day).days >= -3
                ]
                hits = [] if re.search(r"\d{4}", b.text) else hits
            if len(hits) == 1 == rivals[b.currency, b.amount, _name(b.party)]:
                self.put(CASH, "name and amount", [hits[0], b])

    def ads(self) -> None:
        """A debit equals the running sum of the next days not yet billed."""
        w = self.w
        for name, words in w.settings.platforms.items():
            days = sorted((i for i in w.cash_left if i.kind == "ad_spend" and i.sender == name), key=lambda i: i.day)
            debits = [b for b in w.cash_right if any(x in f"{b.party} {b.text}".upper() for x in words)]
            at = 0
            for b in sorted(self.free(CASH, debits), key=lambda b: (b.day, b.id)):
                for start in range(at, min(at + 40, len(days))):
                    run = [d for d in days[start : start + 62] if d.currency == b.currency]
                    sums = list(accumulate((d.amount for d in run), initial=ZERO))
                    if b.amount in sums[1:]:
                        end = start + sums.index(b.amount, 1)
                        self.put(CASH, "running sum", [*run[: end - start], b])
                        at = end
                        break


def lookup_matches(w: World) -> list[Found]:
    return Lookup(w).run()
