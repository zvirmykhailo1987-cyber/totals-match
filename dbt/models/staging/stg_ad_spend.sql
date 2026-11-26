-- Ad spend: the latest version of every row, typed
with latest as (
{{ latest('ad_spend') }}
)
select
  natural_key,
  platform,
  {{ to_date('day') }} as day,
  campaign,
  currency,
  {{ money('spend') }} as spend,
  {{ whole('clicks') }} as clicks,
  {{ whole('impressions') }} as impressions,
  is_late,
  version,
  loaded_at
from latest
