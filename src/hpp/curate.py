"""Raw zone -> curated zone: read each stored price file from S3, parse it, check it,
and write one Parquet file per source file back to S3.

  raw/...                                        what the hospital published (from ingest)
  curated/prices/system=<id>/<file>.parquet      the common price table, quality columns included
  reports/quality/system=<id>.json               rows, usable share, status and issue counts per file
"""
import json
import tempfile
import time
from pathlib import Path

from hpp import parquet_out, quality
from hpp.manifest import read_latest
from hpp.parse import parse_chunks
from hpp.stream_to_s3 import slug

GOOD = ("ok", "unchanged")


def stored_files(s3, bucket: str, system: str | None = None) -> list[dict]:
    """Files whose last full download succeeded (samples are skipped)."""
    rows = [r for r in read_latest(s3, bucket).values()
            if r.get("status") in GOOD and r.get("s3_key", "").startswith("raw/")]
    if system:
        rows = [r for r in rows if r["system_id"] == system]
    return sorted(rows, key=lambda r: (r["system_id"], r["file_name"]))


def s3_chunks(s3, bucket: str, key: str, size: int = 1024 * 1024):
    body = s3.get_object(Bucket=bucket, Key=key)["Body"]
    yield from body.iter_chunks(size)


def curate_file(s3, bucket: str, rec: dict, max_rows: int | None = None) -> dict:
    out_key = f"curated/prices/system={rec['system_id']}/{slug(rec['file_name'])}.parquet"
    tally, start = quality.Tally(), time.time()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "part.parquet"
        rows = (tally.add(quality.check(r)) for r in parse_chunks(s3_chunks(s3, bucket, rec["s3_key"])))
        parquet_out.write(rows, path, rec["system_id"], rec["file_name"], max_rows)
        s3.upload_file(str(path), bucket, out_key)
        parquet_mb = path.stat().st_size / 1e6
    return {"system_id": rec["system_id"], "file_name": rec["file_name"], "raw_key": rec["s3_key"],
            "curated_key": out_key, "seconds": round(time.time() - start, 1),
            "parquet_mb": round(parquet_mb, 1), **tally.to_dict()}


def write_report(s3, bucket: str, system_id: str, results: list[dict]) -> str:
    key = f"reports/quality/system={system_id}.json"
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(results, indent=2).encode())
    return key


def read_reports(s3, bucket: str) -> list[dict]:
    out = []
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="reports/quality/")
    for page in pages:
        for obj in page.get("Contents", []):
            out += json.loads(s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read())
    return out


def duplicate_files(s3, bucket: str) -> list[list[str]]:
    """Groups of stored files with identical content (same sha256)."""
    by_hash: dict[str, list[str]] = {}
    for r in read_latest(s3, bucket).values():
        if r.get("status") in GOOD and r.get("sha256"):
            by_hash.setdefault(r["sha256"], []).append(f"{r['system_id']}/{r['file_name']}")
    return [sorted(v) for v in by_hash.values() if len(v) > 1]
