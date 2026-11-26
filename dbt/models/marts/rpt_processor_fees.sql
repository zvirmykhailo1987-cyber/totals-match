-- month, processor, card region: what the processor kept, in the settlement currency; on charges and on everything else
select
  cast(date_trunc('month', created_at) as date) as month,
  processor,
  coalesce(nullif(card_region, ''), 'unknown') as card_region,
  settle_currency,
  cast(sum(case when type = 'charge' then 1 else 0 end) as bigint) as charges,
  cast(sum(case when type = 'charge' then gross else 0 end) as decimal(18, 2)) as gross,
  cast(sum(case when type = 'charge' then fee else 0 end) as decimal(18, 2)) as fee,
  cast(sum(case when type = 'charge' then 0 else fee end) as decimal(18, 2)) as other_fee
from {{ ref('stg_processor_txns') }}
group by 1, 2, 3, 4
