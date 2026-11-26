{% macro generate_schema_name(custom_schema_name, node) -%}
  {{ custom_schema_name | trim if custom_schema_name else target.schema }}
{%- endmacro %}

{# canonical text to typed columns; '' is missing #}
{% macro money(col) -%} cast(nullif({{ col }}, '') as decimal(18, 2)) {%- endmacro %}
{% macro rate(col) -%} cast(nullif({{ col }}, '') as decimal(18, 6)) {%- endmacro %}
{% macro to_date(col) -%} cast(nullif({{ col }}, '') as date) {%- endmacro %}
{% macro to_ts(col) -%} cast(nullif({{ col }}, '') as timestamp) {%- endmacro %}
{% macro whole(col) -%} cast(nullif({{ col }}, '') as bigint) {%- endmacro %}

{# whole numbers, the rest dropped #}
{% macro int_div(a, b) -%}
{%- if target.type == 'duckdb' -%} (({{ a }}) // ({{ b }})) {%- else -%} (({{ a }}) / ({{ b }})) {%- endif -%}
{%- endmacro %}

{# the latest version of every key #}
{% macro latest(table) -%}
select * from (
  select t.*, row_number() over (partition by natural_key order by version desc) as rn
  from {{ source('raw', table) }} as t
) as v
where rn = 1
{%- endmacro %}
