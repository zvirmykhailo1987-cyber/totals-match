select
  a.match_key,
  a.leg,
  a.side,
  a.item_id,
  m.kind as match_kind,
  m.status,
  i.kind as item_kind,
  i.day,
  a.currency,
  a.amount,
  a.base
from {{ source('rec', 'allocations') }} as a
inner join {{ source('rec', 'matches') }} as m on a.match_key = m.match_key
inner join {{ source('rec', 'items') }} as i on a.leg = i.leg and a.item_id = i.item_id
