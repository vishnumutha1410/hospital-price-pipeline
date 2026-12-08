"""Clean up payer names: "BCBS TX | Star KM" -> Blue Cross Blue Shield of Texas, medicaid_managed.

Three layers, cheapest first:
  1. config/payer_map.csv   answers we already have (manual fixes win over everything)
  2. rules                  plain patterns for the obvious names, free and repeatable
  3. LLM                    only for what is left, and every answer is saved back to the map

So a name goes to the model once. The map is a normal CSV in the repo, so it can be
read, reviewed and fixed by hand like any other code.
"""
import csv
import io
import json
import os
import re
from collections import Counter
from pathlib import Path

TYPES = ["commercial", "medicare", "medicare_advantage", "medicaid", "medicaid_managed", "chip",
         "marketplace", "va_tricare", "rental_network", "employer_plan", "other", "unknown"]
MAP_COLUMNS = ["payer_name", "plan_name", "payer", "type", "confident", "source", "rows"]
DEFAULT_MODEL = "claude-haiku-5-5"

PROMPT = """You label US health insurance payers from Texas hospital price files.

Each numbered line is: payer_name | plan_name | company: the payer's clean name.
For each line, return:
- payer: copy the company given on the line
- type: one of commercial, medicare, medicare_advantage, medicaid, medicaid_managed,
  chip, marketplace, va_tricare, rental_network, employer_plan, other, unknown
- confident: true or false

Rules for type:
- Medicare itself (traditional, Part A/B) = medicare. Texas Medicaid itself = medicaid.
- STAR, STAR Kids, STAR+PLUS = medicaid_managed. CHIP = chip.
- MM, Med Adv, Medicare Advantage = medicare_advantage. HIX, exchange, ACA = marketplace.
- PPO, HMO, POS, EPO or Traditional from a normal insurer = commercial,
  unless the name also says Medicare, Medicaid, STAR or CHIP.
- rental_network is only for companies whose business is renting a provider network to
  other plans (MultiPlan, HealthSmart, First Health). A word like Network or Team in an
  insurer's name or plan name does not make it a rental network.
- A company that is not an insurer (a store, a bank, a credit union, a school district)
  paying for its own employees = employer_plan.
- Workers' comp, county indigent programs, state programs, prisons, other hospitals,
  labs, and billing categories that are not coverage (provider liable, charity) = other.
- Use unknown only when there is truly no hint. Set confident false when unsure.

Return one label for every line number."""

BRAND_PROMPT = """You clean up payer names from Texas hospital price files.

For each numbered payer name, return:
- payer: the clean name people would recognize: the insurance brand on the card
  (UnitedHealthcare, not UnitedHealth Group), or the clean name of the organization
  if it is not an insurer (a network, an employer, a county or state program, a hospital)
- confident: true or false

Rules:
- The same company always gets the same spelling. If the company is already in
  KNOWN NAMES, reuse that name exactly. Product lines of one company get the company
  name: DELL STAR and DELL CHIP are both the same plan company.
- Drop plan codes, dates, region tags and words like PPO, HMO, STAR, CHIP, Exchange,
  Team, Choice or Plus that describe a product, not the company.
- If the example plan shows the company works through an insurer
  ("... MANAGEMENT SOLUTIONS-AETNA"), the payer is that insurer.

Return one label for every line number."""

TOOL = {
    "name": "record_labels",
    "description": "Record one label per input line.",
    "input_schema": {
        "type": "object",
        "properties": {"labels": {"type": "array", "items": {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "payer": {"type": "string"},
                           "type": {"type": "string", "enum": TYPES},
                           "confident": {"type": "boolean"}},
            "required": ["n", "payer", "type", "confident"]}}},
        "required": ["labels"]},
}


def key(payer_name: str | None, plan_name: str | None) -> tuple[str, str]:
    """Same pair, written differently, gives the same key."""
    def norm(s):
        return re.sub(r"\s+", " ", re.sub(r"[^\w\s+&]", " ", (s or "").lower())).strip()
    return norm(payer_name), norm(plan_name)


# ---------- layer 2: rules ----------

BRANDS = [  # (pattern on payer_name, clean brand)
    (r"\bblue ?cross|\bbcbs", "Blue Cross Blue Shield of Texas"),
    (r"\baetna\b", "Aetna"),
    (r"\bcigna\b", "Cigna"),
    (r"\bunited ?health ?care|\buhc\b|\bunited healthcare", "UnitedHealthcare"),
    (r"\bhumana\b", "Humana"),
    (r"\bsuperior\b", "Superior HealthPlan"),
    (r"\bamerigroup\b|\bwellpoint\b", "Wellpoint (Amerigroup)"),
    (r"\bmolina\b", "Molina Healthcare"),
    (r"\bscott ?(and|&) ?white health plan|\bbswhp\b", "Baylor Scott & White Health Plan"),
    (r"\bcommunity first\b", "Community First Health Plans"),
    (r"\btexas children'?s health plan\b", "Texas Children's Health Plan"),
    (r"\bdell children'?s health plan\b", "Dell Children's Health Plan"),
    (r"\bambetter\b", "Ambetter"),
    (r"\bwellcare\b|\ballwell\b", "Wellcare by Allwell"),
    (r"\bdevoted\b", "Devoted Health"),
    (r"\btriwest\b", "TriWest Healthcare Alliance"),
    (r"\btricare\b", "TRICARE"),
    (r"\bmultiplan\b|\bbeech street\b|\bphcs\b", "MultiPlan"),
    (r"\bhealthsmart\b", "HealthSmart"),
    (r"(?<!community )\bfirst health\b", "First Health"),
    (r"\bprovider select\b", "Provider Select"),
    (r"\bhealthcare highways\b", "Healthcare Highways"),
    (r"\bhealth management network\b", "Health Management Network"),
    (r"\bmedicare\b", "Medicare"),
    (r"\bmedicaid\b", "Texas Medicaid"),
]
RENTAL = (r"\bmultiplan\b|\bbeech street\b|\bhealthsmart\b|(?<!community )\bfirst health\b|"
          r"\bprovider select\b|\bhealthcare highways\b|\bphcs\b|\bhealth management network\b")
TYPE_RULES = [  # (pattern on "payer | plan", type), first match wins
    (r"\bchip\b", "chip"),
    (r"\bstar\b|\bstar ?kids\b|\bstar ?\+? ?plus\b", "medicaid_managed"),
    (r"\btricare\b|\btriwest\b|\bva\b|\bveterans\b", "va_tricare"),
    (r"\bmedicare advantage\b|\bmed adv\b|\bmapd\b|\bd-?snp\b|\bmm\b", "medicare_advantage"),
    (r"\bhix\b|\bmarketplace\b|\bexchange\b|\bambetter\b", "marketplace"),
    (RENTAL, "rental_network"),
]
COMMERCIAL_PLAN = r"\b(ppo|hmo|pos|epo|traditional|commercial|open access|choice ?plus)\b"


def rule_label(payer_name: str, plan_name: str) -> dict | None:
    """A label only when both the brand and the type are clear, else None (goes to the LLM)."""
    p, plan = key(payer_name, plan_name)
    both = f"{p} | {plan}"
    brand = next((b for pat, b in BRANDS if re.search(pat, p)), None)
    networks = ("MultiPlan", "HealthSmart", "First Health", "Provider Select", "Healthcare Highways",
                "Health Management Network")
    if re.search(RENTAL, p) and brand in (None, *networks):       # a known insurer is never a network
        return {"payer": brand or (payer_name or "").strip(), "type": "rental_network", "confident": True}
    kind = next((t for pat, t in TYPE_RULES if re.search(pat, both)), None)
    if kind is None and brand == "Medicare":
        kind = "medicare"            # plain Medicare, not an Advantage plan
    elif kind is None and brand == "Texas Medicaid":
        kind = "medicaid"
    elif kind is None and brand and re.search(COMMERCIAL_PLAN, plan):
        kind = "commercial"
    if brand and kind:
        return {"payer": brand, "type": kind, "confident": True}
    return None


BRAND_TOOL = {
    "name": "record_brands",
    "description": "Record one clean name per input line.",
    "input_schema": {
        "type": "object",
        "properties": {"labels": {"type": "array", "items": {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "payer": {"type": "string"},
                           "confident": {"type": "boolean"}},
            "required": ["n", "payer", "confident"]}}},
        "required": ["labels"]},
}


# ---------- layer 3: LLM ----------

_NO_FORCED_TOOL: set[str] = set()      # models that reject tool_choice "tool"


def call_tool(client, model: str, system: str, tool: dict, content: str) -> list[dict]:
    """Ask for an answer through one tool and return its labels. Forcing the tool is the
    safest way to get the schema back, but some models refuse a forced tool, so for those
    we let the model choose (and the system prompt tells it to use the tool)."""
    kw = dict(model=model, max_tokens=8000, tools=[tool],
              messages=[{"role": "user", "content": content}])
    if model not in _NO_FORCED_TOOL:
        try:
            forced = {"type": "tool", "name": tool["name"]}
            resp = client.messages.create(system=system, tool_choice=forced, **kw)
        except Exception as exc:
            if "tool_choice" not in str(exc):
                raise
            _NO_FORCED_TOOL.add(model)
    if model in _NO_FORCED_TOOL:
        resp = client.messages.create(
            system=system + f"\n\nAnswer only by calling the {tool['name']} tool.",
            tool_choice={"type": "auto"}, **kw)
    block = next((b for b in resp.content if getattr(b, "type", "") == "tool_use"), None)
    return block.input.get("labels", []) if block else []

def llm_brand(names: list[tuple[str, str]], client, model: str = DEFAULT_MODEL,
              known: list[str] | None = None) -> list[dict]:
    """Clean company name for each (payer_name, example plan). known: names already chosen."""
    lines = "\n".join(f"{i}. {a} (example plan: {b})" for i, (a, b) in enumerate(names, 1))
    known_block = "\n".join(sorted(set(known or []))) or "(none yet)"
    labels = call_tool(client, model, BRAND_PROMPT, BRAND_TOOL,
                       f"KNOWN NAMES:\n{known_block}\n\nPAYER NAMES:\n{lines}")
    got = {int(x["n"]): x for x in labels if "n" in x}
    out = []
    for i, (name, _) in enumerate(names, 1):
        x = got.get(i)
        if not x or not str(x.get("payer", "")).strip():
            out.append({"payer": name.strip(), "confident": False})
        else:
            out.append({"payer": x["payer"].strip(), "confident": bool(x["confident"])})
    return out

def llm_label(pairs: list[tuple[str, str]], client, model: str = DEFAULT_MODEL,
              companies: list[str] | None = None) -> list[dict]:
    """One call for a batch of pairs. Tool use forces the answer into the schema above."""
    companies = companies or [a for a, _ in pairs]
    lines = "\n".join(f"{i}. {a} | {b} | company: {c}"
                      for i, ((a, b), c) in enumerate(zip(pairs, companies, strict=True), 1))
    labels = call_tool(client, model, PROMPT, TOOL, lines)
    got = {int(x["n"]): x for x in labels if "n" in x}
    out = []
    for i in range(1, len(pairs) + 1):
        x = got.get(i)
        if not x or x.get("type") not in TYPES:      # missing or invalid answer: say so, don't guess
            out.append({"payer": companies[i - 1], "type": "unknown", "confident": False})
        else:
            out.append({"payer": companies[i - 1], "type": x["type"], "confident": bool(x["confident"])})
    return out


def make_client():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    import anthropic
    return anthropic.Anthropic()


# ---------- the map file ----------

def load_map(path: Path) -> dict[tuple[str, str], dict]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        return {key(r["payer_name"], r["plan_name"]): r for r in csv.DictReader(f)}


def save_map(m: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(m.values(), key=lambda r: -int(r.get("rows") or 0))
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=MAP_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def brand_names(names: list[dict], brands: dict, m: dict, client, model=DEFAULT_MODEL,
                batch: int = 100, log=print) -> int:
    """Give every payer_name one clean company name. Sorted alphabetically so related names
    land in the same batch, and every batch sees the names already chosen."""
    # a name that a person or a rule already picked for a payer is that payer's name everywhere
    for r in sorted(m.values(), key=lambda r: r.get("source") != "manual"):   # manual first
        if r.get("source") in ("manual", "rule"):
            brands.setdefault(key(r["payer_name"], "")[0],
                              {"payer_name": r["payer_name"], "payer": r["payer"], "confident": True,
                               "source": r["source"]})
    example: dict[str, str] = {}
    for n in sorted(names, key=lambda r: -int(r["rows"])):
        example.setdefault(n["payer_name"], n["plan_name"])
    todo = sorted((p for p in example if key(p, "")[0] not in brands), key=lambda p: key(p, "")[0])
    known = [b["payer"] for b in brands.values()] + [r["payer"] for r in m.values()]
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        got = llm_brand([(p, example[p]) for p in chunk], client, model, known)
        for p, lab in zip(chunk, got, strict=True):
            brands[key(p, "")[0]] = {"payer_name": p, **lab, "source": "llm"}
            known.append(lab["payer"])
        log(f"  names {min(i + batch, len(todo))}/{len(todo)}")
    return len(todo)


def label_all(names: list[dict], m: dict, client=None, model=DEFAULT_MODEL,
              llm_limit: int = 2000, batch: int = 50, log=print,
              brands: dict | None = None, overrides: list[dict] | None = None) -> Counter:
    """Fill the map for every name. names: dicts with payer_name, plan_name, rows.
    Order: manual overrides, then what the map already has, then rules, then the LLM."""
    stats: Counter = Counter()
    brands = {} if brands is None else brands
    rows_by_key = {key(n["payer_name"], n["plan_name"]): n["rows"] for n in names}
    for o in overrides or []:
        k = key(o["payer_name"], o["plan_name"])
        m[k] = {"payer_name": o["payer_name"], "plan_name": o["plan_name"], "payer": o["payer"],
                "type": o["type"], "confident": True, "source": "manual", "rows": rows_by_key.get(k, 0)}
    todo = []
    for n in sorted(names, key=lambda r: -int(r["rows"])):
        k = key(n["payer_name"], n["plan_name"])
        if k in m:
            m[k]["rows"] = n["rows"]
            stats["manual" if m[k].get("source") == "manual" else "already_mapped"] += 1
        elif (lab := rule_label(n["payer_name"], n["plan_name"])):
            m[k] = {**n, **lab, "source": "rule"}
            stats["rule"] += 1
        else:
            todo.append(n)
    if client is None:
        log(f"no ANTHROPIC_API_KEY: {len(todo)} names left for the LLM, skipped")
        stats["left"] = len(todo)
        return stats
    todo = todo[:llm_limit]                            # biggest names first, cost stays capped
    stats["brand_llm"] = brand_names(todo, brands, m, client, model, log=log)
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        companies = [brands[key(n["payer_name"], "")[0]]["payer"] for n in chunk]
        labels = llm_label([(n["payer_name"], n["plan_name"]) for n in chunk], client, model, companies)
        for n, lab in zip(chunk, labels, strict=True):
            m[key(n["payer_name"], n["plan_name"])] = {**n, **lab, "source": "llm"}
        stats["llm"] += len(chunk)
        log(f"  types {stats['llm']}/{len(todo)}")
    return stats


def load_brands(path: Path) -> dict:
    if not path.exists():
        return {}
    return {key(r["payer_name"], "")[0]: r for r in read_csv(path)}


def save_brands(brands: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        cols = ["payer_name", "payer", "confident", "source"]
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(brands.values(), key=lambda r: r["payer_name"].lower()))


def inconsistent_names(m: dict) -> dict[str, set]:
    """payer_names that ended up with more than one clean name."""
    seen: dict[str, set] = {}
    for r in m.values():
        seen.setdefault(key(r["payer_name"], "")[0], set()).add(r["payer"])
    return {k: v for k, v in seen.items() if len(v) > 1}


# ---------- extract: distinct names from the curated table ----------

class S3File(io.RawIOBase):
    """A seekable file over one S3 object, so pyarrow can read only the bytes it needs
    (the footer and the two name columns) with range requests through boto3."""

    def __init__(self, s3, bucket: str, key: str):
        self.s3, self.bucket, self.key, self.pos = s3, bucket, key, 0
        self.size = s3.head_object(Bucket=bucket, Key=key)["ContentLength"]

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.pos, io.SEEK_END: self.size}[whence]
        self.pos = max(0, base + offset)
        return self.pos

    def readinto(self, buf):
        if self.pos >= self.size or len(buf) == 0:
            return 0
        end = min(self.pos + len(buf), self.size) - 1
        body = self.s3.get_object(Bucket=self.bucket, Key=self.key,
                                  Range=f"bytes={self.pos}-{end}")["Body"].read()
        buf[:len(body)] = body
        self.pos += len(body)
        return len(body)


def extract_names(s3, bucket: str) -> list[dict]:
    """Distinct (payer_name, plan_name) with row counts, reading only those two columns."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    counts: Counter = Counter()
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="curated/prices/")
    keys = [o["Key"] for p in pages for o in p.get("Contents", []) if o["Key"].endswith(".parquet")]
    for i, k in enumerate(keys, 1):
        f = io.BufferedReader(S3File(s3, bucket, k), buffer_size=8 * 1024 * 1024)
        pf = pq.ParquetFile(f)
        for b in pf.iter_batches(columns=["payer_name", "plan_name"], batch_size=1_000_000):
            t = pa.Table.from_batches([b])
            g = t.group_by(["payer_name", "plan_name"]).aggregate([([], "count_all")])
            for r in g.to_pylist():
                if r["payer_name"]:
                    counts[(r["payer_name"], r["plan_name"] or "")] += r["count_all"]
        print(f"[{i}/{len(keys)}] {k}  {len(counts):,} distinct so far")
    return [{"payer_name": a, "plan_name": b, "rows": n} for (a, b), n in counts.most_common()]


# ---------- eval ----------

def evaluate(test_rows: list[dict], labels: list[dict]) -> dict:
    """Compare model labels with hand labels. 'sure' rows are the ones the labeler was sure of."""
    res = {"total": 0, "type_match": 0, "sure_total": 0, "sure_match": 0,
           "confident_right": 0, "confident_total": 0, "misses": []}
    for t, lab in zip(test_rows, labels, strict=True):
        ok = lab["type"] == t["type"]
        res["total"] += 1
        res["type_match"] += ok
        if t.get("sure", "").lower() == "yes":
            res["sure_total"] += 1
            res["sure_match"] += ok
        if lab["confident"]:
            res["confident_total"] += 1
            res["confident_right"] += ok
        if not ok:
            res["misses"].append({"payer_name": t["payer_name"], "plan_name": t["plan_name"],
                                  "expected": t["type"], "got": lab["type"],
                                  "confident": lab["confident"]})
    return res


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def to_json(x) -> str:
    return json.dumps(x, indent=2)
