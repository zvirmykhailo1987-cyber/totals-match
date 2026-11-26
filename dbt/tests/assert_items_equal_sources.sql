{{ config(tags=['marts']) }}
-- items are the source rows, none lost and none invented: same count and same sum in own currency.
-- Rows in a currency without a reference rate are no items; they are listed in rec.excluded and counted here.
with src as (
  select 'orders' as source, currency, count(*) as n, sum(total) as amount from {{ ref('stg_orders') }} where total <> 0 group by currency
  union all
  select 'payouts', currency, count(*), sum(amount) from {{ ref('stg_payouts') }} where amount <> 0 group by currency
  union all
  select 'bank_lines', currency, count(*), sum(amount) from {{ ref('stg_bank_lines') }} where amount <> 0 group by currency
  union all
  select 'invoices', currency, count(*), sum(amount) from {{ ref('stg_invoices') }} where amount <> 0 group by currency
  union all
  select 'order_refunds', currency, count(*), -sum(amount) from {{ ref('stg_order_refunds') }} where amount <> 0 group by currency
  union all
  -- in the payouts leg a line stands with its gross amount; a line with a fee and no gross, with the fee
  select
    'processor_txns',
    settle_currency,
    count(*),
    sum(case when gross <> 0 then gross else -fee end)
  from {{ ref('stg_processor_txns') }}
  where gross <> 0 or fee <> 0
  group by settle_currency
  union all
  select 'ad_spend', currency, count(*), -sum(spend)
  from (
    select platform, day, currency, sum(spend) as spend from {{ ref('stg_ad_spend') }} group by platform, day, currency
  ) as d
  where spend <> 0
  group by currency
),

ours as (
  select
    case
      when kind = 'order' then 'orders'
      when kind = 'payout' then 'payouts'
      when kind = 'bank' then 'bank_lines'
      when kind in ('invoice', 'credit_note') then 'invoices'
      when kind = 'shop_refund' then 'order_refunds'
      when kind = 'ad_spend' then 'ad_spend'
      else 'processor_txns'
    end as source,
    currency,
    count(*) as n,
    sum(amount) as amount
  from {{ ref('fct_items') }}
  where
    (leg = 'sales' and kind in ('order', 'shop_refund'))
    or (leg = 'cash')
    or (leg = 'payouts' and side = 'left')
  group by 1, 2
),

left_out as (
  select source, currency, count(*) as n, sum(amount) as amount from {{ source('rec', 'excluded') }} group by source, currency
),

known as (
  select source, currency, sum(n) as n, sum(amount) as amount
  from (select * from ours union all select * from left_out) as u
  group by source, currency
)

select
  s.source,
  s.currency,
  s.n,
  k.n as items,
  s.amount,
  k.amount as item_amount
from src as s
full outer join known as k on s.source = k.source and s.currency = k.currency
where s.n is null or k.n is null or s.n <> k.n or s.amount <> k.amount
