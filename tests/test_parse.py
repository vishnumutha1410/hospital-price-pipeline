import gzip
import io
import json
import zipfile

import pytest

from hpp.parse import COLUMNS, parse_chunks, pick_code, to_number

META = "hospital_name,last_updated_on,version\nTest Hospital,2026-11-01,3.0.0\n"
TALL = META + (
    "description,code|1,code|1|type,code|2,code|2|type,setting,standard_charge|gross,"
    "standard_charge|discounted_cash,payer_name,plan_name,standard_charge|negotiated_dollar,"
    "standard_charge|negotiated_percentage,standard_charge|methodology,median_amount,count\n"
    'MRI brain,0610,RC,70551,CPT,outpatient,"$3,000.00",1500,Aetna,PPO,1200,,fee schedule,1150,42\n'
    "MRI brain,0610,RC,70551,CPT,outpatient,3000,1500,Cigna,HMO,,60,percent of total billed charges,,\n"
    ",,,,,,,,,,,,,,\n"
)
WIDE = META + (
    "description,code|1,code|1|type,setting,standard_charge|gross,standard_charge|discounted_cash,"
    "standard_charge|Aetna|PPO|negotiated_dollar,standard_charge|Aetna|PPO|methodology,"
    "median_amount|Aetna|PPO,standard_charge|Cigna|HMO|negotiated_dollar\n"
    "MRI brain,70551,CPT,outpatient,3000,1500,1200,fee schedule,1150,\n"
    "Aspirin,J1234,HCPCS,inpatient,5,4,,,,\n"
)
JSON = {
    "hospital_name": "Test Hospital", "last_updated_on": "2026-11-01", "version": "3.0.0",
    "standard_charge_information": [
        {"description": "MRI brain",
         "code_information": [{"code": "0610", "type": "RC"}, {"code": "70551", "type": "CPT"}],
         "standard_charges": [{"setting": "outpatient", "gross_charge": 3000, "discounted_cash": 1500,
                               "payers_information": [
                                   {"payer_name": "Aetna", "plan_name": "PPO", "standard_charge_dollar": 1200,
                                    "methodology": "fee schedule", "median_amount": 1150, "count": "42"},
                                   {"payer_name": "Cigna", "plan_name": "HMO",
                                    "standard_charge_percentage": 60,
                                    "methodology": "percent of total billed charges"}]}]},
        {"description": "Aspirin", "code_information": [{"code": "J1234", "type": "HCPCS"}],
         "standard_charges": [{"setting": "inpatient", "gross_charge": 5, "discounted_cash": 4}]},
    ],
}


def rows(data: bytes, chunk=7):
    # tiny chunks so the stream handling is really exercised
    return list(parse_chunks(data[i:i + chunk] for i in range(0, len(data), chunk)))


def test_tall_csv():
    r = rows(TALL.encode())
    assert len(r) == 2                                  # blank line skipped
    a, c = r
    assert set(a) == set(COLUMNS)
    assert (a["hospital_name"], a["template_version"]) == ("Test Hospital", "3.0.0")
    assert (a["code"], a["code_type"], a["codes"]) == ("70551", "CPT", ["RC:0610", "CPT:70551"])
    assert (a["gross_charge"], a["negotiated_dollar"]) == (3000, 1200)
    assert (a["median_amount"], a["claim_count"]) == (1150, 42)
    assert (c["payer_name"], c["negotiated_dollar"], c["negotiated_percentage"]) == ("Cigna", None, 60)


def test_wide_csv_is_unpivoted():
    r = rows(WIDE.encode())
    assert [(x["description"], x["payer_name"]) for x in r] == [("MRI brain", "Aetna"), ("Aspirin", None)]
    assert (r[0]["plan_name"], r[0]["negotiated_dollar"], r[0]["median_amount"]) == ("PPO", 1200, 1150)
    assert (r[1]["gross_charge"], r[1]["discounted_cash"]) == (5, 4)  # no payer price: cash/gross row


def test_json_matches_tall():
    r = rows(json.dumps(JSON).encode())
    assert [(x["description"], x["payer_name"]) for x in r] == [
        ("MRI brain", "Aetna"), ("MRI brain", "Cigna"), ("Aspirin", None)]
    assert (r[0]["code"], r[0]["negotiated_dollar"], r[0]["claim_count"]) == ("70551", 1200, 42)
    assert r[1]["negotiated_percentage"] == 60
    assert r[0]["last_updated_on"] == "2026-11-01"


def test_gzip_and_zip_give_the_same_rows():
    plain = rows(TALL.encode())
    assert rows(gzip.compress(TALL.encode()), chunk=50) == plain
    for method in (zipfile.ZIP_DEFLATED, zipfile.ZIP_LZMA):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", method) as z:
            z.writestr("prices.csv", TALL)
        assert rows(buf.getvalue(), chunk=50) == plain


def test_v2_estimated_amount():
    v2 = TALL.replace("median_amount", "estimated_amount").replace("3.0.0", "2.0.0")
    assert rows(v2.encode())[0]["median_amount"] == 1150


@pytest.mark.parametrize("raw,expected",
                         [("$1,200.50", 1200.5), ("60%", 60), ("", None), ("N/A", None), (7, 7.0)])
def test_to_number(raw, expected):
    assert to_number(raw) == expected


def test_code_priority():
    assert pick_code([("0610", "RC"), ("12345", "LOCAL"), ("99213", "CPT")]) == ("99213", "CPT")
    assert pick_code([]) == (None, None)


def test_parquet_round_trip(tmp_path):
    import pyarrow.parquet as pq

    from hpp import parquet_out

    out = tmp_path / "x.parquet"
    n = parquet_out.write(rows(TALL.encode()), out, "test-system", "f.csv")
    t = pq.read_table(out)
    assert n == t.num_rows == 2
    assert t.column("negotiated_dollar").to_pylist() == [1200.0, None]
    assert t.column("codes").to_pylist()[0] == ["RC:0610", "CPT:70551"]
    assert parquet_out.write(rows(TALL.encode()), out, "s", "f", max_rows=1) == 1
