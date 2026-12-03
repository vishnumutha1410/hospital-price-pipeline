import gzip
import io
import json

import boto3
import pyarrow.parquet as pq
from moto import mock_aws

from hpp import curate
from hpp.manifest import LATEST

CSV = ("hospital_name,last_updated_on,version\nTest Hospital,2026-11-01,3.0.0\n"
       "description,code|1,code|1|type,setting,standard_charge|gross,payer_name,plan_name,"
       "standard_charge|negotiated_dollar,standard_charge|negotiated_percentage\n"
       "MRI brain,70551,CPT,outpatient,3000,Aetna,PPO,1200,\n"
       "MRI brain,70551,CPT,outpatient,,Cigna,HMO,,60\n")


def setup(s3):
    s3.create_bucket(Bucket="test-bucket", CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
    s3.put_object(Bucket="test-bucket", Key="raw/system=a/f.csv.gz", Body=gzip.compress(CSV.encode()))
    records = [
        {"file_key": "h/f.csv", "system_id": "a", "file_name": "f.csv", "status": "ok",
         "s3_key": "raw/system=a/f.csv.gz", "sha256": "abc"},
        {"file_key": "h/g.csv", "system_id": "a", "file_name": "g.csv", "status": "ok",
         "s3_key": "raw/system=a/g.csv.gz", "sha256": "abc"},          # same content as f.csv
        {"file_key": "h/s.csv", "system_id": "a", "file_name": "s.csv", "status": "sample",
         "s3_key": "samples/system=a/s.csv.gz", "sha256": "zzz"},
    ]
    s3.put_object(Bucket="test-bucket", Key=LATEST, Body="\n".join(json.dumps(r) for r in records).encode())


@mock_aws
def test_curate_writes_parquet_and_report():
    s3 = boto3.client("s3", region_name="us-east-2")
    setup(s3)
    files = curate.stored_files(s3, "test-bucket")
    assert [f["file_name"] for f in files] == ["f.csv", "g.csv"]          # the sample is skipped

    res = curate.curate_file(s3, "test-bucket", files[0])
    assert (res["rows"], res["usable_share"]) == (2, 0.5)
    assert res["status"] == {"ok": 1, "percent_only": 1}
    body = s3.get_object(Bucket="test-bucket", Key=res["curated_key"])["Body"].read()
    t = pq.read_table(io.BytesIO(body))
    assert t.column("price_status").to_pylist() == ["ok", "percent_only"]
    assert t.column("system_id").to_pylist() == ["a", "a"]

    curate.write_report(s3, "test-bucket", "a", [res])
    assert curate.read_reports(s3, "test-bucket")[0]["rows"] == 2


@mock_aws
def test_duplicate_files_by_sha256():
    s3 = boto3.client("s3", region_name="us-east-2")
    setup(s3)
    assert curate.duplicate_files(s3, "test-bucket") == [["a/f.csv", "a/g.csv"]]
