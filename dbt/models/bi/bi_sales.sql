select
  month,
  channel,
  orders,
  sales,
  refunds,
  ad_spend,
  sales - refunds - ad_spend as sales_after_refunds_and_ads
from {{ ref('rpt_sales_by_channel') }}
