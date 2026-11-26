-- every item of every leg with what is still open of it
select
  i.leg,
  i.side,
  i.item_id,
  i.kind,
  i.day,
  i.currency,
  i.amount,
  i.base,
  i.open_amount,
  i.open_base,
  i.base - i.open_base as matched_base,
  i.status,
  i.ref,
  i.party,
  i.sender,
  i.description
from {{ source('rec', 'items') }} as i
