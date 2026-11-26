# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The bank side: payouts, ad spend and invoices against bank lines. One line belongs to one owner
(a processor, an ad platform, the bank itself, or a customer), decided by words in its text."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import timedelta
from decimal import Decimal
from itertools import pairwise

from totalsmatch.engine import Core, Decision, PayoutsPass, Result, SalesPass, comp, money
from totalsmatch.ledger import CASH, Candidate, Item, Leg, TieError, prove
from totalsmatch.money import BASE, ZERO, q, total
from totalsmatch.text import (
    Named,
    Parties,
    References,
    Sums,
    compact,
    only_numbers,
    says_on_account,
    says_qualified,
    says_return,
    spellings,
    subsets,
)
from totalsmatch.world import World

CHARGE_SHARE = 20  # a bank charge is at most a twentieth of what was due
FEE_LIMIT = 100  # the largest debit taken as the bank's own fee
RETURN_DAYS = 90  # a direct debit may come back after eight weeks
DUPLICATE_DAYS = 14
TRANSFER_DAYS = 4
LAG_FIRST, LAG_SLACK = 10, 4  # days a debit in another currency may follow the last day it bills


def names(hay: str, words: Sequence[str]) -> str | None:
    """The first of the words that stands at the start of a word in the text."""
    return next((w for w in words if re.search(rf"(?<![A-Z0-9]){re.escape(w)}", hay)), None)


class BankPayouts(Core):
    def in_window(self, p: Item, b: Item) -> bool:
        return p.day - timedelta(days=1) <= b.day <= p.day + timedelta(days=self.s.payout_days)

    def bank_payouts(self, leg: Leg, name: str, lines: list[Item]) -> None:
        payouts = sorted((i for i in leg.left.values() if i.kind == "payout" and i.sender == name), key=lambda i: (i.day, i.id))
        refs = References(p.ref for p in payouts)
        by_ref = {p.ref: p for p in payouts}
        cited: dict[str, list[Item]] = defaultdict(list)
        for b in lines:
            hits = [p for p in (by_ref[r] for r in refs.find(f"{b.text} {b.party}")) if self.free(leg, p.id)]
            if len(hits) == 1:
                cited[hits[0].id].append(b)
            elif len(hits) > 1:
                whole = total(leg.rem[p.id] for p in hits)
                if all(p.currency == b.currency for p in hits) and whole == b.amount:
                    why = [f"The bank text names payouts {', '.join(p.ref for p in hits)}", "Together they make the line"]
                    self.do(leg, "grouped", [(p.id, None) for p in hits], [(b.id, None)], why=why)
                else:
                    self.ask(leg, b.id, "group_differs", "The line names several payouts that do not add up to it.", [])
        self._payouts_back(leg, payouts, lines)
        for pid, bs in cited.items():
            self._cited_payout(leg, leg.items[pid], [b for b in bs if leg.open(b.id)])
        self._uncited(leg, name, payouts, [b for b in lines if leg.open(b.id) and b.id not in leg.asks])

    def _payouts_back(self, leg: Leg, payouts: list[Item], lines: list[Item]) -> None:
        """Money of a processor that came and went again: neither line is the payout until a person has looked."""
        outs = {(p.currency, p.amount) for p in payouts if self.free(leg, p.id)}
        gone: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        for b in lines:
            gone[b.currency, b.amount].append(b)
        for x in (b for b in lines if b.amount > 0 and (b.currency, -b.amount) in gone):
            for y in gone[x.currency, -x.amount]:
                if abs((y.day - x.day).days) > RETURN_DAYS or {(x.currency, x.amount), (y.currency, y.amount)} <= outs:
                    continue
                for a in (x, y):
                    cand = Candidate("reversed", (), ((x.id, None), (y.id, None)), (), ("They cancel each other",))
                    said = money(x.amount, x.currency)
                    text = f"{said} came on {x.day:%d %b} and went on {y.day:%d %b}: was it taken back?"
                    self.ask(leg, a.id, "maybe_taken_back", text, [cand])
                    self.shaky[a.id] = f"{said} came and went again. Is this line the payout?"

    def _cited_payout(self, leg: Leg, p: Item, bs: list[Item]) -> None:
        if not bs:
            return
        fact = f"The bank text names payout {p.ref}"
        same = all(b.currency == p.currency for b in bs)
        left = leg.rem[p.id]
        one = bs[0]
        if any(b.id in self.shaky for b in bs):
            for b in bs:
                near = (
                    [Candidate("exact", ((p.id, None),), ((b.id, None),), (), (fact, "Same amount"))] if b.amount == left else []
                )
                have = leg.asks.pop(b.id, None)
                text = have.question if have else f"Payout {p.ref} was sent and came back: which line is it?"
                self.ask(leg, b.id, "maybe_taken_back", text, [*(have.candidates if have else ()), *near])
            return
        if same and len(bs) == 1 and one.amount == left:
            self.do(leg, "exact", [(p.id, None)], [(one.id, None)], why=[fact, "Same amount"])
        elif same and total(b.amount for b in bs) == left:
            why = [f"{len(bs)} lines name payout {p.ref}", "Together they make it"]
            self.do(leg, "split", [(p.id, None)], [(b.id, None) for b in bs], why=why, pivot=one.id)
        elif same and len(bs) == 1 and self.books_charge(p, one, left - one.amount):
            self.with_charge(leg, p, one, [fact])
        elif len(bs) == 1 and one.currency != p.currency and self.fx_close(leg.remb[p.id], leg.remb[one.id]):
            self.do(leg, "currency", [(p.id, None)], [(one.id, None)], why=[fact, "Amount within the rate tolerance"])
        elif same and sum(b.amount == left for b in bs) == 1:
            hit = next(b for b in bs if b.amount == left)
            self.do(leg, "exact", [(p.id, None)], [(hit.id, None)], why=[fact, "Same amount"])
            for b in bs:
                if b is not hit:
                    self.ask(leg, b.id, "paid_already", f"Payout {p.ref} already arrived, and this line names it too.", [])
        else:
            for b in bs:
                cands = []
                if b.currency == p.currency:
                    gap = left - b.amount
                    part = (comp("processor_difference", p, gap),)
                    cands.append(
                        Candidate(
                            "processor_difference", ((p.id, None),), ((b.id, None),), part, (fact, "Taken with the difference")
                        )
                    )
                    if gap > 0:
                        cands.append(Candidate("partial", ((p.id, b.amount),), ((b.id, None),), (), (fact, "Taken as a part")))
                text = f"The line names payout {p.ref} of {money(left, p.currency)}, but the amounts differ."
                self.ask(leg, b.id, "amount_differs", text, cands)

    def _uncited(self, leg: Leg, name: str, payouts: list[Item], free: list[Item]) -> None:
        """No payout number in the text: the processor's name, the amount and the expected days."""
        say = f"The bank names {name}"
        groups: dict[tuple[str, Decimal], tuple[list[Item], list[Item]]] = defaultdict(lambda: ([], []))
        for p in payouts:
            if self.free(leg, p.id):
                groups[(p.currency, leg.rem[p.id])][0].append(p)
        for b in free:
            if (b.currency, b.amount) in groups:
                groups[(b.currency, b.amount)][1].append(b)
        for ps, bs in groups.values():
            while bs:
                self._cluster(leg, ps, bs, say)
        asked_for = {i for a in leg.asks.values() for c in a.candidates for i, _ in c.left}
        for b in free:
            if leg.open(b.id) and b.id not in leg.asks:
                rest = [x for x in free if x.id != b.id and leg.open(x.id) and x.id not in leg.asks]
                self._payout_sums(leg, name, say, [p for p in payouts if p.id not in asked_for], rest, b)

    def _cluster(self, leg: Leg, ps: list[Item], bs: list[Item], say: str) -> None:
        """Payouts and lines of one amount whose dates can meet (removed from the lists)."""
        lines = [bs.pop(0)]
        outs: list[Item] = []
        grew = True
        while grew:
            new_p = [p for p in ps if any(self.in_window(p, b) for b in lines)]
            new_b = [b for b in bs if any(self.in_window(p, b) for p in (*outs, *new_p))]
            for p in new_p:
                ps.remove(p)
            for b in new_b:
                bs.remove(b)
            outs += new_p
            lines += new_b
            grew = bool(new_p or new_b)
        outs.sort(key=lambda p: (p.day, p.id))
        lines.sort(key=lambda b: (b.day, b.id))
        if self._dates_decide(outs, lines):
            for p, b in zip(outs, lines, strict=True):
                fact = "In the expected days" if len(outs) == 1 else f"{len(outs)} equal payouts and lines, each on its own day"
                self.do(leg, "exact", [(p.id, None)], [(b.id, None)], why=[say, "Same amount", fact])
        elif outs:
            for b in lines:
                cands = [
                    Candidate("exact", ((p.id, None),), ((b.id, None),), (), (say, f"Payout {p.ref} expected {p.day:%d %b}"))
                    for p in outs
                    if self.in_window(p, b)
                ]
                text = f"{len(outs)} payouts and {len(lines)} bank lines of the same amount: which is which?"
                self.ask(leg, b.id, "equal_payouts", text, cands)

    def _dates_decide(self, outs: list[Item], lines: list[Item]) -> bool:
        """One payout and one line; or several, where every line came on its payout's own day or the working day after."""
        if len(outs) != len(lines) or not all(self.in_window(p, b) for p, b in zip(outs, lines, strict=True)):
            return False
        if len(outs) == 1:
            return True
        own_day = all(0 <= (b.day - p.day).days <= (1 if p.day.weekday() < 4 else 3) for p, b in zip(outs, lines, strict=True))
        apart = all((y.day - x.day).days >= 2 for pair in (outs, lines) for x, y in pairwise(pair))
        others = any(0 <= (b.day - p.day).days <= 1 for i, p in enumerate(outs) for k, b in enumerate(lines) if i != k)
        return own_day and apart and not others

    def _payout_sums(self, leg: Leg, name: str, say: str, payouts: list[Item], rest: list[Item], b: Item) -> None:
        ps = [p for p in payouts if self.free(leg, p.id)]
        near = [p for p in ps if p.day - timedelta(days=1) <= b.day <= p.day + timedelta(days=self.s.payout_days + 4)]
        same = [p for p in near if p.currency == b.currency]
        options: list[Candidate] = []
        place = {p.id: n for n, p in enumerate(same)}
        sums = subsets([(p.id, leg.rem[p.id]) for p in same], b.amount)
        sure = sums.complete
        for s in sums:
            at = sorted(place[i] for i in s)
            row = len(at) <= 4 and at[-1] - at[0] == len(at) - 1 and self.in_window(same[at[-1]], b)
            sure = sure and row
            why = (say, f"{len(at)} payouts {'in a row' if row else 'of these days'} add up to the line")
            options.append(Candidate("grouped", tuple((same[n].id, None) for n in at), ((b.id, None),), (), why))
        two = total(heapq.nlargest(2, (x.amount for x in rest if x.currency == b.currency)))  # all two others can add
        for p in (p for p in same if self.in_window(p, b)):
            gap = leg.rem[p.id] - b.amount
            if self.charge_fits(leg.rem[p.id], gap):
                sure = sure and self.books_charge(p, b, gap)
                note = f"Less the known bank charge of {money(gap, b.currency)}"
                options.append(Candidate("fee", ((p.id, None),), ((b.id, None),), (comp("bank_charge", p, gap),), (say, note)))
            if b.amount > 0 and 0 < gap <= two:
                options += self._split_lines(leg, p, b, gap, rest, say)
        for p in near:
            if p.currency != b.currency and self.in_window(p, b) and self.fx_close(leg.remb[p.id], leg.remb[b.id]):
                why = (say, f"Payout {p.ref} at the reference rate is within {self.s.fx_tolerance:.0%}")
                options.append(Candidate("currency", ((p.id, None),), ((b.id, None),), (), why))
        uniq = list({c.key: c for c in options}.values())
        if len(uniq) == 1 and sure and not self._wanted_elsewhere(leg, uniq[0], rest):
            c = uniq[0]
            self.do(leg, c.kind, c.left, c.right, c.components, c.why, pivot=b.id)
        elif uniq:
            if len(uniq) == 1 and uniq[0].kind == "fee":
                text = f"{name}: the amount fits only less a charge that banks are known to deduct."
                self.ask(leg, b.id, "amount_only_near", text, uniq)
            else:
                self.ask(leg, b.id, "several_explanations", f"{name}: more than one explanation adds up.", uniq)
        else:
            cands = []
            for p in same:
                if self.in_window(p, b) and self.fx_close(p.base, b.base, Decimal("0.05")):
                    gap = leg.rem[p.id] - b.amount
                    note = f"Payout {p.ref}, {money(gap, b.currency)} off"
                    part = (comp("processor_difference", p, gap),)
                    cands.append(Candidate("processor_difference", ((p.id, None),), ((b.id, None),), part, (say, note)))
            text = f"{name} paid {money(b.amount, b.currency)}, which no expected payout explains."
            self.ask(leg, b.id, "payout_unknown", text, cands)

    def _wanted_elsewhere(self, leg: Leg, c: Candidate, rest: list[Item]) -> bool:
        """Whether another line of the processor would fit one of these payouts as well, in another currency or less a charge."""
        mine = {i for i, _ in c.right}
        for pid, _ in c.left:
            p = leg.items[pid]
            for x in rest:
                if x.id in mine or not self.in_window(p, x):
                    continue
                if x.currency == p.currency and (
                    x.amount == leg.rem[pid] or self.charge_fits(leg.rem[pid], leg.rem[pid] - x.amount)
                ):
                    return True
                if x.currency != p.currency and c.kind == "currency" and self.fx_close(leg.remb[pid], leg.remb[x.id]):
                    return True
        return False

    def _split_lines(self, leg: Leg, p: Item, b: Item, gap: Decimal, rest: list[Item], say: str) -> list[Candidate]:
        """The line with one or two others that together make the payout. By lookup: the time does not grow with the square."""
        pool = [x for x in rest if x.currency == b.currency and ZERO < x.amount <= gap and self.in_window(p, x)]
        where: dict[Decimal, list[Item]] = defaultdict(list)
        for x in pool:
            where[x.amount].append(x)
        combos: list[tuple[Item, ...]] = [(x,) for x in where.get(gap, ())]
        for x in pool:
            combos += [(x, y) for y in where.get(gap - x.amount, ()) if x.id < y.id]
            if len(combos) > 4:
                break
        out = []
        for combo in combos:
            parts = tuple(sorted((b, *combo), key=lambda x: (x.day, x.id)))
            why = (say, f"{len(parts)} lines in the expected days add up to payout {p.ref}")
            out.append(Candidate("split", ((p.id, None),), tuple((x.id, None) for x in parts), (), why))
        return out

    def books_charge(self, due: Item, b: Item, gap: Decimal) -> bool:
        """Whether such a shortfall is booked without asking: the settings say so (they do not unless told), it is in euro
        as the list is, and the bank's text holds nothing that could be another reason."""
        ours = self.s.book_listed_charges and due.currency == b.currency == BASE
        return ours and self.charge_fits(due.amount, gap) and not says_qualified(b.text)

    def charge_fits(self, due: Decimal, gap: Decimal) -> bool:
        """A shortfall that is a charge banks are known to deduct, and small against what was due."""
        return gap in self.s.incoming_charges and gap * CHARGE_SHARE <= due

    def with_charge(self, leg: Leg, left: Item, b: Item, why: list[str]) -> None:
        gap = leg.rem[left.id] - leg.rem[b.id]
        note = f"Less the known bank charge of {money(gap, b.currency)}"
        self.do(leg, "fee", [(left.id, None)], [(b.id, None)], [comp("bank_charge", left, gap)], [*why, note])


class BankAds(Core):
    def bank_ads(self, leg: Leg, name: str, lines: list[Item]) -> None:
        """A debit covers days in a row, starting with the first day not yet billed."""
        days = sorted((i for i in leg.left.values() if i.kind == "ad_spend" and i.sender == name), key=lambda i: (i.day, i.id))
        say = f"The bank names {name}"
        lags: list[int] = []  # days from the last day billed to the debit
        for b in lines:
            if not leg.open(b.id) or b.id in leg.asks:
                continue
            free = [d for d in days if self.free(leg, d.id) and d.id not in self.reserved and d.day <= b.day]
            free = [d for d in free if (b.day - d.day).days <= 62]
            runs = self._runs(leg, free, b)
            first = [r for r, at_start in runs if at_start]
            best = first[0] if len(first) == 1 else runs[0][0] if len(runs) == 1 else None
            abroad = best is not None and best[0].currency != b.currency
            if (
                best is not None
                and abroad
                and (b.day - best[-1].day).days > min([x + LAG_SLACK for x in lags], default=LAG_FIRST)
            ):
                note = f"{best[0].day:%d %b} to {best[-1].day:%d %b}, {(b.day - best[-1].day).days} days before the debit"
                cand = Candidate("currency", tuple((d.id, None) for d in best), ((b.id, None),), (), (say, note))
                text = f"{name}: the next days not yet billed nearly make this debit, but it comes late: is a debit missing?"
                self.ask(leg, b.id, "ad_bill_late", text, [cand])
                continue
            if best is not None:
                lags.append((b.day - best[-1].day).days)
                fact = f"{len(best)} days in a row, {best[0].day:%d %b} to {best[-1].day:%d %b}, add up to it"
                kind = "currency" if abroad else "grouped"
                why = [say, fact + (" at the reference rate" if abroad else "")]
                self.do(leg, kind, [(d.id, None) for d in best], [(b.id, None)], why=why, pivot=b.id)
                continue
            cands = [
                Candidate(
                    "grouped",
                    tuple((d.id, None) for d in r),
                    ((b.id, None),),
                    (),
                    (say, f"{r[0].day:%d %b} to {r[-1].day:%d %b}"),
                )
                for r, _ in runs
            ]
            if runs:
                self.ask(leg, b.id, "several_explanations", f"{name}: more than one run of days adds up.", cands)
                continue
            if near := self._nearest(leg, free, b, say):
                cands.append(near)
                self.reserved.update(i for i, _ in near.left)
            text = f"{name} took {money(-b.amount, b.currency)}; no run of reported days adds up to it."
            self.ask(leg, b.id, "ad_bill_differs", text, cands)

    def _runs(self, leg: Leg, free: list[Item], b: Item) -> list[tuple[list[Item], bool]]:
        out = []
        for start in range(len(free)):
            acc = accb = ZERO
            for end in range(start, len(free)):
                d = free[end]
                if d.currency != free[start].currency:
                    break
                acc += leg.rem[d.id]
                accb += leg.remb[d.id]
                if d.currency == b.currency:
                    if acc == b.amount:
                        out.append((free[start : end + 1], start == 0))
                    if acc <= b.amount:
                        break
                elif start == 0 and self.fx_close(accb, leg.remb[b.id]):
                    out.append((free[: end + 1], True))
                elif start > 0 or accb < leg.remb[b.id] * (1 + self.s.fx_tolerance):
                    break
        return out

    def _nearest(self, leg: Leg, free: list[Item], b: Item, say: str) -> Candidate | None:
        acc, best, best_gap = ZERO, 0, abs(b.base)
        for n, d in enumerate(free, 1):
            acc += leg.remb[d.id]
            if abs(acc - b.base) < best_gap:
                best, best_gap = n, abs(acc - b.base)
        run = free[:best]
        if not run or best_gap > abs(b.base) / 10 or len({d.currency for d in run}) > 1:
            return None
        diff = total(leg.rem[d.id] for d in run) - b.amount
        parts = (comp("ad_difference", b, diff),) if run[0].currency == b.currency else ()
        more = "more" if diff > 0 else "less"
        note = f"{run[0].day:%d %b} to {run[-1].day:%d %b}: billed {money(abs(diff), b.currency)} {more} than reported"
        return Candidate("ad_difference", tuple((d.id, None) for d in run), ((b.id, None),), parts, (say, note))


class BankInvoices(BankPayouts):
    """Customers' payments. Exact evidence first: a number as it is written, a name that is equal, an amount to the
    cent, two of them and no rival. Likeness and words only ever turn a match into a question."""

    seen_sums: dict[tuple[object, ...], tuple[list[Candidate], bool]]

    def bank_invoices(self, leg: Leg, lines: list[Item]) -> None:
        self.docs = [i for i in leg.left.values() if i.kind in ("invoice", "credit_note")]
        ordered = [(i.extra["order"], i.ref) for i in self.docs if i.amount > 0 and i.extra["order"].isdigit()]
        refs = References([i.ref for i in self.docs], ordered)
        self.by_ref = {i.ref: i for i in self.docs}
        self.parties = Parties(i.party for i in self.docs)
        self.docs_of: dict[str, list[Item]] = defaultdict(list)
        for i in self.docs:
            self.docs_of[i.party].append(i)
        read = {b.id: refs.scan(b.text) for b in lines}
        self._money_back(leg, lines, read)
        cited: list[tuple[Item, list[Item]]] = []
        rest: list[Item] = []
        for b in lines:
            if not self.free(leg, b.id) or b.id in leg.asks:
                continue
            found = self._named(b, read[b.id])
            if found:
                cited.append((b, found))
            else:
                rest.append(b)
        self._instalments(leg, cited, read)
        for b, found in cited:
            if self.free(leg, b.id) and b.id not in leg.asks:
                self._cited(leg, b, found, read[b.id].unknown)
        self._uncited_invoices(leg, rest, read)
        self._transfers(leg, rest)
        self._cancelled_documents(leg)
        self._left_over(leg, rest)

    # ── who paid, and what the text names ────────────────────────────────────────────────────────

    def payer(self, b: Item, i: Item) -> str:
        """``own``: the name is the customer's. ``other``: it is, or may be, another customer's. ``unsure``: it may be
        his, or the text names him. ``stranger``: no customer at all. Only ``own`` is evidence."""
        exact = self.parties.exact(b.party)
        if exact is not None:
            return "own" if exact == i.party else "other"
        like = self.parties.like(b.party)
        if i.party in like or i.party in self.parties.mentioned(b.text):
            return "unsure"
        return "other" if like else "stranger"

    def owner(self, b: Item) -> str | None:
        return self.parties.exact(b.party) if b.party else None

    def mine(self, leg: Leg, b: Item, days: int = 3) -> list[Item]:
        """The open documents of the line's payer, issued by then. His name must be equal, not alike."""
        owner = self.owner(b)
        return self._open_of(leg, [owner], b, days) if owner is not None else []

    def maybe_mine(self, leg: Leg, b: Item, days: int = 3) -> list[Item]:
        """Open documents of everybody the payer may be: for questions."""
        owner = self.owner(b)
        names = [owner] if owner is not None else [*self.parties.like(b.party), *self.parties.mentioned(b.text)]
        return self._open_of(leg, dict.fromkeys(names), b, days)

    def _open_of(self, leg: Leg, names: Iterable[str], b: Item, days: int) -> list[Item]:
        until = b.day + timedelta(days=days)
        return [i for p in names for i in self.docs_of[p] if self.free(leg, i.id) and i.day <= until]

    def _named(self, b: Item, n: Named) -> list[Item]:
        """The documents a line names. A part of a number counts with the payer's name only."""
        strong = [self.by_ref[r] for r in n.strong]
        weak = [self.by_ref[r] for r in n.weak]
        return [*strong, *(i for i in weak if i not in strong and self.payer(b, i) == "own")]

    # ── money that went back ─────────────────────────────────────────────────────────────────────

    def _money_back(self, leg: Leg, lines: list[Item], read: dict[str, Named]) -> None:
        """A payment that went out again is not the payment of anything until a person has looked. The line that went
        back names the same document, or has the same payer and amount; or it says that it is a return."""
        came = [b for b in lines if b.amount > 0]
        by_doc: dict[str, list[Item]] = defaultdict(list)
        by_amount: dict[tuple[str, str, Decimal], list[Item]] = defaultdict(list)
        by_name: dict[tuple[str, str, str], list[Item]] = defaultdict(list)
        for b in came:
            for r in read[b.id].all:
                by_doc[r].append(b)
            by_amount[b.sender, b.currency, b.amount].append(b)
            by_name[b.sender, b.currency, compact(b.party)].append(b)
        for back in (b for b in lines if b.amount < 0 and self.free(leg, b.id)):
            docs = read[back.id].all
            if any(self.by_ref[r].currency == back.currency and self.by_ref[r].amount == back.amount for r in docs):
                continue  # a credit note paid out, by its number and to the cent
            mates = {b.id: b for r in docs for b in by_doc[r]}
            again = says_return(back.text)
            for b in by_amount[back.sender, back.currency, -back.amount]:
                same = compact(b.party) == compact(back.party) != "" or bool(
                    self.owner(b) and self.owner(b) in self.parties.mentioned(back.text)
                )
                nobody = not docs and (not back.party or _BANK.search(back.party))
                if same or (again and nobody):
                    mates[b.id] = b
            if again and back.party:  # the bank may have taken its charge with it
                for b in by_name[back.sender, back.currency, compact(back.party)]:
                    if b.amount < -back.amount <= b.amount * Decimal("1.1") + 15:
                        mates[b.id] = b
            mates = {
                k: b
                for k, b in mates.items()
                if b.currency == back.currency and timedelta(0) <= back.day - b.day <= timedelta(days=RETURN_DAYS)
            }
            if mates and not self._settled_by_number(docs, by_doc, back, lines, read):
                self._ask_back(leg, back, list(mates.values()))
            elif not mates and not docs and back.party:
                self._came_back(leg, back, by_amount[back.sender, back.currency, -back.amount], read)

    def _came_back(self, leg: Leg, out: Item, came: list[Item], read: dict[str, Named]) -> None:
        """Money that went out and came in again later, the same amount from the same name, no customer's: a question."""
        for b in came:
            late = timedelta(0) <= b.day - out.day <= timedelta(days=RETURN_DAYS)
            if late and compact(b.party) == compact(out.party) and not read[b.id].all and not self.parties.like(b.party):
                cand = Candidate("reversed", (), ((out.id, None), (b.id, None)), (), ("The same name, the opposite amount",))
                days = (b.day - out.day).days
                text = f"{money(b.amount, b.currency)} went to {b.party} and came back {days} days later: undone?"
                for x in (out, b):
                    self.ask(leg, x.id, "maybe_taken_back", text, [cand])
                return

    def _settled_by_number(
        self, docs: list[str], by_doc: dict[str, list[Item]], back: Item, lines: list[Item], read: dict[str, Named]
    ) -> bool:
        """Two cases the numbers decide: too much was paid and the rest went back, so that the lines make the document; or
        it was paid twice, to the cent, before the second payment went back."""
        if len(docs) != 1:
            return False
        doc = self.by_ref[docs[0]]
        all_ = [b for b in lines if read[b.id].all == docs]
        came = [b for b in by_doc[docs[0]] if b in all_]
        if not all(b.currency == doc.currency and self.payer(b, doc) == "own" for b in all_):
            return False
        makes_it = total(b.amount for b in all_) == doc.amount and not any(b.amount == -back.amount for b in came)
        twice = len(came) == 2 and all(b.amount == doc.amount == -back.amount and b.day < back.day for b in came)
        return (makes_it or twice) and sum(b.amount < 0 for b in all_) == 1

    def _ask_back(self, leg: Leg, back: Item, mates: list[Item]) -> None:
        gone = money(-back.amount, back.currency)
        cands = [
            Candidate("reversed", (), ((b.id, None), (back.id, None)), (), (f"Takes back the payment of {b.day:%d %b}",))
            for b in mates
        ]
        who = back.party or "a payer without a name"
        text = f"{gone} went back to {who}: is a payment of his undone, or is this something else?"
        self.ask(leg, back.id, "maybe_taken_back", text, cands)
        for b in mates:
            self.shaky[b.id] = f"{gone} went back on {back.day:%d %b}. Does this payment stand?"

    def _transfers(self, leg: Leg, rest: list[Item]) -> None:
        """The two ends of a transfer. Booked when both lines carry the business's own name, in two own accounts, the same
        amount within days, and nothing else fits; with another equal name, or none, it is a question."""
        by_amount: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        lines = [b for b in rest if self.free(leg, b.id) and b.id not in leg.asks and not self.parties.like(b.party)]
        for b in lines:
            by_amount[b.currency, b.amount].append(b)
        for x in (b for b in lines if b.amount < 0):
            near = [
                y
                for y in by_amount[x.currency, -x.amount]
                if y.sender != x.sender and abs((y.day - x.day).days) <= TRANSFER_DAYS and compact(y.party) == compact(x.party)
            ]
            near = [y for y in near if x.party or (_TRANSFER.search(x.text) and _TRANSFER.search(y.text))]
            if not near:
                continue
            back = [z for z in by_amount[x.currency, x.amount] if any(z.sender != y.sender for y in near) and z.id != x.id]
            own = self._our_name(x.party)
            if own and len(near) == 1 and not any(abs((z.day - near[0].day).days) <= TRANSFER_DAYS for z in back):
                why = ["Both lines carry the business's own name", "The same amount out of one own account and into another"]
                self.do(leg, "own_transfer", [], [(x.id, None), (near[0].id, None)], why=why, pivot=x.id)
                continue
            for a, others in ((x, near), *((y, [x]) for y in near)):
                cands = [
                    Candidate("own_transfer", (), ((a.id, None), (o.id, None)), (), (f"With the line of {o.day:%d %b}",))
                    for o in others
                ]
                text = f"{money(abs(a.amount), a.currency)} out of one account and into another: a transfer between own accounts?"
                self.ask(leg, a.id, "maybe_transfer", text, cands)

    def _our_name(self, party: str) -> bool:
        """The name in the settings, or its first words, two at least."""
        ours = [w for words in spellings(self.s.name) for w in [tuple(words)]]
        theirs = [tuple(words) for words in spellings(party)]
        return any(t == o or (len(t) >= 2 and o[: len(t)] == t) for t in theirs for o in ours)

    # ── a number in the text ─────────────────────────────────────────────────────────────────────

    def _instalments(self, leg: Leg, cited: list[tuple[Item, list[Item]]], read: dict[str, Named]) -> None:
        """Several payments that name one invoice and together make it, to the cent, all by its customer."""
        by_doc: dict[str, list[Item]] = defaultdict(list)
        for b, found in cited:
            if len(found) == 1 and found[0].currency == b.currency and not read[b.id].unknown:
                by_doc[found[0].id].append(b)
        for doc, bs in by_doc.items():
            i = leg.items[doc]
            if not self.free(leg, doc) or i.amount < 0:
                continue
            left = leg.rem[doc]
            full = [b for b in bs if b.amount == left]
            if len(full) > 1 and full[0].day == full[1].day:
                for b in bs:
                    cands = [Candidate("exact", ((doc, None),), ((b.id, None),), (), (f"The text names {i.ref}", "Same amount"))]
                    text = f"{len(full)} payments of one day name {i.ref} and have its amount: which one pays it?"
                    self.ask(leg, b.id, "two_payments_one_invoice", text, cands if b in full else [])
                continue
            if full or len(bs) < 2 or total(b.amount for b in bs) != left or any(self.payer(b, i) != "own" for b in bs):
                continue
            due = {leg.rem[x.id] for x in self.docs_of[i.party] if x is not i and self.free(leg, x.id)}
            if due & {b.amount for b in bs}:
                continue  # one of the parts is exactly another open document: a rival
            why = [f"{len(bs)} lines name {i.ref}, all from {i.party}", "Together they make it"]
            self.do(leg, "instalments", [(doc, None)], [(b.id, None) for b in bs], why=why, pivot=bs[-1].id)

    def _cited(self, leg: Leg, b: Item, found: list[Item], unknown: bool) -> None:
        fact = f"The bank text names {', '.join(i.ref for i in found)}"
        others = [i for i in found if self.payer(b, i) == "other"]
        if others:
            self._other_customer(leg, b, found, others[0])
        elif len(found) > 1:
            self._cited_several(leg, b, found, fact, unknown)
        elif not self.free(leg, found[0].id):
            self._cited_settled(leg, b, found[0], fact)
        elif found[0].currency != b.currency:
            self._cited_abroad(leg, b, found, fact, unknown)
        elif leg.rem[found[0].id] == b.amount:
            i = found[0]
            whole = b.amount == i.amount
            who = (
                "Its customer paid"
                if self.payer(b, i) == "own"
                else f"Paid by {b.party or 'nobody named'}, no customer by that name"
            )
            why = [fact, "Same amount" if whole else "Exactly what was left of it", who]
            self.do(leg, "exact" if whole else "partial", [(i.id, None)], [(b.id, None)], why=why)
        else:
            self._cited_differs(leg, b, found[0], fact, unknown)

    def _cited_abroad(self, leg: Leg, b: Item, found: list[Item], fact: str, unknown: bool) -> None:
        """Documents in one currency, the payment in another: the number, the customer, and the agreed tolerance."""
        value = total(leg.remb[i.id] for i in found)
        own = all(self.payer(b, i) == "own" for i in found)
        left = tuple((i.id, None) for i in found)
        if own and not unknown and not says_qualified(b.text) and self.fx_close(value, leg.remb[b.id]):
            why = [fact, "Its customer paid", f"Within {self.s.fx_tolerance:.0%} of the reference rate"]
            self.do(leg, "currency", left, [(b.id, None)], why=why)
            return
        cands = []
        if self.fx_close(value, leg.remb[b.id], Decimal("0.10")):
            cands = [Candidate("currency", left, ((b.id, None),), (), (fact, "In full, the rest is the rate"))]
        refs = ", ".join(i.ref for i in found)
        text = f"The line names {refs} in another currency; the payer, the words or the rate do not settle it."
        self.ask(leg, b.id, "amount_differs", text, cands)

    def _other_customer(self, leg: Leg, b: Item, found: list[Item], i: Item) -> None:
        """The number belongs to one customer, the payer is another."""
        right = ((b.id, None),)
        cands = []
        if len(found) == 1 and self.free(leg, i.id) and i.currency == b.currency and leg.rem[i.id] == b.amount:
            cands.append(
                Candidate("exact", ((i.id, None),), right, (), (f"Pays {i.ref} of {i.party}", "The number and the amount"))
            )
        mine = [x for x in self.maybe_mine(leg, b) if x.id != i.id and x.currency == b.currency and leg.rem[x.id] == b.amount]
        note = "The payer and the amount; the number taken as a mistake"
        cands += [Candidate("exact", ((x.id, None),), right, (), (f"Pays {x.ref} of {x.party}", note)) for x in mine]
        text = f"{b.party} paid, but {i.ref} is an invoice of {i.party}."
        self.ask(leg, b.id, "other_customer", text, cands)

    def _cited_several(self, leg: Leg, b: Item, found: list[Item], fact: str, unknown: bool) -> None:
        free = [i for i in found if self.free(leg, i.id)]
        same = [i for i in free if i.currency == b.currency]
        whole = total(leg.rem[i.id] for i in same)
        right = ((b.id, None),)
        own = all(self.payer(b, i) == "own" for i in found)
        if len(same) == len(found):
            left = [(i.id, None) for i in same]
            gap = whole - b.amount
            if gap == 0:
                self.do(leg, "grouped", left, right, why=[fact, "Together they make the line"])
                return
            if own and not unknown and gap in self._discounts(b, same, leg) and not self._credit_of(leg, b, same[0], gap):
                note = f"Less {self.s.discount_percent:.0%}, paid within {self.s.discount_days} days, as agreed and said"
                self.do(leg, "discount", left, right, [comp("discount", same[0], gap)], [fact, note])
                return
        elif len(free) == len(found) and not same and len({i.currency for i in free}) == 1:
            self._cited_abroad(leg, b, found, fact, unknown)
            return
        cands = []
        for s in subsets([(i.id, leg.rem[i.id]) for i in same], b.amount, min_size=1):
            kind = "grouped" if len(s) > 1 else "exact"
            cands.append(Candidate(kind, tuple((x, None) for x in s), right, (), (fact, "Only some of them")))
        cands += self._extra_invoice(leg, b, same, whole, fact)
        open_sum = money(whole, b.currency)
        text = f"The line names {len(found)} documents, {open_sum} of them open; the line is {money(b.amount, b.currency)}."
        self.ask(leg, b.id, "group_differs", text, cands)

    def _discounts(self, b: Item, docs: list[Item], leg: Leg) -> set[Decimal]:
        """What the early payment discount on these documents can be: rounded on the sum, or on each. The payer must say it."""
        pct, days = self.s.discount_percent, timedelta(days=self.s.discount_days)
        if not pct or any(b.day > i.day + days or leg.rem[i.id] != i.amount for i in docs):
            return set()
        if not names(b.text.upper(), self.s.discount_words):
            return set()
        return {q(total(i.amount for i in docs) * pct, b.currency), total(q(i.amount * pct, b.currency) for i in docs)}

    def _credit_of(self, leg: Leg, b: Item, i: Item, gap: Decimal) -> bool:
        """Whether an open credit note of the customer explains a shortfall just as well."""
        return any(leg.rem[x.id] == -gap for x in self.docs_of[i.party] if x.currency == b.currency and self.free(leg, x.id))

    def _cited_settled(self, leg: Leg, b: Item, i: Item, fact: str) -> None:
        if i.id in self.parked[leg.name]:
            return
        before = [leg.items[a.item] for m in leg.by_item.get(i.id, []) for a in m.right]
        twin = next((x for x in before if x.amount == b.amount and x.currency == b.currency), None)
        if b.amount < 0:
            twice = [leg.items[a.item] for m in leg.by_item_about.get(i.id, []) if m.kind == "duplicate" for a in m.right]
            hit = [x for x in twice if x.amount == -b.amount and x.currency == b.currency]
            if len(hit) == 1 and self.payer(b, i) == "own":
                why = [fact, f"Returns the second payment of {hit[0].day:%d %b}", "Same amount"]
                part = [comp("duplicate_refund", b, -b.amount)]
                self.do(leg, "duplicate_refund", [], [(b.id, None)], part, why, about=[hit[0].id])
                return
        if twin is not None and b.amount == i.amount and b.amount > 0 and self._is_duplicate(leg, b, twin, i):
            why = [
                fact,
                f"That invoice was already paid in full on {twin.day:%d %b}",
                "The same payer, the same amount, days later",
            ]
            why.append("Nothing else of this customer is open")
            part = [comp("duplicate", b, -b.amount)]
            self.do(leg, "duplicate", [], [(b.id, None)], part, why, about=[twin.id, i.id])
            return
        cands = [*self._by_party(leg, b, self.maybe_mine(leg, b))[0], SalesPass.as_duplicate(b, i.id)]
        self.ask(leg, b.id, "paid_already", f"The line names {i.ref}, which is already settled.", cands)

    def _is_duplicate(self, leg: Leg, b: Item, twin: Item, i: Item) -> bool:
        """The same customer by name, days later, both lines with the bank's own number, and nothing open it could be for."""
        open_docs = [
            x for p in {i.party, *self.parties.like(b.party)} for x in self.docs_of[p] if x.amount > 0 and self.free(leg, x.id)
        ]
        return (
            self.payer(b, i) == self.payer(twin, i) == "own"
            and 0 < (b.day - twin.day).days <= DUPLICATE_DAYS
            and not any(x.key.startswith("h:") for x in (b, twin))
            and not any(x.day <= b.day + timedelta(days=DUPLICATE_DAYS) for x in open_docs)
        )

    def _cited_differs(self, leg: Leg, b: Item, i: Item, fact: str, unknown: bool) -> None:
        """One open invoice is named, same currency, another amount."""
        left = leg.rem[i.id]
        gap = left - b.amount
        right = ((b.id, None),)
        own = self.payer(b, i) == "own"
        others = [x for x in self.maybe_mine(leg, b) if x.id != i.id and x.currency == b.currency and leg.rem[x.id] == b.amount]
        note_ = f"Part payment, {money(gap, b.currency)} still due"
        as_partial = Candidate("partial", ((i.id, b.amount),), right, (), (fact, note_))
        if others:
            note = f"The text says {i.ref}, taken as a mistake"
            cands = [Candidate("exact", ((x.id, None),), right, (), (f"Same amount as {x.ref}", note)) for x in others]
            text = f"The line names {i.ref}, but its amount is exactly that of another open invoice."
            self.ask(leg, b.id, "wrong_number", text, [*cands, as_partial])
        elif unknown:
            text = f"The line names {i.ref} and a document number we do not know; the amounts differ."
            self.ask(leg, b.id, "unknown_number", text, [*self._extra_invoice(leg, b, [i], left, fact), as_partial])
        elif b.amount <= 0 or left <= 0:
            self.ask(leg, b.id, "amount_differs", f"The line names {i.ref}, and the amounts differ.", [as_partial])
        elif not own:
            text = f"The line names {i.ref} of {i.party}, the payer's name is not his, and the amounts differ."
            self.ask(leg, b.id, "unknown_payer", text, [as_partial] if gap > 0 else [])
        elif gap in self._discounts(b, [i], leg) and not self._credit_of(leg, b, i, gap):
            why = [fact, f"Less {self.s.discount_percent:.0%}, paid within {self.s.discount_days} days, as agreed and said"]
            self.do(leg, "discount", [(i.id, None)], right, [comp("discount", i, gap)], why)
        elif self._only_a_charge(leg, b, i, gap):
            self.with_charge(leg, i, b, [fact, "Its customer paid"])
        elif gap > 0:
            self._short(leg, b, i, gap, fact, as_partial)
        else:
            cands = self._extra_invoice(leg, b, [i], left, fact)
            note = f"{money(-gap, b.currency)} too much, owed back"
            cands.append(Candidate("overpayment", ((i.id, None),), right, (comp("overpayment", i, gap),), (fact, note)))
            text = f"The payment of {i.ref} is {money(-gap, b.currency)} more than is due."
            self.ask(leg, b.id, "overpaid", text, cands)

    def _only_a_charge(self, leg: Leg, b: Item, i: Item, gap: Decimal) -> bool:
        """A listed charge is booked when the settings want it and nothing speaks of anything else: no word beside the
        number, no credit note and no discount of that amount, the first payment of the invoice."""
        pct = self.s.discount_percent
        return (
            self.books_charge(i, b, gap)
            and leg.rem[i.id] == i.amount
            and only_numbers(b.text, [i.party])
            and not any(x.amount < 0 and self.free(leg, x.id) for x in self.docs_of[i.party])
            and not (pct and gap == q(i.amount * pct, i.currency))
        )

    def _short(self, leg: Leg, b: Item, i: Item, gap: Decimal, fact: str, as_partial: Candidate) -> None:
        right = ((b.id, None),)
        charge, off = (comp(k, i, gap) for k in ("bank_charge", "write_off"))
        cands = [
            as_partial,
            Candidate("fee", ((i.id, None),), right, (charge,), (fact, f"{money(gap, b.currency)} taken as a bank charge")),
            Candidate("write_off", ((i.id, None),), right, (off,), (fact, f"{money(gap, b.currency)} written off")),
        ]
        pct = self.s.discount_percent
        reason, text = (
            "short_payment",
            f"The payment of {i.ref} is {money(gap, b.currency)} short: still due, a charge, a discount?",
        )
        if pct and gap == q(i.amount * pct, i.currency) and leg.rem[i.id] == i.amount:
            late = b.day > i.day + timedelta(days=self.s.discount_days)
            part = (comp("discount", i, gap),)
            cands = [Candidate("discount", ((i.id, None),), right, part, (fact, "Discount granted")), as_partial]
            reason = "late_discount" if late else "discount_not_said"
            why = f"it came after {self.s.discount_days} days" if late else "the payer does not say so"
            text = f"The payment of {i.ref} is short by exactly the early payment discount, but {why}."
        elif gap * 5 > leg.rem[i.id]:  # nobody calls a fifth of an invoice a bank charge
            cands = [as_partial]
            text = f"The payment of {i.ref} is {money(gap, b.currency)} short: is the rest still due?"
        notes = [x for x in self.docs_of[i.party] if x.currency == b.currency and self.free(leg, x.id) and leg.rem[x.id] == -gap]
        for x in notes:
            cands.insert(0, Candidate("grouped", ((i.id, None), (x.id, None)), right, (), (fact, f"Less credit note {x.ref}")))
        self.ask(leg, b.id, reason, text, cands)

    def _extra_invoice(self, leg: Leg, b: Item, named: list[Item], whole: Decimal, fact: str) -> list[Candidate]:
        """The named invoices plus one or two unnamed ones of the same payer that make up the difference."""
        ids = {i.id for i in named}
        pool = [(x.id, leg.rem[x.id]) for x in self.maybe_mine(leg, b, 30) if x.id not in ids and x.currency == b.currency]
        out = []
        for s in subsets(pool, b.amount - whole, min_size=1):
            if len(s) <= 2:
                refs = ", ".join(leg.items[x].ref for x in s)
                left = tuple((x, None) for x in (*(i.id for i in named), *s))
                out.append(Candidate("grouped", left, ((b.id, None),), (), (fact, f"With {refs} it adds up")))
        return out

    # ── no number in the text ────────────────────────────────────────────────────────────────────

    def _uncited_invoices(self, leg: Leg, rest: list[Item], read: dict[str, Named]) -> None:
        """In the order of the days: a payment can only be for what was issued by then. A payment is matched when
        its payer's open documents allow one explanation, and no other payment would be left without one."""
        contested = {i for a in leg.asks.values() for c in a.candidates for i, _ in c.left}
        todo = [b for b in rest if self.free(leg, b.id) and b.id not in leg.asks]
        waiting: dict[str, list[Item]] = defaultdict(list)
        for b in todo:
            for p in {i.party for i in self.maybe_mine(leg, b)}:
                waiting[p].append(b)
        for b in todo:
            mine = self.mine(leg, b)
            sure = bool(mine)
            mine = mine or self.maybe_mine(leg, b)
            cands, complete = self._by_party(leg, b, mine)
            if not cands:
                continue
            reason, text = self._doubt(b, cands, complete, sure, read[b.id], contested)
            if not reason:
                docs = {i for i, _ in cands[0].left}
                for x in {y.id: y for p in {i.party for i in mine} for y in waiting[p]}.values():
                    if x.id == b.id or not self.free(leg, x.id) or x.id in leg.asks:
                        continue
                    theirs = self._by_party(leg, x, self.maybe_mine(leg, x))[0]
                    touching = [c for c in theirs if docs & {i for i, _ in c.left}]
                    if touching and (len(touching) == len(theirs) or x.day < b.day):
                        reason, text = "two_payments_one_invoice", "Another payment fits the same invoice."
                        break
            if reason:
                contested |= {i for c in cands for i, _ in c.left}
                self.ask(leg, b.id, reason, f"{b.party or 'Unknown payer'}, no invoice number. {text}", cands)
            else:
                c = cands[0]
                self.do(leg, c.kind, c.left, c.right, c.components, c.why)

    def _doubt(
        self, b: Item, cands: list[Candidate], complete: bool, sure: bool, read: Named, contested: set[str]
    ) -> tuple[str, str]:
        """(reason, sentence) why a person has to look at this payment, or two empty texts."""
        c = cands[0]
        if self.parties.unclear(b.party):
            return "several_customers", "More than one customer has this name."
        if not sure:
            return "name_only_like", "The name is only like a customer's, or the text mentions one; the amount fits."
        if read.unknown or read.weak:
            return "unknown_number", "The text has a document number that is not this invoice's, though the amount fits."
        if len(cands) > 1:
            return "several_explanations", "More than one explanation adds up."
        if not complete:
            return "search_incomplete", "The payer has too many open documents to look at every sum: another one may fit as well."
        if says_on_account(b.text):
            return "on_account", "The text says on account, though the amount fits."
        if c.kind == "grouped" and b.amount % 50 == 0:
            return "round_sum", "A round amount that open invoices happen to add up to."
        if c.kind in ("fee", "currency"):
            return "amount_only_near", "The payer fits, the amount only nearly."
        if any(i in contested for i, _ in c.left):
            return "two_payments_one_invoice", "Another payment in question may be for the same invoice."
        return "", ""

    def _by_party(self, leg: Leg, b: Item, mine: list[Item]) -> tuple[list[Candidate], bool]:
        """Explanations for a payment without a number, from its payer's open documents; and whether every sum was looked at."""
        key = (b.currency, b.amount, tuple((i.id, leg.rem[i.id]) for i in mine))
        if key not in self.seen_sums:
            self.seen_sums[key] = self._sums_of(leg, b, mine)
        found, complete = self.seen_sums[key]
        right = ((b.id, None),)
        return [Candidate(c.kind, c.left, right, c.components, c.why) for c in found], complete

    def _sums_of(self, leg: Leg, b: Item, mine: list[Item]) -> tuple[list[Candidate], bool]:
        out: list[Candidate] = []
        same = [i for i in mine if i.currency == b.currency]
        right = ((b.id, None),)
        for i in same:
            if leg.rem[i.id] == b.amount:
                kind = "exact" if leg.rem[i.id] == i.amount else "partial"
                out.append(Candidate(kind, ((i.id, None),), right, (), (f"{i.party} paid", f"Same amount as invoice {i.ref}")))
        sums: Sums = subsets([(i.id, leg.rem[i.id]) for i in same], b.amount)
        for s in sums:
            refs = ", ".join(leg.items[x].ref for x in s)
            why = (f"{leg.items[s[0]].party} paid", f"{refs} add up to it")
            out.append(Candidate("grouped", tuple((x, None) for x in s), right, (), why))
        if out or b.amount <= 0:
            return out, sums.complete
        for i in same:
            gap = leg.rem[i.id] - b.amount
            if self.charge_fits(leg.rem[i.id], gap):
                note = f"Invoice {i.ref} less the known bank charge of {money(gap, b.currency)}"
                out.append(Candidate("fee", ((i.id, None),), right, (comp("bank_charge", i, gap),), (f"{i.party} paid", note)))
        for i in mine:
            if i.currency != b.currency and self.fx_close(leg.remb[i.id], leg.remb[b.id]):
                note = f"Invoice {i.ref} at the reference rate is within {self.s.fx_tolerance:.0%}"
                out.append(Candidate("currency", ((i.id, None),), right, (), (f"{i.party} paid", note)))
        return out, sums.complete

    # ── what is left ─────────────────────────────────────────────────────────────────────────────

    def _cancelled_documents(self, leg: Leg) -> None:
        """An invoice and a credit note of the same customer, order and amount, and no third document of them: nothing is due."""
        wanted = {i for a in leg.asks.values() for c in a.candidates for i, _ in c.left}
        whole = [i for i in self.docs if i.extra["order"] and self.free(leg, i.id) and leg.rem[i.id] == i.amount]
        groups: dict[tuple[object, ...], list[Item]] = defaultdict(list)
        for i in whole:
            groups[i.party, i.extra["order"], i.currency, abs(i.amount)].append(i)
        for pair in groups.values():
            if len(pair) != 2 or pair[0].amount != -pair[1].amount or {i.id for i in pair} & wanted:
                continue
            inv, note = sorted(pair, key=lambda i: -i.amount)
            why = [f"Credit note {note.ref} and invoice {inv.ref} name order {inv.extra['order']}", "Same customer, same amount"]
            self.do(leg, "cancelled_by_credit_note", [(inv.id, None), (note.id, None)], [], why=why, pivot=inv.id)

    def _left_over(self, leg: Leg, rest: list[Item]) -> None:
        by_amount: dict[tuple[str, Decimal], list[Item]] = defaultdict(list)
        for i in self.docs:
            if self.free(leg, i.id):
                by_amount[i.currency, leg.rem[i.id]].append(i)
        for b in rest:
            if not self.free(leg, b.id) or b.id in leg.asks:
                continue
            mine = self.maybe_mine(leg, b)
            if mine and (b.amount > 0 or self.owner(b) is not None):  # money out to a name that is only alike: a supplier's
                self.ask(leg, b.id, "on_account", *self._on_account(leg, b, mine))
            elif docs := [i for i in by_amount[b.currency, b.amount] if i.day <= b.day]:
                cands = [
                    Candidate("exact", ((i.id, None),), ((b.id, None),), (), ("Same amount", f"Invoice {i.ref} of {i.party}"))
                    for i in docs[:6]
                ]
                text = "Only the amount points to an invoice; the payer is not its customer."
                self.ask(leg, b.id, "amount_only", text, cands)

    @staticmethod
    def _on_account(leg: Leg, b: Item, mine: list[Item]) -> tuple[str, list[Candidate]]:
        cands = []
        for i in sorted(mine, key=lambda i: i.extra["due"])[:6]:
            if i.currency != b.currency:
                note = f"Invoice {i.ref} in full, the rest is the rate"
                if abs(leg.remb[i.id] - b.base) <= abs(b.base) / 10:
                    cands.append(Candidate("currency", ((i.id, None),), ((b.id, None),), (), (note,)))
            elif ZERO < b.amount < leg.rem[i.id]:
                cands.append(Candidate("partial", ((i.id, b.amount),), ((b.id, None),), (), (f"Part of invoice {i.ref}",)))
        who = (
            f"{b.party} paid {money(b.amount, b.currency)}"
            if b.amount > 0
            else f"{money(-b.amount, b.currency)} went to {b.party}"
        )
        return f"{who}; no number, and no open invoices add up to it.", cands


_TRANSFER = re.compile(r"\b(TRANSFER|GIROCONTO|UEBERTRAG|ÜBERTRAG|UMBUCHUNG|VIREMENT|OWN ACCOUNT|ПЕРЕКАЗ)", re.I)


class Engine(SalesPass, PayoutsPass, BankAds, BankInvoices):
    def run(self) -> Result:
        self.apply_decisions()
        self.run_sales()
        self.run_payouts()
        self.run_cash()
        for (name, item), d in self.undone.items():  # nothing else asked about it
            if self.free(self.legs[name], item):
                text = f"A person undid a match of this line ({d.reason or 'no reason given'}). What is it?"
                self.ask(self.legs[name], item, "undone", text, [])
        for leg in self.legs.values():
            for pivot in [p for p in leg.asks if not leg.open(p)]:
                del leg.asks[pivot]  # answered by a later pass
        proofs = {name: prove(leg) for name, leg in self.legs.items()}
        res = Result(self.w, self.legs, proofs, self.stale)
        if not res.ties:  # unreachable unless the code is wrong: never show numbers that do not tie
            raise TieError("; ".join(f"{n}: difference {p.difference}, leak {p.leak}" for n, p in proofs.items() if not p.ties))
        return res

    def run_cash(self) -> None:
        leg = self.legs[CASH]
        self.seen_sums = {}
        lines = sorted((b for b in leg.right.values() if self.free(leg, b.id)), key=lambda b: (b.day, b.id))
        invoices = [i for i in leg.left.values() if i.kind in ("invoice", "credit_note")]
        refs, customers = References(i.ref for i in invoices), Parties(i.party for i in invoices)
        self._find_twins(leg, refs)
        owned: dict[tuple[str, str], list[Item]] = defaultdict(list)
        rest = []
        for b in lines:
            hay = f"{b.party} {b.text}".upper()
            owner = next((("processor", n) for n, w in self.s.processors.items() if names(hay, w)), None)
            owner = owner or next((("platform", n) for n, w in self.s.platforms.items() if names(hay, w)), None)
            if owner and refs.find(b.text) and customers.exact(b.party):
                owner = None  # a customer with a processor's name in his own, and an invoice number
            if owner:
                owned[owner].append(b)
            elif not self._bank_fee(leg, b):
                rest.append(b)
        for name in self.s.processors:
            self.bank_payouts(leg, name, owned["processor", name])
        for name in self.s.platforms:
            self.bank_ads(leg, name, owned["platform", name])
        self.bank_invoices(leg, rest)
        self._ask_doubled(leg)

    def _find_twins(self, leg: Leg, refs: References) -> None:
        """Rows of one account and day with one amount and payer: equal in every field; or, without the bank's own
        number, with another text, as a pending line has when it is booked."""
        groups: dict[tuple[object, ...], list[Item]] = defaultdict(list)
        for b in leg.right.values():
            groups[b.sender, b.day, b.currency, b.amount, compact(b.party)].append(b)
        self.doubled: list[list[Item]] = []
        for bs in groups.values():
            if len(bs) < 2:
                continue
            bare = [b for b in bs if b.key.startswith("h:")]
            numbers = [tuple(refs.find(b.text)) for b in bare]
            apart = all(numbers) and len(set(numbers)) == len(bare)  # each names a document of its own
            if len(bare) > 1 and len({compact(b.text) for b in bare}) > 1 and not apart:
                self.doubled.append(bare)
                self.twins.update(b.id for b in bare)
            by_text: dict[str, list[Item]] = defaultdict(list)
            for b in bs:
                by_text[compact(b.text)].append(b)
            self.twins.update(b.id for same in by_text.values() if len(same) > 1 for b in same)

    def _ask_doubled(self, leg: Leg) -> None:
        for bs in self.doubled:
            for b in bs:
                if not self.free(leg, b.id):
                    continue
                have = leg.asks.pop(b.id, None)
                part = (comp("double_row", b, -b.amount),)
                about = tuple(x.id for x in bs if x is not b)
                once = Candidate("double_row", (), ((b.id, None),), part, ("The same movement, exported twice",), about)
                text = "Account, day, amount and payer twice, without the bank's number, with another text: one movement or two?"
                self.ask(leg, b.id, "maybe_one_movement", text, [*(have.candidates if have else ()), once])

    def _bank_fee(self, leg: Leg, b: Item) -> bool:
        """The bank's own fee: its words, a small debit, and nobody else named as the other side."""
        if b.amount >= 0 or abs(b.base) > FEE_LIMIT:
            return False
        texts = (b.text.upper(), b.party.upper())
        word = next((w for w in self.s.bank_fee_words if any(_fee_word(w, t) for t in texts)), None)
        if word is None or not (b.party == "" or _BANK.search(b.party) or _fee_word(word, b.party.upper())):
            return False
        why = [f"The bank's text says {word!r}", "A small debit, and no other party named"]
        return self.do(leg, "bank_fee", [], [(b.id, None)], [comp("bank_fee", b, -b.amount)], why) is not None


_BANK = re.compile(r"BANK\b|\bBANKHAUS\b|\b(BANCA|BANQUE|BANCO|POSTE)\b|SPARKASSE|БАНК", re.I)


def _fee_word(word: str, text: str) -> bool:
    """At the start of a word, or as the end of a compound (KONTOGEBUEHR), and not 'fee-free'."""
    rest = r"(?!\W*(FREE|WAIVED|REFUND))"
    head = r"(?<![A-Z0-9])" if len(word) < 6 or " " in word else ""
    return bool(re.search(rf"{head}{re.escape(word)}{rest}", text))


def reconcile(world: World, decisions: Sequence[Decision] = ()) -> Result:
    return Engine(world, decisions).run()
