# Holdout format

For an author who writes a blind holdout **without reading the engine or the generator**. A holdout is a
folder; one command scores it:

```bash
python -m totalsmatch.evals --folder path/to/holdout --out evals/results/holdout.json
```

It prints and writes: whether everything ties, precision and recall with counts and 95% Wilson intervals,
wrong automatic matches (count, share, euro; per leg and per kind of match), how many ambiguous cases were
asked, per case type, what the bank lines in question and open sum to, and the same for two baselines
without questions: a careful lookup join and the naive amount+date join. Please do not tune the folder
after seeing a score; score it once.

Several worlds: one folder each, below one folder, and `--blind path/to/all` scores each on its own and adds
the counts up. Nothing is shared between worlds.

## Files

All CSV, UTF-8 (or cp1252), comma, semicolon or tab. Any file may be split into several (`bank_lines-1.csv`,
`bank_lines-2.csv`): all `<source>*.csv` are read in the order of the numbers in their names (2 before 10), and
a row of a later file replaces the row with the same key. Within one file a key stands once: two different
rows under one key are both rejected. Keys: `order_id`, `refund_id`, `processor` + `txn_id`, `processor` +
`payout_id`, `invoice_id`, `account` + `line_id`, `platform` + `day` + `campaign`, `day` + `currency`.

Amounts are text such as `1234.56` or `1.234,56` (one convention per column of a file), with one sign at most
(`-5.00`, `5.00-`, `(5.00)`, `5.00 DR`). Dates are ISO, or `31.12.2026`, or slashed dates that show which part is
the day; a time follows after a space or a `T`, and an offset is read into UTC. Currencies: EUR (base), USD,
GBP, CHF, PLN, SEK, DKK, NOK, CZK, JPY. Optional columns may be missing or empty. Column names are the ones
below; a few renamings are understood, do not test them here.

| File | Columns (bold = required) |
|---|---|
| `orders` | **order_id**, **created_at** (date and time), **currency**, **total**, customer_ref (opaque token), **payment_method** (`card`, `paylink`, `invoice`), **status** (`paid`, `cancelled`), channel, country |
| `order_refunds` | **refund_id**, **order_id**, **created_at**, **currency**, **amount** (positive) |
| `processor_txns` | **txn_id**, **processor**, **type** (`charge`, `refund`, `chargeback`, `chargeback_reversal`, `fee_adjustment`), **created_at**, currency and amount (what the customer saw), **settle_currency**, **gross**, **fee**, **net** (= gross - fee; refunds and chargebacks negative), order_ref, payout_id, customer_ref, card_region, related_txn (the charge a refund or chargeback belongs to) |
| `payouts` | **payout_id**, **processor**, **arrival_date**, **currency**, **amount** (net), status |
| `invoices` | **invoice_id**, **issued_on**, **due_on**, **customer_name**, **currency**, **amount** (negative = credit note), order_ref |
| `bank_lines` | line_id, **account**, **booked_on**, **currency**, **amount** (signed), counterparty, text |
| `ad_spend` | **platform**, **day**, **campaign**, **currency**, **spend**, clicks, impressions |
| `fx_rates` | **day**, **currency**, **rate** (EUR per 1 unit; at least one per week and currency, starting a week before the first row) |

`settings.json` is what the business knows about its own contracts. All keys are optional:

```json
{
 "name": "Any shop",
 "processors": {"cardway": ["CARDWAY"]},
 "methods": {"card": "cardway", "paylink": "paylink"},
 "platforms": {"adnet": ["ADNET"]},
 "bank_fee_words": ["ACCOUNT FEE"],
 "incoming_charges": ["12.00", "15.00"],
 "fx_tolerance": "0.02",
 "discount_percent": "0.02", "discount_days": 10, "discount_words": ["DISCOUNT"],
 "fees": {"cardway/eu": {"percent": "0.014", "fixed": "0.25"}},
 "chargeback_fee": {"cardway": "15.00"},
 "payout_days": 5
}
```

`processors` and `platforms` map a name to the words its bank lines carry. `incoming_charges` are the
charges banks are known to deduct from incoming transfers. A payment that names an invoice and is short by exactly this
much is `ask`; with `"book_listed_charges": true` it is `auto` when it comes from the customer, in euro, at most a twentieth
of what was due, its text holds nothing besides the number and the name, the customer has no open credit note, and the
gap is not the discount as well; a payout short by such a charge likewise. `fx_tolerance` is relative. `fees` keys are
`processor/card_region`; they are the contract, they raise alerts and change no match. `payouts.status` is
shown, never used.

## truth.json

```json
{"cases": [
 {"id": "c1", "leg": "cash", "type": "invoice_exact", "expect": "auto", "left": ["invoice:INV-7"], "right": ["bank:B12"], "amount": "480.00"},
 {"id": "c2", "leg": "cash", "type": "two_equal_invoices", "expect": "ask", "left": ["invoice:INV-8", "invoice:INV-9"], "right": ["bank:B13"], "pivot": ["bank:B13"]},
 {"id": "c3", "leg": "cash", "type": "rent", "expect": "open", "left": [], "right": ["bank:B14"], "pivot": ["bank:B14"]}
]}
```

* `leg`: `sales` (orders, shop refunds | processor lines, invoices of orders), `payouts` (processor lines |
  payouts) or `cash` (payouts, invoices, credit notes, ad days | bank lines).
* `expect`:
  * `auto` — exactly these lines belong together, and a careful accountant would book it without asking;
  * `ask` — the documents allow more than one explanation, or none without guessing;
  * `open` — there is nothing in the data it belongs to.
* `type` is free text; scores are reported per type. `amount` is optional and only for people; other keys of a
  case are ignored.
* Ids: `order:<order_id>`, `shop_refund:<refund_id>`, `txn:<txn_id>`, `payout:<payout_id>`,
  `invoice:<invoice_id>` (credit notes too), `bank:<line_id>`, `ad:<platform>|<day>|<currency>` (all campaigns
  of a day are one line). Give bank lines a `line_id`.
* Two accounts (or two processors) that use one number: `bank:<account>/<line_id>`, `txn:<processor>/<txn_id>`,
  `payout:<processor>/<payout_id>`. Otherwise without the prefix.
* A line stands in at most one case of a leg. An invoice that is paid in parts is **one** case with all the
  payments, as far as they came: `auto` when they make the invoice; a payment that is short is `ask`, whatever it says. Lines that cannot be told apart (two equal invoices,
  two equal payments) are one `ask` case with several pivots.
* Only a `right` side: a duplicate payment or charge, its return (a case of its own), a chargeback, a chargeback
  won back (a case of its own, not a pair), a bank fee, and in `sales` a `fee_adjustment`.
* Two lines of the `right` side and no `left`: the two ends of a transfer between own accounts, `auto` when both carry the
  business's own name (`name` in the settings), else `ask`. A payment and its recall, a bank's error and its reversal, a
  payout that came back: one `ask` case with both lines as pivots. The invoice of a recalled payment is `open`.
* Only a `left` side: a cancelled order without a charge (a charged one is `ask` unless the shop refunded it in
  full); and an invoice with the credit note that cancels it (same customer, order and amount).
* In `sales`, an invoice belongs to the order it names when the order was bought on invoice, several invoices
  that make the order together included; a credit note belongs to the shop refund of the same order and amount.
  The invoice of an order paid by card is `ask`.
* `open` cases: one line each. `pivot` is the line a person would be asked about: the bank line, the processor
  line, or the payout (in `payouts`). Default: the `right` side; for a line that stands on the left, give it.
* A document nobody paid, a day of ads not billed, a processor line not paid out: `open`, one case per line.
* Two bank rows that are equal in every field (account, day, amount, payer, text) are `ask`, except bank fees:
  paid twice and exported twice look the same.

## How it is counted

An automatic match is right only when it holds exactly the lines of an `auto` case. An automatic match that
touches the pivot of an `ask` case is wrong, lucky or not. Lines that are in no case and are matched
automatically count as wrong, so list everything. A question about an `open` or `auto` line is not wrong, it is
counted as a question that was not needed. `engine_parts_joined` in the result counts matches that share a line
(an invoice booked part by part) as one; the first number is always the strict one.

What a careful accountant books without asking, as this format means it: two facts that do not depend on each
other (a number, the payer, a processor's name, a customer token, the days, the amount) and no second
explanation with the same facts. An amount alone is never enough; nor is a number with another amount, a name that is only
similar, or a word.

The two blind sets in this folder were written for earlier texts of this format, in which listed charges were booked
unless the settings said no, a payment that said it was a part was `auto`, and so were recalls (`blind-2/FORMAT.md` is the
text its author had). They are scored with their own labels: what is a question now counts there as not found.

## Ideas worth testing

Payers who quote the wrong number; a payment for two invoices of which one was corrected later; a customer
whose name changed; a processor that changes its fee mid-month; payouts across a year end; a bank export with
a day missing; refunds larger than the order; equal subscriptions paid on one day; an invoice in a
currency the bank converted badly; documents in a language nobody expected.
