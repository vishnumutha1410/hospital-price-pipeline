import gzip
import hashlib
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
import pytest
from moto import mock_aws

from hpp import manifest
from hpp.discover import PriceFile
from hpp.stream_to_s3 import ingest_file, to_dict

BUCKET = "test-bucket"
PAYLOAD = os.urandom(3 * 1024 * 1024) + b'{"x":1}' * 1_500_000  # ~13.5 MB: forces several S3 parts


class Handler(BaseHTTPRequestHandler):
    def _headers(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.send_header("Last-Modified", "Tue, 20 Oct 2026 23:29:31 GMT")
        self.end_headers()

    def do_HEAD(self):
        self._headers()

    def do_GET(self):
        self._headers()
        try:
            self.wfile.write(PAYLOAD)
        except (BrokenPipeError, ConnectionResetError):
            pass  # sample mode hangs up early on purpose

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/74-2781812_TEST_standardcharges.json"
    srv.shutdown()


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def price_file(url):
    return PriceFile("test-system", url, "host/74-2781812_TEST_standardcharges.json",
                     "74-2781812_TEST_standardcharges.json", ["Test Hospital"])


def test_full_file_round_trips_exactly(s3, server_url):
    rec = ingest_file(s3, BUCKET, price_file(server_url), "2026-12-01")
    assert rec.status == "ok", rec.error
    assert rec.raw_bytes == len(PAYLOAD)
    assert rec.sha256 == hashlib.sha256(PAYLOAD).hexdigest()
    stored = s3.get_object(Bucket=BUCKET, Key=rec.s3_key)["Body"].read()
    assert len(stored) == rec.gzip_bytes
    assert gzip.decompress(stored) == PAYLOAD  # what is in S3 is exactly what the hospital published


def test_unchanged_file_is_skipped(s3, server_url):
    first = to_dict(ingest_file(s3, BUCKET, price_file(server_url), "2026-12-01"))
    again = ingest_file(s3, BUCKET, price_file(server_url), "2026-12-02", previous=first)
    assert again.status == "unchanged"
    assert again.s3_key == first["s3_key"]


def test_sample_mode_stops_early(s3, server_url):
    rec = ingest_file(s3, BUCKET, price_file(server_url), "2026-12-01", max_bytes=2 * 1024 * 1024)
    assert rec.status == "sample"
    assert rec.raw_bytes == 2 * 1024 * 1024
    assert rec.s3_key.startswith("samples/")


def test_failed_download_leaves_nothing_behind(s3, monkeypatch):
    import requests

    from hpp import stream_to_s3
    monkeypatch.setattr(stream_to_s3, "session", requests.Session)  # no retries, so the test is fast
    rec = ingest_file(s3, BUCKET, price_file("http://127.0.0.1:9/nothing.json"), "2026-12-01")
    assert rec.status == "error"
    assert s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads") is None
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


def test_manifest_keeps_last_good_state(s3):
    good = {"file_key": "k", "status": "ok", "s3_key": "raw/a.gz"}
    manifest.write_run(s3, BUCKET, "t1", [good], {})
    bad = {"file_key": "k", "status": "error", "s3_key": None}
    manifest.write_run(s3, BUCKET, "t2", [bad], manifest.read_latest(s3, BUCKET))
    assert manifest.read_latest(s3, BUCKET)["k"]["status"] == "ok"


# --- Behaviour seen on Ascension's real server on 2026-12-01 -------------------------------
# HEAD answers 404 with a 103-byte error page, GET serves the file, and the ".csv" is a ZIP.
import io  # noqa: E402
import zipfile  # noqa: E402

_buf = io.BytesIO()
with zipfile.ZipFile(_buf, "w", zipfile.ZIP_DEFLATED) as _z:
    _z.writestr("741109643_ascension-seton_standardcharges.csv", "description,code\nMRI,70551\n" * 50_000)
ZIP_BYTES = _buf.getvalue()


class AscensionLikeHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(404)
        self.send_header("Content-Length", "103")
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(len(ZIP_BYTES)))
        self.end_headers()
        self.wfile.write(ZIP_BYTES)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def ascension_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), AscensionLikeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/741109643_ascension-seton_standardcharges.csv"
    srv.shutdown()


def test_head_404_does_not_fake_a_size_mismatch(s3, ascension_url):
    pf = PriceFile("ascension-seton", ascension_url, "k", "741109643_ascension-seton_standardcharges.csv", [])
    rec = ingest_file(s3, BUCKET, pf, "2026-12-01")
    assert rec.status == "ok", rec.error
    assert rec.content_length == len(ZIP_BYTES)  # taken from the GET, not the 404 HEAD


def test_zip_mislabelled_as_csv_is_stored_as_is(s3, ascension_url):
    pf = PriceFile("ascension-seton", ascension_url, "k", "741109643_ascension-seton_standardcharges.csv", [])
    rec = ingest_file(s3, BUCKET, pf, "2026-12-01")
    assert rec.detected_format == "zip"
    assert rec.s3_key.endswith(".csv.zip")
    stored = s3.get_object(Bucket=BUCKET, Key=rec.s3_key)["Body"].read()
    assert stored == ZIP_BYTES  # not gzipped a second time


def test_sniff():
    from hpp.stream_to_s3 import sniff
    assert sniff(b'{"hospital_name":"X"}') == "json"
    assert sniff(b"\xef\xbb\xbfdescription,code\n") == "csv"
    assert sniff(b"PK\x03\x04rest") == "zip"
    assert sniff(b"\x1f\x8b\x08") == "gzip"
