# Design notes

Why the tool is built the way it is. Numbers live in the README and in `evals/results/`; this file explains
the choices behind them.

## The question

A shop sells in three currencies, two processors pay out after their fees, business customers pay by transfer,
ad platforms take what they like, and the bank sees only lines. At the end of the month someone asks: *where is
the money, and does it add up?* A spreadsheet that joins on amount and date answers most of it and is silently
wrong on the rest. The tool has two jobs: find what belongs together without guessing, and prove the result.

## Nothing can leak

Three legs, each with a left side (what should be) and a right side (what there is):

| Leg | Left | Right |
|---|---|---|
| sales | orders, shop refunds | processor lines (as the customer saw them), invoices of orders |
| payouts | processor lines, gross | payouts |
| cash | payouts, invoices, credit notes, ad days | bank lines |

A match allocates amounts of items and names the difference (`processor_fee`, `bank_charge`, `fx_difference`,
`duplicate`, ...). `Leg.build` refuses a match that does not tie to the cent: in the items' own currency when
they share one, and in euro always; between currencies the remainder is a rate difference and is shown as one.
It also refuses to take more from an item than it has. Whatever is not allocated stays open. A rule that asks for a
match that does not tie does not stop the run: it becomes a question without answers.

Tying is not the same as explaining. `difference 0.00` says that what was matched adds up; what is in question and what
is open is listed beside it everywhere, in euro. Money that is in no total at all (a refused file, a rejected row, an
amount without a reference rate) is named in the console, the report, the workbook and the exit code.

`prove` then recomputes everything from the items and the matches, without the running balances, and the engine
raises instead of returning a result that does not tie. Per leg, always:

    left total  = left matched  + in question + open
    right total = right matched + in question + open
    left matched = right matched + named differences

`tests/test_totals.py` sums the input rows itself and checks exactly this on worlds Hypothesis makes up, on damaged
worlds, in half-loaded states and after random answers of a person. The same proof is a dbt test
(`assert_totals_tie`) on DuckDB and PostgreSQL, a block of live formulas in the workbook (recalculated by
LibreOffice and compared), and the bridge on the overview, whose totals are summed separately from their parts.

### Money

`Decimal` from the first character to the last. `money.D` refuses floats, JSON numbers with a fraction are
rejected at load, amounts with two signs or odd thousands groups are refused (`(-5.00)`, `1234,567`), warehouse columns are `DECIMAL(18,2)`, no model uses a float (a test greps for it, the BigQuery
translation fails on `FLOAT64`). Amounts with more decimals than their currency has are rejected, not rounded:
a file that says 1.005 EUR is a question for its sender. Conversions round half up once, per item; the parts of
a partly matched foreign item take the rest of the base amount at the end, so no cent is lost on the way.
The one exception is the workbook: spreadsheets store doubles, so its cells are a copy for reading and its
check cells round to the cent.

## An amount alone never decides

**Exact evidence comes before likeness, and likeness and words never make a match.** A document number is the number as
it is written; only what is left of the text is searched for numbers that are spaced or prefixed differently. A name is the
customer's when it is the same words in the same order, in any spelling of their letters (`MUELLER` is Müller; another
legal form is another company). A similar name, a name mentioned in the text, a number that is one digit off, a word such
as *part payment*, *returned* or *transfer*: each can take a match away and put a question in its place, with the likely
answers; none of them can book anything. Words that do book are the business's own, from the settings: what its bank calls
a processor, an ad platform, an account fee, the agreed discount. The first two rounds had it the other way round in places, and every audit and
blind run found wrong matches there.

What books: a number and an amount, equal, unless the payer is, or may be, another customer; the customer's own name and an
amount, equal, with no second explanation and no other payment that wants it; documents that a customer names or owes and
that add up to the cent; an agreed discount in time that the payer says; an agreed rate tolerance on a named document of the
payer; a processor's name, the days and the amount; on the sales side an order number and an amount, a customer token and an
amount, or an amount within five minutes of the only order that fits. A search that was cut short is no proof that there is
no rival: then a person is asked.

Everything else is a question with those answers that would tie. Some choices that follow:

* Two equal payouts and two equal lines are paired only when each line came on its payout's own day or the working day
  after and the pairs are apart. Two bank rows that are equal in every field are never told apart: paid twice and
  exported twice look the same.
* A payment that names an invoice but is exactly as large as another open one is a question; so is a number that
  belongs to another customer than the payer.
* A payment that is short is a question, unless the gap is an agreed discount, said and in time, or several payments of
  the customer together make the invoice. With `book_listed_charges: true` (off unless told) a gap that is exactly a charge
  the settings list is booked as well, for invoices and payouts alike; not when the text says anything besides numbers and
  the payer's name, not beside an open credit note, not when it is the discount too, not in another currency, not above a
  twentieth. A payer who withholds exactly such an amount looks the same: the README shows what both settings cost.
* Money that went back (the same document, or the same name and amount, or a return through the bank, within 90 days) makes
  a question of every line concerned; the invoice stays open. Only two things are settled by the numbers alone: too much
  came and the rest went back, and the second of two equal payments went back. A payout that came back is a question too.
* A transfer between own accounts is booked when both lines carry the business's own name from the settings, and only
  after every customer's payment has been looked at. Any other pair is at most a question.
* A part of a number (`4437` for `RE-26-4437`), a short number or the order's number counts only with the payer's name.
* Payments without a number are taken in the order of their days: each can only be for what was issued by then, and it
  is matched only when no other payment would be left without an explanation.
* A charge whose order number two other facts contradict (amount, customer, processor, time), or that names an order
  that is not there, is always a question. The shop's clock may be up to 14 hours off the processor's, and customer tokens
  are compared only when at least half of the fewer of them are in both systems; a token on every tenth order is nobody's.
* An order paid by card keeps its charge; an invoice that names it too is a question. Refunds and chargebacks of a
  charge never exceed it. A charge on a cancelled order is a question unless it was refunded in full.
* A second charge with the same order number is a duplicate only when no unpaid order of that amount within a week could be
  meant; a second payment of an invoice only within 14 days, from the customer by name, both lines with the bank's own
  number, and with nothing else of his open.
* A processor that writes no payout numbers: a payout takes the run of lines from where the last one ended, when no other
  run of lines makes it.
* A document that is already an answer to an open question is not given to another payment.
* A text with something like a document number that is none of ours is never a part payment or a lucky amount.

A person's answers are applied first, so they win over the rules. An answer remembers the amounts, in their currency and
in euro, it was given for: when one of them changes the answer is stale, reported and not applied. Undoing an automatic
match takes its line out of the rules' hands: whatever else would fit it is a question from then on.

## The order of work

Strong facts first (numbers), then weaker ones (payer and amount), each tier collected completely before anything is
decided. Items are taken in the order of their ids, so the result does not depend on the order of rows (a property
test). Up to 16 documents of one payer every sum is looked at, by meeting in the middle; above that the search looks at
up to three and says that it is incomplete, and an incomplete search decides nothing. Names are looked up through an
index, not compared with every customer.

## Loading

A row is its natural key and its content hash; the same content is a no-op, a change is a new version, the models
read the latest. A key holds its sender: two accounts may use one line number, two processors one transaction number.
Two different rows under one key in one file are both rejected, because whichever was kept, the other one's money would
be gone (of two versions on one API page the later one counts, as it does across pages); after every batch the sum of the file is compared with the sum the warehouse holds for its keys. Bank lines
without the bank's own number get a content key plus an occurrence number inside the file, so two genuine equal lines
stay two and an overlapping export adds none (an export that starts in the middle of a day could undercount; give the
loader whole days). Such a line that comes back with another text (pending, then booked) cannot be told from a second
movement: both are questions, and one answer is that it is one movement. A batch (a file, or a page of the API with its cursor) is one
transaction. The decimal separator and the order of day and month are inferred per column from evidence and refused
when there is none. A file without a required column is refused whole, because half a file would not tie.
Renamed columns are read through known aliases and recorded; an API page may mix the old and the new shape.

A file is loaded when its bytes are not the ones last loaded under its name, so an earlier version that is put back counts
again; under a new name it is a new file, and of two files the later one counts. Uploads are stored in the order they came.

What could not be read stays outstanding, whatever else arrives: a row until its key is read in a later batch, an API page
until its days are read when asked for again, a whole file or a row without a readable key until somebody writes
`totals-match resolve ID --who --why`, which is an entry of the audit log. Until then it is in the status, the report, the
workbook, the console, the schedule's log and the exit code. Another file of the same name does not make up for a refused
one: a monthly file overwritten in place would otherwise bury the month that was lost.

Deletions at the source are not detected: a line that disappears from an export stays.

Times with an offset are read into one business time zone (`TM_TIME_ZONE`, UTC unless set), times without one are taken to
be in it; every day and month in the tool is a day and month there.

One run at a time: an operating-system lock on a file beside the DuckDB file, an advisory lock in PostgreSQL, and a lock on
the output folder. Such a lock dies with its owner and is never taken over from a live one. Rights other PostgreSQL users
have on the tables dbt replaces are written down before and given again after, also when the build fails; after a run that
was killed the next one gives them back.

A running console looks at the size and time of the DuckDB file, not into it, and reads it again only when it changed and
only under the runs' lock, without waiting. Commands that read wait for a run to end (`TM_LOCK_WAIT_S`, 30 seconds).

A run is load, staging models and their tests (dbt), match, marts and their tests (dbt), report. Each stage can be
repeated; a run that died is finished by the next one. `tests/test_pipeline.py` kills the process with `os._exit` at
five points and compares the result byte for byte with a run that was never interrupted, and the PostgreSQL result
with the DuckDB result. DuckDB lets one process write, so the pipeline closes its connection around dbt and the
console reads a snapshot and closes.

Why matching is Python between two dbt builds and not SQL: the rules need bounded subset search, text distance and a
"collect everything, then decide" order; as SQL they would be unreadable and untestable one by one. What SQL is good at
(typing, deduplication, sums, tests) stays in dbt.

## People

The audit log is the only store of decisions: append-only SQLite (triggers refuse UPDATE and DELETE), each entry
hashed over the one before; the current decisions are read off it. `verify` finds changed, missing and inserted
entries; the last hash a run saw is kept in the warehouse, so a log that was cut off or replaced is found as well. A log
with a problem decides nothing and takes nothing: the console says so on every page and the pipeline stops. Console,
command line, pipeline and MCP server read the same log (`TM_AUDIT`), and a running process notices what another one
wrote. Files uploaded to the real books are kept beside the log and loaded by the next run. Somebody who can write to
both the log and the warehouse can still rewrite history. The name in the log is what the person typed at login; there is one shared access code, no
user directory. That is enough for a small office behind its own proxy and not more.

## The model layer

Off unless `TM_MODEL=1` and a key is in the environment, never called while building this. It is asked only about
questions with two or more answers, gets the line and the answers' facts (no customer tokens, no account numbers),
must answer in a fixed schema, and is thrown away unless its choice is one of the offered answers, its two quotes
stand word for word in the line and in *that* answer, and every number in its explanation was given to it. What
survives is shown next to the question. It cannot answer: a prompt injection in a bank text can at worst
produce a wrong opinion about an answer that ties anyway.

## Evaluation

The unit is a case (lines that belong together, or a line to ask about). Matching an ambiguous line is wrong even when
lucky. There are two baselines. `lookup` is what a careful spreadsheet user does with every key and the same settings;
it never matches when two documents fit, so it is seldom wrong and leaves more open. `naive` is the amount+date join.
The first version of this project compared itself with the second one only, and an auditor called that a straw man; he
was right, and on wrong matches the lookup join was better than the engine of that day. Because the author of the engine
wrote the generator, these things try to keep the numbers honest:

* wrong matches are counted per leg and per kind, and nothing is excused: the generator plants payers who withhold
  exactly a listed bank charge; with the setting on the engine books it and is wrong, and it counts;
* two blind sets by other authors, each scored once on frozen code: 31 of 1 835 automatic matches wrong
  (`evals/blind-1`), then, after the fixes, 21 of 2 999 (`evals/blind-2`). Both are training data now, and the code has
  changed again since. No third set is planned;
* a second measurement damages the data without knowing the rules (letters, digits, dates, missing documents).
  It found real weaknesses: order numbers believed against two facts, unknown document numbers ignored;
* `evals/HOLDOUT_FORMAT.md` lets someone else write a blind folder.

Apart from the two blind runs it is circular. Read the results as a regression test.

An invoice paid in three parts is one case. The first engine booked it part by part, which the scorer counted as three
wrong matches. By the format ("exactly these lines belong together") the scorer is right, and one match is also what
an accountant wants to see, so the engine changed and the scorer did not. Every result carries the number under the other
reading as well (`engine_parts_joined`).

Found by tests while building, fixed: single-digit tokens were dropped from company names (so "Tarn Supply 2" matched
"Tarn Supply 3"); the number check of the model layer glued a year to an amount; an invoice in question could be given
to the next payment of the same customer.

## The console

Server-rendered, no script on any page (`script-src 'none'`), charts are SVG from the server. Double-submit is not
needed: the form token is an HMAC of the session id. Bodies are limited while they arrive. In the demo every visitor
reads the shared books until the first change and then gets a copy of their own; at most 40 changed copies are kept.

Visual idea: **the statement line**. A person who keeps books knows a bank statement line and the document next to
it, so every question, open line and own match starts with that line (day, who, bank text, amount) and puts the
document beside it with both sums. Matches are T accounts; a proved total keeps the accountant's double rule. One
accent (petrol) means one thing, "this waits for you or can be pressed"; a status is said in words and shape, not by
a second colour; amounts are monospaced; white ground, graphite text.

What a person can do alone, without touching a rule: answer a question with one press; pick another open document
when the offer is wrong (the pick has to add up like every match); leave a line open with a note; look at a file
before it is written and take a written file back; say what became of a row that could not be read. Each is one
entry in the hashed history and, except the last, can be taken back there. A form that cannot be recorded is shown
again on its own page with what was typed.

## What it deliberately does not do

It does not book, pay, send, file taxes or decide about customers. It does not learn rules from answers: a rule
that was wrong once would be wrong silently. It does not read PDFs or e-mails.
