-- Bank lines: the latest version of every row, typed
with latest as (
{{ latest('bank_lines') }}
)
select
  natural_key,
  line_id,
  account,
  {{ to_date('booked_on') }} as booked_on,
  currency,
  {{ money('amount') }} as amount,
  counterparty,
  text,
  is_late,
  version,
  loaded_at
from latest
