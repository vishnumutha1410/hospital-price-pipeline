# hospital-price-pipeline

US hospitals are required by law to publish their prices, including the rates they negotiate with every insurer. The files exist, but they are huge, inconsistent and close to unusable. This project turns them into one comparable price table for the Austin, TX metro.

**Phase 1 (this commit): find every file and land it in S3.**

```
CMS hospital list (29 Austin-metro hospitals)
        |
        v
each system's /cms-hpt.txt  ->  price-file URLs, deduplicated
        |
        v
stream -> sha256 + gzip on the fly -> S3 multipart upload (raw/)
        |
        v
manifest: one JSON line per file (size, last-modified, hash, format, status)
```

Nothing is written to local disk. Memory stays around 20 MB per file, even for a 1.15 GB file.

## What the real sources looked like (checked 2026-12-01)

| System | What we found |
|---|---|
| St. David's (HCA) | 9 JSON files, 710 MB to 1.15 GB each, about 8.3 GB in total. Several ERs share their parent hospital's file. |
| Ascension Seton | 13 Austin-area locations in a 93-location national list. Files named `.csv` are actually ZIP archives. HEAD returns 404 while GET works. |
| Baylor Scott & White | No `cms-hpt.txt` at the site root (404). Logged as a failure each run. |

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                          # 12 tests, no internet or AWS needed
hpp hospitals                      # CMS list for the region -> data/reference/
hpp discover                       # every price file, deduplicated -> data/discovery.json
hpp ingest --sample-mb 5 --limit 2 # small test upload to S3 (needs S3_BUCKET and AWS keys)
```

Full runs happen in GitHub Actions (`.github/workflows/ingest.yml`) so the data never passes through a laptop.

## Design decisions

- **Deduplicate by URL path, not full URL.** Signed URLs change every run, so the query string can't identify a file.
- **Trust HEAD only when it says 200.** One real server answers HEAD with a 404 page while serving the file to GET.
- **Detect format from the first bytes.** Extensions and content types were wrong in practice.
- **Skip unchanged files.** Same size and last-modified as the last good run means no download.
- **Abort multipart uploads on failure.** A half-written object never appears in the bucket.
- **Manifest keeps the last good state.** A failed run never erases the record of a good one.
