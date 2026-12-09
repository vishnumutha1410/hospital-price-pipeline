-- The procedure list for the dashboard: codes priced at 3 or more hospitals.
select
    code_type,
    code,
    any_value(description)              as description,
    count(distinct hospital_name)       as hospitals,
    count(distinct payer_clean)         as payers,
    sum(price_rows)                     as price_rows
from {{ ref('mart_price_compare') }}
group by code_type, code
having count(distinct hospital_name) >= 3
