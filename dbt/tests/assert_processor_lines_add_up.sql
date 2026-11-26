{{ config(tags=['staging']) }}
select *
from {{ ref('stg_processor_txns') }}
where gross - fee <> net
