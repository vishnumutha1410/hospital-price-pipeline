"""Check every price row and say how usable it is. Rows are labelled, never dropped.

price_status
  ok             a dollar amount we can compare (negotiated $, or cash/gross when no payer)
  derived        payer rate is a % of charges; dollars worked out as gross x % (gross was listed)
  percent_only   payer rate is a % of charges but the file gives no gross to apply it to
  algorithm_only the only "price" is a formula written as text
  no_price       nothing usable
  invalid        breaks a hard rule (negative amount, no description)

effective_price is the dollar figure used for comparisons (None unless ok or derived).
issues lists every rule a row tripped, including soft warnings that do not change the status.
"""
import re
from collections import Counter

MAX_SANE_PRICE = 5_000_000      # above this, flag as a likely data-entry error
AMOUNT_FIELDS = ("gross_charge", "discounted_cash", "min_charge", "max_charge",
                 "negotiated_dollar", "median_amount", "p10_amount", "p90_amount")


def clean_text(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", s.replace('""', '"')).strip()
    if len(s) > 1 and s[0] == s[-1] == '"':
        s = s[1:-1].strip()               # whole value wrapped in quotes
    return s or None


def check(row: dict) -> dict:
    issues: list[str] = []
    row["description"] = clean_text(row.get("description"))
    for f in ("payer_name", "plan_name"):
        row[f] = clean_text(row.get(f))

    if not row.get("description"):
        issues.append("missing_description")
    if not row.get("code"):
        issues.append("missing_code")
    if any((row.get(f) or 0) < 0 for f in AMOUNT_FIELDS):
        issues.append("negative_amount")
    if (row.get("min_charge") and row.get("max_charge")
            and row["min_charge"] > row["max_charge"]):
        issues.append("min_above_max")
    pct = row.get("negotiated_percentage")
    if pct is not None and pct > 1000:
        issues.append("percentage_over_1000")

    gross, cash, dollar = row.get("gross_charge"), row.get("discounted_cash"), row.get("negotiated_dollar")
    has_payer = bool(row.get("payer_name"))
    effective, status = None, "no_price"

    if "missing_description" in issues or "negative_amount" in issues:
        status = "invalid"
    elif has_payer:
        if dollar:
            effective, status = dollar, "ok"
        elif pct and gross:
            effective, status = round(gross * pct / 100, 2), "derived"
        elif pct:
            status = "percent_only"
            issues.append("percent_without_gross")
        elif row.get("negotiated_algorithm"):
            status = "algorithm_only"
        else:
            issues.append("payer_without_price")
    elif cash or gross:
        effective, status = cash or gross, "ok"

    if effective and effective > MAX_SANE_PRICE:
        issues.append("price_over_5m")

    row["price_status"], row["effective_price"], row["issues"] = status, effective, issues
    return row


class Tally:
    """Counts per status and per issue, for the run report."""

    def __init__(self):
        self.status, self.issues, self.rows = Counter(), Counter(), 0

    def add(self, row: dict) -> dict:
        self.rows += 1
        self.status[row["price_status"]] += 1
        self.issues.update(row["issues"])
        return row

    def usable_share(self) -> float:
        return (self.status["ok"] + self.status["derived"]) / self.rows if self.rows else 0.0

    def to_dict(self) -> dict:
        return {"rows": self.rows, "usable_share": round(self.usable_share(), 4),
                "status": dict(self.status), "issues": dict(self.issues)}
