{#
  Same key as hpp.payers.key() in Python: lower case, anything that is not a letter,
  digit, underscore, space, + or & becomes a space, runs of spaces become one, trimmed.
  "Blue Cross  Blue Shield Of Texas." and "blue cross blue shield of texas" match.
#}
{% macro norm_name(col) -%}
    trim(regexp_replace(
        regexp_replace(lower(coalesce({{ col }}, '')), '[^a-z0-9_[:space:]+&]', ' '),
        '[[:space:]]+', ' '))
{%- endmacro %}

{% macro payer_key(payer_col, plan_col) -%}
    {{ norm_name(payer_col) }} || '|' || {{ norm_name(plan_col) }}
{%- endmacro %}
