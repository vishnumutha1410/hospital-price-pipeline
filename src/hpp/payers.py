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

PROMPT = """You clean up US health insurance payer names from Texas hospital price files.

For each numbered line (payer_name | plan_name), return:
- payer: the clean brand name people see on their insurance card
- type: one of commercial, medicare, medicare_advantage, medicaid, medicaid_managed,
  chip, marketplace, va_tricare, rental_network, employer_plan, other, unknown
- confident: true or false

Rules for type:
- Medicare itself (traditional, Part A/B) = medicare. Texas Medicaid itself = medicaid.
- STAR, STAR Kids, STAR+PLUS = medicaid_managed. CHIP = chip.
- MM, Med Adv, Medicare Advantage = medicare_advantage. HIX = marketplace.
- PPO, HMO, POS, EPO or Traditional from a normal insurer = commercial,
  unless the name also says Medicare, Medicaid, STAR or CHIP.
- Networks that other plans rent (Beech Street, MultiPlan, HealthSmart,
  First Health, Provider Select, Healthcare Highways) = rental_network.
- A company that is not an insurer (a bank, a credit union, a school district)
  paying for its own employees = employer_plan.
- Use unknown only when there is truly no hint. Set confident false when unsure.

Rules for payer:
- Use the brand name, not the parent company: UnitedHealthcare, not UnitedHealth Group.
- Fix spelling and case: BCBS TX = Blue Cross Blue Shield of Texas.
- Beech Street = MultiPlan. Allwell = Wellcare by Allwell.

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
    (r"\bmultiplan\b|\bbeech street\b", "MultiPlan"),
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
    if re.search(RENTAL, p) and brand in (None, "MultiPlan"):   # a known insurer is never a network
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


# ---------- layer 3: LLM ----------

def llm_label(pairs: list[tuple[str, str]], client, model: str = DEFAULT_MODEL) -> list[dict]:
    """One call for a batch of pairs. Tool use forces the answer into the schema above."""
    lines = "\n".join(f"{i}. {a} | {b}" for i, (a, b) in enumerate(pairs, 1))
    resp = client.messages.create(
        model=model, max_tokens=8000, system=PROMPT, tools=[TOOL],
        tool_choice={"type": "tool", "name": "record_labels"},
        messages=[{"role": "user", "content": lines}])
    block = next(b for b in resp.content if getattr(b, "type", "") == "tool_use")
    got = {int(x["n"]): x for x in block.input["labels"]}
    out = []
    for i in range(1, len(pairs) + 1):
        x = got.get(i)
        if not x or x.get("type") not in TYPES:      # missing or invalid answer: say so, don't guess
            out.append({"payer": pairs[i - 1][0], "type": "unknown", "confident": False})
        else:
            out.append({"payer": x["payer"].strip(), "type": x["type"], "confident": bool(x["confident"])})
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


def label_all(names: list[dict], m: dict, client=None, model=DEFAULT_MODEL,
              llm_limit: int = 2000, batch: int = 50, log=print) -> Counter:
    """Fill the map for every name. names: dicts with payer_name, plan_name, rows."""
    stats: Counter = Counter()
    todo = []
    for n in sorted(names, key=lambda r: -int(r["rows"])):
        k = key(n["payer_name"], n["plan_name"])
        if k in m:
            m[k]["rows"] = n["rows"]
            stats["already_mapped"] += 1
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
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        labels = llm_label([(n["payer_name"], n["plan_name"]) for n in chunk], client, model)
        for n, lab in zip(chunk, labels, strict=True):
            m[key(n["payer_name"], n["plan_name"])] = {**n, **lab, "source": "llm"}
        stats["llm"] += len(chunk)
        log(f"  llm {stats['llm']}/{len(todo)}")
    return stats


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
