-- One procedure, every hospital, every payer: the table behind "where is this cheapest for my plan?"
-- Only usable prices (ok or derived) for standard billing codes.
select
    code_type,
    code,
    any_value(description)                  as description,
    hospital_name,
    system_id,
    setting,
    payer_clean,
    payer_type,
    count(*)                                as price_rows,
    min(effective_price)                    as min_price,
    median(effective_price)                 as median_price,
    max(effective_price)                    as max_price,
    median(discounted_cash)                 as median_cash_price,
    median(gross_charge)                    as median_gross_charge
from {{ ref('fct_prices') }}
where price_status in ('ok', 'derived')
  and code_type in ('CPT', 'HCPCS', 'MS-DRG', 'APR-DRG')
  and payer_clean is not null
group by code_type, code, hospital_name, system_id, setting, payer_clean, payer_type
