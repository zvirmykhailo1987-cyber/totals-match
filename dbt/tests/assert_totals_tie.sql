{{ config(tags=['marts']) }}
-- to the cent: no leg may have a difference, and every total splits into matched, in question and open
select *
from {{ ref('rpt_tie_out') }}
where
  difference <> 0
  or left_total <> left_matched + left_question + left_open
  or right_total <> right_matched + right_question + right_open
