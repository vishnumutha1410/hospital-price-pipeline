-- One row per payer/plan key: the clean payer name and what kind of coverage it is.
select
    {{ payer_key('payer_name', 'plan_name') }} as payer_key,
    payer                                      as payer_clean,
    type                                       as payer_type,
    confident                                  as is_confident,
    source                                     as label_source
from {{ source('raw', 'payer_map') }}
-- "ROWS" is quoted because ROWS is a reserved word in Snowflake
qualify row_number() over (partition by payer_key order by "ROWS" desc nulls last) = 1
