# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Break the code on purpose and check that the tests notice. Writes docs/mutation-results.json.

Coverage says a line ran. This says a test fails when the line is wrong. Each mutation removes one
guarantee from a temporary copy of the project, and the suite runs against that copy (without the tests
that need dbt; mutations of the SQL run the dbt tests instead). A mutation nothing catches is reported as
"survived", not hidden: the fix is a missing test, never deleting the mutation.

    python scripts/mutation_check.py           # all mutations, stops each at the first failing test
    python scripts/mutation_check.py --check   # only verify that every mutation still applies to the code
    python scripts/mutation_check.py --only text
    python scripts/mutation_check.py --python   # or --sql: one half; --again: only what survived or is new
"""

import datetime as dt
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable
SKIP = {
    ".venv",
    ".git",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".coverage",
    "out",
    ".hypothesis",
    "target",
    "logs",
    "build",
}
FAST = [
    f"tests/test_{n}.py"
    for n in (
        "audit2",
        "audit1",
        "money",
        "engine",
        "cash",
        "sources",
        "totals",
        "parts",
        "load",
        "web",
        "pipeline",
        "full_cycle",
    )
]
S = "src/totalsmatch/"
WORKERS = int(os.environ.get("TM_MUTATION_WORKERS", "4"))
TIMEOUT = float(os.environ.get("TM_MUTATION_TIMEOUT_S", "600"))
SQL = ["tests/test_pipeline.py", "-k", "engines_numbers or failing_data or bigquery or without_a_rate"]

MUTATIONS = [
    # money
    ("Floats are accepted as money", S + "money.py", "if isinstance(value, (float, bool)):", "if False:"),
    (
        "Half cents are rounded to even",
        S + "money.py",
        "value.quantize(quantum(currency), rounding=ROUND_HALF_UP)",
        "value.quantize(quantum(currency))",
    ),
    ("A third decimal is silently rounded away", S + "money.py", "    if out != value:\n", "    if False:\n"),
    ("Allocation drops the remainder", S + "money.py", "for i in order[: n - sum(base)]:", "for i in order[:0]:"),
    ("An ambiguous thousands mark is guessed", S + "money.py", "    if not seen and undecided:\n", "    if False:\n"),
    (
        "A bracketed amount is read as positive",
        S + "money.py",
        'negative = m["paren"] is not None or m["sign"]',
        'negative = m["sign"]',
    ),
    # sources
    (
        "A file without a required column is half loaded",
        S + "sources.py",
        "    if missing:\n        out.rejects",
        "    if False:\n        out.rejects",
    ),
    (
        "Day and month are guessed",
        S + "sources.py",
        '    raise ValueError("cannot tell day/month from month/day in this column")',
        '    return "dmy"',
    ),
    ("Processor lines need not add up", S + "sources.py", "    if gross - fee != net:", "    if False:"),
    ("Two equal bank lines become one", S + "sources.py", "seen[digest] += 1", "seen[digest] = 1"),
    (
        "A negative order is loaded",
        S + "sources.py",
        'if src.name in ("orders", "order_refunds", "ad_spend") and',
        "if src.name in () and",
    ),
    (
        "Control characters reach the books",
        S + "sources.py",
        'v = re.sub(r"\\s+", " ", _CONTROL.sub(" ", v)).strip()',
        "v = v.strip()",
    ),
    ("A JSON float is taken as money", S + "sources.py", "if isinstance(v, float):", "if False:"),
    # ledger
    ("A match that does not tie is accepted", S + "ledger.py", "own != parts:", "False:"),
    (
        "A component whose two numbers differ is accepted",
        S + "ledger.py",
        "            if currencies == {BASE}:\n",
        "            if False:\n",
    ),
    ("More than an item has can be taken", S + "ledger.py", " or abs(amount) > abs(have):", ":"),
    (
        "The proof trusts the running balances",
        S + "ledger.py",
        "rest, restb = it.amount - got, it.base - gotb",
        "rest, restb = leg.rem[it.id], leg.remb[it.id]",
    ),
    (
        "The proof forgets the components",
        S + "ledger.py",
        "return self.left_matched - self.right_matched - total(self.components.values())",
        "return self.left_matched - self.left_matched",
    ),
    ("Base balances are not reduced", S + "ledger.py", "            self.remb[a.item] -= a.base\n", ""),
    # world
    ("An old reference rate is used for ever", S + "world.py", "(day - days[i]).days <= 7", "True"),
    (
        "Rows without a rate vanish without a word",
        S + "world.py",
        "            w.excluded.append((source, key, amount, cur))\n",
        "",
    ),
    ("A pure fee line is dropped", S + "world.py", "if not gross and fee:", "if False:"),
    ("A misspelled setting is ignored", S + "world.py", "if extra := sorted(set(raw) - known):", "if extra := []:"),
    # engine: sales
    ("An amount alone decides", S + "engine.py", "(best == 2 or (best == 1 and len(fs) == 1))", "True"),
    ("A contradicted order number is believed", S + "engine.py", "return sum(against) >= 2", "return False"),
    ("A second basket is called a duplicate", S + "engine.py", "        if twins:\n", "        if False:\n"),
    ("A duplicate is returned twice", S + "engine.py", "and not back:", ":"),
    # engine: payouts
    (
        "A payout that is a cent off is accepted",
        S + "engine.py",
        "if ts and clean and net == p.amount:",
        "if ts and clean and abs(net - p.amount) <= type(net)('0.01'):",
    ),
    (
        "One of two late lines is taken",
        S + "engine.py",
        "if only and len(only) <= 3 and all(claims[i] == 1 for i in only):",
        "if options and all(claims[i] == 1 for i in options[0]) and (only := options[0]):",
    ),
    (
        "One line goes into two payouts' gap",
        S + "engine.py",
        "if only and len(only) <= 3 and all(claims[i] == 1 for i in only):",
        "if only and len(only) <= 3 and all(leg.open(i) for i in only):",
    ),
    (
        "Another processor's line fills a payout",
        S + "engine.py",
        "t.currency == p.currency and t.sender == p.sender for t in ts",
        "t.currency == p.currency for t in ts",
    ),
    # people
    ("An undone match is made again", S + "engine.py", "        if back is not None:\n", "        if False:\n"),
    (
        "A line left open is asked again",
        S + "engine.py",
        "return leg.open(item_id) and item_id not in self.parked[leg.name]",
        "return leg.open(item_id)",
    ),
    (
        "Offered answers need not tie",
        S + "engine.py",
        "good.append(leg.offered(c))",
        "good.append(c)",
    ),
    # engine: bank
    (
        "Payouts are found outside their days",
        S + "cash.py",
        "return p.day - timedelta(days=1) <= b.day <= p.day + timedelta(days=self.s.payout_days)",
        "return True",
    ),
    (
        "Two equal payouts, one line: the first is taken",
        S + "cash.py",
        "        if len(outs) != len(lines) or not all(",
        "        if not all(",
    ),
    ("Two explanations: the first is taken", S + "cash.py", "if len(uniq) == 1 and sure and not", "if uniq and sure and not"),
    (
        "A descriptor inside a word counts",
        S + "cash.py",
        're.search(rf"(?<![A-Z0-9]){re.escape(w)}", hay)',
        're.search(rf"{re.escape(w)}", hay)',
    ),
    (
        "The days of a bill in question go to the next",
        S + "cash.py",
        "                self.reserved.update(i for i, _ in near.left)\n",
        "",
    ),
    ("A large debit counts as a bank fee", S + "cash.py", " or abs(b.base) > FEE_LIMIT:", ":"),
    (
        "A number that disagrees with the amount is believed",
        S + "cash.py",
        "        if others:\n            note",
        "        if False:\n            note",
    ),
    ("A discount is granted late", S + "cash.py", "any(b.day > i.day + days or leg.rem", "any(leg.rem"),
    (
        "Two payments, one invoice: the first wins",
        S + "cash.py",
        "if touching and (len(touching) == len(theirs) or x.day < b.day):",
        "if False:",
    ),
    (
        "An invoice in question is given away",
        S + "cash.py",
        "        if any(i in contested for i, _ in c.left):\n",
        "        if False:\n",
    ),
    # text
    ("Numbers in names do not matter", S + "text.py", "    if digits_of(ca) != digits_of(cb):\n        return False\n", ""),
    ("A shared short number counts", S + "text.py", "ref if known == ref else None", "ref"),
    (
        "A longer number contains a shorter one",
        S + "text.py",
        "                if (after.isdigit()",
        "                if False and (after.isdigit()",
    ),
    # loading
    ("The same row again is a new version", S + "load.py", "            if old and old[0] == h:\n", "            if False:\n"),
    (
        "The cursor is saved after the transaction",
        S + "load.py",
        "        if after:\n            after()\n    fault",
        "    if after:\n        after()\n    fault",
    ),
    ("Late rows are not marked", S + "load.py", 'late = old is None and r[src.event][:10] < marks.get(part, "")', "late = False"),
    ("A refused page counts as loaded", S + "load.py", 'if total.status == "loaded":', "if True:"),
    ("An interrupted load starts from the beginning", S + "load.py", 'cursor = resume["cursor"] if', 'cursor = "" if'),
    ("Retry-After is ignored", S + "apiclient.py", "                        wait = self._retry_after(r, wait)\n", ""),
    (
        "A cut page is taken as the end",
        S + "apiclient.py",
        'last = "a page that is not JSON"  # cut off in transit: ask again',
        'return {"data": []}',
    ),
    (
        "A cursor that repeats loops for ever",
        S + "apiclient.py",
        '            if nxt in seen:\n                raise ApiError(f"{resource}: the cursor repeats")\n',
        "            if nxt in seen:\n                return\n",
    ),
    ("A failed run looks finished", S + "pipeline.py", 'r.status, r.note = "failed",', 'r.status, r.note = "ok",'),
    ("The schedule does not back off", S + "pipeline.py", "60.0 * 2 ** min(failures - 1, 6)", "60.0"),
    (
        "The result is appended, not replaced",
        S + "pipeline.py",
        '            wh.execute(f"DELETE FROM rec.{name}")  # noqa: S608  # nosec B608 - fixed names\n',
        "            pass\n",
    ),
    # audit and people
    (
        "A changed entry is not noticed",
        S + "audit.py",
        "if p != prev or h != _hash(seq, at, who, action, payload, p):",
        "if p != prev:",
    ),
    ("A missing entry is not noticed", S + "audit.py", "            if seq != n:\n", "            if False:\n"),
    ("The log can be edited", S + "audit.py", "BEFORE UPDATE ON log", "BEFORE UPDATE OF seq ON log"),
    ("Taking an answer back does nothing", S + "audit.py", '                out.pop(d["seq"], None)\n', ""),
    (
        "Staying open needs no reason",
        S + "service.py",
        '                if not reason:\n                    raise Refused("Say why it stays open.")\n',
        "",
    ),
    ("Pages show the books as they were", S + "service.py", "        self.memo.clear()\n        if data:", "        if data:"),
    ("The bridge need not meet", S + "service.py", "ok = ok and (n == 0 or running == st.amount)", "ok = True"),
    # alerts
    ("Fees are compared with a wrong contract", S + "alerts.py", "t.amount * c.percent + c.fixed", "t.amount * c.percent"),
    ("A returned duplicate is still owed", S + "alerts.py", "if owed > 0 and x.item not in returned:", "if owed > 0:"),
    ("Money in question is called overdue", S + "alerts.py", " and i.id not in asked:\n            days", ":\n            days"),
    # web
    (
        "Forms need no token",
        S + "web.py",
        "if not hmac.compare_digest(token(session(request)).encode(), csrf.encode()):",
        "if False:",
    ),
    (
        "Visitors share their changes",
        S + "web.py",
        "return sessions.own_books(session(request), lambda: current().books)",
        "return shared()",
    ),
    ("Real books need no code", S + "web.py", "if not demo and not s.who and not is_open:", "if False:"),
    (
        "The name in the form counts over the login",
        S + "web.py",
        "m = b.answer(key, choice, s.who if demo else s.who or who, reason)",
        "m = b.answer(key, choice, who, reason)",
    ),
    (
        "The session survives the login",
        S + "web.py",
        "        new = sessions.new()\n        new.who",
        "        new = s\n        new.who",
    ),
    ("Scripts may run", S + "web.py", "script-src 'none'", "script-src 'self'"),
    ("Uploads of any size are read", S + "web.py", "if not declared.isdigit() or int(declared) > self.limit:", "if False:"),
    ("A body that lies about its length is read", S + "web.py", "            if seen > self.limit:", "            if False:"),
    ("Text is not escaped in the report", S + "report.py", 'autoescape=select_autoescape(["html"])', "autoescape=False"),
    # workbook, suggestions, evals
    ("A bank text runs as a formula", S + "xlsx.py", '        cell.data_type = "s"\n', ""),
    (
        "The summary is pasted numbers",
        S + "xlsx.py",
        "    cell.value = text\n    cell.number_format = fmt\n",
        '    cell.value = 0 if text.startswith("=ROUND") else text\n    cell.number_format = fmt\n',
    ),
    ("A model's quote is not checked", S + "suggest.py", "lq not in line", "False"),
    ("A model may quote another answer", S + "suggest.py", "aq not in answers[label]", "False"),
    ("A model may invent numbers", S + "suggest.py", "    if not _numbers(why) <=", "    if False and not _numbers(why) <="),
    ("The spend cap is not checked", S + "llm.py", "    budget.check()\n", ""),
    ("The model is on by default", S + "llm.py", 'if os.environ.get("TM_MODEL") != "1":', "if False:"),
    (
        "A lucky guess on an ambiguous case counts as right",
        S + "evals.py",
        "        if hit and not ambiguous:\n",
        "        if hit or ambiguous:\n",
    ),
    ("A wrong match is not counted", S + "evals.py", "            s.auto_wrong += 1\n", ""),
    # the mutations that survived the first audit, and what the audit and the blind run brought
    ("The sign of a presentment amount is believed", S + "world.py", "(shown[0] > 0) != (gross > 0) or ", ""),
    (
        "A search that was cut short counts as complete",
        S + "text.py",
        "    return Sums(out[:limit], False)\n\n\ndef _all_subsets",
        "    return Sums(out[:limit], True)\n\n\ndef _all_subsets",
    ),
    ("Ad bills reach back for years", S + "cash.py", "(b.day - d.day).days <= 62", "(b.day - d.day).days <= 620"),
    ("Payouts in a row may lie weeks apart", S + "cash.py", "self.s.payout_days + 4)", "self.s.payout_days + 40)"),
    ("A card's rate may be anything", S + "engine.py", 'Decimal("0.01")  # a processor', 'Decimal("0.05")  # a processor'),
    ("A charge months after its order is ordinary", S + "engine.py", "<= timedelta(days=10)", "<= timedelta(days=100)"),
    ("Two missing lines at most", S + "engine.py", "if only and len(only) <= 3", "if only and len(only) <= 2"),
    ("Four missing lines are filled in", S + "engine.py", "if only and len(only) <= 3", "if only and len(only) <= 4"),
    (
        "A chargeback's currency does not matter",
        S + "engine.py",
        "            if src is not None and src.currency == t.currency:\n                taken",
        "            if src is not None:\n                taken",
    ),
    ("The API is not asked again for the days before", S + "load.py", "LOOKBACK_DAYS = 2", "LOOKBACK_DAYS = 0"),
    ("The chain need not join", S + "audit.py", "if p != prev or h !=", "if h !="),
    (
        "The session before the login stays logged in",
        S + "web.py",
        "        sessions.drop(s)  # a new session id after login\n",
        "",
    ),
    ("Uploads have no end", S + "web.py", "> MAX_UPLOADED:", "> 60_000_000:"),
    ("A busy demo drops one's own changes", S + "web.py", " and x is not s]", "]"),
    (
        "A positive chargeback is loaded",
        S + "sources.py",
        'if row["type"] in ("refund", "chargeback") and gross > 0:',
        'if row["type"] == "refund" and gross > 0:',
    ),
    ("Ten cents over the contract are rounding", S + "alerts.py", "if over > CENT:", "if over > 10 * CENT:"),
    ("Questions are markup in the Markdown report", S + "report.py", "_md(a.question)", "a.question"),
    ("Names are markup in the Markdown report", S + "report.py", "_md(describe(i))", "describe(i)"),
    ("The rate tolerance is doubled", S + "engine.py", "abs(a - b) <= abs(a) * tol", "abs(a - b) <= abs(a) * tol * 2"),
    (
        "A refund in another currency may be any amount",
        S + "engine.py",
        "if r.currency != t.currency and self.fx_close(r.base, t.base, self.card_fx)]",
        "if r.currency != t.currency]",
    ),
    (
        "Parts take more euros than there are",
        S + "ledger.py",
        "        if abs(base) > abs(haveb):\n            base = haveb\n",
        "",
    ),
    (
        "One currency may have two amounts",
        S + "sources.py",
        'if row["currency"] == row["settle_currency"] and row["amount"]',
        'if False and row["amount"]',
    ),
    (
        "A match that does not tie stops everything",
        S + "engine.py",
        '        except TieError as exc:\n            self.ask(leg, p, "does_not_tie"',
        '        except ZeroDivisionError as exc:\n            self.ask(leg, p, "does_not_tie"',
    ),
    ("Two signs in one amount", S + "money.py", ' or (m["sign"] and m["tail"])', ""),
    ("Four digits before a thousands mark", S + "money.py", " or not 1 <= len(groups[0]) <= 3", ""),
    (
        "Another currency in the cell is ignored",
        S + "sources.py",
        "if (said := currency_in(row[c.name])) and said != cur:",
        "if False:",
    ),
    ("Accounts share their line numbers", S + "sources.py", '            ("account", "line_id"),', '            ("line_id",),'),
    (
        "The last of two rows under one key wins",
        S + "sources.py",
        "        drop.update(at)\n        for n in at:",
        "        drop.update(at[:-1])\n        for n in ():",
    ),
    ("The batch is not compared with the warehouse", S + "load.py", "        if stored != wanted:", "        if False:"),
    ("Letters that are not ASCII do not count", S + "text.py", "if ch.isalnum())", "if ch.isalnum() and ch.isascii())"),
    ("A date is an invoice number", S + "text.py", "    text = _YMD.sub(out, text)\n", ""),
    (
        "Anybody's short payment is a bank charge",
        S + "cash.py",
        "        elif not own:\n            text",
        "        elif False:\n            text",
    ),
    (
        "A bank charge may be half of the invoice",
        S + "cash.py",
        "gap in self.s.incoming_charges and gap * CHARGE_SHARE <= due",
        "gap in self.s.incoming_charges",
    ),
    (
        "Another customer's number is believed",
        S + "cash.py",
        '        others = [i for i in found if self.payer(b, i) == "other"]',
        "        others = []",
    ),
    (
        "An incomplete search decides",
        S + "cash.py",
        "        if not complete:\n            return",
        "        if False:\n            return",
    ),
    ("A round sum decides", S + "cash.py", 'if c.kind == "grouped" and b.amount % 50 == 0:', "if False:"),
    ("On account is ignored", S + "cash.py", "        if says_on_account(b.text):", "        if False:"),
    ("Equal rows of one day are told apart", S + "engine.py", "if kind not in TWIN_FREE and (twin :=", "if False and (twin :="),
    ("A pending line and its booking are two", S + "cash.py", "self.doubled.append(bare)", "pass"),
    (
        "Equal payouts are paired by guess",
        S + "cash.py",
        "        return own_day and apart and not others",
        "        return True",
    ),
    ("Equal refunds within minutes are paired", S + "engine.py", "if len(mine) > 1 and any(", "if False and any("),
    (
        "A refunded charge can be charged back too",
        S + "engine.py",
        "                taken[src.id] += r.amount\n",
        "                pass\n",
    ),
    ("A charge on a cancelled order is sold", S + "engine.py", "            if back != -o.amount:", "            if False:"),
    (
        "The order's invoice takes the card order",
        S + "engine.py",
        'if leg.by_item.get(o.id) or (named.get(ref) and o.extra["method"] != "invoice"):',
        "if False:",
    ),
    (
        "A charge that contradicts its number is dropped",
        S + "engine.py",
        "                if t.id in slips and not leg.asks.get(t.id):",
        "                if False:",
    ),
    ("Local time is a contradiction", S + "engine.py", "not -ZONE <= t.at - o.at", "not timedelta(0) <= t.at - o.at"),
    (
        "An answer holds for any amount",
        S + "ledger.py",
        "        if c.takes and c.takes != (*m.left, *m.right):",
        "        if False:",
    ),
    (
        "Left open holds for any amount",
        S + "engine.py",
        "if it is not None and d.state in (None, (it.amount, it.base)):",
        "if it is not None:",
    ),
    ("Items come in the order of the rows", S + "world.py", "return sorted(items, key=lambda i: i.id)", "return items"),
    ("A text can mean NULL", S + "warehouse.py", "quoting=csv.QUOTE_NOTNULL", "quoting=csv.QUOTE_MINIMAL"),
    (
        "A broken log still decides",
        S + "audit.py",
        "        if told := self.problem(kept):\n            raise",
        "        if False:\n            raise",
    ),
    (
        "A log that was cut off is intact",
        S + "audit.py",
        "if kept and kept != GENESIS and kept not in",
        "if False and kept not in",
    ),
    (
        "An entry can be replaced",
        S + "audit.py",
        "CREATE TRIGGER IF NOT EXISTS log_next_only BEFORE INSERT ON log\n              WHEN",
        "CREATE TRIGGER IF NOT EXISTS log_next_only BEFORE INSERT ON log\n              WHEN 0 AND",
    ),
    ("Uploads are gone after a restart", S + "service.py", "            self._replay(store, loaded)\n", "            pass\n"),
    (
        "A refused file is not said",
        S + "cli.py",
        'return 0 if s["ties"] and not r.needs_a_look else 2',
        'return 0 if s["ties"] else 2',
    ),
    ("Files are read in the order of letters", S + "world.py", '(1, int(p), "") if p.isdigit() else (0, 0, p)', "(0, 0, p)"),
    (
        "The warehouse is not locked",
        S + "pipeline.py",
        'with lock(out / "run.lock"), warehouse_lock(url):',
        'with lock(out / "run.lock"):',
    ),
    (
        "Visitors without a name are kept",
        S + "web.py",
        "        if not (s.who or s.books is not None or s.flash or s.id in self.by):\n            return\n",
        "",
    ),
    (
        "The shop is named before the login",
        S + "web.py",
        "        if not demo and not s.who:  # nobody has logged in: nothing about the books",
        "        if False:",
    ),
    ("Any forwarded address is believed", S + "web.py", "return chain[-hops][:60]", "return chain[0][:60]"),
    (
        "A packed page is unpacked",
        S + "apiclient.py",
        '            if r.headers.get("content-encoding", "identity").lower() != "identity":',
        "            if False:",
    ),
    (
        "A third party's fee is the bank's",
        S + "cash.py",
        'if word is None or not (b.party == "" or _BANK.search(b.party) or _fee_word(word, b.party.upper())):',
        "if word is None:",
    ),
    (
        "The lookup join takes the first of two",
        S + "lookup.py",
        "if len(hits) == 1 == rivals[b.currency, b.amount, _name(b.party)]:",
        "if hits:",
    ),
    # what the second audit and the second blind run brought, and the reverts no test caught before
    ("The baseline compares a time with a day", S + "lookup.py", "(t.day, t.at or datetime.min, t.id)", "(t.at or t.day, t.id)"),
    ("Dates in document numbers are dates only", S + "text.py", "out.unknown = out.unknown or dated", "pass"),
    ("An unknown document number is ignored", S + "cash.py", "        if read.unknown or read.weak:\n", "        if False:\n"),
    ("A part of a number is enough for anybody", S + "cash.py", ' and self.payer(b, i) == "own")]', ")]"),
    (
        "Two orders that fit: the first is taken",
        S + "engine.py",
        "if sure and len(top) == 1 and not rivals and",
        "if sure and not rivals and",
    ),
    (
        "Two charges that fit one order: the first is taken",
        S + "engine.py",
        "if sure and len(top) == 1 and not rivals and",
        "if sure and len(top) == 1 and",
    ),
    (
        "Another customer's order is taken",
        S + "engine.py",
        "if not self._differ(o, t) and self.near(o, t, hours=48):",
        "if self.near(o, t, hours=48):",
    ),
    (
        "A charge that names an order is given to another",
        S + "engine.py",
        "sure = not said and not cancelled",
        "sure = not cancelled",
    ),
    ("A cancelled order takes a charge", S + "engine.py", "sure = not said and not cancelled", "sure = not said"),
    (
        "A cancelled order is closed while its charge is in question",
        S + "engine.py",
        "                    continue  # a charge in question may be its charge",
        "                    pass",
    ),
    (
        "More is charged back than was charged",
        S + "engine.py",
        "if ZERO <= src.amount + taken[src.id] <= src.amount and won:",
        "if won:",
    ),
    (
        "More is won back than was charged back",
        S + "engine.py",
        "if ZERO <= src.amount + taken[src.id] <= src.amount and won:",
        "if ZERO <= src.amount + taken[src.id] <= src.amount:",
    ),
    (
        "One common token makes a common name space",
        S + "engine.py",
        "        if len(both) * 2 < min(len(ours), len(theirs)):\n            return set()\n",
        "",
    ),
    ("Tokens of two systems are compared", S + "engine.py", "return bool(self.tokens and a and b", "return bool(a and b"),
    ("A token of everybody is somebody's", S + "engine.py", " and not {a, b} & self.everybody)", ")"),
    (
        "A shared token proves the customer",
        S + "engine.py",
        "token = t.customer == o.customer and t.customer in self.tokens",
        "token = bool(t.customer and t.customer == o.customer)",
    ),
    ("A second charge is a duplicate whatever else is unpaid", S + "engine.py", "        if twins:\n", "        if False:\n"),
    (
        "Another customer's second charge is a duplicate",
        S + "engine.py",
        "self.near(first, t, hours=72) and not self._differ(o, t):",
        "self.near(first, t, hours=72):",
    ),
    (
        "Payouts without numbers start anywhere",
        S + "engine.py",
        "if len(runs) == 1 and runs[0][0] == start:",
        "if len(runs) == 1:",
    ),
    (
        "A run of lines need not be the only one",
        S + "engine.py",
        "if len(runs) == 1 and runs[0][0] == start:",
        "if runs and runs[0][0] == start:",
    ),
    ("Two items with one id", S + "ledger.py", "if len(self.left) != len(left) or len(self.right) != len(right):", "if False:"),
    (
        "Line numbers that read like account and number",
        S + "world.py",
        "    if len(set(out.values())) == len(out):\n        return out\n",
        "    return out\n",
    ),
    (
        "Ids written out may clash again",
        S + "world.py",
        "    return some if len(set(some.values())) == len(some) else full",
        "    return some",
    ),
    (
        "Listed charges are booked unless told",
        S + "world.py",
        "book_listed_charges: bool = False",
        "book_listed_charges: bool = True",
    ),
    ("The setting for bank charges is ignored", S + "cash.py", "ours = self.s.book_listed_charges and", "ours ="),
    (
        "A charge in another currency is taken as listed",
        S + "cash.py",
        "and due.currency == b.currency == BASE",
        "and due.currency == b.currency",
    ),
    ("A charge is booked against the payer's words", S + "cash.py", "            and only_numbers(b.text, [i.party])\n", ""),
    (
        "A payout's charge is booked against the words",
        S + "cash.py",
        "self.charge_fits(due.amount, gap) and not says_qualified(b.text)",
        "self.charge_fits(due.amount, gap)",
    ),
    (
        "A charge is booked beside an open credit note",
        S + "cash.py",
        "            and not any(x.amount < 0 and self.free(leg, x.id) for x in self.docs_of[i.party])\n",
        "",
    ),
    (
        "A charge that is the discount is booked",
        S + "cash.py",
        "            and not (pct and gap == q(i.amount * pct, i.currency))\n",
        "",
    ),
    (
        "A charge on the second payment is booked",
        S + "cash.py",
        "            and leg.rem[i.id] == i.amount\n            and only",
        "            and only",
    ),
    (
        "Cited payouts ignore the setting",
        S + "cash.py",
        "elif same and len(bs) == 1 and self.books_charge(p, one, left - one.amount):",
        "elif same and len(bs) == 1 and self.charge_fits(left, left - one.amount):",
    ),
    ("Payouts without a number ignore the setting", S + "cash.py", "sure = sure and self.books_charge(p, b, gap)", "pass"),
    ("Payouts not in a row are added up by rule", S + "cash.py", "sure = sure and row", "pass"),
    ("A stranger's instalments count", S + "cash.py", 'or any(self.payer(b, i) != "own" for b in bs):', "or False:"),
    (
        "Instalments ignore a rival invoice",
        S + "cash.py",
        "            if due & {b.amount for b in bs}:\n",
        "            if False:\n",
    ),
    (
        "A discount nobody said is granted",
        S + "cash.py",
        "        if not names(b.text.upper(), self.s.discount_words):\n            return set()\n",
        "",
    ),
    (
        "A discount is granted although a credit note explains it",
        S + "cash.py",
        "elif gap in self._discounts(b, [i], leg) and not self._credit_of(leg, b, i, gap):",
        "elif gap in self._discounts(b, [i], leg):",
    ),
    (
        "A stranger's shortfall is his customer's discount",
        S + "cash.py",
        '        elif not own:\n            text = f"The line names {i.ref} of',
        '        elif False:\n            text = f"The line names {i.ref} of',
    ),
    (
        "A stranger's payment is near enough in another currency",
        S + "cash.py",
        "if own and not unknown and not says_qualified(b.text) and self.fx_close",
        "if self.fx_close",
    ),
    ("A foreign amount that is near needs no number", S + "cash.py", 'if c.kind in ("fee", "currency"):', 'if c.kind == "fee":'),
    (
        "A similar name is the name",
        S + "cash.py",
        '        if not sure:\n            return "name_only_like"',
        '        if False:\n            return "name_only_like"',
    ),
    (
        "Two customers of one name: one is taken",
        S + "text.py",
        "self._exact[name] = (hits[0] if len(hits) == 1 else None, len(hits) > 1)",
        "self._exact[name] = (hits[0] if hits else None, False)",
    ),
    ("Two legal forms are one company", S + "text.py", "return not la or not lb or la == lb", "return True"),
    (
        "An invoice paid twice swallows the second payment",
        S + "cash.py",
        "if twin is not None and b.amount == i.amount and b.amount > 0 and",
        "if False and",
    ),
    (
        "A duplicate is booked while something else is open",
        S + "cash.py",
        "            and not any(x.day <= b.day + timedelta(days=DUPLICATE_DAYS) for x in open_docs)\n",
        "",
    ),
    (
        "A duplicate need not be the same payer's",
        S + "cash.py",
        '            self.payer(b, i) == self.payer(twin, i) == "own"\n            and 0 <',
        "            0 <",
    ),
    (
        "A duplicate may come any time",
        S + "cash.py",
        "0 < (b.day - twin.day).days <= DUPLICATE_DAYS",
        "0 < (b.day - twin.day).days",
    ),
    (
        "A pending line is a second payment",
        S + "cash.py",
        '            and not any(x.key.startswith("h:") for x in (b, twin))\n',
        "",
    ),
    ("A payment that went back settles its invoice", S + "cash.py", "        self._money_back(leg, lines, read)\n", ""),
    (
        "Only the first of the lines that went back is doubted",
        S + "cash.py",
        '        for b in mates:\n            self.shaky[b.id] = f"{gone}',
        '        for b in mates[:0]:\n            self.shaky[b.id] = f"{gone}',
    ),
    (
        "What the numbers settle is asked all the same",
        S + "cash.py",
        "if mates and not self._settled_by_number(docs, by_doc, back, lines, read):",
        "if mates:",
    ),
    (
        "Somebody else's return settles it",
        S + "cash.py",
        'if not all(b.currency == doc.currency and self.payer(b, doc) == "own" for b in all_):',
        "if False:",
    ),
    (
        "A credit note paid out is a recall",
        S + "cash.py",
        "                continue  # a credit note paid out, by its number and to the cent",
        "                pass",
    ),
    (
        "A return with the bank's charge is missed",
        S + "cash.py",
        "if b.amount < -back.amount <= b.amount * Decimal",
        "if False and b.amount < -back.amount <= b.amount * Decimal",
    ),
    ("A return through the bank is missed", S + "cash.py", "if same or (again and nobody):", "if same:"),
    ("A payout that came back stays matched", S + "cash.py", "        self._payouts_back(leg, payouts, lines)\n", ""),
    (
        "Any equal names make a transfer",
        S + "cash.py",
        "            if own and len(near) == 1 and not any",
        "            if len(near) == 1 and not any",
    ),
    ("One account's lines are a transfer", S + "cash.py", "if y.sender != x.sender and abs((y.day", "if abs((y.day"),
    (
        "A transfer takes the first of two",
        S + "cash.py",
        "            if own and len(near) == 1 and not any(abs((z.day - near[0].day).days) <= TRANSFER_DAYS for z in back):",
        "            if own:",
    ),
    ("A payment before the invoice existed is matched", S + "cash.py", " and i.day <= until]", "]"),
    ("The answers for a split are endless", S + "cash.py", "            if len(combos) > 4:\n                break\n", ""),
    ("The search for similar names has no end", S + "text.py", "if alike(name, n)][:20]", "if alike(name, n)] * 30"),
    (
        "Sums depend on the order of the pool",
        S + "text.py",
        "pool = sorted((i, v) for i, v in pool if v)",
        "pool = [(i, v) for i, v in pool if v]",
    ),
    (
        "Documents are matched before charges",
        S + "engine.py",
        "        self.tokens = self._shared_tokens(orders.values(), charges)\n",
        "        self.tokens = self._shared_tokens(orders.values(), charges)\n        self._documents(leg, orders, named)\n",
    ),
    (
        "Uploads the warehouse has are laid over it again",
        S + "service.py",
        "if (tidy(path.name), file_hash(source, data)) not in loaded:",
        "if True:",
    ),
    (
        "An upload is known by its bytes alone",
        S + "service.py",
        "if (tidy(path.name), file_hash(source, data)) not in loaded:",
        "if file_hash(source, data) not in {h for _, h in loaded}:",
    ),
    ("Uploads are stored in no order", S + "service.py", "{self.log.head()[0] + 1:08d}-", ""),
    ("The real books do not keep uploads", S + "snapshot.py", "log, store, self.loaded, kept", "log, None, self.loaded, kept"),
    ("Rows an upload lost are not said", S + "service.py", "        if p.ok and p.rejects:\n", "        if False:\n"),
    (
        "A file is loaded every time",
        S + "load.py",
        "            if last.get((source, name)) == digest:\n                continue\n",
        "",
    ),
    (
        "A file put back is ignored",
        S + "load.py",
        "            if last.get((source, name)) == digest:\n",
        "            if digest in {str(h) for (h,) in wh.query('SELECT file_hash FROM ctl.batches')}:\n",
    ),
    (
        "A row that was read stays outstanding",
        S + "load.py",
        '[f"read in {origin}", p.source, list(batch)],',
        '[f"read in {origin}", p.source, []],',
    ),
    (
        "What was rejected is forgotten",
        S + "load.py",
        "        if not row:\n            refused",
        "        if row:\n            continue\n        if not row:\n            refused",
    ),
    (
        "What was refused is forgotten",
        S + "load.py",
        "            refused.setdefault((s, o, str(digest)), one)",
        "            pass",
    ),
    (
        "A rejected row has no key",
        S + "sources.py",
        "Reject(n, str(exc), raw, _key_of(src, rec, cell, orders))",
        "Reject(n, str(exc), raw)",
    ),
    (
        "A refused page is outstanding for ever",
        S + "load.py",
        '["read when asked again", source, f"api {source}"],',
        '["read when asked again", source, "x"],',
    ),
    (
        "Two versions on a page are refused",
        S + "sources.py",
        "        if versions:\n            drop",
        "        if False:\n            drop",
    ),
    (
        "Rejected rows end a run with 0",
        S + "pipeline.py",
        'self.outside["refused"] or self.outside["rejected"] or self',
        'self.outside["refused"] or self',
    ),
    ("Money without a rate ends a run with 0", S + "pipeline.py", ' or self.summary.get("excluded"))', ")"),
    ("The schedule does not say what is missing", S + "pipeline.py", "                say(line)\n", "                pass\n"),
    (
        "The schedule ends with 0 whatever is missing",
        S + "pipeline.py",
        'out.append("needs a look" if r.needs_a_look else r.status)',
        "out.append(r.status)",
    ),
    (
        "A folder's rejected rows end with 0",
        S + "cli.py",
        'outside["refused"] or outside["rejected"] or books',
        'outside["refused"] or books',
    ),
    ("Something is resolved without a reason", S + "cli.py", "    if not who or not why:\n", "    if not who:\n"),
    (
        "Resolving leaves no trace",
        S + "cli.py",
        '            e = log.append(who, "resolve", {"id": a.id, "reason": why})\n',
        '            e = log.append(who, "note", {"id": a.id, "reason": why})\n',
    ),
    (
        "The audit command compares with nothing",
        S + "cli.py",
        '            kept = get_state(wh, "audit_head")\n        compared',
        '            get_state(wh, "audit_head")\n        compared',
    ),
    ("Two runs at once", S + "pipeline.py", "        while not _grab(f.fileno()):", "        while False:"),
    ("A reader takes no lock", S + "pipeline.py", "if _writable(held) else nullcontext():", "if False else nullcontext():"),
    (
        "A poll opens the warehouse every time",
        S + "snapshot.py",
        "                if at == self._stamp:\n                    return\n",
        "",
    ),
    (
        "A poll waits for a run",
        S + "snapshot.py",
        "snap = _from_warehouse(self.url, wait_s=0)",
        "snap = _from_warehouse(self.url, wait_s=60)",
    ),
    ("Nobody waits for a warehouse in use", S + "pipeline.py", 'path.name + ".lock"), until):', 'path.name + ".lock"), 0.0):'),
    (
        "A failed build takes the readers' rights",
        S + "pipeline.py",
        "            grant(wh, given)\n            if built",
        "            if built:\n                grant(wh, given)\n            if built",
    ),
    (
        "A run that died in a build takes the readers' rights",
        S + "pipeline.py",
        "given = list(dict.fromkeys([*grants(wh), *(tuple(g) for g in known)]))",
        "given = grants(wh)",
    ),
    (
        "A line that is only a fee breaks the way to the bank",
        S + "service.py",
        'if i.kind == "fee_adjustment" or i.id not in s.items)',
        'if i.kind == "fee_adjustment")',
    ),
    ("A day with an offset is cut off", S + "sources.py", "return parse_datetime(t)[:10]", "t = t[:10]"),
    ("A poster is a post office", S + "cash.py", "(BANCA|BANQUE|BANCO|POSTE)\\b", "(BANCA|BANQUE|BANCO|POSTE)"),
    (
        "Every supplier with a similar name is asked about",
        S + "cash.py",
        "if mine and (b.amount > 0 or self.owner(b) is not None):",
        "if mine:",
    ),
    ("A dbt that hangs holds the lock for ever", S + "pipeline.py", "timeout=limit", "timeout=None"),
    # SQL (with dbt)
    ("Staging takes the first version of a row", "dbt/macros/names.sql", "order by version desc", "order by version", SQL),
    (
        "The marts forget the components",
        "dbt/models/marts/rpt_tie_out.sql",
        "cast(i.left_matched - i.right_matched - coalesce(p.components, 0) as decimal(18, 2))",
        "cast(i.left_matched - i.right_matched as decimal(18, 2))",
        SQL,
    ),
    ("Cancelled orders count as sales", "dbt/models/marts/rpt_sales_by_channel.sql", " and o.status <> 'cancelled'", "", SQL),
    (
        "Money is stored as a float",
        "dbt/macros/names.sql",
        "as decimal(18, 2)) {%- endmacro %}",
        "as double) {%- endmacro %}",
        SQL,
    ),
    (
        "Refunds of unknown orders are dropped",
        "dbt/models/marts/rpt_sales_by_channel.sql",
        "  left join {{ ref('stg_orders') }} as o on i.ref",
        "  inner join {{ ref('stg_orders') }} as o on i.ref",
        SQL,
    ),
    (
        "Money without a rate is not counted",
        "dbt/tests/assert_items_equal_sources.sql",
        "select * from ours union all select * from left_out",
        "select * from ours",
        SQL,
    ),
    ("The fee share is cut, not rounded", "dbt/models/bi/bi_fees.sql", "200000 * fee_c + gross_c", "200000 * fee_c", SQL),
    ("Staging loses a row", "dbt/macros/names.sql", "where rn = 1", "where rn = 1 and natural_key <> 'R1'", SQL),
]


def unpack(m):
    name, relative, old, new = m[:4]
    return name, relative, old, new, (m[4] if len(m) > 4 else None)


def copy_project(target: Path) -> None:
    shutil.copytree(
        ROOT,
        target,
        ignore=lambda _d, names: [n for n in names if n in SKIP or n.endswith((".duckdb", ".egg-info"))],
        dirs_exist_ok=True,
    )


FIRST = {  # where a bug of this file should be noticed first; the rest of the suite still runs after it
    "money.py": "money",
    "sources.py": "sources",
    "cash.py": "cash",
    "text.py": "cash",
    "load.py": "load",
    "apiclient.py": "load",
    "pipeline.py": "pipeline",
    "web.py": "web",
    "audit.py": "parts",
    "service.py": "parts",
    "alerts.py": "parts",
    "report.py": "parts",
    "xlsx.py": "parts",
    "suggest.py": "parts",
    "llm.py": "parts",
    "evals.py": "parts",
}


def order(relative: str) -> list[str]:
    head = f"tests/test_{FIRST.get(Path(relative).name, 'engine')}.py"
    return [head, *(t for t in FAST if t != head)]


def run_tests(cwd: Path, only: list[str] | None, relative: str = "") -> tuple[bool, str]:
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(cwd / "src"),
        "TM_HOME": str(cwd),
    }
    env.pop("TM_PG_DSN", None)
    if only is None:
        env["TM_SKIP_DBT"] = "1"
    cmd = [
        PYTHON,
        "-m",
        "pytest",
        "-x",
        "-q",
        "--no-header",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:randomly",
        "--deselect",  # a loaded machine must not pass for a caught bug
        "tests/test_audit1.py::test_h4_a_day_of_payouts_and_a_list_of_customers_stay_fast",
        "--deselect",
        "tests/test_audit2.py::test_h9_similar_names_stay_fast",
        *(only or order(relative)),
    ]
    try:
        done = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, "timeout (a hang is a failure)"
    found = re.findall(r"^FAILED (\S+)", done.stdout, re.M) or re.findall(r"^ERROR (\S+)", done.stdout, re.M)
    return done.returncode == 0, found[0] if found else done.stdout[-200:] + done.stderr[-200:]


def apply(text: str, old: str, new: str, name: str) -> str:
    if text.count(old) != 1:
        raise SystemExit(f"Mutation no longer applies exactly once ({text.count(old)}), fix the script: {name}")
    return text.replace(old, new, 1)


def main() -> None:
    for m in MUTATIONS:
        name, relative, old, new, _ = unpack(m)
        apply((ROOT / relative).read_text(encoding="utf-8"), old, new, name)
    if "--check" in sys.argv:
        print(len(MUTATIONS), "mutations apply")
        return
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else ""
    chosen = [m for m in MUTATIONS if only.lower() in m[0].lower() or only in m[1]]
    if "--sql" in sys.argv or "--python" in sys.argv:  # one half; the other half's results stay as they were measured
        chosen = [m for m in chosen if (unpack(m)[4] is SQL) == ("--sql" in sys.argv)]
    if "--again" in sys.argv:  # what survived, or is new; the other results stay as they were measured
        known = json.loads((ROOT / "docs" / "mutation-results.json").read_text(encoding="utf-8"))["results"]
        done = {r["bug"] for r in known if r["caught"] and "::" in (r["caught_by"] or "")}
        chosen = [m for m in MUTATIONS if m[0] not in done]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        copies: queue.Queue[Path] = queue.Queue()
        for n in range(WORKERS):
            copy_project(Path(tmp) / f"copy{n}")
            copies.put(Path(tmp) / f"copy{n}")
        for sel in (None, SQL):
            if any(unpack(m)[4] is sel for m in chosen):
                passed, failing = run_tests(Path(tmp) / "copy0", sel)
                if not passed:
                    raise SystemExit(f"The unmodified copy does not pass ({failing}), so nothing here could be trusted.")

        def one(m):
            name, relative, old, new, sel = unpack(m)
            work = copies.get()
            path = work / relative
            original = path.read_text(encoding="utf-8")
            path.write_text(apply(original, old, new, name), encoding="utf-8", newline="\n")
            t0 = time.time()
            passed, caught_by = run_tests(work, sel, relative)
            path.write_text(original, encoding="utf-8", newline="\n")
            copies.put(work)
            print(
                ("caught  " if not passed else "SURVIVED"),
                f"{time.time() - t0:5.0f}s",
                name,
                "|",
                caught_by if not passed else "",
                flush=True,
            )
            return {"bug": name, "file": relative, "caught": not passed, "caught_by": caught_by if not passed else None}

        with ThreadPoolExecutor(WORKERS) as ex:
            results = list(ex.map(one, chosen))
    path = ROOT / "docs" / "mutation-results.json"
    if len(chosen) < len(MUTATIONS) and not only:
        kept = {r["bug"]: r for r in json.loads(path.read_text(encoding="utf-8"))["results"]}
        kept |= {r["bug"]: r for r in results}
        results = [kept[m[0]] for m in MUTATIONS if m[0] in kept]
    survived = [r["bug"] for r in results if not r["caught"]]
    summary = {
        "measured": dt.date.today().isoformat(),
        "bugs": len(results),
        "caught": len(results) - len(survived),
        "survived": survived,
        "results": results,
    }
    if not only:
        path.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{summary['caught']} of {summary['bugs']} caught", survived)
    raise SystemExit(1 if survived else 0)


if __name__ == "__main__":
    main()
