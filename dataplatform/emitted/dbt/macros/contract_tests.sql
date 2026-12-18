{#
  The generic tests a data contract needs that neither dbt_utils nor dbt_expectations has. Each one
  restates a check dataplatform/contract_checks.py generates, with the same semantics: an
  expectation whose value is NULL fails, as `IS NOT TRUE` does there. A test returns the rows that
  break it.
#}

{% macro _joined_on(join) -%}
  {%- for column in join %}other.{{ adapter.quote(column) }} = this.{{ adapter.quote(column) }}{% if not loop.last %} and {% endif %}{% endfor -%}
{%- endmacro %}

{# consistent_with: each row (`this`) against the row of `to` (`other`) it joins to. #}
{% test consistent_with(model, to, join, expect) %}
select this.*
from {{ model }} as this
join {{ to }} as other on {{ _joined_on(join) }}
where not coalesce(({{ expect }}), false)
{% endtest %}

{# reconciles_with: each row against every row of `to` that joins to it, taken together; `expect` aggregates over `other`. #}
{% test reconciles_with(model, to, join, expect) %}
select this.*
from {{ model }} as this
left join {{ to }} as other on {{ _joined_on(join) }}
group by all
having not coalesce(({{ expect }}), false)
{% endtest %}

{# source_fields: every delivered record carries exactly the declared fields, null or not. #}
{% test source_fields(model, raw_record, fields) %}
with declared(field) as (
  values {% for field in fields %}('{{ field }}'){% if not loop.last %}, {% endif %}{% endfor %}
),
carried as (
  select unnest(json_keys({{ adapter.quote(raw_record) }})) as field
  from {{ model }}
)
select 'lacks ' || d.field as problem
from {{ model }} as m, declared as d
where not list_contains(json_keys(m.{{ adapter.quote(raw_record) }}), d.field)
union all
select 'carries the undeclared field ' || field
from carried
where field not in (select field from declared)
{% endtest %}

{# quarantine_empty: the table this one sets rows aside in holds none. #}
{% test quarantine_empty(model, quarantine) %}
select * from {{ quarantine }}
{% endtest %}

{#
  fresh_rows: at least `min_fresh_rows` rows are no older than `max_age_hours`, and none is stamped
  more than `max_future_skew_minutes` ahead. Measured from var('as_of') when it is set, else now.
#}
{% test fresh_rows(model, column, max_age_hours, min_fresh_rows, max_future_skew_minutes) %}
{%- set now = "timestamp '" ~ var('as_of') ~ "'" if var('as_of') else "cast(current_timestamp as timestamp)" -%}
with stamped as (
  select cast(replace(cast({{ adapter.quote(column) }} as varchar), 'Z', '') as timestamp) as stamped_at
  from {{ model }}
)
select count(*) filter (where stamped_at >= {{ now }} - interval ({{ max_age_hours * 60 }}) minute) as fresh_rows,
       'fewer than {{ min_fresh_rows }} rows inside the age limit' as problem
from stamped
having count(*) filter (where stamped_at >= {{ now }} - interval ({{ max_age_hours * 60 }}) minute) < {{ min_fresh_rows }}
union all
select count(*), 'stamped more than {{ max_future_skew_minutes }} minutes ahead'
from stamped
where stamped_at > {{ now }} + interval ({{ max_future_skew_minutes }}) minute
having count(*) > 0
{% endtest %}

{#
  overdue: no row for which `rows_where` holds has a `column` more than `max_age_hours` before the build time.
  Measured from var('as_of') when it is set, else now, as fresh_rows is.
#}
{% test overdue(model, rows_where, column, max_age_hours) %}
{%- set now = "timestamp '" ~ var('as_of') ~ "'" if var('as_of') else "cast(current_timestamp as timestamp)" -%}
select *
from {{ model }}
where ({{ rows_where }})
  and cast(replace(cast({{ adapter.quote(column) }} as varchar), 'Z', '') as timestamp) < {{ now }} - interval ({{ max_age_hours * 60 }}) minute
{% endtest %}
