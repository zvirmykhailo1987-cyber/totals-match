# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""What the pages show: rows for lists and geometry for charts. No page computes an amount of its own."""

from __future__ import annotations

import csv
import io
import math
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import wraps
from typing import Any, Concatenate

from totalsmatch.alerts import Alert
from totalsmatch.audit import Entry
from totalsmatch.ledger import CASH, COMPONENTS, CONFIRMED, LEGS, SALES, Ask, Item, Match
from totalsmatch.money import ZERO, q, show, total
from totalsmatch.service import Books, Step, describe
from totalsmatch.sources import decode

LEG_NAME = {"sales": "Sales", "payouts": "Payouts", "cash": "Bank"}
LEG_SAYS = {
    "sales": "Orders and refunds in the shop against what the payment processor took",
    "payouts": "What the payment processor took against what it paid out, after its fees",
    "cash": "Payouts, invoices and ad bills against the bank statement",
}
LEG_HEAD = {
    "sales": "Shop and payment processor",
    "payouts": "Payment processor and its payouts",
    "cash": "Documents and the bank",
}
# what stands on each side of a match, in the words a person uses for it
SIDES = {
    "sales": ("In the shop", "At the payment processor"),
    "payouts": ("Taken by the payment processor", "Paid out by it"),
    "cash": ("Documents", "On the bank statement"),
}
KIND_NAME = {
    "exact": "Exact",
    "no_reference": "Without a number",
    "currency": "Other currency",
    "grouped": "Grouped",
    "split": "Split",
    "partial": "Part payment",
    "fee": "Bank charge deducted",
    "discount": "Early discount",
    "invoiced": "Invoiced order",
    "cancelled": "Cancelled order",
    "refund": "Refund",
    "chargeback": "Chargeback",
    "chargeback_reversal": "Chargeback won back",
    "duplicate": "Duplicate",
    "duplicate_refund": "Duplicate returned",
    "payout": "Payout of its lines",
    "late_line": "Payout with a late line",
    "bank_fee": "Bank's own fee",
    "ad_difference": "Ad bill with a difference",
    "processor_difference": "Payout with a difference",
    "order_edited": "Edited order",
    "unrecorded_refund": "Unrecorded refund",
    "overpayment": "Overpaid",
    "write_off": "Short, written off",
    "instalments": "Paid in instalments",
    "reversed": "Taken back",
    "own_transfer": "Between own accounts",
    "cancelled_by_credit_note": "Cancelled by credit note",
    "run_of_lines": "Payout of lines in a row",
    "fee_adjustment": "Processor adjustment",
    "document_only": "Document of a paid order",
    "double_row": "One movement, exported twice",
}
REASON_NAME = {
    "several_orders": "More than one order fits",
    "amount_only": "Only the amount fits",
    "amount_differs": "Amounts differ",
    "second_order": "Second order or paid twice",
    "paid_already": "Already paid",
    "group_differs": "Group does not add up",
    "refund_not_in_shop": "Refund not in the shop",
    "chargeback_unknown": "Chargeback of nothing known",
    "payout_without_lines": "Payout without lines",
    "payout_does_not_add_up": "Payout does not add up",
    "lines_fill_twice": "Two lines fill the gap",
    "equal_payouts": "Equal payouts",
    "several_explanations": "Several explanations",
    "payout_unknown": "Unknown payout",
    "ad_bill_differs": "Ad bill differs",
    "several_customers": "More than one customer",
    "unknown_number": "Unknown document number",
    "two_payments_one_invoice": "Two payments, one invoice",
    "on_account": "Payment on account",
    "wrong_number": "Number and amount disagree",
    "short_payment": "Short, not said why",
    "late_discount": "Discount taken late",
    "overpaid": "Paid too much",
    "undone": "Undone by a person",
    "identical_rows": "Two equal rows",
    "maybe_transfer": "Transfer between own accounts?",
    "name_only_like": "Name only like a customer's",
    "discount_not_said": "Discount not said",
    "maybe_taken_back": "Maybe taken back",
    "maybe_one_movement": "One movement or two",
    "does_not_tie": "Does not add up",
    "other_customer": "Another customer's number",
    "unknown_payer": "Payer not known",
    "search_incomplete": "Too many open documents",
    "round_sum": "Round sum",
    "amount_only_near": "Amount differs by a charge or a rate",
    "ad_bill_late": "Ad debit comes late",
    "cancelled_but_charged": "Cancelled, but charged",
    "equal_refunds": "Two equal refunds",
    "order_contradicted": "Order number contradicted",
    "paid_order_invoiced": "Invoice of a paid order",
    "invoiced_twice": "Invoiced twice",
}
# What the program lacks to decide alone, where the short name of a reason leaves a person guessing.
REASON_LACKS = {
    "amount_only_near": "Why the sums differ is the program's guess: the line itself does not say it. "
    "The program does not match on a guess, so it asks you.",
    "amount_only": "Only the amount is the same. The program matches by itself when two things agree, "
    "for example the amount and a document number; here it has one, so it asks you.",
}
BANDS = (
    ("not due yet", -10_000, -1),
    ("0–7 days", 0, 7),
    ("8–30 days", 8, 30),
    ("31–60 days", 31, 60),
    ("over 60 days", 61, 100_000),
)


def per_state[T, **P](fn: Callable[Concatenate[Books, P], T]) -> Callable[Concatenate[Books, P], T]:
    """Computed once per state of the books; the pages only read it."""

    @wraps(fn)
    def inner(b: Books, /, *args: P.args, **kw: P.kwargs) -> T:
        out: T = b.once((fn.__name__, args, tuple(sorted(kw.items()))), lambda: fn(b, *args, **kw))
        return out

    return inner


@dataclass(frozen=True)
class MatchRow:
    m: Match
    day: date
    title: str
    base: Decimal
    diff: Decimal


@per_state
def match_rows(b: Books, leg: str = "", kind: str = "", status: str = "", q_: str = "") -> list[MatchRow]:
    out = []
    needle = q_.lower().strip()
    for m in b.result.matches:
        if (leg and m.leg != leg) or (kind and m.kind != kind) or (status and m.status != status):
            continue
        lg = b.result.legs[m.leg]
        items = [lg.items[i] for i in m.items]
        if needle and not any(needle in f"{i.key} {i.ref} {i.party} {i.text}".lower() for i in items) and needle != m.key:
            continue
        left = [lg.items[a.item] for a in m.left]
        head = left or [lg.items[a.item] for a in m.right]
        title = describe(head[0]) + (f" and {len(head) - 1} more" if len(head) > 1 else "")
        out.append(MatchRow(m, max(i.day for i in items), title, m.base, total(c.base for c in m.components)))
    out.sort(key=lambda r: (r.day, r.m.key), reverse=True)
    return out


@per_state
def ask_rows(b: Books, leg: str = "", reason: str = "", q_: str = "") -> list[tuple[Ask, Item, Decimal]]:
    out = []
    needle = q_.lower().strip()
    for a in b.result.asks:
        lg = b.result.legs[a.leg]
        i = lg.items[a.pivot]
        if (leg and a.leg != leg) or (reason and a.reason != reason):
            continue
        if needle and needle not in f"{i.key} {i.ref} {i.party} {i.text} {a.question}".lower():
            continue
        out.append((a, i, lg.remb[a.pivot]))
    out.sort(key=lambda x: (-abs(x[2]), x[0].key))
    return out


def best_first(b: Books, a: Ask) -> list[Any]:
    """The offered answers in the order a person reads them. The rules decide which answers there are; this only
    puts first the answer that takes the documents whole and leaves exactly a charge the shop's bank is known to
    deduct (the list in the settings). The others keep the order the rules gave them."""
    known = {abs(x) for x in b.settings.incoming_charges}

    def closes(c: Any) -> bool:
        whole = all(x is None for _, x in (*c.left, *c.right))
        (k,) = c.components if len(c.components) == 1 else (None,)
        return whole and k is not None and k.kind == "bank_charge" and abs(k.amount if k.amount else k.base) in known

    return sorted(a.candidates, key=lambda c: not closes(c))


def same_name_open(b: Books, a: Ask) -> list[DocRow]:
    """Open documents under the name on the line that no offered answer uses: where the money may belong when
    the number on the line is a slip."""
    used = {i for c in a.candidates for i, _ in (*c.left, *c.right)} | {i for c in a.candidates for i in c.about}
    return [r for r in doc_rows(b, a.leg, a.pivot)[0] if r.same_name and not r.cannot and r.item.id not in used]


_READ_AS = re.compile(r"^column '(.*)' read as '(.*)'$")
_IGNORED = re.compile(r"^unknown column '(.*)' ignored$")


def plain_reason(reason: str, events: Sequence[str] = ()) -> str:
    """Why a row of a file could not be read, in words for the person who has to correct the file. ``events``:
    what the reading noticed about the file's columns, so that a column is called as the person's file calls it."""
    low = reason.lower()
    said = reason.partition(":")[2].strip().strip("'\"") or reason.rpartition(" ")[2].strip("'\"")
    theirs = {m[2]: m[1] for m in map(_READ_AS.match, events) if m}
    if low.startswith("not an amount"):
        return f"“{said}” where an amount should be"
    if low.startswith("unsupported currency"):
        return f"“{said}” is not a currency the program knows"
    if "out of range for month" in low or "month must be" in low or "invalid isoformat" in low or "does not match format" in low:
        return "a date that does not exist"
    if low.endswith(" is empty") and reason.startswith("'"):
        name = reason.split("'")[1]
        return f"the cell under “{theirs.get(name, name)}” is empty"
    if low.startswith("required column missing"):
        return f"the file has no column named {said}: name the columns as in the sample file"
    if m := _READ_AS.match(reason):
        return f"the column “{m[1]}” is understood"
    if m := _IGNORED.match(reason):
        return f"the column “{m[1]}” is not used"
    return reason


_DATES = re.compile(r"^column '(.*)': (the column mixes|cannot tell day/month)")
_DAY_MONTH = re.compile(r"^(\d{1,2})([./-])(\d{1,2})\2(\d{4})$")


def which_rows(reason: str, data: bytes) -> str:
    """A file refused whole because its dates do not say how they are written: the same refusal with the rows at
    fault named by their number and as they stand in the file. The refusal itself is the reader's; this only looks
    the rows up for the person who has to correct them. Any other reason comes back as it is."""
    m = _DATES.match(reason)
    if not m:
        return reason
    col = m[1]
    try:
        text = decode(data)
        delim = max(",;\t|", key=text.split("\n", 1)[0].count)
        cells = [(n, str(r.get(col) or "").strip()) for n, r in enumerate(csv.DictReader(io.StringIO(text), delimiter=delim), 1)]
    except (ValueError, csv.Error):
        return reason
    iso = [(n, v) for n, v in cells if re.match(r"^\d{4}-\d{2}-\d{2}", v)]
    dm = [(n, v, int(x[1]), int(x[3])) for n, v in cells if (x := _DAY_MONTH.match(v.split(" ")[0]))]
    whole = "Nothing of the file is taken until its dates read one way: correct it and add the file again"
    if neither := [(n, v) for n, v, a, b in dm if a > 12 and b > 12]:
        rows = ", ".join(f"row {n} has “{v}”" for n, v in neither[:3]) + (f" and {len(neither) - 3} more" if neither[3:] else "")
        return f"{rows} in the column “{col}”: that is not a date, whichever number is the month. {whole}"
    day_first, month_first = [x for x in dm if x[2] > 12], [x for x in dm if x[3] > 12]
    if day_first and month_first:
        (n, v, *_), (k, w, *_) = day_first[0], month_first[0]
        return f"row {n} writes the day first (“{v}”) and row {k} the month first (“{w}”) in the column “{col}”. {whole}"
    if iso and dm:
        (n, v), (k, w, *_) = iso[0], dm[0]
        return f"row {n} writes “{v}” and row {k} writes “{w}” in the column “{col}”: two ways to write a date. {whole}"
    if dm:
        n, v, a, b = dm[0]
        return (
            f"the dates in the column “{col}” can be read two ways: “{v}” in row {n} is day {a} of month {b} or day {b} "
            f"of month {a}. Write them year first, as 2026-07-06, and add the file again"
        )
    return reason


_FORMS = "ltd limited llc llp plc inc corp co gmbh ag kg ug ohg sas sarl sa srl spa bv nv ab oy as aps sl slu sro kft doo"
LEGAL_FORMS = frozenset(_FORMS.split())


_DOTTED = re.compile(r"^(?:[^\W\d_]\.)+[^\W\d_]?$")  # S.r.l., B.V., S.p.A
_SPELT = {"limited": "ltd", "incorporated": "inc", "corporation": "corp", "company": "co"}


def _words(name: str) -> list[str]:
    """The words of a name, with one spelling for each legal form: Limited is Ltd and S.r.l. is Srl. Two different
    forms stay two different words."""
    joined = " ".join(w.replace(".", "") if _DOTTED.match(w) else w for w in name.lower().split())
    return [_SPELT.get(w, w) for w in "".join(ch if ch.isalnum() else " " for ch in joined).split()]


def _bare(name: str) -> list[str]:
    """A name without its legal form, as a bank often writes it."""
    return [w for w in _words(name) if w not in LEGAL_FORMS] or _words(name)


def same_party(a: str, b: str) -> bool:
    """Two names that may be one party as people and banks write them: case, punctuation and the legal form do not
    count. Whether they are one party is for ``name_doubts`` to say: two customers may differ in the form alone."""
    return bool(a.strip()) and _bare(a) == _bare(b)


@per_state
def customers(b: Books, leg: str) -> dict[tuple[str, ...], dict[tuple[str, ...], str]]:
    """The parties the documents of a leg are made out to, as the data names them: for each name without its legal
    form, every full name that carries it. Two entries under one name are two customers who differ in the form."""
    out: dict[tuple[str, ...], dict[tuple[str, ...], str]] = defaultdict(dict)
    for i in b.result.legs[leg].left.values():
        for name in (i.party, i.customer):
            if name.strip():
                out[tuple(_bare(name))].setdefault(tuple(_words(name)), name.strip())
    return dict(out)


def name_verdict(said: str, owner: str, namesakes: int) -> str:
    """Whether the name a bank line says may stand for the customer a document belongs to. The files carry no
    customer number, tax number or account of the payer, so the name is all there is; it is read strictly:
    ``""`` the same customer (the same words, or the line lacks only the legal form and no second customer carries
    the name); ``"other"`` another name; ``"form"`` the same name under another legal form, which is never the same
    customer; ``"which"`` one of the two gives no legal form and ``namesakes`` customers carry the name."""
    a, o = _words(said), _words(owner)
    if not a or not o or a == o:
        return ""
    if _bare(said) != _bare(owner):
        return "other"
    mine, theirs = (sorted(w for w in x if w in LEGAL_FORMS) for x in (a, o))
    if mine and theirs:
        return "form" if mine != theirs else ""
    return "which" if namesakes > 1 else ""


def _open_of(lg: Any, line: Item, key: tuple[str, ...]) -> str:
    """What a customer has open, for a person to check against a payment: how many documents and the nearest one."""
    mine = [i for i in lg.left.values() if lg.open(i.id) and i.currency == line.currency and tuple(_words(i.party)) == key]
    if not mine:
        return "nothing open"
    near = min(mine, key=lambda i: (abs(abs(lg.rem[i.id]) - abs(lg.rem[line.id])), i.id))
    return f"{len(mine)} open, the nearest {describe(near)} with {show(abs(lg.rem[near.id]), near.currency)}"


def name_doubts(b: Books, leg: str, pivot: str, picked: Sequence[str]) -> list[str]:
    """What does not fit between the name on a line and the documents a person picked for it, said before the match
    is recorded; it forbids nothing. The name is compared with the customers in the data (``name_verdict``). Where
    more than one customer carries the name, all of them are shown with something to check against the payment:
    how many documents each has open and the one nearest to the line in amount."""
    lg = b.result.legs[leg]
    known = customers(b, leg)
    out = []
    for d in picked:
        line, doc = (lg.items[pivot], lg.items[d]) if d in lg.left else (lg.items[d], lg.items[pivot])
        said, owners = line.party.strip(), [x.strip() for x in (doc.party, doc.customer) if x.strip()]
        sakes = {o: known.get(tuple(_bare(o)), {}) for o in owners}
        found = {o: name_verdict(said, o, len(sakes[o])) for o in owners}
        if not said or not owners or "" in found.values():
            continue
        owner = next((o for o in owners if found[o] != "other"), owners[0])
        if found[owner] == "other":
            out.append(f"The names differ: {describe(doc)} is for {owner}, the line says {said}.")
            continue
        only = "" if any(w in LEGAL_FORMS for w in _words(said)) else "only "
        text = f"The line says {only}{said}; {describe(doc)} belongs to {owner}."
        if len(sakes[owner]) > 1:
            bare = " ".join(w for w in owner.split() if any(x not in LEGAL_FORMS for x in _words(w)))
            all_ = sorted(sakes[owner].items(), key=lambda x: x[1])
            each = "; ".join(f"{name} ({_open_of(lg, line, key)})" for key, name in all_)
            exact = sakes[owner].get(tuple(_words(said)))
            whose = f"The name on the line is that of {exact}" if exact else "The program cannot tell which of them paid"
            text += (
                f" There are {len(sakes[owner])} customers named {bare}: {each}. {whose}:"
                " check the invoice number or the amount against the payment."
            )
        elif found[owner] == "form":
            text += " Another legal form is another company."
        out.append(text)
    return out


def says(b: Books, a: Ask) -> dict[str, Any] | None:
    """What the overview says about a question, with its numbers: the documents of the first offered answer with
    their amounts as they are in the data, the line, and what lies between the two to the cent. The sentence says
    "adds up" only when the difference is one charge the shop's bank is known to deduct."""
    lg = b.result.legs[a.leg]
    line = lg.items[a.pivot]
    first = best_first(b, a)
    if not first:
        return None
    c = first[0]
    ids = [i for i, _ in (c.right if any(i == a.pivot for i, _ in c.left) else c.left) if i != a.pivot]
    named = [lg.items[i] for i in c.about if i in lg.items and i != a.pivot]
    docs = [lg.items[i] for i in ids]
    cur = line.currency
    of_line = abs(lg.rem[line.id])
    out: dict[str, Any] = {"docs": docs, "named": named, "line": of_line, "currency": cur, "mode": "", "diff": None, "parts": []}
    name = REASON_NAME.get(a.reason, a.reason)
    if not docs or any(d.currency != cur for d in docs):
        if not docs and named:
            what = ", ".join(f"{describe(d)}, {show(abs(d.amount), d.currency)}" for d in named[:2])
            out["text"] = f"{name}. The line names {what}; this line is {show(of_line, cur)}."
        elif not docs:
            out["text"] = f"{name}. No open document stands against this line of {show(of_line, cur)}."
        else:
            what = ", ".join(f"{describe(d)}, {show(abs(d.amount), d.currency)}" for d in docs[:2])
            out["text"] = f"{name}. The nearest: {what}; this line is {show(of_line, cur)}."
        return out
    total_, open_ = sum((abs(d.amount) for d in docs), ZERO), sum((abs(lg.rem[d.id]) for d in docs), ZERO)
    diff = open_ - of_line
    what = ", ".join(describe(d) for d in docs[:2]) + (f" and {len(docs) - 2} more" if len(docs) > 2 else "")
    verb = "is" if len(docs) == 1 else "come to"
    still = f", {show(open_, cur)} of it still open" if open_ != total_ else ""
    head = f"{what} {verb} {show(total_, cur)}{still}; this line is {show(of_line, cur)}"
    known = {abs(x) for x in b.settings.incoming_charges}
    (k,) = c.components if len(c.components) == 1 else (None,)
    out.update(total=total_, open=open_, diff=diff)
    if k is not None and k.kind == "bank_charge" and diff > 0 and diff in known and abs(k.amount if k.amount else k.base) == diff:
        out["mode"] = "charge"
        out["lead"] = "It adds up after a bank charge:"
        out["text"] = (
            f"{what} {show(open_, cur)} − {show(diff, cur)} bank charge = {show(of_line, cur)}, this line. "
            "The bank line does not mention a charge, so the program asks you."
        )
        return out
    parts = [(COMPONENTS.get(x.kind, x.kind).lower(), abs(x.amount if x.amount else x.base)) for x in c.components]
    if len(parts) > 1 and all(x.currency == cur for x in c.components) and sum((v for _, v in parts), ZERO) == abs(diff):
        out["parts"] = parts
    told = (
        " The offered answer splits it: " + ", ".join(f"{n} {show(v, cur)}" for n, v in out["parts"]) + "."
        if out["parts"]
        else ""
    )
    if diff == 0:
        out["mode"], out["text"] = "equal", f"{head}: the sums are equal. {name}."
    elif diff > 0:
        out["mode"] = "short"
        tail = "" if a.reason == "short_payment" else f" {name}."
        out["text"] = f"{head}: {show(diff, cur)} short{', not said why' if not tail else ''}.{tail}{told}"
    else:
        out["mode"], out["text"] = (
            "over",
            f"{head}: {show(-diff, cur)} more than {'it' if len(docs) == 1 else 'they'}. {name}.{told}",
        )
    return out


def verdict(b: Books, a: Ask) -> dict[str, Any]:
    """One reading of a question for its page: the heading, the one sentence under the line and the offered answers,
    first the answer the sentence speaks of. All three come from here, so they cannot say different things: when
    the sentence says the sums add up after a charge, the heading says so too and not "short"."""
    s = says(b, a)
    told = s is not None and bool(s["docs"] or s["named"])
    charge = told and s is not None and s["mode"] == "charge"
    lacks = "" if charge else REASON_LACKS.get(a.reason, "")
    return {
        "title": "Adds up after a bank charge" if charge else REASON_NAME.get(a.reason, a.reason),
        "lead": s.get("lead", "") if told and s else "",
        "text": (s["text"] if told and s else a.question) + (f" {lacks}" if lacks else ""),
        "mode": s["mode"] if told and s else "",
        "answers": best_first(b, a),
    }


def ask_count(b: Books) -> int:
    """How many questions wait: the one number the menu, the overview and the list of questions all show."""
    return len(b.result.asks)


PORTION = 10  # questions a person is offered at a time; the queue itself has no portions


def portion(b: Books, ahead: int = 0) -> dict[str, int]:
    """Where a person stands in the questions, ten at a time. Two counters only: the answers of people that stand
    (the history; one taken back counts no more) and the questions that wait (the number the list shows).
    `ahead` is how many waiting questions come before the one on the page."""
    left = ask_count(b)
    answered = 0 if b.log_problem else sum(d.action in ("choose", "leave") for d in b.log.live().values())
    done = answered % PORTION
    size = min(PORTION, done + left)
    return {
        "answered": answered,
        "done": done,
        "size": size,
        "here": done + ahead + 1,
        "left_here": size - done,
        "left": left,
    }


@per_state
def question_split(b: Books) -> dict[str, Any]:
    """The questions by what they are about: bank lines (part of the bank's sum) and everything else (not part of it)."""
    names = {"charge": "card payments", "refund": "refunds", "chargeback": "chargebacks", "payout": "payouts"}
    bank_n, bank_sum, other_sum = 0, ZERO, ZERO
    kinds: dict[str, int] = defaultdict(int)
    for a in b.result.asks:
        lg = b.result.legs[a.leg]
        v = abs(lg.remb[a.pivot])
        if a.leg == CASH and a.pivot in lg.right:
            bank_n, bank_sum = bank_n + 1, bank_sum + v
        else:
            other_sum += v
            kinds[names.get(lg.items[a.pivot].kind, "other documents")] += 1
    what = [k for k, _ in sorted(kinds.items(), key=lambda x: -x[1])]
    cash = b.result.legs[CASH]
    closed = [i for i in cash.right if not cash.open(i)]
    yours = sum(any(m.status == CONFIRMED for m in cash.by_item.get(i, [])) for i in closed)
    return {
        "lines": len(cash.right),  # what the program has done already, in the unit of the bank statement
        "alone": len(closed) - yours,
        "yours": yours,
        "n": ask_count(b),
        "cash_n": len(ask_rows(b, CASH)),  # what the list shows when it is opened for the bank
        "bank_n": bank_n,
        "bank_sum": bank_sum,
        "other_n": sum(kinds.values()),
        "other_sum": other_sum,
        "other_what": ", ".join(what[:-1]) + (" and " if len(what) > 1 else "") + what[-1] if what else "",
    }


def unread(b: Books) -> dict[str, Any]:
    """Rows and files that are in no sum, said so that a person knows who dropped them and why."""
    rows = [(x["origin"], w) for x in b.outside["rejected"] for w in x["what"]]
    refused, no_rate = [x["origin"] for x in b.outside["refused"]], len(b.world.excluded)

    def some(n: int, one: str, many: str) -> list[str]:
        return [f"{n} {one if n == 1 else many}"] if n else []

    says = [
        *some(len(rows), "row that could not be read", "rows that could not be read"),
        *some(len(refused), "file refused whole", "files refused whole"),
        *some(no_rate, "amount in a currency without a rate", "amounts in a currency without a rate"),
    ]
    return {
        "rows": len(rows),
        "files": sorted({o for o, _ in rows}),
        "reasons": list(dict.fromkeys(w["reason"] for _, w in rows))[:3],
        "plain": list(dict.fromkeys(plain_reason(w["reason"]) for _, w in rows))[:3],
        "refused": refused,
        "says": ", ".join(says),
        "n": len(rows) + len(refused) + no_rate,
    }


def _hay(i: Item, rem: Decimal) -> str:
    """Everything a person may type to find a document: number, name, text, day and amount as they are written."""
    amounts = {f"{abs(v):.2f}" for v in (i.amount, rem)}
    amounts |= {a.replace(".", ",") for a in amounts}
    days = (i.day.isoformat(), f"{i.day:%d.%m.%Y}", f"{i.day.day} {i.day:%b %Y}", f"{i.day:%d/%m/%Y}")
    return " ".join([describe(i), i.key, i.ref, i.party, i.customer, i.text, i.sender, *days, *sorted(amounts)]).lower()


@dataclass(frozen=True)
class DocRow:
    item: Item
    rem: Decimal
    asked: bool  # it is itself in question
    same_name: bool
    cannot: str = ""  # why it cannot be picked for this line; such a document shows only when it is searched for
    held: str = ""  # the key of the match that took it in full, for a link to that match


def _held(b: Books, leg: str, i: Item) -> tuple[str, str]:
    """A document matched in full: with what, in words, and the key of the match that holds it."""
    lg = b.result.legs[leg]
    m = next((m for m in reversed(lg.by_item.get(i.id, [])) if m.status != "undone"), None)
    if m is None:
        return "it is closed", ""
    others = [describe(lg.items[x]) for x in m.items if x != i.id]
    if not others:
        return "it is closed", m.key
    more = f" and {len(others) - 1} more" if len(others) > 1 else ""
    return f"it is already matched with {others[0]}{more}", m.key


def doc_rows(b: Books, leg: str, pivot: str, q_: str = "", picked: tuple[str, ...] = ()) -> tuple[list[DocRow], int]:
    """Open documents on the other side of a line, for a person who looks for the right one: those of the same
    name first, then by how near the amount is. With a search text: only what holds every word of it. The plain
    list leaves out what is unlikely for this line (money going the other way under another name) and what cannot
    be matched by hand at all (another currency); a search still finds both, the second with the reason said."""
    lg = b.result.legs[leg]
    line = lg.items[pivot]
    pool = lg.right if pivot in lg.left else lg.left
    words = q_.lower().split()
    mine = lg.rem[pivot]
    want = abs(mine)
    name = line.party.lower().strip()
    out = []
    for i in pool.values():
        if i.id in picked or i.id == pivot:
            continue
        same = bool(name) and name in (i.party.lower().strip(), i.customer.lower().strip())
        if not lg.open(i.id):  # taken in full: a search still finds it and says what holds it
            if words and all(w in _hay(i, lg.rem[i.id]) for w in words):
                cannot, held = _held(b, leg, i)
                out.append(DocRow(i, lg.rem[i.id], False, same, cannot, held))
            continue
        cannot = "" if i.currency == line.currency else f"it is in {i.currency}, the line is in {line.currency}"
        if words:
            hay = _hay(i, lg.rem[i.id])
            if not all(w in hay for w in words):
                continue
        elif cannot or ((lg.rem[i.id] > 0) != (mine > 0) and not same):
            continue
        out.append(DocRow(i, lg.rem[i.id], i.id in lg.asks, same, cannot))
    out.sort(key=lambda r: (bool(r.cannot), not r.same_name, abs(abs(r.rem) - want), r.item.id))
    return out[:25], len(out)


@dataclass(frozen=True)
class OpenRow:
    leg: str
    side: str
    item: Item
    rem: Decimal
    base: Decimal
    age: int
    band: str
    why: str = ""  # what the person said who left it open
    who: str = ""


@per_state
def open_rows(b: Books, leg: str = "", kind: str = "") -> list[OpenRow]:
    out = []
    as_of = b.world.as_of
    parked = b.parked()
    for name in LEGS:
        lg = b.result.legs[name]
        if leg and leg != name:
            continue
        for side in ("left", "right"):
            if name == "payouts" and side == "right":
                continue
            for i in b.result.open_items(name, side):
                if kind and i.kind != kind:
                    continue
                if name == SALES and side == "right" and i.kind in ("invoice", "credit_note"):
                    continue  # the same document is open on the bank side
                due = i.extra.get("due", i.day) if i.kind == "invoice" else i.day
                age = (as_of - due).days
                band = next(n for n, lo, hi in BANDS if lo <= age <= hi)
                _, who, why = parked.get((name, i.id), (0, "", ""))
                out.append(OpenRow(name, side, i, lg.rem[i.id], lg.remb[i.id], age, band, why, who))
    out.sort(key=lambda r: (-abs(r.base), r.item.id))
    return out


def age_bands(rows: list[OpenRow]) -> list[dict[str, Any]]:
    out = []
    top = max((total(abs(r.base) for r in rows if r.band == n) for n, _, _ in BANDS), default=ZERO)
    for name, _, _ in BANDS:
        mine = [r for r in rows if r.band == name]
        amount = total(abs(r.base) for r in mine)
        out.append({"name": name, "n": len(mine), "amount": amount, "w": pct_of(amount, top)})
    return out


def pct_of(a: Decimal, b: Decimal) -> str:
    """A width for an SVG bar, 0 to 100 as text."""
    return f"{(100 * a / b):.2f}" if b else "0"


def axis(top: Decimal) -> tuple[Decimal, list[Decimal]]:
    """A round top of a scale and its ticks."""
    if top <= 0:
        return Decimal(1), [Decimal(0), Decimal(1)]
    mag = Decimal(10) ** math.floor(math.log10(float(top)))
    step = next(mag * f for f in (Decimal("0.2"), Decimal("0.5"), Decimal(1), Decimal(2)) if top / (mag * f) <= 5)
    n = math.ceil(top / step)
    return step * n, [step * i for i in range(n + 1)]


def waterfall(steps: tuple[Step, ...]) -> dict[str, Any]:
    """Each step as a bar from where the last one ended; totals start at zero."""
    hi, ticks = axis(max((s.amount for s in steps if s.kind == "total"), default=ZERO))
    running = ZERO
    rows = []
    for s in steps:
        start = ZERO if s.kind == "total" else running
        end = s.amount if s.kind == "total" else running + s.amount
        lo, up = sorted((start, end))
        rows.append(
            {
                "label": s.label,
                "note": s.note,
                "amount": s.amount,
                "kind": s.kind if s.kind == "total" else ("up" if s.amount > 0 else "down"),
                "x": f"{100 * lo / hi:.3f}",
                "w": f"{max(Decimal('0.35'), 100 * (up - lo) / hi):.3f}",
            }
        )
        running = end
    return {"rows": rows, "ticks": [{"x": f"{100 * t / hi:.2f}", "v": t} for t in ticks], "top": hi}


@per_state
def weeks(b: Books) -> list[dict[str, Any]]:
    """Per week: orders (not cancelled), refunds and ad spend per platform, in the base currency."""
    acc: dict[date, dict[str, Any]] = defaultdict(
        lambda: {"sales": ZERO, "orders": 0, "refunds": ZERO, "ads": defaultdict(lambda: ZERO)}
    )

    def monday(d: date) -> date:
        return d - timedelta(days=d.weekday())

    for i in b.world.sales_left:
        w = acc[monday(i.day)]
        if i.kind == "order" and i.extra["status"] != "cancelled":
            w["sales"] += i.base
            w["orders"] += 1
        elif i.kind == "shop_refund":
            w["refunds"] -= i.base
    for i in b.world.cash_left:
        if i.kind == "ad_spend":
            acc[monday(i.day)]["ads"][i.sender] -= i.base
    return [{"week": d, **acc[d]} for d in sorted(acc)]


def columns(values: list[tuple[str, list[Decimal], str]], width: int = 960, height: int = 240) -> dict[str, Any]:
    """Grouped columns with a scale. values = (label, one value per series, tooltip)."""
    left, right, top_pad, bottom = 64, 8, 12, 32
    hi, ticks = axis(max((v for _, vs, _ in values for v in vs), default=ZERO))
    plot = height - top_pad - bottom
    slot = (width - left - right) / max(1, len(values))
    bars, labels = [], []
    every = max(1, math.ceil(len(values) / 9))
    for n, (label, vs, tip) in enumerate(values):
        bw = slot * 0.74 / max(1, len(vs))
        for k, v in enumerate(vs):
            h = float(Decimal(plot) * max(v, ZERO) / hi)
            x = left + n * slot + slot * 0.13 + k * bw
            bars.append(
                {
                    "x": f"{x:.1f}",
                    "y": f"{top_pad + plot - h:.1f}",
                    "w": f"{max(1.5, bw - 1):.1f}",
                    "h": f"{h:.1f}",
                    "s": k,
                    "tip": tip,
                }
            )
        if n % every == 0:
            labels.append({"x": f"{left + n * slot + slot / 2:.1f}", "text": label})
    return {
        "w": width,
        "h": height,
        "bars": bars,
        "labels": labels,
        "ticks": [{"y": f"{top_pad + plot - float(Decimal(plot) * t / hi):.1f}", "v": t} for t in ticks],
        "x0": left,
        "x1": width - right,
        "base": top_pad + plot,
    }


@per_state
def channels(b: Books) -> list[dict[str, Any]]:
    acc: dict[str, dict[str, Any]] = defaultdict(lambda: {"orders": 0, "sales": ZERO, "refunds": ZERO, "ads": ZERO})
    of_order: dict[str, str] = {}
    for i in b.world.sales_left:
        if i.kind == "order":
            of_order[i.ref] = i.extra["channel"] or "unknown"
            if i.extra["status"] != "cancelled":
                c = acc[of_order[i.ref]]
                c["orders"] += 1
                c["sales"] += i.base
    for i in b.world.sales_left:
        if i.kind == "shop_refund":
            acc[of_order.get(i.ref, "unknown")]["refunds"] -= i.base
    for i in b.world.cash_left:
        if i.kind == "ad_spend":
            acc[i.sender]["ads"] -= i.base
    out = []
    for name, c in acc.items():
        net = c["sales"] - c["refunds"]
        per = q(net / c["ads"]) if c["ads"] else None
        out.append({"name": name, **c, "left": net - c["ads"], "per_euro": per})
    return sorted(out, key=lambda c: -c["sales"])


@per_state
def fees(b: Books) -> list[dict[str, Any]]:
    """Processor and card region: what it kept, as a share of what it took, against the contract."""
    acc: dict[tuple[str, str], list[Decimal]] = defaultdict(lambda: [ZERO, ZERO, ZERO])
    for t in b.world.payouts_left:
        if t.kind != "charge":
            continue
        row = acc[(t.sender, t.extra["region"] or "unknown")]
        fee = t.extra["fee"] if t.currency == "EUR" else q(t.extra["fee"] * t.base / t.amount)
        row[0] += t.base
        row[1] += fee
        c = b.settings.fees.get(f"{t.sender}/{t.extra['region']}")
        if c:
            agreed = q(t.amount * c.percent + c.fixed, t.currency)
            row[2] += agreed if t.currency == "EUR" else q(agreed * t.base / t.amount)
    out = []
    for (sender, region), (gross, fee, agreed) in sorted(acc.items()):
        out.append({"sender": sender, "region": region, "gross": gross, "fee": fee, "agreed": agreed, "over": fee - agreed})
    return out


@per_state
def kinds(b: Books) -> list[dict[str, Any]]:
    """Matches by kind, for the overview."""
    acc: dict[str, list[Any]] = defaultdict(lambda: [0, 0, ZERO])
    for m in b.result.matches:
        acc[m.kind][0] += 1
        acc[m.kind][1] += m.status == CONFIRMED
        acc[m.kind][2] += abs(m.base)
    rows = [{"kind": k, "n": n, "confirmed": c, "base": v} for k, (n, c, v) in acc.items()]
    return sorted(rows, key=lambda r: -r["n"])


@per_state
def bank_split(b: Books) -> list[dict[str, Any]]:
    """Every euro that moved at the bank: explained by what, in question, or open. The parts make the whole."""
    lg = b.result.legs[CASH]
    acc: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for m in lg.matches:
        kind = next((lg.items[a.item].kind for a in m.left), "bank_fee" if m.kind == "bank_fee" else "other")
        kind = {"credit_note": "invoice"}.get(kind, kind)
        for a in m.right:
            acc[kind] += abs(a.base)
    asked = total(abs(lg.remb[p]) for p in lg.asks if p in lg.right)
    rest = total(abs(lg.remb[i.id]) for i in b.result.open_items(CASH, "right"))
    whole = total(abs(i.base) for i in lg.right.values())
    names = {
        "payout": "Processor payouts",
        "invoice": "Invoices and credit notes",
        "ad_spend": "Ad platforms",
        "bank_fee": "Bank's own fees",
        "other": "Paid twice",
    }
    rows: list[dict[str, Any]]
    rows = [{"name": names.get(k, k), "amount": v, "cls": "ok"} for k, v in sorted(acc.items(), key=lambda x: -x[1])]
    rows.append({"name": "Waiting for your answer", "amount": asked, "cls": "ask"})
    rows.append({"name": "No document yet: rent, salaries, suppliers, unknown", "amount": rest, "cls": "open"})
    for r in rows:
        r["w"] = pct_of(r["amount"], whole)
    return rows


@dataclass(frozen=True)
class LogRow:
    """One entry of the history, said for a person: what it was about, and whether it still counts."""

    e: Entry
    leg: str
    item: Item | None  # the line it is about, when it is still in the books
    state: str  # in force | taken back | replaced | "" for entries that only record
    can: str  # revoke | unload | "": what a person can still do about it


def log_rows(b: Books) -> list[LogRow]:
    """The log, newest first. Not kept between pages: somebody else may write to it."""
    live = {} if b.log_problem else b.log.live()
    gone = b.taken_back()
    out = []
    for e in reversed(b.log.entries()):
        leg = str(e.payload.get("leg", ""))
        ids = [str(e.payload.get("pivot", "")), *map(str, e.payload.get("items", ()))]
        item = next((it for i in ids if i and (it := b.result.item(i, leg if leg in LEGS else None))), None)
        if e.action in ("choose", "leave", "undo"):
            state = "in force" if e.seq in live else "taken back" if e.seq in gone else "replaced"
            can = "revoke" if e.seq in live else ""
        elif e.action == "upload":
            state = "taken back" if e.seq in gone else "in force"
            can = "" if e.seq in gone else "unload"
        else:
            state = can = ""
        out.append(LogRow(e, leg, item, state, can))
    return out


def alert_by_id(b: Books, alert_id: str) -> Alert | None:
    return next((a for a in b.alerts if a.id == alert_id), None)
