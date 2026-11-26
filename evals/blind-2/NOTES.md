# Second blind holdout: notes

Written from FORMAT.md alone. The author has seen neither the tool, its generator, the first holdout nor any
audit, and has not run the tool.

* `python generate.py` writes the ten worlds (seeds 7101, 7202 ... 8010 inside; the same bytes on every run).
  Library: `genlib.py`, `gen_cash.py`, `gen_sales.py`, `gen_names.py`.
* `python check_truth.py` re-derives the truth from the CSV files; `--self-test` breaks worlds on purpose.
  It imports nothing of the generator and has its own reading, names, transliteration and rules. It also has
  no list of the case types: a case is judged by its lines only.
* All money is `Decimal`.

## Worlds

| World | Business | Seed | Files | Cases |
|---|---|---:|---|---:|
| w01_bottega_lanza | Italian ceramics workshop | 7101 | cp1252, `;`, `1.234,56`, `5,00-`, dd.mm.yyyy | 317 |
| w02_hafenwerk | German coffee roaster | 7202 | `;`, `-1.234,56`, ISO | 307 |
| w03_yavir | Ukrainian-Polish translators | 7303 | `,`, three scripts, EUR and PLN account, a late bank file | 276 |
| w04_fjordlight | Nordic kayak rental | 7404 | tab, times with +02:00, two processors share payout numbers | 385 |
| w05_blackthorn | English joiner | 7505 | `,`, `(5.00)`, EUR and GBP account, a late invoice file | 262 |
| w06_pixelmoss | Online games over the year end | 7606 | split files, late files with number 10, USD, GBP, JPY | 915 |
| w07_alpenruh | Alpine guesthouse | 7707 | `;`, dd.mm.yyyy, two accounts share line numbers | 294 |
| w08_respire | French yoga studio | 7808 | `;`, comma, invoice numbers of digits only, a late invoice file | 325 |
| w09_zielona | Polish plant wholesaler | 7909 | tab, comma, numbers with slashes, `book_listed_charges: false` | 311 |
| w10_mizu | Importer of Japanese goods, Greece | 8010 | `5.00 DR`, split files, Greek and katakana, USD account | 386 |

3778 cases: 3051 auto, 314 ask, 413 open.

## Judgement calls

Auto, where a tool may reasonably ask:

1. Somebody else pays, but with the right number and the exact amount (`third_party_with_number`, family, sister
   company, katakana, cash slip with number). Two facts: number and amount.
2. A relative names the customer in full in the text (`family_member_names_customer`); a renamed payer shows the old
   name (`customer_renamed_old_name_shown`); the same name in Latin letters (`payer_in_another_script`).
3. `payer_and_amount_own_reference`: payer and amount fit his only open invoice; the number quoted is of his own books
   (no document has it). A number of *another document in the data* is `ask` (`old_number_quoted_again`,
   `number_of_another_customer`), because the rows then contradict each other.
4. `one_payment_all_open_no_number`: payer, and the sum of all he owes to the cent; no other combination makes it.
5. `equal_monthly_one_open_at_a_time`: equal monthly invoices, each paid before the next was issued.
6. `credit_note_netted_not_named`: quotes the invoice, short by exactly his only credit note.
7. `retainer_then_balance`: the first payment has no number; the balance quotes the invoice, the amount of the retainer
   and its day. `retention_and_release` and stage payments: both quote the invoice and make it.
8. `bank_correction_of_amount`: the bank's correction quotes the invoice of the payment; the two lines make it.
9. `order_paid_with_two_cards`: two charges of one order number make the total.
10. `one_line_without_payout_id`: the only unassigned line that makes the payout to the cent.
11. `transfer_own_accounts_fx`: own name on both ends, the foreign amount in the text, the rate within the tolerance.
12. `payment_with_fee_word_in_text`, `customer_named_like_processor`: money in with number, payer and amount.

Ask, where a tool may reasonably book:

1. Anything short that the business has not agreed: withholding tax, CIS, retention not released yet. The text says
   why, but FORMAT.md lets only "a part" pass, and the certificate is not in the data.
2. `discount_not_said`: the agreed percent in the agreed days, but the word is missing.
3. `discount_and_charge_together`, `listed_charge_no_number`, `listed_charge_foreign_payer`.
4. `same_amount_again_no_number`: a second equal payment without number is a double payment or a prepayment. With the
   number it is a duplicate (`auto`, right side only), as FORMAT.md says.
5. `returned_with_charge_inside`: the return is larger than the payment. The invoice and both lines are one case.
6. `two_equal_invoices_two_payments`, also when the payments are a day apart.
7. `similar_names_equal_amount`: initials or a spelling between two customers of one amount, even where one of them
   is nearer.
8. `one_of_two_corrected_after_payment`: only the later version of the invoice is in the data.

Open, where a tool may ask: a processor refund the shop does not know (it names the charge, but there is no document on
the left), money in from the owner, cash takings, a credit of the ad platform, a retainer of a customer without any
invoice, a number that is in no file. Where no document can be a candidate, the case is `open`, not `ask`.

## Where FORMAT.md left room

* "Two accounts that use one number": read per number. Only the numbers that really stand twice carry the prefix.
  Two worlds use it (bank lines in w07, payouts in w04).
* "The invoice of an order paid by card is `ask`": the order and its charge are an `auto` pair, the invoice alone is
  the `ask` case in `sales`, and `open` in `cash`.
* Fee, duplicate, chargeback, adjustment, pair of recalled payments, cancelled order, cancelled invoice: `auto` with one
  side empty.
* A duplicate is the later of two lines that differ in the day (or the minute); equal in every field is `ask`.
* Order paid, refund of an order that was cancelled: the two pairs are separate `auto` cases.
* A payout id, a processor word or the amount of a payout may stand anywhere in the bank text.
* A returned payout is a pair of bank lines; the payout belongs to the line that stayed.
* Slashed dates and renamed columns are not used; every world has all eight files and all columns.
* A key twice in one file is not used in the worlds: FORMAT.md does not say what the bank line of a rejected invoice
  should be.
* Ads billed in another currency always name their period in the text; in the same currency the run of days is unique
  to the cent.
* No card payment is left with nothing but amount and minute: FORMAT.md counts days and amount as two facts in one
  place and refuses an amount alone in another.

## Counts by type

| Leg | Type | Expect | Cases |
|---|---|---|---:|
| cash | identical_bank_rows | ask | 15 |
| cash | fx_margin_too_large | ask | 13 |
| cash | cash_deposit_amount_only | ask | 12 |
| cash | family_member_no_number | ask | 12 |
| cash | similar_names_equal_amount | ask | 12 |
| cash | number_of_another_customer | ask | 11 |
| cash | old_number_quoted_again | ask | 11 |
| cash | listed_charge_foreign_payer | ask | 10 |
| cash | listed_charge_no_number | ask | 10 |
| cash | listed_charge_too_large_a_share | ask | 10 |
| cash | overpaid | ask | 10 |
| cash | two_equal_invoices_one_payment | ask | 10 |
| cash | two_payments_do_not_make_it | ask | 10 |
| cash | unknown_payer_equal_amount | ask | 10 |
| cash | unlisted_charge_deducted | ask | 10 |
| cash | ads_charge_differs | ask | 6 |
| cash | sister_company_no_number | ask | 6 |
| cash | digits_transposed_in_amount | ask | 5 |
| cash | same_amount_again_no_number | ask | 4 |
| cash | two_equal_payouts | ask | 4 |
| cash | discount_not_said | ask | 3 |
| cash | discount_taken_late | ask | 3 |
| cash | discount_too_high | ask | 3 |
| cash | one_of_two_equal_credit_notes | ask | 3 |
| cash | one_payment_two_combinations | ask | 3 |
| cash | payout_short_at_bank | ask | 3 |
| cash | returned_with_charge_inside | ask | 3 |
| cash | two_equal_invoices_two_payments | ask | 3 |
| cash | listed_charge_switched_off | ask | 2 |
| cash | one_invoice_or_two_others | ask | 2 |
| cash | one_of_two_corrected_after_payment | ask | 2 |
| cash | payout_fx_margin_too_large | ask | 2 |
| cash | retention_not_released | ask | 2 |
| cash | subcontractor_deduction_kept | ask | 2 |
| cash | three_numbers_sum_of_two | ask | 2 |
| cash | withholding_tax_kept | ask | 2 |
| cash | cash_deposit_sum_of_two_customers | ask | 1 |
| cash | direct_debit_lump_some_of_equal | ask | 1 |
| cash | discount_and_charge_together | ask | 1 |
| cash | group_leader_no_numbers | ask | 1 |
| cash | own_transfer_one_end_missing | ask | 1 |
| cash | payer_in_katakana_no_number | ask | 1 |
| cash | two_members_one_name | ask | 1 |
| cash | invoice_exact | auto | 358 |
| cash | payout_bank | auto | 207 |
| cash | payer_and_amount | auto | 60 |
| cash | bank_fee | auto | 53 |
| cash | fx_invoice_bank_margin | auto | 38 |
| cash | payout_over_weekend | auto | 35 |
| cash | ads_week | auto | 33 |
| cash | third_party_with_number | auto | 30 |
| cash | one_payment_several_numbers | auto | 23 |
| cash | credit_note_paid_out | auto | 20 |
| cash | payout_fx | auto | 20 |
| cash | bank_error_and_reversal | auto | 16 |
| cash | payment_and_recall | auto | 15 |
| cash | duplicate_payment | auto | 14 |
| cash | listed_charge_deducted | auto | 13 |
| cash | bank_fee_twice_one_day | auto | 12 |
| cash | part_payment_says_so | auto | 12 |
| cash | duplicate_payment_returned | auto | 11 |
| cash | equal_monthly_one_open_at_a_time | auto | 11 |
| cash | family_member_names_customer | auto | 11 |
| cash | family_member_with_number | auto | 11 |
| cash | one_payment_all_open_no_number | auto | 11 |
| cash | ads_week_fx | auto | 10 |
| cash | invoice_cancelled_by_credit_note | auto | 10 |
| cash | paid_in_two_parts | auto | 10 |
| cash | discount_in_time | auto | 9 |
| cash | equal_subscription_payer_decides | auto | 9 |
| cash | prepayment_quotes_order | auto | 9 |
| cash | retainer_then_balance | auto | 9 |
| cash | payout_in_two_bank_lines | auto | 7 |
| cash | credit_note_netted_named | auto | 6 |
| cash | payer_and_amount_own_reference | auto | 6 |
| cash | booked_again_by_bank | auto | 5 |
| cash | cash_deposit_with_number | auto | 5 |
| cash | split_over_weekend | auto | 5 |
| cash | bank_correction_of_amount | auto | 4 |
| cash | customer_renamed_old_name_shown | auto | 4 |
| cash | paid_again_after_recall | auto | 4 |
| cash | two_equal_invoices_number_decides | auto | 4 |
| cash | two_payouts_in_one_bank_line | auto | 4 |
| cash | credit_note_netted_not_named | auto | 3 |
| cash | equal_prices_payer_decides | auto | 3 |
| cash | negative_payout_bank | auto | 3 |
| cash | payer_in_another_script | auto | 3 |
| cash | payout_returned | auto | 3 |
| cash | payout_sent_again | auto | 3 |
| cash | retention_and_release | auto | 3 |
| cash | sister_company_with_number | auto | 3 |
| cash | transfer_own_accounts | auto | 3 |
| cash | bookkeeper_pays_two_customers | auto | 2 |
| cash | one_of_two_corrected_before_payment | auto | 2 |
| cash | payer_in_katakana_with_number | auto | 2 |
| cash | text_in_greek | auto | 2 |
| cash | transfer_own_accounts_fx | auto | 2 |
| cash | customer_named_like_processor | auto | 1 |
| cash | group_leader_with_numbers | auto | 1 |
| cash | instant_transfer_on_sunday | auto | 1 |
| cash | payment_with_fee_word_in_text | auto | 1 |
| cash | stage_payments_complete | auto | 1 |
| cash | unpaid_invoice | open | 74 |
| cash | ads_not_billed | open | 66 |
| cash | rent | open | 17 |
| cash | cash_deposit_takings | open | 12 |
| cash | invoice_of_recalled_payment | open | 11 |
| cash | wages | open | 11 |
| cash | credit_note_not_used | open | 10 |
| cash | invoice_of_card_order | open | 10 |
| cash | number_not_in_the_files | open | 10 |
| cash | payout_not_in_bank_export | open | 6 |
| cash | subsidy | open | 6 |
| cash | supplier | open | 6 |
| cash | tax | open | 5 |
| cash | retainer_before_any_invoice | open | 4 |
| cash | ad_platform_credit | open | 3 |
| cash | bakery | open | 3 |
| cash | customs | open | 3 |
| cash | freelancer | open | 3 |
| cash | freight | open | 3 |
| cash | heating | open | 3 |
| cash | insurance_claim | open | 3 |
| cash | interest | open | 3 |
| cash | laundry | open | 3 |
| cash | owner_money_in | open | 3 |
| cash | owner_money_out | open | 3 |
| cash | peat | open | 3 |
| cash | supplier_rebate | open | 3 |
| cash | tax_refund | open | 3 |
| cash | teacher | open | 3 |
| cash | timber | open | 3 |
| cash | tourist_tax | open | 3 |
| cash | van | open | 3 |
| cash | water | open | 3 |
| cash | fuel | open | 2 |
| cash | grant | open | 2 |
| cash | hosting | open | 2 |
| cash | insurance | open | 2 |
| cash | loan | open | 2 |
| payouts | payout_more_than_its_lines | ask | 3 |
| payouts | payout_short_of_reserve_no_line | ask | 3 |
| payouts | payout_lines | auto | 289 |
| payouts | negative_payout | auto | 7 |
| payouts | one_line_without_payout_id | auto | 3 |
| payouts | not_paid_out_yet | open | 50 |
| sales | cancelled_but_charged | ask | 12 |
| sales | charge_differs_from_order | ask | 12 |
| sales | refund_larger_than_order | ask | 12 |
| sales | two_equal_orders_two_charges | ask | 12 |
| sales | two_equal_refunds | ask | 12 |
| sales | invoice_of_card_order | ask | 10 |
| sales | order_charge | auto | 1219 |
| sales | order_charge_by_token | auto | 96 |
| sales | order_on_invoice | auto | 39 |
| sales | chargeback | auto | 29 |
| sales | refund_full_next_month | auto | 25 |
| sales | duplicate_charge | auto | 24 |
| sales | refund_full | auto | 21 |
| sales | credit_note_of_refund | auto | 20 |
| sales | chargeback_won | auto | 14 |
| sales | cancelled_charged_refunded | auto | 12 |
| sales | cancelled_without_charge | auto | 12 |
| sales | duplicate_charge_returned | auto | 12 |
| sales | order_paid_with_two_cards | auto | 12 |
| sales | refund_partial_next_month | auto | 11 |
| sales | order_on_two_invoices | auto | 10 |
| sales | refund_partial | auto | 10 |
| sales | fee_adjustment | auto | 4 |
| sales | reserve_held | auto | 3 |
| sales | reserve_released | auto | 3 |
| sales | charge_of_unknown_order | open | 12 |
| sales | order_never_charged | open | 12 |
| sales | processor_refund_shop_does_not_know | open | 12 |
| sales | shop_refund_not_executed | open | 12 |

## Check run

check_truth.py: 0 problems in ten worlds; self-test with --n 7: 1774 of 1774 breaks found (30 kinds). An earlier run with --n 4 missed 3 of 1038 and led to more rules; the first run found two discounts with half cents, which were corrected in the generator.
