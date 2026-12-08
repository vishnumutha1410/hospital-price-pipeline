-- Fails if a price row has a payer name that the payer map does not cover.
-- That would mean the Python key and the SQL key disagree, or the map is out of date.
select payer_name, plan_name, count(*) as price_rows
from {{ ref('fct_prices') }}
where payer_name is not null
  and payer_clean is null
group by payer_name, plan_name
