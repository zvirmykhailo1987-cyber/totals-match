-- Processor payouts: the latest version of every row, typed
with latest as (
{{ latest('payouts') }}
)
select
  natural_key,
  payout_id,
  processor,
  {{ to_date('arrival_date') }} as arrival_date,
  currency,
  {{ money('amount') }} as amount,
  status,
  is_late,
  version,
  loaded_at
from latest
