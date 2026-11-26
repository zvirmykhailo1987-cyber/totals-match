select
  o.*,
  case
    when o.age_days < 0 then 'not due yet'
    when o.age_days <= 7 then '0-7 days'
    when o.age_days <= 30 then '8-30 days'
    when o.age_days <= 60 then '31-60 days'
    else 'over 60 days'
  end as age_band
from {{ ref('rpt_open_items') }} as o
