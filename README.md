# totals-match

**Where is the money, and does it add up?** `totals-match` brings together shop orders, processor lines and
payouts, invoices, ad spend and bank lines of a small business, finds what belongs together, explains every
match, and proves the result to the cent. What it cannot decide without guessing becomes a question for the
accountant, with the answers that would tie.

It comes as a pipeline (incremental loads, dbt models on DuckDB or PostgreSQL, data tests, schedule, report), a
web console, a workbook with live formulas, SQL views for BI, a command line and an MCP server. Rules decide;
a model is off by default and can never answer. Nothing is sent anywhere.

![Overview](docs/screenshot-home.png)

## Results

Rules only, no model was called. Three kinds of evidence, the strongest first.

**1. Blind: the second set, first result.** Another author wrote ten worlds (3 778 cases) from the
[format](evals/HOLDOUT_FORMAT.md) alone, after the fixes of the first round. The frozen code scored them once, on
25 November 2026 ([`evals/blind-2`](evals/blind-2/README.md)). **The circumstances:** the official scoring command crashed
on every world, in the lookup baseline, which compared a time with a day. The figures come from a wrapper that repaired that
one line of the baseline in memory and touched nothing of the engine. **The code has changed since**; no result of the
present code is blind.

| Blind, first run, frozen code | Wrong automatic matches | In them | Decidable cases found | Asked of 314 to be asked |
|---|---|---|---|---|
| **totals-match** | **21 of 2 999 (0.70%, CI 0.46–1.07%)** | **22 802 EUR** | 2 978 of 3 051 (97.6%) | 295 |
| lookup join | 33 of 2 775 (1.19%, CI 0.85–1.67%) | 23 582 EUR | 2 742 of 3 051 (89.9%) | 0 |
| amount + date join | 214 of 2 724 (7.9%, CI 6.9–9.0%) | 81 664 EUR | 2 510 of 3 051 (82.3%) | 0 |

By leg: cash 21 wrong of 1 124, sales 0 of 1 576, payouts 0 of 299 (lookup join: 33 of 971, 0 of 1 508, 0 of 296). 429
questions, 357 of them needed. Wrong were: a retainer and its balance booked as parts (7, which the author of the set calls
contestable), similar names with equal amounts, a discount nobody had mentioned, payouts that came back, returns with a
charge inside. An independent audit of the same code found five ways to a confident wrong match or a lost amount that its
tests had not.

**The first blind set** ([`evals/blind-1`](evals/blind-1/README.md), 24 November 2026, 2 137 cases, the code of that day):
31 wrong of 1 835 (1.7%, CI 1.2–2.4%), 35 683 EUR; with the parts of one invoice counted as one match 17 of 1 826, 11 873
EUR; amount + date join 182 of 1 599. 1 804 of 1 879 found, 44 of 55 asked, 105 questions (57 needed).

**2. The same worlds after the fixes: no longer blind.** Every failure of both sets has been read, so this says that the
fixes work, and what they cost; it predicts nothing. No third blind set is planned.

| The code as it is now | Wrong | Found | Asked of those to be asked | Questions; needed |
|---|---|---|---|---|
| blind set 1, listed charges asked (the default) | 0 of 1 841 | 1 841 of 1 879 (before this round 1 879) | 55 of 55 | 120; 73 (77; 73) |
| blind set 1, listed charges booked | 0 of 1 854 | 1 854 of 1 879 | 55 of 55 | 107; 73 |
| blind set 2, listed charges asked (the default) | 0 of 2 922 | 2 922 of 3 051 (first run 2 978) | 306 of 314 | 537; 368 (429; 357) |
| blind set 2, listed charges booked | 3 of 2 937, 1 733 EUR | 2 934 of 3 051 | 303 of 314 | 522; 365 |

**What got worse on purpose.** Whatever rested on a similar name, a number one digit off or a word is now asked: on set 1
38 decidable cases (10 + 3 listed charges, 4 invoices paid from abroad under a name in other letters, 3 part payments that say so, 3 own transfers under a name that
is not the settings', 4 recalls and bank errors, 2 misspelt payers, 2 numbers that exist nowhere, 2 mistyped order numbers,
2 for a duplicate and its return, 1 credit note issued after the payment, 2 others), on set 2 118: 38 recalls, bank errors
and returned payouts, 21 part payments and retainers, 13 listed charges, 11 relatives, 11 duplicates and their returns, 24
others. Two rules that existed for one row each are gone; on set 1 that costs 1 question (a credit note issued after the
payment) and 2 (a misspelt number). On set 2, 9 prepayments that quote an order and 2 transfers between currencies are
found by no rule and stay in the open list; so do 8 lines that should have been asked about.

**3. Synthetic data by the author of the engine: circular.** Source:
[`evals/results/latest.json`](evals/results/latest.json), recomputed by `python -m totalsmatch.evals --verify`. The main
baseline, the lookup join, is what a careful spreadsheet user does: every key, the same settings, no match when two fit
([`lookup.py`](src/totalsmatch/lookup.py)); the weak one is amount + date, first one wins. The generator's labels are as
before this round, so what is asked now and was booked before counts as not found.

| Five half-year worlds, 36 779 rows | **totals-match** | lookup join | amount + date |
|---|---|---|---|
| **wrong automatic matches** | **2 of 15 457 (0.01%, CI 0.00–0.05%)** | **1 of 14 764 (0.01%)** | 630 of 13 965 (4.5%) |
| EUR in them | 1 085 | 360 | 100 029 |
| wrong per leg: sales, payouts, cash | 0 of 12 369, 0 of 927, 2 of 2 161 | 0, 0, 1 of 1 913 | 519, 0, 111 |
| decidable cases found | 98.9% (CI 98.7–99.1%) | 94.5% | 85.3% |
| bank lines of 2 688 988 EUR: matched | 2 128 980 | 1 945 908 | |
| in question; of it decidable | 226 187; 108 888 | none asked | |
| open although it could be matched | 0 | 291 234 | |
| questions; of them needed | 681; 504 | none | none |

With `"book_listed_charges": true` on the same worlds: 9 wrong of 15 506 (5 904 EUR), found 99.2%, 632 questions (497
needed). The generator lets some payers withhold exactly a listed charge, and nothing in the data tells them apart. That is
why the setting is off unless you switch it on: what a missing amount is, a person says.

**Where the engine is hardly better: wrong matches of the lookup join are as rare** (1 against the engine's 2 here, 4
against 0 on five fresh seeds, 2, 13 and 13 against 1, 2 and 10 on damaged data), and asks nothing. It buys that by leaving 5% of the cases and
291 000 EUR of bank lines unexplained. The engine's own two are a retainer paid early for a month that has no invoice yet,
and one the labels call ambiguous.

| Damaged without knowledge of the rules | wrong: totals-match, lookup, amount + date | found: totals-match, lookup | questions; needed |
|---|---|---|---|
| 5% | 1 of 5 794, 2 of 5 629, 272 of 5 401 | 96.0%, 93.2% | 465; 217 |
| 15% | 2 of 5 419, 13 of 5 292, 279 of 5 311 | 91.3%, 89.0% | 746; 205 |
| 30% | 10 of 4 847, 13 of 4 747, 279 of 5 179 | 83.6%, 81.8% | 1 164; 200 |

(Letters of bank texts change, order numbers vanish or lose a digit, dates slip, documents go missing.) **On damaged texts
the new caution is expensive**: at 30% five of six questions would not have been needed with perfect data, and the engine
finds hardly more than the lookup join. Per case type and per kind of match with intervals: the same file, and the
console's *Quality* page.

**To the cent.** `matched + unmatched + fees = source totals` is a property test
([`tests/test_totals.py`](tests/test_totals.py)) over worlds Hypothesis makes up, damaged worlds, half-loaded states
and random answers of a person; a dbt test on both databases; formulas in the workbook; and recomputed for every page.

**Speed** ([`evals/results/speed.json`](evals/results/speed.json)): 103 929 rows built and matched in 7.9 s on one core of a
laptop (7.6 s per 100 000 rows; more than 30 s while the machine was fully loaded), without loading and dbt. 500 customers
with nearly the same name: under a second (23 s before).

**A month of use** ([`scripts/simulate.py`](scripts/simulate.py),
[`evals/results/simulation.json`](evals/results/simulation.json)): 30 evenings, 1 155 new rows (9 late), through an API
that rate-limits, fails and cuts pages. 51 questions (1.7 an evening), 51 answers by a script that knows the truth, no match
taken back, no wrong automatic match left at the end of all 43 evenings, tied to the cent every evening.

## The console

`python -m totalsmatch.web`, port 8164. The menu, in the words on the screen:

- **Overview** says in one sentence how much of the bank statement is explained, how much waits for a person's answer and
  how much has no document yet, and what to do first.
- **Questions for you**: each shows the statement line next to the document the rules offer; one press records the answer.
  When the right document is not among the offers, **Find the document yourself** searches the open documents by number,
  amount, date or name; the pick is recorded as the person's own match and has to add up like every match. The list keeps
  its filter from one question to the next.
- **Explained** (matches as T accounts with the facts behind them), **No document yet** (open lines by age, with the note
  a person left), **Money to follow up** (alerts, with what each costs and what that number means), **Sales and ads**.
- **Files**: a file is shown before it is written (what it would add, change, skip and leave out, and why), and a written
  file can be taken back whole. Rows that could not be read are listed with the reason.
- **History** (every answer, match and file, each with a way to take it back), **Check the sums** (the proof),
  **How often it is right** (the measurements below).

A form that cannot be recorded stays on its page with what was typed and says what to correct.

| A question | A match | Dark |
|---|---|---|
| ![question](docs/screenshot-question.png) | ![match](docs/screenshot-match.png) | ![dark](docs/screenshot-home-dark.png) |

No page runs a script (`script-src 'none'`); charts are SVG drawn on the server. Every screen was rendered at 1280 and
375 px, light and dark, looked at, and measured for overflow, overlaps, contrast and emptiness
([`scripts/screens.py`](scripts/screens.py), [`evals/results/screens.json`](evals/results/screens.json)). Five-minute tour: [`docs/DEMO.md`](docs/DEMO.md).

## Use

(PowerShell: `$env:TM_DEMO=1; $env:TM_COOKIE_SECURE=0` before the command. The console needs HTTPS unless `TM_COOKIE_SECURE=0`.)

```bash
pip install -c requirements.lock -e .

# the demo: synthetic books, every visitor gets an isolated copy
TM_DEMO=1 TM_COOKIE_SECURE=0 python -m totalsmatch.web             # http://127.0.0.1:8164

# the pipeline: load, dbt, match, dbt, report
python -m totalsmatch.cli demo data/demo                            # writes the synthetic inbox
python -m totalsmatch.cli run --inbox data/demo                     # DuckDB in out/
python -m totalsmatch.cli --warehouse postgresql://USER:PASSWORD@HOST:5432/DB --out out/pg run --inbox data/demo
python -m totalsmatch.cli schedule --inbox data/demo --every-minutes 60
python -m totalsmatch.cli status                                    # runs, batches, rejects, schema changes
python -m totalsmatch.cli tie-out                                   # the proof
python -m totalsmatch.cli questions
python -m totalsmatch.cli alerts
python -m totalsmatch.cli audit                                     # verifies the log, also against the warehouse
python -m totalsmatch.cli resolve 1a2b3c4d --who Ada --why "sent again, complete"   # what could not be read is dealt with
python -m totalsmatch.cli export out/reconciliation.xlsx
python -m totalsmatch.cli match data/demo                           # a folder of CSV, no warehouse

# with the mock REST API (pages, rate limits, errors, schema change) as a second process
python -m totalsmatch.mockapi --port 8169
python -m totalsmatch.cli run --inbox data/demo --api http://127.0.0.1:8169 --today 2026-11-20

python -m totalsmatch.mcp_server                                    # read-only MCP tools over stdio
docker build -t totals-match . && docker run --read-only --tmpfs /tmp -e TM_DEMO=1 -e TM_COOKIE_SECURE=0 -p 8164:8164 totals-match
```

For your own books: an inbox of CSV files (columns: [`evals/HOLDOUT_FORMAT.md`](evals/HOLDOUT_FORMAT.md)) with a
`settings.json` that holds your processors, contracts and known bank charges; `TM_WAREHOUSE` points the console at the
warehouse, `TM_ACCESS_CODE` (8 characters or more) is required instead of `TM_DEMO`. Serve it over HTTPS behind your own
proxy. Wrong settings give wrong explanations; the totals still tie.

`run`, `match` and `schedule` end with exit code 2 when the books tie but not everything is in them: a refused file or API
page, a rejected row, an amount without a reference rate. Each is named, with its reason, in the output, the status, the
report and the console, and counted in the workbook, until the row is read in a later batch or
`totals-match resolve ID --who NAME --why TEXT` says in the log what became of it. The demo data has three such rows.

| Variable | Meaning |
|---|---|
| `TM_WAREHOUSE` | `duckdb:///file` or `postgresql://...`; `TM_FOLDER` reads CSV files instead |
| `TM_SETTINGS` | settings file; without it those of the run that filled the warehouse, or of the folder |
| `TM_AUDIT`, `TM_UPLOADS` | the audit log (default `out/audit.db`), and the files uploaded to real books (default beside it): the same for console, CLI, pipeline and MCP |
| `TM_TIME_ZONE` | the business's time zone for times with an offset (default UTC) |
| `TM_PROXY_HOPS` | reverse proxies in front whose `X-Forwarded-For` is believed (default 0) |
| `TM_LOCK_WAIT_S` | how long a run or a reading command waits for a warehouse in use (30) |
| `TM_DBT_TIMEOUT_S` | when a dbt build that does not end is given up and the run fails (1800) |
| `TM_REFRESH_S` | how often a running console or MCP server looks for a newer run (20) |
| `TM_API_KEY` | bearer key of the REST API |
| `TM_WRITES_PER_IP`, `TM_EXPORTS_PER_IP` | limits per address and ten minutes (120, 20) |
| `TM_MODEL`, `TM_MODEL_MAX_USD` | model opinions on questions: off unless `1`; spend cap per process (0.50) |

BI: views in schema `bi` (`bi_tie_out`, `bi_bank`, `bi_sales`, `bi_open_items`, `bi_alerts`, `bi_fees`), a
[Looker Studio / Power BI guide](bi/LOOKER_STUDIO_POWER_BI.md) with a
[live Looker Studio report](https://lookerstudio.google.com/reporting/3c22706e-f2ba-4982-b7fb-720f1ce2641d) on the views of one demo run, an
[Apps Script sample](bi/apps_script_sample.gs) and the models in the [BigQuery dialect](bigquery/).

Reproduce the numbers:

```bash
python -m totalsmatch.evals --verify               # must equal evals/results/latest.json
python -m totalsmatch.evals --speed                # this machine's speed, rewrites speed.json
python scripts/simulate.py --check                 # must equal evals/results/simulation.json
python scripts/build_bigquery.py --check           # bigquery/ must be what the models translate to
python scripts/xlsx_check.py                       # the workbook, recalculated by LibreOffice
python scripts/e2e_check.py                        # the running console, MCP over stdio, CLI, pipeline + API
python -m totalsmatch.evals --blind evals/blind-2/worlds   # a blind set (no longer blind), as the code is now; also blind-1
pip install playwright && python -m playwright install chromium
python scripts/screens.py                          # screenshots and measurements
python scripts/mutation_check.py                   # every injected bug must break a test (an hour or more)
```

## How it works

```
CSV inbox ─┐                                                    ┌─► console, MCP, CLI
REST API ──┴─► raw versions ─► dbt staging ─► matching ─► dbt marts + tests ─► bi.* views
               (rejects,        (typed,        (Python,     (totals tie)      └─► report, workbook
                control totals)  latest)        proof)
                                                  ▲
                                   audit log: what people answered
```

* **Nothing can leak.** A match that does not tie to the cent cannot be made; what is not matched stays open; both are
  proved again from scratch. Money is `Decimal` end to end; floats are refused.
* **Exact evidence first; likeness and words only ever ask.** A number as written, a name that is equal, an amount to the
  cent; no second explanation, no other line that wants the same document, and no match on a search that was cut short. A
  similar name, a digit off, a word, money that went back, a short payment: a question.
* **Loads are idempotent.** Key and content hash; versions; late rows marked; rejects outstanding until resolved; every batch
  compared with what the warehouse holds; a killed run is finished by the next one, byte for byte.
* **People decide.** Append-only log with a hash chain, checked before every use; an answer holds for the amounts it was
  given for; every answer and undo is an entry and can be taken back.

Why it is built this way: [`docs/DESIGN.md`](docs/DESIGN.md).

## Tested

* **569 tests, coverage 98%** (branches included): one test per matching rule, Hypothesis on amounts, readers, the
  totals and the order of the rows, hostile text in every field, and the warehouse on DuckDB and PostgreSQL 17 with equal
  digests. What the two audits and the blind runs found, with variations: [`tests/test_audit1.py`](tests/test_audit1.py) and
  [`tests/test_audit2.py`](tests/test_audit2.py); of the first 150 tests of the second file 109 fail on the code that audit
  looked at, the others are the other half of a rule: what must still work.
* **Full circle** ([`tests/test_full_cycle.py`](tests/test_full_cycle.py)): a month through the misbehaving API over real
  HTTP, files, dbt, matching, every question answered in the console, undo, a second run, workbook, report, MCP: the
  same numbers everywhere.
* **Crash and recovery** ([`tests/test_pipeline.py`](tests/test_pipeline.py)): the process is killed at five points; the
  next run gives the same digest as one that was never interrupted.
* **255 injected bugs, all caught** ([`scripts/mutation_check.py`](scripts/mutation_check.py)), among them every revert that
  an auditor made and no test had noticed. Eight survived the first run of this round and one was not valid Python; tests
  were added and only those were run again, so most results in
  [`docs/mutation-results.json`](docs/mutation-results.json) are of the code a few small edits earlier, and the ones of SQL
  of the round before (the SQL did not change).
* **Workbook** ([`evals/results/xlsx.json`](evals/results/xlsx.json)): 77 formulas recalculated by LibreOffice, 66
  compared with the engine's Decimal totals; adding one cent to a match turns the verdict.
* **Against the real processes** ([`evals/results/e2e.json`](evals/results/e2e.json)) and against the container, read-only
  and not root ([`evals/results/e2e-container.json`](evals/results/e2e-container.json)).
* ruff, mypy (strict), bandit, pip-audit against the locked dependencies.

## Limits

* **The blind results are those of earlier code.** Everything measured since is on data the author has seen or made. The
  fresh seeds come from the same generator. No third blind set is planned; [`evals/HOLDOUT_FORMAT.md`](evals/HOLDOUT_FORMAT.md)
  lets someone else write one.
* **It asks a lot where texts are bad**: names in another script, abbreviations, missing payers, typed-over numbers, exports
  without the bank's line numbers, recalls, bank errors, part payments. A customer with more than 16 open documents who pays
  without a number is always a question; at 30% damage five of six questions would not be needed with perfect data.
* **It can still be wrong**: a retainer paid early for a month that has no invoice yet pays the old one; an exact number with
  the exact amount is believed from a payer who is no customer; a charge without a number within five minutes of the only
  order of its amount is believed. Undo is one click, but somebody has to notice.
* **With `book_listed_charges: true`** a payer who withholds exactly a listed charge is booked as charged.
* **A line without a partner is only in the open list.** Prepayments that quote an order and transfers between currencies are
  not proposed; a payment by somebody for several others is not asked about.
* **An answer is tied to a line's number.** When another account later brings a line with the same number, both get longer
  ids and an answer given before is reported as stale; it has to be given again.
* **The demo keeps 40 changed copies.** Whoever makes many visitors can push out another visitor's changes; real books are
  not affected.
* **A file with rejected rows that is refused at upload is told to the person in front of it** and not kept; the uploads of
  the console are loaded after the inbox, so of an upload and a newer inbox file the upload counts.
* **Reading names and words has an end.** Names are compared in any script but not transliterated (`Ελληνικά` is not
  `Ellinika`); the words that raise questions are known in English, German, Italian, French and a few more, so a return
  that gives neither document, nor name, nor such a word is not noticed.
* **A line without the bank's number that comes back with another text or another day** is a question or two
  movements: nothing in the file says which.
* **Deletions at the source are not detected**, and an export that starts in the middle of a day can undercount equal
  lines that carry no bank number.
* **Settings are believed**, and one time zone counts for every day and month. Times without an offset are taken as they are.
* **One base currency** (EUR), one legal entity, no VAT or tax logic, no PDF or e-mail reading. Files over 8 MB are refused
  whole. Rates come from a table you load; the synthetic one is invented.
* **Access control is one shared code**; the name in the log is what the person typed. Who can write to both the log and
  the warehouse can rewrite history.
* **Workbook cells are doubles**, as in every spreadsheet; the check cells round to the cent.
* **CI** runs on GitHub (Ubuntu) on every push; before publication every check was run on one Windows machine and in the
  container.
* **Not tested against the live service:** BigQuery (translated and linted with sqlglot only, and nothing writes `rec.*`
  there), Looker Studio's PostgreSQL connector (the live report reads the views exported to Google Sheets), Power BI, Google Apps Script, any real shop, processor, ad platform or bank API (only the mock),
  the Anthropic API (fakes only).

## AI and privacy

* **The code was written with AI agents under the author's direction, tests and reviews.**
* No published number comes from a model, and the tool called none while it was built. With `TM_MODEL=1` and a key in the
  environment, the line and the answers of a question you open (company names, amounts, bank texts; no customer tokens,
  no account numbers) go to the Anthropic API under your key; the opinion is marked and can be wrong.
* Everything else stays in your installation. No telemetry; dbt's is switched off.
* The demo holds synthetic data only. No person, company, processor or platform in it is real.

## Data and licences

Synthetic, generated by [`totalsmatch.synth`](src/totalsmatch/synth.py); no open data set was downloaded. MIT licence,
© 2026 Mykhailo Zvir. Fonts: IBM Plex (OFL). Icons: Lucide (ISC).
