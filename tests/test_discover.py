from hpp.discover import dedupe, file_identity, parse_cms_hpt

# Shaped like the real St. David's file: two ERs share their parent hospital's price file,
# and every URL carries a signature in the query string.
SAMPLE = """location-name: ST DAVID'S MEDICAL CENTER
source-page-url: https://example.org/pricing
mrf-url: https://blob.example.net/files/74-2781812_ST.-DAVID'S-MEDICAL-CENTER_standardcharges.json?sig=AAA
contact-name: MRF Team
contact-email: team@example.org

location-name: ST. DAVID'S EMERGENCY CENTER - MANOR
source-page-url: https://example.org/pricing
mrf-url: https://blob.example.net/files/74-2781812_ST.-DAVID'S-MEDICAL-CENTER_standardcharges.json?sig=BBB

location-name:  Ascension Seton Northwest (Ascension Seton)\r
mrf-url: https://other.example.net/tx-csv/741109643-112413705.csv
location-name: Ascension Providence
mrf-url: https://other.example.net/tx-csv/741109636_ascension-providence.csv

location-name: Broken block with no file
contact-name: nobody
"""


def test_parse_keeps_only_blocks_with_a_file():
    entries = parse_cms_hpt(SAMPLE)
    assert len(entries) == 4
    assert entries[2]["location-name"] == "Ascension Seton Northwest (Ascension Seton)"


def test_identity_ignores_signature():
    a, _ = file_identity("https://h/x/file.json?sig=1")
    b, name = file_identity("https://h/x/file.json?sig=2")
    assert a == b
    assert name == "file.json"


def test_shared_files_are_deduplicated():
    files, kept = dedupe("st-davids", parse_cms_hpt(SAMPLE), "DAVID")
    assert kept == 2
    assert len(files) == 1
    assert files[0].locations == ["ST DAVID'S MEDICAL CENTER", "ST. DAVID'S EMERGENCY CENTER - MANOR"]


def test_include_filter_drops_other_regions():
    files, kept = dedupe("ascension-seton", parse_cms_hpt(SAMPLE), "Seton|Dell")
    assert kept == 1
    assert files[0].file_name == "741109643-112413705.csv"


def test_comment_lines_are_ignored():
    assert len(parse_cms_hpt("# captured: 2026-12-01\n" + SAMPLE)) == 4


def test_snapshot_used_when_live_is_blocked(monkeypatch, tmp_path):
    import requests

    from hpp import discover as d

    class Blocked:
        def get(self, *a, **k):
            raise requests.exceptions.RetryError("too many 429 error responses")

    monkeypatch.setattr(d, "session", lambda: Blocked())
    snap = tmp_path / "snap.txt"
    snap.write_text("# saved copy\n" + SAMPLE, encoding="utf-8")
    system = {"id": "st-davids", "cms_hpt_url": "https://x/cms-hpt.txt", "include": "DAVID",
              "snapshot": str(snap)}
    res = d.discover(system)
    assert res.status == "snapshot"
    assert "429" in res.error
    assert len(res.files) == 1


def test_no_snapshot_means_error(monkeypatch):
    import requests

    from hpp import discover as d

    class Blocked:
        def get(self, *a, **k):
            raise requests.exceptions.RetryError("too many 429 error responses")

    monkeypatch.setattr(d, "session", lambda: Blocked())
    res = d.discover({"id": "x", "cms_hpt_url": "https://x/cms-hpt.txt"})
    assert res.status == "error"
    assert res.files == []


def test_ascension_filter_keeps_only_austin_locations():
    import yaml

    from hpp.config import ROOT

    asc = next(s for s in yaml.safe_load((ROOT / "config/systems.yaml").read_text())["systems"]
               if s["id"] == "ascension-seton")
    names = [
        "Ascension St. Vincent Seton (St. Vincent Seton Specialty Hospital, Inc.)",  # Indiana
        "Ascension Seton Highland Lakes (Ascension Seton)",                          # Burnet County
        "Ascension Seton Medical Center Austin (Ascension Seton)",
        "Dell Children's Medical Center (Ascension Seton)",
        "Ascension Seton Cedar Park Hospital",
    ]
    entries = [{"location-name": n, "mrf-url": f"https://h/{i}.csv"} for i, n in enumerate(names)]
    files, kept = dedupe("ascension-seton", entries, asc["include"], asc.get("exclude"))
    assert kept == 3
    assert [f.locations[0] for f in files] == names[2:]
