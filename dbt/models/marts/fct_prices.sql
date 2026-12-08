-- Every price with its clean payer. This is the table to query.
select
    p.system_id,
    p.hospital_name,
    p.code_type,
    p.code,
    p.description,
    p.setting,
    p.modifiers,
    p.payer_name,
    p.plan_name,
    m.payer_clean,
    coalesce(m.payer_type, case when p.payer_name is null then 'no_payer' end) as payer_type,
    m.label_source,
    p.gross_charge,
    p.discounted_cash,
    p.negotiated_dollar,
    p.negotiated_percentage,
    p.negotiated_algorithm,
    p.methodology,
    p.price_status,
    p.effective_price,
    p.last_updated_on,
    p.source_file
from {{ ref('stg_prices') }} p
left join {{ ref('stg_payer_map') }} m
    on p.payer_key = m.payer_key
