-- Invoices: the latest version of every row, typed
with latest as (
{{ latest('invoices') }}
)
select
  natural_key,
  invoice_id,
  {{ to_date('issued_on') }} as issued_on,
  {{ to_date('due_on') }} as due_on,
  customer_name,
  currency,
  {{ money('amount') }} as amount,
  order_ref,
  is_late,
  version,
  loaded_at
from latest
