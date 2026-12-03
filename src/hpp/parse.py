"""Turn a price file (JSON, tall CSV or wide CSV) into rows of one common price table.

Each output row is one price for one item at one hospital: either a payer/plan's negotiated
rate, or (when the file lists no payer for that line) just the gross and cash prices.
Everything is streamed, so a 1 GB file never sits in memory.
"""
import csv
import io
import lzma
import struct
import zlib
from collections.abc import Iterable, Iterator
from decimal import Decimal

import ijson

COLUMNS = [
    "hospital_name", "last_updated_on", "template_version",
    "description", "setting", "modifiers",
    "code", "code_type", "codes",
    "drug_unit", "drug_unit_type",
    "gross_charge", "discounted_cash", "min_charge", "max_charge",
    "payer_name", "plan_name",
    "negotiated_dollar", "negotiated_percentage", "negotiated_algorithm", "methodology",
    "median_amount", "p10_amount", "p90_amount", "claim_count",
    "notes",
]
NUMERIC = {"gross_charge", "discounted_cash", "min_charge", "max_charge", "negotiated_dollar",
           "negotiated_percentage", "median_amount", "p10_amount", "p90_amount", "claim_count"}

# Which code to show first when an item has several (CPT is what patients usually search by).
CODE_PRIORITY = ["CPT", "HCPCS", "MS-DRG", "APR-DRG", "NDC", "RC", "ICD", "CDM", "LOCAL"]


def to_number(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float | Decimal):
        return float(value)
    s = str(value).strip().replace("$", "").replace(",", "")
    if s.endswith("%"):
        s = s[:-1]
    try:
        return float(s) if s else None
    except ValueError:
        return None


def clean(value):
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def pick_code(codes: list[tuple[str, str]]) -> tuple[str | None, str | None]:
    if not codes:
        return None, None
    rank = {t: i for i, t in enumerate(CODE_PRIORITY)}
    code, ctype = min(codes, key=lambda c: rank.get((c[1] or "").upper(), len(rank)))
    return code, ctype


def finish(row: dict) -> dict:
    out = {c: row.get(c) for c in COLUMNS}
    for c in NUMERIC:
        out[c] = to_number(out[c])
    for c in COLUMNS:
        if c not in NUMERIC and c != "codes":
            out[c] = clean(out[c])
    return out


# ---------------------------------------------------------------- byte streams

def decompress(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Yield the uncompressed bytes of a plain, gzip or single-member zip stream."""
    it = iter(chunks)
    first = b""
    for chunk in it:
        first += chunk
        if len(first) >= 64 * 1024:
            break
    if first.startswith(b"\x1f\x8b"):
        d = zlib.decompressobj(31)
        yield d.decompress(first)
        for chunk in it:
            yield d.decompress(chunk)
        yield d.flush()
    elif first.startswith(b"PK\x03\x04"):
        yield from _unzip_first_member(first, it)
    else:
        yield first
        yield from it


def _unzip_first_member(first: bytes, it: Iterator[bytes]) -> Iterator[bytes]:
    method = struct.unpack("<H", first[8:10])[0]
    name_len, extra_len = struct.unpack("<HH", first[26:30])
    body = first[30 + name_len + extra_len:]
    if method == 8:
        d = zlib.decompressobj(-15)
        decomp = d.decompress
    elif method == 14:
        props_len = struct.unpack("<H", body[2:4])[0]
        filt = lzma._decode_filter_properties(lzma.FILTER_LZMA1, body[4:4 + props_len])
        d = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[filt])
        body = body[4 + props_len:]
        decomp = d.decompress
    elif method == 0:
        size = struct.unpack("<I", first[18:22])[0]
        if not size:
            raise ValueError("stored zip member without a size in its header")
        yield body[:size]
        remaining = size - len(body[:size])
        for chunk in it:
            if remaining <= 0:
                break
            yield chunk[:remaining]
            remaining -= len(chunk[:remaining])
        return
    else:
        raise ValueError(f"unsupported zip compression method {method}")
    yield decomp(body)
    for chunk in it:
        if d.eof:
            break
        yield decomp(chunk)


class _ChunkReader(io.RawIOBase):
    """File-like wrapper around an iterator of bytes (for csv and ijson)."""

    def __init__(self, chunks: Iterable[bytes]):
        self._it, self._buf = iter(chunks), b""

    def readable(self):
        return True

    def readinto(self, b):
        while not self._buf:
            try:
                self._buf = next(self._it)
            except StopIteration:
                return 0
        n = min(len(b), len(self._buf))
        b[:n], self._buf = self._buf[:n], self._buf[n:]
        return n


def open_text(chunks: Iterable[bytes]) -> io.TextIOBase:
    raw = io.BufferedReader(_ChunkReader(chunks), buffer_size=1024 * 1024)
    return io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")


def open_binary(chunks: Iterable[bytes]) -> io.BufferedReader:
    return io.BufferedReader(_ChunkReader(chunks), buffer_size=1024 * 1024)


# ---------------------------------------------------------------- CSV

def _codes_from_csv(rec: dict) -> list[tuple[str, str]]:
    codes, i = [], 1
    while f"code|{i}" in rec:
        code = clean(rec.get(f"code|{i}"))
        if code:
            codes.append((code, clean(rec.get(f"code|{i}|type")) or ""))
        i += 1
    return codes


def _base_from_csv(rec: dict, meta: dict) -> dict:
    codes = _codes_from_csv(rec)
    code, ctype = pick_code(codes)
    return {
        **meta,
        "description": rec.get("description"),
        "setting": rec.get("setting"),
        "modifiers": rec.get("modifiers"),
        "code": code, "code_type": ctype, "codes": [f"{t}:{c}" for c, t in codes],
        "drug_unit": rec.get("drug_unit_of_measurement"),
        "drug_unit_type": rec.get("drug_type_of_measurement"),
        "gross_charge": rec.get("standard_charge|gross"),
        "discounted_cash": rec.get("standard_charge|discounted_cash"),
        "min_charge": rec.get("standard_charge|min"),
        "max_charge": rec.get("standard_charge|max"),
        "notes": rec.get("additional_generic_notes"),
    }


def _payer_fields(get) -> dict:
    return {
        "negotiated_dollar": get("standard_charge|negotiated_dollar"),
        "negotiated_percentage": get("standard_charge|negotiated_percentage"),
        "negotiated_algorithm": get("standard_charge|negotiated_algorithm"),
        "methodology": get("standard_charge|methodology"),
        "median_amount": get("median_amount") or get("estimated_amount"),   # v2 used estimated_amount
        "p10_amount": get("10th_percentile"),
        "p90_amount": get("90th_percentile"),
        "claim_count": get("count"),
    }


def read_csv(text: io.TextIOBase) -> Iterator[dict]:
    """Rows 1-2: hospital fields. Row 3: the header. Tall if it has payer_name, else wide."""
    reader = csv.reader(text)
    meta_head = [h.strip().lower() for h in next(reader)]
    meta_vals = next(reader)
    m = dict(zip(meta_head, meta_vals, strict=False))
    meta = {"hospital_name": m.get("hospital_name"), "last_updated_on": m.get("last_updated_on"),
            "template_version": m.get("version")}
    header = [h.strip() for h in next(reader)]
    lower = [h.lower() for h in header]
    if "payer_name" in lower:
        yield from _read_tall(reader, lower, meta)
    else:
        yield from _read_wide(reader, header, lower, meta)


def _read_tall(reader, header: list[str], meta: dict) -> Iterator[dict]:
    for values in reader:
        if not any(v.strip() for v in values):
            continue
        rec = dict(zip(header, values, strict=False))
        row = _base_from_csv(rec, meta)
        row["payer_name"], row["plan_name"] = rec.get("payer_name"), rec.get("plan_name")
        row.update(_payer_fields(rec.get))
        yield finish(row)


PER_PAYER_3 = {"median_amount", "10th_percentile", "90th_percentile", "count", "estimated_amount",
               "additional_payer_notes"}


def _wide_columns(header: list[str]) -> dict[tuple[str, str], dict[str, int]]:
    """Map (payer, plan) -> {field name as in a tall file: column index}."""
    pairs: dict[tuple[str, str], dict[str, int]] = {}
    for i, h in enumerate(header):
        parts = [p.strip() for p in h.split("|")]
        if len(parts) == 4 and parts[0].lower() == "standard_charge":
            payer, plan, field = parts[1], parts[2], "standard_charge|" + parts[3].lower()
        elif len(parts) == 3 and parts[0].lower() in PER_PAYER_3:
            payer, plan, field = parts[1], parts[2], parts[0].lower()
        else:
            continue
        pairs.setdefault((payer, plan), {})[field] = i
    return pairs


def _read_wide(reader, header: list[str], lower: list[str], meta: dict) -> Iterator[dict]:
    pairs = _wide_columns(header)
    for values in reader:
        if not any(v.strip() for v in values):
            continue
        rec = dict(zip(lower, values, strict=False))
        base = _base_from_csv(rec, meta)
        emitted = False
        for (payer, plan), cols in pairs.items():
            def get(field, cols=cols, values=values):
                i = cols.get(field)
                return values[i] if i is not None and i < len(values) else None
            fields = _payer_fields(get)
            if not any(clean(v) for v in fields.values()):
                continue                      # this payer has no price for this item
            emitted = True
            yield finish({**base, "payer_name": payer, "plan_name": plan, **fields,
                          "notes": get("additional_payer_notes") or base["notes"]})
        if not emitted:
            yield finish(base)                # gross / cash only


# ---------------------------------------------------------------- JSON

def read_json(stream) -> Iterator[dict]:
    """Stream standard_charge_information items one at a time with ijson."""
    meta = {"hospital_name": None, "last_updated_on": None, "template_version": None}
    keys = {"hospital_name": "hospital_name", "last_updated_on": "last_updated_on",
            "version": "template_version"}
    builder, depth_prefix = None, "standard_charge_information.item"
    for prefix, event, value in ijson.parse(stream, use_float=True):
        if builder is None:
            if prefix in keys and event in ("string", "number"):
                meta[keys[prefix]] = str(value)
            elif prefix == depth_prefix and event == "start_map":
                builder = ijson.ObjectBuilder()
                builder.event(event, value)
            continue
        if prefix == depth_prefix and event == "end_map":
            builder.event(event, value)
            yield from _rows_from_json_item(builder.value, meta)
            builder = None
        else:
            builder.event(event, value)


def _rows_from_json_item(item: dict, meta: dict) -> Iterator[dict]:
    codes = [(clean(c.get("code")), clean(c.get("type")) or "") for c in item.get("code_information") or []]
    codes = [c for c in codes if c[0]]
    code, ctype = pick_code(codes)
    drug = item.get("drug_information") or {}
    for sc in item.get("standard_charges") or []:
        base = {
            **meta,
            "description": item.get("description"),
            "setting": sc.get("setting"),
            "modifiers": ",".join(sc.get("modifier_code") or []) or None,
            "code": code, "code_type": ctype, "codes": [f"{t}:{c}" for c, t in codes],
            "drug_unit": drug.get("unit"), "drug_unit_type": drug.get("type"),
            "gross_charge": sc.get("gross_charge"), "discounted_cash": sc.get("discounted_cash"),
            "min_charge": sc.get("minimum"), "max_charge": sc.get("maximum"),
            "notes": sc.get("additional_generic_notes"),
        }
        payers = sc.get("payers_information") or []
        if not payers:
            yield finish(base)
        for p in payers:
            yield finish({
                **base,
                "payer_name": p.get("payer_name"), "plan_name": p.get("plan_name"),
                "negotiated_dollar": p.get("standard_charge_dollar"),
                "negotiated_percentage": p.get("standard_charge_percentage"),
                "negotiated_algorithm": p.get("standard_charge_algorithm"),
                "methodology": p.get("methodology"),
                "median_amount": p.get("median_amount", p.get("estimated_amount")),
                "p10_amount": p.get("10th_percentile"), "p90_amount": p.get("90th_percentile"),
                "claim_count": p.get("count"),
                "notes": p.get("additional_payer_notes") or base["notes"],
            })


# ---------------------------------------------------------------- entry point

def parse_chunks(chunks: Iterable[bytes]) -> Iterator[dict]:
    """Detect the layout from the first bytes and yield price rows."""
    data = decompress(chunks)
    first = b""
    for chunk in data:
        first += chunk
        if first.lstrip(b"\xef\xbb\xbf \t\r\n"):
            break
    rest = _prepend(first, data)
    if first.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"{", b"["):
        yield from read_json(open_binary(rest))
    else:
        yield from read_csv(open_text(rest))


def _prepend(first: bytes, it: Iterator[bytes]) -> Iterator[bytes]:
    yield first
    yield from it
