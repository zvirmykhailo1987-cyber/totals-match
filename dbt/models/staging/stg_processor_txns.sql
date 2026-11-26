-- Processor balance lines: the latest version of every row, typed
with latest as (
{{ latest('processor_txns') }}
)
select
  natural_key,
  txn_id,
  processor,
  type,
  {{ to_ts('created_at') }} as created_at,
  currency,
  {{ money('amount') }} as amount,
  settle_currency,
  {{ money('gross') }} as gross,
  {{ money('fee') }} as fee,
  {{ money('net') }} as net,
  order_ref,
  payout_id,
  customer_ref,
  card_region,
  related_txn,
  is_late,
  version,
  loaded_at
from latest
