-- Shop orders: the latest version of every row, typed
with latest as (
{{ latest('orders') }}
)
select
  natural_key,
  order_id,
  {{ to_ts('created_at') }} as created_at,
  currency,
  {{ money('total') }} as total,
  customer_ref,
  payment_method,
  status,
  channel,
  country,
  is_late,
  version,
  loaded_at
from latest
