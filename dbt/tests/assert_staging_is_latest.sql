{{ config(tags=['staging']) }}
-- staging holds the latest version of every key: the same count and the same money as the raw tables, read another way
with raw_latest as (
  select
    'orders' as source,
    currency as currency,
    count(*) as n,
    sum(cast(total as decimal(18, 2))) as amount
  from {{ source('raw', 'orders') }} as t
  where version = (select max(u.version) from {{ source('raw', 'orders') }} as u where u.natural_key = t.natural_key)
  group by currency
  union all
  select
    'order_refunds' as source,
    currency as currency,
    count(*) as n,
    sum(cast(amount as decimal(18, 2))) as amount
  from {{ source('raw', 'order_refunds') }} as t
  where version = (select max(u.version) from {{ source('raw', 'order_refunds') }} as u where u.natural_key = t.natural_key)
  group by currency
  union all
  select
    'processor_txns' as source,
    settle_currency as currency,
    count(*) as n,
    sum(cast(net as decimal(18, 2))) as amount
  from {{ source('raw', 'processor_txns') }} as t
  where version = (select max(u.version) from {{ source('raw', 'processor_txns') }} as u where u.natural_key = t.natural_key)
  group by settle_currency
  union all
  select
    'payouts' as source,
    currency as currency,
    count(*) as n,
    sum(cast(amount as decimal(18, 2))) as amount
  from {{ source('raw', 'payouts') }} as t
  where version = (select max(u.version) from {{ source('raw', 'payouts') }} as u where u.natural_key = t.natural_key)
  group by currency
  union all
  select
    'invoices' as source,
    currency as currency,
    count(*) as n,
    sum(cast(amount as decimal(18, 2))) as amount
  from {{ source('raw', 'invoices') }} as t
  where version = (select max(u.version) from {{ source('raw', 'invoices') }} as u where u.natural_key = t.natural_key)
  group by currency
  union all
  select
    'bank_lines' as source,
    currency as currency,
    count(*) as n,
    sum(cast(amount as decimal(18, 2))) as amount
  from {{ source('raw', 'bank_lines') }} as t
  where version = (select max(u.version) from {{ source('raw', 'bank_lines') }} as u where u.natural_key = t.natural_key)
  group by currency
  union all
  select
    'ad_spend' as source,
    currency as currency,
    count(*) as n,
    sum(cast(spend as decimal(18, 2))) as amount
  from {{ source('raw', 'ad_spend') }} as t
  where version = (select max(u.version) from {{ source('raw', 'ad_spend') }} as u where u.natural_key = t.natural_key)
  group by currency
),

staged as (
  select 'orders' as source, currency as currency, count(*) as n, sum(total) as amount from {{ ref('stg_orders') }} group by currency
  union all
  select 'order_refunds' as source, currency as currency, count(*) as n, sum(amount) as amount from {{ ref('stg_order_refunds') }} group by currency
  union all
  select 'processor_txns' as source, settle_currency as currency, count(*) as n, sum(net) as amount from {{ ref('stg_processor_txns') }} group by settle_currency
  union all
  select 'payouts' as source, currency as currency, count(*) as n, sum(amount) as amount from {{ ref('stg_payouts') }} group by currency
  union all
  select 'invoices' as source, currency as currency, count(*) as n, sum(amount) as amount from {{ ref('stg_invoices') }} group by currency
  union all
  select 'bank_lines' as source, currency as currency, count(*) as n, sum(amount) as amount from {{ ref('stg_bank_lines') }} group by currency
  union all
  select 'ad_spend' as source, currency as currency, count(*) as n, sum(spend) as amount from {{ ref('stg_ad_spend') }} group by currency
)

select
  r.source,
  r.currency,
  r.n,
  s.n as staged,
  r.amount,
  s.amount as staged_amount
from raw_latest as r
full outer join staged as s on r.source = s.source and r.currency = s.currency
where r.n is null or s.n is null or r.n <> s.n or r.amount <> s.amount
