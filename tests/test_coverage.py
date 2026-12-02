import csv

import yaml

from hpp import coverage
from hpp.config import ROOT

SYSTEMS = yaml.safe_load((ROOT / "config/systems.yaml").read_text())["systems"]

# The 29 names exactly as the CMS list printed them on 2026-12-01 (double spaces included).
CMS_NAMES = """ASCENSION SETON MEDICAL CENTER AUSTIN
DELL SETON  MED CENTER AT THE UNIVERSITY OF TX
CHRISTUS SANTA ROSA HOSPITAL-SAN MARCOS
ST DAVID'S MEDICAL CENTER
ST DAVID'S SOUTH AUSTIN MEDICAL CENTER
ROUND ROCK MEDICAL CENTER
NORTHWEST HILLS SURGICAL HOSPITAL
NORTH AUSTIN MEDICAL CENTER
ASCENSION SETON  SOUTHWEST
ASCENSION SETON NORTHWEST
ASCENSION SETON EDGAR B DAVIS
BAYLOR SCOTT & WHITE MEDICAL CENTER -TAYLOR
DELL CHILDREN'S MEDICAL CENTER
TEXAS CHILDRENS HOSPITAL NORTH AUSTIN CAMPUS
AUSTIN STATE HOSPITAL
AUSTIN OAKS HOSPITAL
ROCK SPRINGS
GEORGETOWN BEHAVIORAL HEALTH INSTITUTE
CROSS CREEK HOSPITAL
THE HOSPITAL AT WESTLAKE MEDICAL CENTER
BAYLOR SCOTT & WHITE MEDICAL CENTER - ROUND ROCK
ASCENSION SETON WILLIAMSON
ASCENSION SETON CEDAR PARK
ASCENSION  SETON HAYS
BAYLOR SCOTT & WHITE MEDICAL CENTER PFLUGERVILLE
BAYLOR SCOTT & WHITE MEDICAL CENTER - BUDA
BAYLOR SCOTT & WHITE MEDICAL CENTER- AUSTIN
BRUSHY CREEK FAMILY HOSPITAL LLC
ASCENSION SETON SMITHVILLE""".splitlines()


def test_every_cms_hospital_matches_exactly_one_system():
    rows = coverage.build([{"facility_name": n} for n in CMS_NAMES], SYSTEMS, [])
    bad = [(r.facility_name, r.status, r.system_id) for r in rows if r.status in ("unassigned", "ambiguous")]
    assert bad == []
    assert len(rows) == 29


def test_status_follows_discovery(tmp_path):
    hospitals = [{"facility_name": "ROUND ROCK MEDICAL CENTER"}, {"facility_name": "AUSTIN STATE HOSPITAL"},
                 {"facility_name": "BRAND NEW HOSPITAL"}]
    discovery = [
        {"system_id": "st-davids", "status": "snapshot", "files": [{}], "error": "live failed"},
        {"system_id": "austin-state-hospital", "status": "error", "files": [], "error": "HTTP 404"},
    ]
    rows = coverage.build(hospitals, SYSTEMS, discovery)
    assert [(r.system_id, r.status) for r in rows] == [
        ("st-davids", "covered"), ("austin-state-hospital", "missing"), ("", "unassigned")]
    assert rows[1].reason == "HTTP 404"
    out = tmp_path / "c.csv"
    coverage.write_csv(rows, out)
    assert len(list(csv.DictReader(out.open()))) == 3
