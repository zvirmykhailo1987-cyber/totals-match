# Connecting a BI tool

**Partly tested.** Looker Studio: a [live report](https://lookerstudio.google.com/reporting/3c22706e-f2ba-4982-b7fb-720f1ce2641d)
(30.11.2026) reads `bi_tie_out`, `bi_sales` and `bi_open_items` of one demo run, exported to Google Sheets and connected with the
Google Sheets connector and owner's credentials. The PostgreSQL connector below and Power BI are written from the tools'
public documentation and have not been tried. The views themselves are built and tested by dbt on DuckDB and PostgreSQL.

## What to connect to

The schema `bi` (PostgreSQL) or the dataset `bi` (BigQuery, see below). Views, one row grain each:

| View | One row per | Use for |
|---|---|---|
| `bi_tie_out` | leg | the proof: `difference` must be 0.00, show it as a scorecard |
| `bi_bank` | bank line and match | what every bank line turned out to be |
| `bi_sales` | month and channel | sales, refunds, ad spend, what is left |
| `bi_open_items` | open line | ageing (`age_band`), amounts still open |
| `bi_alerts` | alert | cost and what the number means; do not add up different meanings |
| `bi_fees` | month, processor, card region, currency | effective fee against the contract |

All amounts are `DECIMAL(18,2)`. In Power BI choose **Fixed decimal number** for them, not *Decimal number*
(which is a float). In Looker Studio numbers are shown from the source; aggregate in the view, not in a
calculated field, when cents matter.

## Looker Studio

1. Create a user that can only read (its rights on these tables survive the pipeline's next run): `GRANT USAGE ON SCHEMA bi TO reader; GRANT SELECT ON ALL TABLES IN SCHEMA bi TO reader;`
2. Add data, PostgreSQL connector, host, port, database, the reader, TLS on. (Looker Studio connects from the
   internet: allow only its published addresses, or use BigQuery.)
3. One data source per view. Set `day` / `month` to *Date*, amounts to *Currency EUR*.
4. Page 1: scorecards `bi_tie_out.difference` (sum, must be 0.00), open items, alerts per meaning. Page 2: `bi_sales`
   by month and channel. Page 3: `bi_open_items` by `age_band`, with the line list. Page 4: `bi_fees`.

## Power BI

1. Get data, PostgreSQL, *Import*; select the six views.
2. Model: no relationships are needed except `bi_bank[bank_line]` to `bi_open_items[item_id]` (one to many, single
   direction) if you want to drill.
3. Measure for the traffic light: `Ties = IF(SUM(bi_tie_out[difference]) = 0, "Ties to the cent", "DOES NOT TIE")`.
4. Schedule the refresh after the pipeline run.

## BigQuery

`bigquery/*.sql` are the same models in the BigQuery dialect: translated and linted with sqlglot
(`scripts/build_bigquery.py --check`), **not run on live BigQuery**. Load `raw.*` with the loader of your choice
(every column is STRING except the bookkeeping ones). **Nothing here writes `rec.*` to BigQuery**: the matching step
writes it to DuckDB or PostgreSQL, and you would have to export those seven tables and load them yourself. Then run
the files in order.
