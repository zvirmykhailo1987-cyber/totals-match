-- the share is worked out in whole cents, half up: no division of decimals, which the warehouses round differently
with cents as (
  select
    *,
    cast(gross * 100 as bigint) as gross_c,
    cast(fee * 100 as bigint) as fee_c
  from {{ ref('rpt_processor_fees') }}
)

select
  month,
  processor,
  card_region,
  settle_currency,
  charges,
  gross,
  fee,
  other_fee,
  cast(case when gross_c > 0 then {{ int_div('200000 * fee_c + gross_c', '2 * gross_c') }} end * cast(0.001 as decimal(4, 3)) as decimal(9, 3)) as fee_percent
from cents
