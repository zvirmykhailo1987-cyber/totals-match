-- month and channel: what was sold, what was refunded, what the ads of that channel cost
with orders as (
  select
    cast(date_trunc('month', i.day) as date) as month,
    coalesce(nullif(o.channel, ''), 'unknown') as channel,
    count(*) as orders,
    sum(i.base) as sales
  from {{ ref('fct_items') }} as i
  inner join {{ ref('stg_orders') }} as o on i.ref = o.order_id
  where i.leg = 'sales' and i.kind = 'order' and o.status <> 'cancelled'
  group by 1, 2
),

refunds as (
  select
    cast(date_trunc('month', i.day) as date) as month,
    coalesce(nullif(o.channel, ''), 'unknown') as channel,
    -sum(i.base) as refunds
  from {{ ref('fct_items') }} as i
  left join {{ ref('stg_orders') }} as o on i.ref = o.order_id
  where i.leg = 'sales' and i.kind = 'shop_refund'
  group by 1, 2
),

ads as (
  select
    cast(date_trunc('month', day) as date) as month,
    sender as channel,
    -sum(base) as ad_spend
  from {{ ref('fct_items') }}
  where leg = 'cash' and kind = 'ad_spend'
  group by 1, 2
),

keys as (
  select month, channel from orders
  union
  select month, channel from refunds
  union
  select month, channel from ads
)

select
  k.month,
  k.channel,
  cast(coalesce(o.orders, 0) as bigint) as orders,
  cast(coalesce(o.sales, 0) as decimal(18, 2)) as sales,
  cast(coalesce(r.refunds, 0) as decimal(18, 2)) as refunds,
  cast(coalesce(a.ad_spend, 0) as decimal(18, 2)) as ad_spend
from keys as k
left join orders as o on k.month = o.month and k.channel = o.channel
left join refunds as r on k.month = r.month and k.channel = r.channel
left join ads as a on k.month = a.month and k.channel = a.channel
