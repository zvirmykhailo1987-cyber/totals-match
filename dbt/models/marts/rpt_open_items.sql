-- what is not matched, with its age in days at the last day of the data
with last_day as (
  select max(day) as as_of from {{ ref('fct_items') }} where kind in ('bank', 'order', 'charge')
)

select
  i.leg,
  i.side,
  i.item_id,
  i.kind,
  i.day,
  i.currency,
  i.open_amount,
  i.open_base,
  i.status,
  i.ref,
  i.party,
  i.sender,
  i.description,
  cast(d.as_of as date) as as_of,
  cast({{ dbt.datediff('i.day', 'd.as_of', 'day') }} as bigint) as age_days
from {{ ref('fct_items') }} as i
cross join last_day as d
where i.status <> 'matched'
