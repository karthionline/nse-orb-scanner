import os
import pandas as pd
import psycopg2
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv

load_dotenv()

st.set_page_config(
    page_title="NSE Breadth & ORB Scanner",
    layout="wide",
)

def get_db_url() -> str:
    if "DATABASE_URL" in st.secrets:
        return st.secrets["DATABASE_URL"]
    return os.getenv("DATABASE_URL", "")

@st.cache_data(ttl=4)
def load_live_state() -> pd.DataFrame:
    db_url = get_db_url()
    if not db_url:
        return pd.DataFrame()
    with psycopg2.connect(db_url) as conn:
        return pd.read_sql("SELECT * FROM live_state ORDER BY rel_vol DESC", conn)

@st.cache_data(ttl=15)
def load_breadth_history() -> pd.DataFrame:
    db_url = get_db_url()
    if not db_url:
        return pd.DataFrame()
    query = """
        SELECT * FROM breadth_history
        WHERE recorded_at::date = CURRENT_DATE
        ORDER BY recorded_at ASC
    """
    with psycopg2.connect(db_url) as conn:
        return pd.read_sql(query, conn)

st.title("NSE Live Market Breadth & Dual ORB Scanner (5-Min & 15-Min)")
st.caption("Zero-Broker-Login | Full Nifty 50 + Nifty Next 50 | Neon PostgreSQL")

@st.fragment(run_every=5)
def render_dashboard():
    df = load_live_state()
    hist = load_breadth_history()

    if df.empty:
        st.info("Waiting for scanner_engine.py to push live data to Neon PostgreSQL...")
        return

    bull_count = int((df["breadth"] == "BULL").sum())
    bear_count = int((df["breadth"] == "BEAR").sum())
    last_ts = pd.to_datetime(df["updated_at"].max()).tz_convert("Asia/Kolkata").strftime("%H:%M:%S IST")

    # Top KPI row
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Bulls (VWAP+Open+RVOL)", bull_count)
    c2.metric("Bears (VWAP+Open+RVOL)", bear_count)
    c3.metric("5m ORB L / S", f"{(df['orb5_signal']=='LONG_5M').sum()} / {(df['orb5_signal']=='SHORT_5M').sum()}")
    c4.metric("15m ORB L / S", f"{(df['orb15_signal']=='LONG_15M').sum()} / {(df['orb15_signal']=='SHORT_15M').sum()}")
    c5.metric("Last Update", last_ts)

    # Breadth Gauge + Intraday Trend
    col_g, col_t = st.columns([1, 2])
    with col_g:
        total_active = max(bull_count + bear_count, 1)
        bull_pct = (bull_count / total_active) * 100
        fig_gauge = go.Figure(
            go.Indicator(
                mode="gauge+number",
                value=round(bull_pct, 1),
                title={"text": "Bull Share (%)"},
                gauge={
                    "axis": {"range": [0, 100]},
                    "bar": {"color": "#16a34a" if bull_pct >= 50 else "#dc2626"},
                    "steps": [
                        {"range": [0, 40], "color": "rgba(220,38,38,0.18)"},
                        {"range": [40, 60], "color": "rgba(156,163,175,0.18)"},
                        {"range": [60, 100], "color": "rgba(22,163,74,0.18)"},
                    ],
                },
            )
        )
        fig_gauge.update_layout(height=260, margin=dict(l=20, r=20, t=40, b=10))
        st.plotly_chart(fig_gauge, use_container_width=True)

    with col_t:
        if not hist.empty:
            hist["time_ist"] = pd.to_datetime(hist["recorded_at"]).dt.tz_convert("Asia/Kolkata")
            fig_trend = go.Figure()
            fig_trend.add_trace(go.Scatter(x=hist["time_ist"], y=hist["bull_count"], mode="lines+markers", name="Bulls", line=dict(color="#16a34a")))
            fig_trend.add_trace(go.Scatter(x=hist["time_ist"], y=hist["bear_count"], mode="lines+markers", name="Bears", line=dict(color="#dc2626")))
            fig_trend.update_layout(
                title="Intraday Breadth Trend (5-Min Snapshots)",
                height=260,
                margin=dict(l=20, r=20, t=40, b=10),
                legend=dict(orientation="h", y=1.15),
            )
            st.plotly_chart(fig_trend, use_container_width=True)
        else:
            st.info("Intraday trend chart will populate after the first 5-minute snapshot.")

    # Tabs for 5-Min ORB, 15-Min ORB, and Full Universe
    tab_5m, tab_15m, tab_all = st.tabs(["5-Min ORB Signals", "15-Min ORB Signals", "Full Live Universe"])

    with tab_5m:
        l5 = df[df["orb5_signal"] == "LONG_5M"][["symbol", "ltp", "vwap", "vwap_dist_pct", "orb5_high", "orb5_low", "rel_vol", "atr_5d"]]
        s5 = df[df["orb5_signal"] == "SHORT_5M"][["symbol", "ltp", "vwap", "vwap_dist_pct", "orb5_high", "orb5_low", "rel_vol", "atr_5d"]]
        c_l, c_s = st.columns(2)
        with c_l:
            st.subheader(f"Long 5-Min Breakouts ({len(l5)})")
            st.dataframe(l5, use_container_width=True, hide_index=True)
        with c_s:
            st.subheader(f"Short 5-Min Breakdowns ({len(s5)})")
            st.dataframe(s5, use_container_width=True, hide_index=True)

    with tab_15m:
        l15 = df[df["orb15_signal"] == "LONG_15M"][["symbol", "ltp", "vwap", "vwap_dist_pct", "orb15_high", "orb15_low", "rel_vol", "atr_5d"]]
        s15 = df[df["orb15_signal"] == "SHORT_15M"][["symbol", "ltp", "vwap", "vwap_dist_pct", "orb15_high", "orb15_low", "rel_vol", "atr_5d"]]
        c_l, c_s = st.columns(2)
        with c_l:
            st.subheader(f"Long 15-Min Breakouts ({len(l15)})")
            st.dataframe(l15, use_container_width=True, hide_index=True)
        with c_s:
            st.subheader(f"Short 15-Min Breakdowns ({len(s15)})")
            st.dataframe(s15, use_container_width=True, hide_index=True)

    with tab_all:
        st.dataframe(df.drop(columns=["updated_at"]), use_container_width=True, hide_index=True)

render_dashboard()
