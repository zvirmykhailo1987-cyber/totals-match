-- every bank line and what it turned out to be
select
  i.item_id as bank_line,
  i.day,
  i.party as counterparty,
  i.description,
  i.currency,
  i.amount,
  i.base,
  i.status,
  a.match_kind,
  a.match_key,
  coalesce(a.base, 0) as explained_base,
  i.open_base
from {{ ref('fct_items') }} as i
left join {{ ref('fct_allocations') }} as a on i.leg = a.leg and i.item_id = a.item_id
where i.leg = 'cash' and i.side = 'right'
