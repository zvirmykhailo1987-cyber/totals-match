# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The baseline most spreadsheets implement: same amount, date within a few days, first one wins."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from totalsmatch.ledger import CASH, PAYOUTS, SALES, Item
from totalsmatch.world import World

if TYPE_CHECKING:
    from totalsmatch.evals import Found


def _join(leg: str, left: list[Item], right: list[Item], days: tuple[int, int]) -> list[Found]:
    from totalsmatch.evals import Found

    pool: dict[tuple[str, str], list[Item]] = defaultdict(list)
    for i in sorted(left, key=lambda i: (i.day, i.id)):
        pool[(i.currency, f"{i.amount:f}")].append(i)
    out = []
    used: set[str] = set()
    for b in sorted(right, key=lambda i: (i.day, i.id)):
        for i in pool.get((b.currency, f"{b.amount:f}"), ()):
            if i.id not in used and -days[0] <= (b.day - i.day).days <= days[1]:
                used.add(i.id)
                out.append(Found(leg, "amount+date", frozenset((i.id, b.id)), b.base))
                break
    return out


def naive_matches(w: World) -> list[Found]:
    """Orders to charges within 3 days, shop refunds likewise, payouts and invoices to bank lines (payouts
    within 5 days, invoices within 60), payout lines by their payout number when the net adds up."""
    from totalsmatch.evals import Found

    sales = _join(SALES, w.sales_left, [i for i in w.sales_right if i.kind not in ("chargeback", "chargeback_reversal")], (1, 3))
    groups: dict[str, list[Item]] = defaultdict(list)
    for t in w.payouts_left:
        groups[t.extra["payout"]].append(t)
    payouts = [
        Found(PAYOUTS, "payout number", frozenset((p.id, *(t.id for t in groups[p.id]))), p.base)
        for p in w.payouts_right
        if groups.get(p.id) and sum(t.extra["net"] for t in groups[p.id]) == p.amount
    ]
    near = _join(CASH, [i for i in w.cash_left if i.kind != "invoice"], w.cash_right, (1, 5))
    done = {x for f in near for x in f.items}
    far = _join(CASH, [i for i in w.cash_left if i.kind == "invoice"], [b for b in w.cash_right if b.id not in done], (0, 60))
    return [*sales, *payouts, *near, *far]
