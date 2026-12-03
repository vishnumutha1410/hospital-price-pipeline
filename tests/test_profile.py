import gzip
import io
import zipfile

from hpp import profile
from hpp.discover import PriceFile

META = "hospital_name,last_updated_on,version,location_name\nTest Hospital,2026-11-01,3.0.0,Austin\n"
TALL = META + ("description,code|1,code|1|type,setting,standard_charge|gross,payer_name,plan_name,"
               "standard_charge|negotiated_dollar,standard_charge|methodology\n"
               "MRI brain,70551,CPT,outpatient,3000,Aetna,PPO,1200,fee schedule\n")
WIDE = META + ("description,code|1,code|1|type,setting,standard_charge|gross,"
               "standard_charge|Aetna|PPO|negotiated_dollar,standard_charge|Aetna|PPO|methodology,"
               "standard_charge|Cigna|HMO|negotiated_dollar\n"
               "MRI brain,70551,CPT,outpatient,3000,1200,fee schedule,1100\n")
JSON = ('{"hospital_name": "Test Hospital", "last_updated_on": "2026-11-01", "version": "3.0.0", '
        '"standard_charge_information": [{"description": "MRI brain", "code_information": '
        '[{"code": "70551", "type": "CPT"}], "standard_charges": [{"payers_information": [')


def run(monkeypatch, data: bytes):
    monkeypatch.setattr(profile, "_head_of_stream", lambda url: data)
    return profile.profile_file(PriceFile("x", "https://h/f", "h/f", "f"))


def test_tall_csv(monkeypatch):
    p = run(monkeypatch, TALL.encode())
    assert (p.container, p.layout, p.version) == ("csv", "csv_tall", "3.0.0")
    assert p.hospital_name == "Test Hospital"
    assert "payer_name" in p.columns


def test_wide_csv_counts_payer_columns(monkeypatch):
    p = run(monkeypatch, WIDE.encode())
    assert p.layout == "csv_wide"
    assert p.payer_columns == 3


def test_truncated_json_is_still_profiled(monkeypatch):
    p = run(monkeypatch, JSON.encode())
    assert (p.layout, p.version, p.last_updated_on) == ("json", "3.0.0", "2026-11-01")
    assert "standard_charge_information" in p.json_keys


def test_gzip(monkeypatch):
    p = run(monkeypatch, gzip.compress(TALL.encode()))
    assert (p.container, p.layout) == ("gzip", "csv_tall")


def test_zip_read_from_the_start_only(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("prices.csv", TALL * 5000)
    data = buf.getvalue()
    # only the first 2 KB of the zip, like a server that ignores Range requests
    p = run(monkeypatch, data[:2048])
    assert (p.container, p.member, p.layout) == ("zip", "prices.csv", "csv_tall")


def test_zip_lzma(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_LZMA) as z:
        z.writestr("prices.csv", TALL * 5000)
    p = run(monkeypatch, buf.getvalue()[:4096])   # Ascension Seton Hays uses LZMA (method 14)
    assert (p.container, p.layout) == ("zip", "csv_tall")


def test_zip_stored_without_compression():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.csv", "x,y\n1,2\n")
    name, content = profile.zip_first_member(buf.getvalue())
    assert (name, content) == ("a.csv", b"x,y\n1,2\n")


def test_errors_are_reported_not_raised(monkeypatch):
    def boom(url):
        raise OSError("connection reset")

    monkeypatch.setattr(profile, "_head_of_stream", boom)
    p = profile.profile_file(PriceFile("x", "https://h/f", "h/f", "f"))
    assert p.error and "connection reset" in p.error
