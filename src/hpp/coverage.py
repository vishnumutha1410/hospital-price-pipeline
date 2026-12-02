"""Coverage report: which hospitals on the CMS list do we actually have price files for?

Each system in config/systems.yaml has a `cms_match` regex on the CMS facility_name.
Every CMS hospital should match exactly one system. A hospital that matches none is a
new hospital we have not added yet; one that matches two means a regex is too loose.
"""
import csv
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Row:
    facility_id: str
    facility_name: str
    city: str
    hospital_type: str
    system_id: str      # "" if unassigned
    status: str         # covered | missing | unassigned | ambiguous
    reason: str


def build(hospitals: list[dict], systems: list[dict], discovery: list[dict]) -> list[Row]:
    by_id = {d["system_id"]: d for d in discovery}
    rows = []
    for h in hospitals:
        name = " ".join(h["facility_name"].split())       # CMS names have double spaces
        hits = [s for s in systems if s.get("cms_match") and re.search(s["cms_match"], name, re.I)]
        base = dict(facility_id=h.get("facility_id", ""), facility_name=name,
                    city=h.get("citytown", ""), hospital_type=h.get("hospital_type", ""))
        if not hits:
            rows.append(Row(**base, system_id="", status="unassigned",
                            reason="no system in config/systems.yaml matches this hospital"))
            continue
        if len(hits) > 1:
            rows.append(Row(**base, system_id=",".join(s["id"] for s in hits), status="ambiguous",
                            reason="matches more than one cms_match regex"))
            continue
        sid = hits[0]["id"]
        d = by_id.get(sid)
        if d is None:
            rows.append(Row(**base, system_id=sid, status="missing",
                            reason="system not in discovery results (run hpp discover)"))
        elif d["status"] in ("ok", "snapshot") and d["files"]:
            how = "cms-hpt.txt" if d["status"] == "ok" else "saved copy (live cms-hpt.txt failed)"
            rows.append(Row(**base, system_id=sid, status="covered", reason=how))
        else:
            rows.append(Row(**base, system_id=sid, status="missing",
                            reason=d.get("error") or "no price files listed"))
    return rows


def write_csv(rows: list[Row], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(Row.__dataclass_fields__.keys())
        for r in rows:
            w.writerow([getattr(r, k) for k in Row.__dataclass_fields__])
