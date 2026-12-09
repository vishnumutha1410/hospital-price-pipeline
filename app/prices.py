"""Data access and the small calculations behind the dashboard.

The app reads two tables from Snowflake: mart_procedures (the picker) and
mart_price_compare (one row per procedure, hospital, setting and payer).
Without Snowflake settings it falls back to a small sample so it still runs locally.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

SAMPLE = Path(__file__).parent / "sample_prices.csv"

PRICE_COLUMNS = [
    "hospital_name", "payer_clean", "payer_type", "setting",
    "min_price", "median_price", "max_price", "median_cash_price", "median_gross_charge", "price_rows",
]

PROCEDURES_SQL = """
select code_type, code, description, hospitals, payers
from hpp.marts.mart_procedures
order by hospitals desc, code_type, code
"""

PRICES_SQL = """
select hospital_name, payer_clean, payer_type, setting,
       min_price, median_price, max_price, median_cash_price, median_gross_charge, price_rows
from hpp.marts.mart_price_compare
where code_type = %(code_type)s and code = %(code)s
"""

TYPE_LABELS = {
    "commercial": "Commercial",
    "medicare": "Medicare",
    "medicare_advantage": "Medicare Advantage",
    "medicaid": "Medicaid",
    "medicaid_managed": "Medicaid managed care",
    "chip": "CHIP",
    "marketplace": "Marketplace (ACA)",
    "va_tricare": "VA / TRICARE",
    "rental_network": "Rental network",
    "employer_plan": "Employer plan",
    "other": "Other",
    "unknown": "Unknown",
}


def private_key_der(pem: str) -> bytes:
    """Snowflake's connector wants the key as DER bytes; secrets store it as PEM text."""
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(pem.strip().encode(), password=None)
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def connect(cfg: dict):
    import snowflake.connector

    return snowflake.connector.connect(
        account=cfg["account"],
        user=cfg["user"],
        private_key=private_key_der(cfg["private_key"]),
        role=cfg.get("role", "hpp_app_role"),
        warehouse=cfg.get("warehouse", "hpp_app_wh"),
        database="hpp",
        schema="marts",
        client_session_keep_alive=False,
    )


def query(conn, sql: str, params: dict | None = None) -> pd.DataFrame:
    cur = conn.cursor()
    try:
        cur.execute(sql, params or {})
        cols = [c[0].lower() for c in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)
    finally:
        cur.close()


def sample_prices() -> pd.DataFrame:
    return pd.read_csv(SAMPLE, dtype={"code": str})


def sample_procedures() -> pd.DataFrame:
    df = sample_prices()
    return (df.groupby(["code_type", "code"], as_index=False)
              .agg(description=("description", "first"),
                   hospitals=("hospital_name", "nunique"),
                   payers=("payer_clean", "nunique")))


def procedure_label(row) -> str:
    desc = str(row["description"] or "").strip()
    if len(desc) > 70:
        desc = desc[:67].rstrip() + "..."
    return f"{row['code_type']} {row['code']}  {desc}  ({row['hospitals']} hospitals)"


SHORT = [
    ("Baylor Scott & White Medical Center", "BSW"),
    ("Medical Center", "MC"),
    ("MEDICAL CENTER", "MC"),
    ("Hospital", "Hosp"),
    ("HOSPITAL", "HOSP"),
]


def short_name(name: str) -> str:
    """Hospital names for chart labels, short enough for a phone screen."""
    name = str(name)
    if " DBA " in name:
        name = name.split(" DBA ", 1)[1]
    for long, short in SHORT:
        name = name.replace(long, short)
    return name


def numeric(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for c in ["min_price", "median_price", "max_price", "median_cash_price", "median_gross_charge"]:
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def apply_filters(df: pd.DataFrame, setting: str = "All", types: list[str] | None = None,
                  payer: str = "All payers") -> pd.DataFrame:
    out = df
    if setting != "All":
        # BOTH means the rate applies to inpatient and outpatient alike
        out = out[out["setting"].isin([setting.upper(), "BOTH"])]
    if types:
        out = out[out["payer_type"].isin(types)]
    if payer != "All payers":
        out = out[out["payer_clean"] == payer]
    return out


def summary(df: pd.DataFrame) -> dict:
    """Headline numbers. Negotiated prices are per payer; cash is one price per hospital."""
    if df.empty:
        return {}
    cash = df.groupby("hospital_name")["median_cash_price"].median().dropna()
    return {
        "hospitals": int(df["hospital_name"].nunique()),
        "payers": int(df["payer_clean"].nunique()),
        "low": float(df["median_price"].min()),
        "median": float(df["median_price"].median()),
        "high": float(df["median_price"].max()),
        "cash_median": float(cash.median()) if not cash.empty else None,
    }


def by_hospital(df: pd.DataFrame) -> pd.DataFrame:
    """One row per hospital: the spread of negotiated rates and the cash price, cheapest first."""
    g = (df.groupby("hospital_name")
           .agg(lowest=("median_price", "min"),
                typical=("median_price", "median"),
                highest=("median_price", "max"),
                payers=("payer_clean", "nunique"),
                cash=("median_cash_price", "median"))
           .reset_index()
           .sort_values("typical"))
    return g
