"""Look at the first part of each price file and report its layout, without downloading it all.

The CMS template comes in three shapes:
  JSON       one big object: hospital fields, then standard_charge_information
  CSV tall   one row per (item, payer, plan); columns payer_name, plan_name
  CSV wide   one row per item; one column per payer/plan, e.g.
             standard_charge|Aetna|PPO|negotiated_dollar

Rows 1-2 of a CSV are hospital fields (name, version, ...). Row 3 is the real header.

ZIP files keep their table of contents at the end, but every member also starts with a small
"local header". So we read the ZIP from the start and unpack the first member as it streams.
Ascension's server ignores HTTP Range requests, so jumping to the end is not an option there.
"""
import csv
import json
import lzma
import re
import struct
import zlib
from dataclasses import asdict, dataclass, field

from hpp.discover import PriceFile
from hpp.http import TIMEOUT, session
from hpp.stream_to_s3 import sniff

HEAD_BYTES = 1024 * 1024  # how much of the (uncompressed) file to look at


@dataclass
class Profile:
    system_id: str
    file_name: str
    container: str = ""          # json | csv | zip | gzip | unknown
    member: str | None = None    # file inside the zip
    layout: str = ""             # json | csv_tall | csv_wide | unknown
    version: str | None = None
    hospital_name: str | None = None
    last_updated_on: str | None = None
    columns: list[str] = field(default_factory=list)
    payer_columns: int = 0       # wide CSV only
    json_keys: list[str] = field(default_factory=list)
    error: str | None = None


def zip_first_member(data: bytes, limit: int = HEAD_BYTES) -> tuple[str, bytes]:
    """Unpack the start of the first file inside a ZIP, from the first bytes of the ZIP only.

    Local file header: signature PK\\x03\\x04, then fixed fields; compression method at
    offset 8, name length at 26, extra-field length at 28, file name from 30.
    """
    if not data.startswith(b"PK\x03\x04") or len(data) < 30:
        raise ValueError("not a zip local file header")
    method = struct.unpack("<H", data[8:10])[0]
    name_len, extra_len = struct.unpack("<HH", data[26:30])
    name = data[30:30 + name_len].decode("utf-8", errors="replace")
    body = data[30 + name_len + extra_len:]
    if method == 0:                       # stored, no compression
        size = struct.unpack("<I", data[18:22])[0]   # 0 when the size comes after the data
        return name, body[: min(size or limit, limit)]
    if method == 8:                       # deflate
        return name, zlib.decompressobj(-15).decompress(body, limit)
    if method == 14:                      # LZMA: 2-byte version, 2-byte props size, props, raw stream
        props_len = struct.unpack("<H", body[2:4])[0]
        props = body[4:4 + props_len]
        filt = lzma._decode_filter_properties(lzma.FILTER_LZMA1, props)
        d = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[filt])
        return name, d.decompress(body[4 + props_len:], limit)
    raise ValueError(f"unsupported zip compression method {method}")


def _head_of_stream(url: str) -> bytes:
    with session().get(url, stream=True, timeout=TIMEOUT, headers={"Accept-Encoding": "identity"}) as r:
        r.raise_for_status()
        buf = b""
        for chunk in r.iter_content(64 * 1024):
            buf += chunk
            if len(buf) >= HEAD_BYTES:
                break
        return buf


def _gunzip_head(data: bytes) -> bytes:
    return zlib.decompressobj(31).decompress(data, HEAD_BYTES)


def _json_profile(p: Profile, text: str) -> None:
    p.layout = "json"
    for k in ("version", "hospital_name", "last_updated_on"):
        m = re.search(rf'"{k}"\s*:\s*"([^"]*)"', text)
        if m:
            setattr(p, k, m.group(1))
    keys = re.findall(r'"([a-z_0-9]+)"\s*:', text)
    p.json_keys = sorted(set(keys))[:60]


WIDE = re.compile(r"^standard_charge\|(.+)\|(.+)\|(negotiated_dollar|negotiated_percentage|"
                  r"negotiated_algorithm|methodology)$", re.I)


def _csv_profile(p: Profile, text: str) -> None:
    lines = text.splitlines()
    rows = list(csv.reader(lines[:3]))
    if len(rows) < 3:
        p.layout, p.error = "unknown", "fewer than 3 lines"
        return
    meta = dict(zip([h.strip().lower() for h in rows[0]], rows[1], strict=False))
    p.version = meta.get("version")
    p.hospital_name = meta.get("hospital_name")
    p.last_updated_on = meta.get("last_updated_on")
    p.columns = [c.strip() for c in rows[2]]
    lower = [c.lower() for c in p.columns]
    p.payer_columns = sum(bool(WIDE.match(c)) for c in p.columns)
    if "payer_name" in lower:
        p.layout = "csv_tall"
    elif p.payer_columns:
        p.layout = "csv_wide"
    else:
        p.layout = "unknown"


def _content_profile(p: Profile, data: bytes) -> None:
    text = data.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith(("{", "[")):
        _json_profile(p, text)
    else:
        _csv_profile(p, text)


def profile_file(pf: PriceFile) -> Profile:
    p = Profile(pf.system_id, pf.file_name)
    try:
        head = _head_of_stream(pf.mrf_url)
        p.container = sniff(head[:2048])
        if p.container == "zip":
            p.member, content = zip_first_member(head)
            _content_profile(p, content)
        elif p.container == "gzip":
            _content_profile(p, _gunzip_head(head))
        else:
            _content_profile(p, head)
    except Exception as exc:  # one bad file should not stop the report
        p.error = f"{type(exc).__name__}: {exc}"[:200]
    return p


def to_dict(p: Profile) -> dict:
    return asdict(p)


def dumps(profiles: list[Profile]) -> str:
    return json.dumps([to_dict(p) for p in profiles], indent=2)
