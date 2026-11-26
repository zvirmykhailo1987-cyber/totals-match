-- one row per match with the sums of its two sides and of its components
with sides as (
  select
    match_key,
    sum(case when side = 'left' then base else 0 end) as left_base,
    sum(case when side = 'right' then base else 0 end) as right_base,
    sum(case when side = 'left' then 1 else 0 end) as left_items,
    sum(case when side = 'right' then 1 else 0 end) as right_items
  from {{ source('rec', 'allocations') }}
  group by match_key
),

parts as (
  select
    match_key,
    sum(base) as component_base
  from {{ source('rec', 'components') }}
  group by match_key
)

select
  m.match_key,
  m.leg,
  m.kind,
  m.status,
  m.confirmed_by,
  cast(coalesce(s.left_base, 0) as decimal(18, 2)) as left_base,
  cast(coalesce(s.right_base, 0) as decimal(18, 2)) as right_base,
  cast(coalesce(p.component_base, 0) as decimal(18, 2)) as component_base,
  cast(coalesce(s.left_base, 0) - coalesce(s.right_base, 0) - coalesce(p.component_base, 0) as decimal(18, 2)) as difference,
  cast(coalesce(s.left_items, 0) as bigint) as left_items,
  cast(coalesce(s.right_items, 0) as bigint) as right_items,
  m.why
from {{ source('rec', 'matches') }} as m
left join sides as s on m.match_key = s.match_key
left join parts as p on m.match_key = p.match_key
