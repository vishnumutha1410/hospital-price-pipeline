from hpp.quality import Tally, check, clean_text


def row(**kw):
    base = {"description": "MRI brain", "code": "70551", "payer_name": None, "plan_name": None,
            "gross_charge": None, "discounted_cash": None, "min_charge": None, "max_charge": None,
            "negotiated_dollar": None, "negotiated_percentage": None, "negotiated_algorithm": None,
            "median_amount": None, "p10_amount": None, "p90_amount": None}
    return check({**base, **kw})


def test_negotiated_dollar_is_ok():
    r = row(payer_name="Aetna", negotiated_dollar=1200, gross_charge=3000)
    assert (r["price_status"], r["effective_price"], r["issues"]) == ("ok", 1200, [])


def test_percent_with_gross_is_derived():
    r = row(payer_name="Aetna", negotiated_percentage=42, gross_charge=1000)
    assert (r["price_status"], r["effective_price"]) == ("derived", 420)


def test_percent_without_gross_is_flagged_not_dropped():
    # the real CHRISTUS case: "42% of total billed charges" with no gross charge listed
    r = row(payer_name="Aetna", negotiated_percentage=42)
    assert (r["price_status"], r["effective_price"]) == ("percent_only", None)
    assert "percent_without_gross" in r["issues"]


def test_algorithm_only_and_no_price():
    assert row(payer_name="Aetna", negotiated_algorithm="per diem x days")["price_status"] == "algorithm_only"
    r = row(payer_name="Aetna")
    assert (r["price_status"], r["issues"]) == ("no_price", ["payer_without_price"])


def test_cash_price_when_no_payer():
    assert row(discounted_cash=400, gross_charge=1000)["effective_price"] == 400
    assert row(gross_charge=1000)["effective_price"] == 1000


def test_hard_rules():
    assert row(payer_name="Aetna", negotiated_dollar=-5)["price_status"] == "invalid"
    assert row(description="  ", gross_charge=10)["price_status"] == "invalid"


def test_soft_warnings_keep_status():
    r = row(payer_name="X", negotiated_dollar=9_000_000, code=None, min_charge=5, max_charge=1)
    assert r["price_status"] == "ok"
    assert set(r["issues"]) == {"price_over_5m", "missing_code", "min_above_max"}


def test_clean_text():
    assert clean_text('""Y SET"" TUBING') == '"Y SET" TUBING'      # seen in the CHRISTUS file
    assert clean_text('"ASPIRIN 81MG"') == "ASPIRIN 81MG"
    assert clean_text("  MRI   brain\n") == "MRI brain"
    assert clean_text("   ") is None


def test_tally():
    t = Tally()
    for r in (row(payer_name="A", negotiated_dollar=1), row(payer_name="A", negotiated_percentage=5)):
        t.add(r)
    d = t.to_dict()
    assert d["rows"] == 2 and d["usable_share"] == 0.5
    assert d["status"] == {"ok": 1, "percent_only": 1}
