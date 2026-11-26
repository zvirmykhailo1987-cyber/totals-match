-- the proof, per leg: left matched = right matched + components, and every total = matched + in question + open
with items as (
  select
    leg,
    sum(case when side = 'left' then base else 0 end) as left_total,
    sum(case when side = 'left' then matched_base else 0 end) as left_matched,
    sum(case when side = 'left' and status = 'question' then open_base else 0 end) as left_question,
    sum(case when side = 'left' and status <> 'question' then open_base else 0 end) as left_open,
    sum(case when side = 'right' then base else 0 end) as right_total,
    sum(case when side = 'right' then matched_base else 0 end) as right_matched,
    sum(case when side = 'right' and status = 'question' then open_base else 0 end) as right_question,
    sum(case when side = 'right' and status <> 'question' then open_base else 0 end) as right_open
  from {{ ref('fct_items') }}
  group by leg
),

parts as (
  select
    leg,
    sum(base) as components
  from {{ ref('fct_components') }}
  group by leg
)

select
  i.leg,
  cast(i.left_total as decimal(18, 2)) as left_total,
  cast(i.left_matched as decimal(18, 2)) as left_matched,
  cast(i.left_question as decimal(18, 2)) as left_question,
  cast(i.left_open as decimal(18, 2)) as left_open,
  cast(i.right_total as decimal(18, 2)) as right_total,
  cast(i.right_matched as decimal(18, 2)) as right_matched,
  cast(i.right_question as decimal(18, 2)) as right_question,
  cast(i.right_open as decimal(18, 2)) as right_open,
  cast(coalesce(p.components, 0) as decimal(18, 2)) as components,
  cast(i.left_matched - i.right_matched - coalesce(p.components, 0) as decimal(18, 2)) as difference
from items as i
left join parts as p on i.leg = p.leg
