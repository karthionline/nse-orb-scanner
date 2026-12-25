import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf
from dotenv import load_dotenv

from src.universe_builder import build_full_universe

load_dotenv()

IST = ZoneInfo("Asia/Kolkata")
UNIVERSE_PATH = "data/today_universe.csv"

CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS live_state (
    symbol TEXT PRIMARY KEY,
    ltp NUMERIC(12, 2),
    day_open NUMERIC(12, 2),
    vwap NUMERIC(12, 2),
    vwap_dist_pct NUMERIC(8, 2),
    rel_vol NUMERIC(8, 2),
    atr_5d NUMERIC(10, 2),
    breadth TEXT,
    orb5_high NUMERIC(12, 2),
    orb5_low NUMERIC(12, 2),
    orb5_signal TEXT,
    orb15_high NUMERIC(12, 2),
    orb15_low NUMERIC(12, 2),
    orb15_signal TEXT,
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS breadth_history (
    id SERIAL PRIMARY KEY,
    recorded_at TIMESTAMPTZ NOT NULL,
    bull_count INT NOT NULL,
    bear_count INT NOT NULL,
    neutral_count INT NOT NULL,
    total_stocks INT NOT NULL,
    long_5m_count INT NOT NULL,
    short_5m_count INT NOT NULL,
    long_15m_count INT NOT NULL,
    short_15m_count INT NOT NULL
);
"""

st.set_page_config(
    page_title="NSE Breadth & ORB Scanner",
    layout="wide",
)


def get_db_url() -> str:
    if "DATABASE_URL" in st.secrets:
        return st.secrets["DATABASE_URL"]
    return os.getenv("DATABASE_URL", "")


def init_db(db_url: str):
    if not db_url:
        return
    with psycopg2.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLES_SQL)
        conn.commit()


@st.cache_data(ttl=21600, show_spinner="Building Nifty 50 + Next 50 morning baselines...")
def get_daily_universe(date_key: str) -> pd.DataFrame:
    return build_full_universe(UNIVERSE_PATH)


def fetch_and_compute(uni: pd.DataFrame) -> pd.DataFrame:
    tickers = uni["yf_ticker"].tolist()
    baseline_map = uni.set_index("yf_ticker").to_dict("index")

    intraday = yf.download(
        tickers=tickers,
        period="1d",
        interval="1m",
        group_by="ticker",
        threads=True,
        progress=False,
        auto_adjust=True,
    )

    rows = []
    for ticker in tickers:
        try:
            df = intraday[ticker].dropna()
            if df.empty:
                continue

            if df.index.tz is None:
                df.index = df.index.tz_localize("UTC").tz_convert(IST)
            else:
                df.index = df.index.tz_convert(IST)

            typical_price = (df["High"] + df["Low"] + df["Close"]) / 3.0
            cum_vol = df["Volume"].cumsum()
            vwap_series = (typical_price * df["Volume"]).cumsum() / cum_vol.replace(0, float("nan"))

            ltp = float(df["Close"].iloc[-1])
            day_open = float(df["Open"].iloc[0])
            current_vwap = float(vwap_series.iloc[-1])
            total_vol = int(df["Volume"].sum())

            if pd.isna(current_vwap) or current_vwap == 0:
                continue

            vwap_dist_pct = ((ltp - current_vwap) / current_vwap) * 100.0
            base = baseline_map[ticker]
            elapsed_mins = max(len(df), 1)
            expected_vol = base["avg_vol_5d"] * (elapsed_mins / 375.0)
            rel_vol = round(total_vol / expected_vol, 2) if expected_vol > 0 else 0.0

            is_bull = (ltp > current_vwap) and (ltp > day_open) and (rel_vol >= 1.3)
            is_bear = (ltp < current_vwap) and (ltp < day_open) and (rel_vol >= 1.3)
            breadth = "BULL" if is_bull else ("BEAR" if is_bear else "NEUTRAL")

            # 5-Min ORB (09:15 to 09:19 IST)
            orb5_win = df.between_time("09:15", "09:19")
            orb5_high = round(float(orb5_win["High"].max()), 2) if not orb5_win.empty else None
            orb5_low = round(float(orb5_win["Low"].min()), 2) if not orb5_win.empty else None
            orb5_signal = "NONE"
            if orb5_high is not None and orb5_low is not None:
                if ltp > orb5_high and is_bull:
                    orb5_signal = "LONG_5M"
                elif ltp < orb5_low and is_bear:
                    orb5_signal = "SHORT_5M"

            # 15-Min ORB (09:15 to 09:29 IST)
            orb15_win = df.between_time("09:15", "09:29")
            orb15_ready = len(orb15_win) >= 15
            orb15_high = round(float(orb15_win["High"].max()), 2) if orb15_ready else None
            orb15_low = round(float(orb15_win["Low"].min()), 2) if orb15_ready else None
            orb15_signal = "PENDING"
            if orb15_ready:
                if ltp > orb15_high and is_bull:
                    orb15_signal = "LONG_15M"
                elif ltp < orb15_low and is_bear:
                    orb15_signal = "SHORT_15M"
                else:
                    orb15_signal = "NONE"

            rows.append({
                "symbol": base["symbol"],
                "ltp": round(ltp, 2),
                "day_open": round(day_open, 2),
                "vwap": round(current_vwap, 2),
                "vwap_dist_pct": round(vwap_dist_pct, 2),
                "rel_vol": rel_vol,
                "atr_5d": float(base["atr_5d"]),
                "breadth": breadth,
                "orb5_high": orb5_high,
                "orb5_low": orb5_low,
                "orb5_signal": orb5_signal,
                "orb15_high": orb15_high,
                "orb15_low": orb15_low,
                "orb15_signal": orb15_signal,
            })
        except Exception:
            continue

    return pd.DataFrame(rows)


def upsert_live_state(db_url: str, df: pd.DataFrame, log_history: bool):
    if df.empty or not db_url:
        return

    now_ist = datetime.now(IST)
    records = [
        (
            r.symbol, r.ltp, r.day_open, r.vwap, r.vwap_dist_pct, r.rel_vol,
            r.atr_5d, r.breadth, r.orb5_high, r.orb5_low, r.orb5_signal,
            r.orb15_high, r.orb15_low, r.orb15_signal, now_ist,
        )
        for r in df.itertuples(index=False)
    ]

    upsert_sql = """
        INSERT INTO live_state (
            symbol, ltp, day_open, vwap, vwap_dist_pct, rel_vol, atr_5d,
            breadth, orb5_high, orb5_low, orb5_signal,
            orb15_high, orb15_low, orb15_signal, updated_at
        ) VALUES %s
        ON CONFLICT (symbol) DO UPDATE SET
            ltp = EXCLUDED.ltp,
            day_open = EXCLUDED.day_open,
            vwap = EXCLUDED.vwap,
            vwap_dist_pct = EXCLUDED.vwap_dist_pct,
            rel_vol = EXCLUDED.rel_vol,
            atr_5d = EXCLUDED.atr_5d,
            breadth = EXCLUDED.breadth,
            orb5_high = EXCLUDED.orb5_high,
            orb5_low = EXCLUDED.orb5_low,
            orb5_signal = EXCLUDED.orb5_signal,
            orb15_high = EXCLUDED.orb15_high,
            orb15_low = EXCLUDED.orb15_low,
            orb15_signal = EXCLUDED.orb15_signal,
            updated_at = EXCLUDED.updated_at;
    """

    with psycopg2.connect(db_url) as conn:
        with conn.cursor() as cur:
            execute_values(cur, upsert_sql, records)

            if log_history:
                bull = int((df["breadth"] == "BULL").sum())
                bear = int((df["breadth"] == "BEAR").sum())
                neutral = int((df["breadth"] == "NEUTRAL").sum())
                l5 = int((df["orb5_signal"] == "LONG_5M").sum())
                s5 = int((df["orb5_signal"] == "SHORT_5M").sum())
                l15 = int((df["orb15_signal"] == "LONG_15M").sum())
                s15 = int((df["orb15_signal"] == "SHORT_15M").sum())

                cur.execute(
                    """
                    INSERT INTO breadth_history (
                        recorded_at, bull_count, bear_count, neutral_count,
                        total_stocks, long_5m_count, short_5m_count,
                        long_15m_count, short_15m_count
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (now_ist, bull, bear, neutral, len(df), l5, s5, l15, s15),
                )
        conn.commit()


@st.cache_data(ttl=10)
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


def rank_orb_signals(sub_df: pd.DataFrame, high_col: str, low_col: str) -> pd.DataFrame:
    if sub_df.empty:
        return sub_df

    ranked = sub_df.copy()

    # Ensure numeric types from Postgres DECIMAL columns
    for col in ["ltp", "vwap", "vwap_dist_pct", "rel_vol", "atr_5d", high_col, low_col]:
        ranked[col] = pd.to_numeric(ranked[col], errors="coerce").fillna(0.0)

    # 1. Relative Volume Score (0–40 pts)
    rvol_score = (ranked["rel_vol"] / 4.0).clip(0, 1) * 40.0

    # 2. VWAP Extension Sweet Spot (0–25 pts): peaks between 0.3% and 1.5%
    dist = ranked["vwap_dist_pct"].abs()
    vwap_score = dist.apply(
        lambda d: 25.0 if 0.3 <= d <= 1.5 else (max(0.0, 25.0 - (d - 1.5) * 12.0) if d > 1.5 else (d / 0.3) * 25.0)
    )

    # 3. Volatility / Move Potential (0–20 pts): ATR as % of LTP
    atr_pct = (ranked["atr_5d"] / ranked["ltp"].replace(0, float("nan"))).fillna(0.0) * 100.0
    vol_score = (atr_pct / 3.0).clip(0, 1) * 20.0

    # 4. Tight Opening Range vs ATR (0–15 pts): smaller range = more room to run
    orb_range = (ranked[high_col] - ranked[low_col]).abs()
    range_ratio = (orb_range / ranked["atr_5d"].replace(0, float("nan"))).fillna(1.0)
    orb_score = ((1.0 - (range_ratio - 0.15) / 0.65).clip(0, 1)) * 15.0

    ranked["score"] = (rvol_score + vwap_score + vol_score + orb_score).round(1)
    ranked = ranked.sort_values("score", ascending=False).reset_index(drop=True)
    ranked.insert(0, "rank", ranked.index + 1)

    return ranked[["rank", "score", "symbol", "ltp", "vwap", "vwap_dist_pct", high_col, low_col, "rel_vol", "atr_5d"]]


# --- Sidebar Controls ---
with st.sidebar:
    st.header("Scanner Controls")
    live_scan = st.toggle(
        "Live Market Scan",
        value=False,
        help="When ON, pulls live 1-min NSE data via yfinance every 15s and saves to Neon PostgreSQL—no Codespaces needed.",
    )
    if st.button("Refresh Universe Baselines"):
        st.cache_data.clear()
        st.success("Cache cleared. Will rebuild baselines on next scan.")
    st.divider()
    st.caption(
        "Tip: Toggle **Live Market Scan** ON at 9:15 AM IST and OFF (or close the tab) at 11:15 AM IST."
    )

st.title("NSE Live Market Breadth & Dual ORB Scanner (5-Min & 15-Min)")
st.caption("Zero-Broker-Login | Full Nifty 50 + Nifty Next 50 | Neon PostgreSQL")


@st.fragment(run_every=15)
def render_dashboard():
    db_url = get_db_url()
    if not db_url:
        st.error("DATABASE_URL is not configured in Streamlit Secrets or .env.")
        return

    if live_scan:
        try:
            init_db(db_url)
            today_key = datetime.now(IST).strftime("%Y-%m-%d")
            uni = get_daily_universe(today_key)
            now_ist = datetime.now(IST)
            current_bucket = now_ist.strftime("%Y-%m-%d %H:") + f"{(now_ist.minute // 5) * 5:02d}"
            last_bucket = st.session_state.get("last_snapshot_bucket")
            should_log = current_bucket != last_bucket

            fresh_df = fetch_and_compute(uni)
            if not fresh_df.empty:
                upsert_live_state(db_url, fresh_df, log_history=should_log)
                if should_log:
                    st.session_state["last_snapshot_bucket"] = current_bucket
                load_live_state.clear()
                if should_log:
                    load_breadth_history.clear()
                st.sidebar.success(f"Last live fetch: {now_ist.strftime('%H:%M:%S IST')}")
            else:
                st.sidebar.warning("No intraday bars returned (market may be closed).")
        except Exception as e:
            st.sidebar.error(f"Scan error: {e}")
    else:
        st.sidebar.info("Live Scan is OFF (viewing saved Neon data).")

    df = load_live_state()
    hist = load_breadth_history()

    if df.empty:
        st.info("No data in Neon yet. Toggle **Live Market Scan** ON in the left sidebar to start.")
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

    # Tabs for Ranked 5-Min ORB, Ranked 15-Min ORB, and Full Universe
    tab_5m, tab_15m, tab_all = st.tabs(["5-Min ORB Signals", "15-Min ORB Signals", "Full Live Universe"])

    with tab_5m:
        l5 = rank_orb_signals(df[df["orb5_signal"] == "LONG_5M"], "orb5_high", "orb5_low")
        s5 = rank_orb_signals(df[df["orb5_signal"] == "SHORT_5M"], "orb5_high", "orb5_low")
        c_l, c_s = st.columns(2)
        with c_l:
            st.subheader(f"Long 5-Min Breakouts ({len(l5)})")
            st.dataframe(l5, use_container_width=True, hide_index=True)
        with c_s:
            st.subheader(f"Short 5-Min Breakdowns ({len(s5)})")
            st.dataframe(s5, use_container_width=True, hide_index=True)

    with tab_15m:
        l15 = rank_orb_signals(df[df["orb15_signal"] == "LONG_15M"], "orb15_high", "orb15_low")
        s15 = rank_orb_signals(df[df["orb15_signal"] == "SHORT_15M"], "orb15_high", "orb15_low")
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
