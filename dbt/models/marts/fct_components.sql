select
  c.match_key,
  c.leg,
  c.kind,
  m.kind as match_kind,
  c.currency,
  c.amount,
  c.base
from {{ source('rec', 'components') }} as c
inner join {{ source('rec', 'matches') }} as m on c.match_key = m.match_key
