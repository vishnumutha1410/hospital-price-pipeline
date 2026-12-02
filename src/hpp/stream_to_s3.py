"""Step 6: stream a price file from the hospital straight into S3, gzipped, never touching disk.

How it works:
  1. HEAD the URL for size and last-modified. If both match the last successful run, skip it.
     Only a 200 answer is trusted: some servers (Ascension) answer HEAD with 404 but serve GET fine.
  2. GET with stream=True and read 1 MB at a time.
  3. Each chunk is hashed (sha256 of the ORIGINAL bytes) and gzip-compressed, unless the file is
     already compressed (a ZIP or gzip, detected from its first bytes), which is stored as-is.
  4. Compressed bytes collect in a buffer; every 8 MB we send one S3 multipart "part".
  5. At the end we complete the multipart upload. If anything fails, we abort it,
     so no half-written object is ever left in the bucket.
Memory stays around 10-20 MB no matter how big the file is.
"""
import hashlib
import re
import time
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from hpp.discover import PriceFile
from hpp.http import TIMEOUT, session

CHUNK = 1024 * 1024          # read 1 MB from the network at a time
PART_SIZE = 8 * 1024 * 1024  # S3 parts must be >= 5 MB, except the last one


@dataclass
class IngestRecord:
    system_id: str
    file_key: str
    file_name: str
    locations: list[str]
    s3_key: str | None
    status: str               # ok | unchanged | sample | error
    http_status: int | None = None
    content_length: int | None = None
    last_modified: str | None = None
    raw_bytes: int = 0
    gzip_bytes: int = 0
    sha256: str | None = None
    detected_format: str | None = None   # json | csv | zip | gzip | unknown, from the first bytes
    seconds: float = 0.0
    error: str | None = None
    ingested_at: str = ""


def slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")


class S3MultipartWriter:
    def __init__(self, s3, bucket: str, key: str):
        self.s3, self.bucket, self.key = s3, bucket, key
        self.upload_id = s3.create_multipart_upload(
            Bucket=bucket, Key=key, ContentType="application/gzip")["UploadId"]
        self.parts, self.buf, self.written = [], bytearray(), 0

    def write(self, data: bytes) -> None:
        self.buf.extend(data)
        while len(self.buf) >= PART_SIZE:
            self._send(bytes(self.buf[:PART_SIZE]))
            del self.buf[:PART_SIZE]

    def _send(self, body: bytes) -> None:
        n = len(self.parts) + 1
        etag = self.s3.upload_part(Bucket=self.bucket, Key=self.key, PartNumber=n,
                                   UploadId=self.upload_id, Body=body)["ETag"]
        self.parts.append({"PartNumber": n, "ETag": etag})
        self.written += len(body)

    def close(self) -> int:
        if self.buf or not self.parts:
            self._send(bytes(self.buf))
            self.buf.clear()
        self.s3.complete_multipart_upload(Bucket=self.bucket, Key=self.key, UploadId=self.upload_id,
                                          MultipartUpload={"Parts": self.parts})
        return self.written

    def abort(self) -> None:
        self.s3.abort_multipart_upload(Bucket=self.bucket, Key=self.key, UploadId=self.upload_id)


def head(url: str) -> tuple[int | None, int | None, str | None]:
    try:
        r = session().head(url, timeout=TIMEOUT, allow_redirects=True,
                           headers={"Accept-Encoding": "identity"})
        if r.status_code != 200:
            return r.status_code, None, None  # don't trust size/date from an error page
        size = r.headers.get("Content-Length")
        return r.status_code, int(size) if size else None, r.headers.get("Last-Modified")
    except Exception:
        return None, None, None  # some servers refuse HEAD; the GET below still works


def sniff(first: bytes) -> str:
    """Identify the real format from magic bytes; file extensions and content types lie."""
    if first.startswith(b"PK\x03\x04"):
        return "zip"
    if first.startswith(b"\x1f\x8b"):
        return "gzip"
    head_txt = first[:2048].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head_txt[:1] in (b"{", b"["):
        return "json"
    if b"," in head_txt.split(b"\n", 1)[0]:
        return "csv"
    return "unknown"


class _Passthrough:
    def compress(self, data: bytes) -> bytes:
        return data

    def flush(self) -> bytes:
        return b""


def is_unchanged(prev: dict | None, size: int | None, last_modified: str | None) -> bool:
    return bool(prev and prev.get("status") == "ok" and size and last_modified
                and prev.get("content_length") == size and prev.get("last_modified") == last_modified)


def ingest_file(s3, bucket: str, pf: PriceFile, ingest_date: str,
                previous: dict | None = None, max_bytes: int | None = None) -> IngestRecord:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rec = IngestRecord(pf.system_id, pf.file_key, pf.file_name, pf.locations, None, "error", ingested_at=now)

    rec.http_status, rec.content_length, rec.last_modified = head(pf.mrf_url)
    if max_bytes is None and is_unchanged(previous, rec.content_length, rec.last_modified):
        rec.status, rec.s3_key, rec.sha256 = "unchanged", previous.get("s3_key"), previous.get("sha256")
        rec.raw_bytes, rec.gzip_bytes = previous.get("raw_bytes", 0), previous.get("gzip_bytes", 0)
        return rec

    folder = "samples" if max_bytes else "raw"
    base = f"{folder}/system={pf.system_id}/ingest_date={ingest_date}/{slug(pf.file_name)}"
    start, writer = time.monotonic(), None
    try:
        # identity = ask the server not to add its own transfer compression, so the bytes we
        # hash are exactly the bytes of the published file
        with session().get(pf.mrf_url, stream=True, timeout=TIMEOUT,
                           headers={"Accept-Encoding": "identity"}) as r:
            rec.http_status = r.status_code
            r.raise_for_status()
            if rec.content_length is None and r.headers.get("Content-Length"):
                rec.content_length = int(r.headers["Content-Length"])
            rec.last_modified = rec.last_modified or r.headers.get("Last-Modified")
            chunks = r.iter_content(CHUNK)
            first = next(chunks, b"")
            rec.detected_format = sniff(first)
            if rec.detected_format in ("zip", "gzip"):
                gz, rec.s3_key = _Passthrough(), f"{base}.{rec.detected_format}"
            else:
                gz, rec.s3_key = zlib.compressobj(6, zlib.DEFLATED, 31), f"{base}.gz"  # 31 = .gz
            writer = S3MultipartWriter(s3, bucket, rec.s3_key)
            digest = hashlib.sha256()
            for chunk in _chain(first, chunks):
                if max_bytes is not None and rec.raw_bytes + len(chunk) > max_bytes:
                    chunk = chunk[: max_bytes - rec.raw_bytes]
                digest.update(chunk)
                rec.raw_bytes += len(chunk)
                writer.write(gz.compress(chunk))
                if max_bytes is not None and rec.raw_bytes >= max_bytes:
                    break
            writer.write(gz.flush())
            rec.gzip_bytes = writer.close()
            writer = None
        rec.sha256 = digest.hexdigest()
        rec.status = "sample" if max_bytes else "ok"
        if rec.status == "ok" and rec.content_length and rec.raw_bytes != rec.content_length:
            rec.status = "error"
            rec.error = f"size mismatch: header {rec.content_length}, read {rec.raw_bytes}"
    except Exception as exc:
        if writer is not None:
            writer.abort()
        rec.error = f"{type(exc).__name__}: {exc}"
    rec.seconds = round(time.monotonic() - start, 1)
    return rec


def _chain(first: bytes, rest):
    if first:
        yield first
    yield from rest


def to_dict(rec: IngestRecord) -> dict:
    return asdict(rec)
