"""Austin hospital prices: compare one procedure across hospitals and insurers."""
from __future__ import annotations

import altair as alt
import pandas as pd
import prices
import streamlit as st

st.set_page_config(page_title="Austin hospital prices", layout="wide")

TWELVE_HOURS = 12 * 60 * 60
NEGOTIATED = "#4C6EF5"
CASH = "#E8590C"


def snowflake_settings() -> dict | None:
    try:
        return dict(st.secrets["snowflake"])
    except Exception:
        return None


@st.cache_resource
def connection(cfg_items: tuple):
    return prices.connect(dict(cfg_items))


def run(sql: str, params: dict | None = None) -> pd.DataFrame:
    cfg = snowflake_settings()
    items = tuple(sorted(cfg.items()))
    try:
        return prices.query(connection(items), sql, params)
    except Exception:
        # idle sessions expire; reconnect once
        connection.clear()
        return prices.query(connection(items), sql, params)


@st.cache_data(ttl=TWELVE_HOURS, show_spinner=False)
def load_procedures(live: bool) -> pd.DataFrame:
    return run(prices.PROCEDURES_SQL) if live else prices.sample_procedures()


@st.cache_data(ttl=TWELVE_HOURS, show_spinner=False)
def load_prices(live: bool, code_type: str, code: str) -> pd.DataFrame:
    if live:
        df = run(prices.PRICES_SQL, {"code_type": code_type, "code": code})
    else:
        df = prices.sample_prices()
        df = df[(df.code_type == code_type) & (df.code == code)][prices.PRICE_COLUMNS]
    return prices.numeric(df)


def money(x) -> str:
    if x is None or pd.isna(x):
        return "n/a"
    return f"${x:,.0f}" if x >= 1000 else f"${x:,.2f}"


live = snowflake_settings() is not None

st.title("Austin hospital prices")
st.caption(
    "What Austin-area hospitals have negotiated with each insurer, from the price files hospitals "
    "must publish under federal law. 28 hospitals, 193.8M prices, refreshed Dec 2026."
)
if not live:
    st.info("Demo mode: showing a small sample (one procedure). Add Snowflake settings to see everything.")

with st.spinner("Loading procedures..."):
    procs = load_procedures(live)
if procs.empty:
    st.error("No procedures found.")
    st.stop()

labels = procs.apply(prices.procedure_label, axis=1).tolist()
default = next((i for i, (t, c) in enumerate(zip(procs.code_type, procs.code, strict=True))
                if t == "CPT" and str(c) == "70450"), 0)
choice = st.selectbox("Procedure (type a code or a word like 'MRI')", range(len(labels)),
                      index=default, format_func=lambda i: labels[i])
proc = procs.iloc[choice]

with st.spinner("Loading prices..."):
    df = load_prices(live, proc.code_type, str(proc.code))

c1, c2, c3 = st.columns([1, 2, 2])
setting = c1.radio("Setting", ["All", "Outpatient", "Inpatient"], horizontal=False)
present = [t for t in prices.TYPE_LABELS if t in set(df.payer_type)]
types = c2.multiselect("Insurance type", present, default=present,
                       format_func=lambda t: prices.TYPE_LABELS.get(t, t))
payer_options = ["All payers"] + sorted(prices.apply_filters(df, setting, types).payer_clean.unique())
payer = c3.selectbox("Your insurer", payer_options)

view = prices.apply_filters(df, setting, types, payer)
if view.empty:
    st.warning("No prices match these filters.")
    st.stop()

s = prices.summary(view)
m = st.columns(5)
m[0].metric("Hospitals", s["hospitals"])
m[1].metric("Lowest negotiated", money(s["low"]))
m[2].metric("Median negotiated", money(s["median"]))
m[3].metric("Highest negotiated", money(s["high"]))
m[4].metric("Median cash price", money(s["cash_median"]))

st.subheader("By hospital")
st.caption("Each blue dot is one insurer's negotiated rate. Orange is the hospital's cash price. "
           "Hospitals are sorted by their typical negotiated rate. Log scale, because cash prices "
           "are often many times higher.")

view = view.assign(hospital=view.hospital_name.map(prices.short_name))
hosp = prices.by_hospital(view).assign(hospital=lambda d: d.hospital_name.map(prices.short_name))
order = hosp.hospital.tolist()
height = max(220, 34 * len(order))
x = alt.X("price:Q", title="Price (USD, log scale)", scale=alt.Scale(type="log"),
          axis=alt.Axis(format="$,.0f"))
y = alt.Y("hospital:N", sort=order, title=None, axis=alt.Axis(labelLimit=200))

dots = (alt.Chart(view.rename(columns={"median_price": "price"}))
        .mark_circle(size=70, opacity=0.65, color=NEGOTIATED)
        .encode(x=x, y=y, tooltip=[
            alt.Tooltip("hospital_name:N", title="Hospital"),
            alt.Tooltip("payer_clean:N", title="Insurer"),
            alt.Tooltip("payer_type:N", title="Type"),
            alt.Tooltip("setting:N", title="Setting"),
            alt.Tooltip("price:Q", title="Negotiated", format="$,.2f")]))
cash = (alt.Chart(hosp.dropna(subset=["cash"]).rename(columns={"cash": "price"}))
        .mark_point(shape="diamond", size=110, filled=True, color=CASH)
        .encode(x=x, y=y, tooltip=[
            alt.Tooltip("hospital_name:N", title="Hospital"),
            alt.Tooltip("price:Q", title="Cash price", format="$,.2f")]))
st.altair_chart((dots + cash).properties(height=height), width="stretch")

st.subheader("Every price")
table = (view.assign(payer_type=view.payer_type.map(lambda t: prices.TYPE_LABELS.get(t, t)))
             .sort_values(["median_price", "hospital_name"])
             [["hospital_name", "payer_clean", "payer_type", "setting",
               "median_price", "min_price", "max_price", "median_cash_price"]])
st.dataframe(
    table, hide_index=True, width="stretch",
    column_config={
        "hospital_name": "Hospital",
        "payer_clean": "Insurer",
        "payer_type": "Type",
        "setting": "Setting",
        "median_price": st.column_config.NumberColumn("Negotiated", format="dollar"),
        "min_price": st.column_config.NumberColumn("Low", format="dollar"),
        "max_price": st.column_config.NumberColumn("High", format="dollar"),
        "median_cash_price": st.column_config.NumberColumn("Cash price", format="dollar"),
    },
)

with st.expander("About this data"):
    st.markdown(
        "- Prices come from each hospital's machine-readable price file (45 CFR 180.50), parsed into one "
        "schema. Only dollar prices are shown; rates given only as a percent of charges are left out.\n"
        "- Insurer names were cleaned with rules, hand-checked fixes and an LLM, then grouped into types.\n"
        "- A negotiated rate is what the insurer and hospital agreed on, not what you pay. Your share "
        "depends on your plan.\n"
        "- Files are published by hospitals and sometimes contradict themselves. These are the files as "
        "published.\n"
        "- Code: [github.com/vishnumutha1410/hospital-price-pipeline]"
        "(https://github.com/vishnumutha1410/hospital-price-pipeline)"
    )
