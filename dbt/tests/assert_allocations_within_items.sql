{{ config(tags=['marts']) }}
-- no item gives away more than it has, and what is open is exactly the rest
with given as (
  select
    leg,
    item_id,
    sum(amount) as amount,
    sum(base) as base
  from {{ ref('fct_allocations') }}
  group by leg, item_id
)

select
  i.item_id,
  i.amount,
  g.amount as allocated
from {{ ref('fct_items') }} as i
left join given as g on i.leg = g.leg and i.item_id = g.item_id
where
  i.amount - coalesce(g.amount, 0) <> i.open_amount
  or i.base - coalesce(g.base, 0) <> i.open_base
  or abs(coalesce(g.amount, 0)) > abs(i.amount)
