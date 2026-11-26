-- Shop refunds: the latest version of every row, typed
with latest as (
{{ latest('order_refunds') }}
)
select
  natural_key,
  refund_id,
  order_id,
  {{ to_ts('created_at') }} as created_at,
  currency,
  {{ money('amount') }} as amount,
  is_late,
  version,
  loaded_at
from latest
