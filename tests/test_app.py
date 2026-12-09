import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import pandas as pd  # noqa: E402
import prices  # noqa: E402


def frame():
    return prices.numeric(pd.DataFrame([
        {"hospital_name": "A", "payer_clean": "Aetna", "payer_type": "commercial", "setting": "OUTPATIENT",
         "median_price": 100, "median_cash_price": 500},
        {"hospital_name": "A", "payer_clean": "Humana", "payer_type": "medicare_advantage", "setting": "BOTH",
         "median_price": 80, "median_cash_price": 500},
        {"hospital_name": "B", "payer_clean": "Aetna", "payer_type": "commercial", "setting": "INPATIENT",
         "median_price": 300, "median_cash_price": None},
    ]))


def test_setting_filter_keeps_both():
    out = prices.apply_filters(frame(), setting="Inpatient")
    assert sorted(out.payer_clean) == ["Aetna", "Humana"]


def test_type_and_payer_filters():
    df = frame()
    assert len(prices.apply_filters(df, types=["commercial"])) == 2
    assert len(prices.apply_filters(df, payer="Humana")) == 1


def test_summary_counts_cash_once_per_hospital():
    s = prices.summary(frame())
    assert s["hospitals"] == 2 and s["low"] == 80 and s["high"] == 300
    assert s["cash_median"] == 500


def test_by_hospital_sorted_cheapest_first():
    assert prices.by_hospital(frame()).hospital_name.tolist() == ["A", "B"]


def test_sample_runs_without_snowflake():
    procs = prices.sample_procedures()
    assert procs.iloc[0].code == "70450"
    assert "70450" in prices.procedure_label(procs.iloc[0])


def test_short_names_stay_distinct():
    names = ["Baylor Scott & White Medical Center - Buda", "Baylor Scott & White Medical Center - Austin",
             "Austin Center for Outpatient Surgery LP, DBA Northwest Hills Surgical Hospital"]
    short = [prices.short_name(n) for n in names]
    assert short == ["BSW - Buda", "BSW - Austin", "Northwest Hills Surgical Hosp"]
