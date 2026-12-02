"""Hospital list from the CMS Hospital General Information dataset (xubh-q36u).

Used as the reference list of hospitals in the region, so coverage gets checked against
something other than my own config.
"""
import csv
from pathlib import Path

from hpp.http import TIMEOUT, session

DATASET_ID = "xubh-q36u"  # CMS Provider Data Catalog: Hospital General Information
API = f"https://data.cms.gov/provider-data/api/1/datastore/query/{DATASET_ID}/0"
FIELDS = ["facility_id", "facility_name", "address", "citytown", "state", "zip_code",
          "countyparish", "hospital_type", "hospital_ownership", "emergency_services"]


def fetch_state(state: str, page_size: int = 500) -> list[dict]:
    """Page through the CMS API and return every hospital in one state."""
    s = session()
    rows, offset = [], 0
    while True:
        params = {
            "limit": page_size,
            "offset": offset,
            "conditions[0][property]": "state",
            "conditions[0][value]": state,
            "conditions[0][operator]": "=",
        }
        r = s.get(API, params=params, timeout=TIMEOUT)
        r.raise_for_status()
        batch = r.json().get("results", [])
        rows.extend(batch)
        if len(batch) < page_size:
            return rows
        offset += page_size


def in_region(rows: list[dict], counties: list[str]) -> list[dict]:
    wanted = {c.upper() for c in counties}
    return [r for r in rows if (r.get("countyparish") or "").upper() in wanted]


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: r["facility_id"]))
