# hospital-price-pipeline

Hospitals in the US have to publish their prices, including the rates they negotiate with each insurer (45 CFR 180.50). The files exist, but they are huge, inconsistent and hard to use. This project collects them for the Austin metro and turns them into one table where the same procedure can be compared across hospitals and insurers.

**Live dashboard: [austin-hospital-prices.streamlit.app](https://austin-hospital-prices.streamlit.app/)**

Example: a head CT (CPT 70450). UnitedHealthcare's commercial rate for it runs from $96.19 to $2,177 across 18 Austin hospitals, and the median cash price is $2,374.

## Results (Dec 2026)

- 28 of 29 Austin-area hospitals have a price file (33 files, 13 systems). Missing: Austin State Hospital, which publishes nothing.
- 193,831,165 price rows parsed into one schema, 99.0% usable (a dollar price or one derived from the file)
- 1,180 distinct payer and plan names cleaned into 181 payers, each with a type (commercial, Medicare Advantage, Medicaid managed care, and so on)
- A Streamlit dashboard reads the marts through a read-only Snowflake user with its own warehouse and credit cap.
- Loaded into Snowflake and modeled with dbt. Every build runs 10 data tests, including one that fails if any payer name has no label.

## How it works

```
CMS hospital list -> each system's cms-hpt.txt -> price file URLs
        |
stream -> sha256 + gzip -> S3 raw/                      (ingest)
        |
parse JSON/CSV -> one schema + quality status -> S3 curated/ Parquet   (curate)
        |
payer names -> rules + manual fixes + LLM -> payer map -> S3 reference/   (payers)
        |
Snowflake (storage integration, no keys) -> dbt staging views -> marts   (dbt)
```

Every step runs as a GitHub Actions workflow. Files are streamed and never saved locally.

## Cleaning payer names with an LLM

Hospitals write the same insurer dozens of ways ("BCBS", "Blue Cross Blue Shield TX", "BLUE CROSS - PPO"), and the plan name decides the type (Superior STAR is Medicaid, Superior Ambetter is a marketplace plan). Regex alone could not cover 1,180 names, so the labeling runs in layers:

1. Manual overrides (37 rows I checked by hand) always win.
2. Rules (regex for known brands and rental networks) cover 467 names.
3. An LLM picks one clean company name per payer, with the names already chosen passed in so it reuses them. Result: 0 payer names end up with two different clean names.
4. An LLM picks the type for each payer and plan pair, using structured output (tool use) so every answer is one of 12 allowed types.

The map is cached in S3, so reruns only send new names to the model.

Evaluation on names I labeled myself, 3 runs each:

| Model | Test set (15) | Holdout (40) |
|---|---|---|
| Claude Haiku | 14/15 | 25-26/40 |
| Claude Sonnet | 14/15 | 32/40 |

Sonnet was clearly better on hard cases like rental networks and state programs, so the full map uses it. Less than 1% of price rows (1.25M) still have payer type unknown.

## Things I ran into

- St. David's returns 429 to scripts asking for cms-hpt.txt, and Baylor Scott & White's is a 404. Both fall back to saved copies or links from their pricing pages, and the run says so.
- Ascension's ".csv" files are actually ZIPs, and HEAD returns 404 while GET works. Format is detected from the first bytes.
- Some rows say "percent of total billed charges" but fill in a dollar amount, and one hospital lists the same CT scan for the same plan at $28 and $209.70. The pipeline keeps what the file says and marks percent-only rows so they stay out of price comparisons.
- pyarrow's S3 reader failed with a region redirect, so the payer step reads Parquet through boto3 range requests instead.
- Snowflake infers lowercase column names from CSV headers unless told to ignore case, which breaks unquoted SQL.

## Run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                     # 61 tests, no network, AWS or API key needed
hpp discover                  # find price files
hpp ingest                    # stream them to S3
hpp curate                    # parse into Parquet
hpp payers extract            # distinct payer names
hpp payers map                # build the payer map (needs ANTHROPIC_API_KEY)
hpp payers eval --runs 3      # score the labeling
```

Snowflake setup is in `snowflake/setup.sql`, run once by hand. dbt runs from the `dbt` workflow with a key-pair service user.

## Querying

```sql
select hospital_name, payer_clean, payer_type, median_price, median_cash_price
from hpp.marts.mart_price_compare
where code_type = 'CPT' and code = '70450'
order by median_price;
```
