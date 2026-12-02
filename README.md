# hospital-price-pipeline

Hospitals in the US have to publish their prices, including the rates they negotiate with each insurer (45 CFR 180.50). The files exist, but they are big, inconsistent and hard to use. This project collects them for the Austin metro and turns them into one table that can be compared across hospitals.

## Status

- Done: finding every price file and loading it into S3
- Next: parsing the JSON/CSV files into one schema

Coverage, checked against the CMS hospital list for Travis, Williamson, Hays, Bastrop and Caldwell counties (Dec 2026):

- 28 of 29 hospitals have a price file (33 unique files, 13 systems)
- Missing: Austin State Hospital. No cms-hpt.txt and no price file found anywhere.

## How it works

```
CMS hospital list
        |
each system's cms-hpt.txt  ->  price file URLs (deduplicated)
        |
stream  ->  sha256 + gzip  ->  S3 multipart upload
        |
manifest (one JSON line per file)
```

Files are streamed straight to S3 and never saved locally. Full runs go through GitHub Actions.

## Things I ran into

- St. David's returns 429 to scripts asking for cms-hpt.txt (a browser works). When the live fetch fails the pipeline uses a dated copy of the file, and the run output says so.
- Baylor Scott & White's cms-hpt.txt is a 404. Their five Austin files are linked from their pricing page, so those links are saved the same way.
- Ascension's ".csv" files are actually ZIPs, and HEAD returns 404 while GET works. Format is detected from the first bytes, and HEAD is only trusted on a 200.
- Ascension's and Georgetown Behavioral's lists include hospitals in other states, which slipped through a loose filter at first. There's a test for that now.
- Price file URLs carry signatures that change, so files are deduplicated on the URL path.

## Run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                            # 18 tests, no network or AWS needed
hpp hospitals                        # CMS hospital list -> data/reference/
hpp discover                         # price files -> data/discovery.json
hpp coverage                         # CMS list vs. what was found -> data/coverage.csv
hpp ingest --sample-mb 5 --limit 2   # small upload test (needs S3_BUCKET and AWS keys)
```
