"""Every run writes a manifest: one JSON line per file, describing exactly what happened.

  manifests/ingest/run_ts=<timestamp>.jsonl   history, never overwritten
  manifests/ingest/latest.jsonl               the last known state of every file

The next run reads latest.jsonl to skip files that have not changed.
"""
import json

LATEST = "manifests/ingest/latest.jsonl"


def read_latest(s3, bucket: str) -> dict[str, dict]:
    try:
        body = s3.get_object(Bucket=bucket, Key=LATEST)["Body"].read().decode()
    except s3.exceptions.NoSuchKey:
        return {}
    rows = [json.loads(line) for line in body.splitlines() if line.strip()]
    return {r["file_key"]: r for r in rows}


def write_run(s3, bucket: str, run_ts: str, records: list[dict], latest: dict[str, dict]) -> str:
    body = "\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n"
    key = f"manifests/ingest/run_ts={run_ts}.jsonl"
    s3.put_object(Bucket=bucket, Key=key, Body=body.encode())
    for r in records:
        if r["status"] in ("ok", "unchanged"):  # keep the last good state; errors never erase it
            latest[r["file_key"]] = r
        elif r["file_key"] not in latest:
            latest[r["file_key"]] = r
    merged = "\n".join(json.dumps(v, sort_keys=True) for v in latest.values()) + "\n"
    s3.put_object(Bucket=bucket, Key=LATEST, Body=merged.encode())
    return key
