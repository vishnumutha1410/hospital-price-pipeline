"""Look at the first part of each price file and report its layout, without downloading it all.

The CMS template comes in three shapes:
  JSON       one big object: hospital fields, then standard_charge_information
  CSV tall   one row per (item, payer, plan); columns payer_name, plan_name
  CSV wide   one row per item; one column per payer/plan, e.g.
             standard_charge|Aetna|PPO|negotiated_dollar

Rows 1-2 of a CSV are hospital fields (name, version, ...). Row 3 is the real header.

ZIP files keep their table of contents at the end, so for those we read just the end
and the start of the first member using HTTP Range requests.
"""
import csv
import io
import json
import re
import zipfile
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


class RangeFile(io.RawIOBase):
    """A read-only, seekable file over HTTP Range requests (enough for zipfile)."""

    def __init__(self, url: str, s=None):
        self.url, self.s, self.pos = url, s or session(), 0
        r = self.s.get(url, headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"}, timeout=TIMEOUT)
        m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
        if r.status_code != 206 or not m:
            raise OSError(f"server does not support Range requests (HTTP {r.status_code})")
        self.size = int(m.group(1))

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = {0: offset, 1: self.pos + offset, 2: self.size + offset}[whence]
        return self.pos

    def readinto(self, b):
        if self.pos >= self.size:
            return 0
        end = min(self.pos + len(b), self.size) - 1
        r = self.s.get(self.url, headers={"Range": f"bytes={self.pos}-{end}",
                                          "Accept-Encoding": "identity"}, timeout=TIMEOUT)
        data = r.content
        b[: len(data)] = data
        self.pos += len(data)
        return len(data)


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
            with zipfile.ZipFile(RangeFile(pf.mrf_url)) as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
                p.member = names[0] if names else None
                with zf.open(p.member) as f:
                    _content_profile(p, f.read(HEAD_BYTES))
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
