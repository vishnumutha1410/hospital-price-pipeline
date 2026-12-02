"""Step 5: read each system's cms-hpt.txt and turn it into a deduplicated list of price files.

cms-hpt.txt is a plain-text file of blocks separated by blank lines:

    location-name: HEART HOSPITAL OF AUSTIN
    source-page-url: https://...
    mrf-url: https://...json?sig=...
    contact-name: ...
    contact-email: ...

Several locations often point at the SAME file (an ER sharing its parent hospital's file),
so we deduplicate by the file URL without its query string (signatures change every run).
"""
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from hpp.config import ROOT
from hpp.http import TIMEOUT, session


@dataclass
class PriceFile:
    system_id: str
    mrf_url: str                      # full URL, including any signature
    file_key: str                     # URL path without the query string: stable identity
    file_name: str
    locations: list[str] = field(default_factory=list)


@dataclass
class DiscoveryResult:
    system_id: str
    cms_hpt_url: str
    status: str                       # "ok", "snapshot" (live failed, saved copy used) or "error"
    http_status: int | None = None
    error: str | None = None
    locations_listed: int = 0
    locations_kept: int = 0
    files: list[PriceFile] = field(default_factory=list)


def parse_cms_hpt(text: str) -> list[dict]:
    """Parse the key: value blocks. Tolerates extra spaces, CRLF line endings and odd casing."""
    entries, current = [], {}
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if line.startswith("#"):
            continue                  # comments, used in saved snapshots
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip().lower()
        if key == "location-name" and "location-name" in current:
            entries.append(current)   # a new block started without a blank line
            current = {}
        current[key] = value.strip()
    if current:
        entries.append(current)
    return [e for e in entries if e.get("mrf-url")]


def file_identity(mrf_url: str) -> tuple[str, str]:
    parts = urlsplit(mrf_url)
    path = unquote(parts.path)
    return f"{parts.netloc}{path}", path.rstrip("/").split("/")[-1]


def dedupe(system_id: str, entries: list[dict], include: str,
           exclude: str | None = None) -> tuple[list[PriceFile], int]:
    pattern = re.compile(include, re.IGNORECASE)
    skip = re.compile(exclude, re.IGNORECASE) if exclude else None
    files: dict[str, PriceFile] = {}
    kept = 0
    for e in entries:
        name = e.get("location-name", "")
        if not pattern.search(name) or (skip and skip.search(name)):
            continue
        kept += 1
        key, fname = file_identity(e["mrf-url"])
        pf = files.setdefault(key, PriceFile(system_id, e["mrf-url"], key, fname))
        pf.locations.append(name)
    return list(files.values()), kept


def _fill(res: DiscoveryResult, system: dict, text: str) -> bool:
    entries = parse_cms_hpt(text)
    if not entries:
        return False
    res.locations_listed = len(entries)
    res.files, res.locations_kept = dedupe(system["id"], entries, system.get("include", ".*"),
                                           system.get("exclude"))
    return True


def discover(system: dict) -> DiscoveryResult:
    """Try the live cms-hpt.txt first. If that fails and the system has a saved snapshot,
    use the snapshot and say so in the result. Never silently pretend the live file worked."""
    res = DiscoveryResult(system["id"], system["cms_hpt_url"], status="error")
    try:
        r = session().get(system["cms_hpt_url"], timeout=TIMEOUT)
        res.http_status = r.status_code
        if r.status_code != 200:
            res.error = f"HTTP {r.status_code}"
        elif _fill(res, system, r.text):
            res.status = "ok"
            return res
        else:
            res.error = "no mrf-url entries found (page may not be a cms-hpt.txt)"
    except Exception as exc:  # network errors are logged, never crash the whole run
        reason = getattr(exc, "args", [""])[0]
        res.error = f"{type(exc).__name__}: {reason}"[:160]

    snapshot = system.get("snapshot")
    if snapshot:
        path = Path(snapshot) if Path(snapshot).is_absolute() else ROOT / snapshot
        if path.exists() and _fill(res, system, path.read_text(encoding="utf-8")):
            res.status = "snapshot"
            res.error = f"live failed ({res.error}); used {snapshot}"
    return res
