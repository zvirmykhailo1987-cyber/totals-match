-- Reference rates: the latest version of every row, typed
with latest as (
{{ latest('fx_rates') }}
)
select
  natural_key,
  {{ to_date('day') }} as day,
  currency,
  {{ rate('rate') }} as rate,
  is_late,
  version,
  loaded_at
from latest
