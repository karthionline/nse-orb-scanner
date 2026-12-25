import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values
import yfinance as yf
from dotenv import load_dotenv

from src.universe_builder import build_full_universe

load_dotenv()

IST = ZoneInfo("Asia/Kolkata")
DB_URL = os.getenv("DATABASE_URL")
POLL_SECONDS = 10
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

def init_db():
    if not DB_URL:
        raise ValueError("DATABASE_URL is missing in environment / .env")
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLES_SQL)
        conn.commit()
    print("[SUCCESS] Neon PostgreSQL tables verified.")

def ensure_universe() -> pd.DataFrame:
    if not os.path.exists(UNIVERSE_PATH):
        return build_full_universe(UNIVERSE_PATH)
    return pd.read_csv(UNIVERSE_PATH)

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

def upsert_live_state(df: pd.DataFrame, log_history: bool):
    if df.empty:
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

    with psycopg2.connect(DB_URL) as conn:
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

def main():
    init_db()
    uni = ensure_universe()
    last_snapshot_bucket = None
    print(f"Starting scanner loop for {len(uni)} stocks (polling every {POLL_SECONDS}s)...")

    while True:
        start = time.time()
        now_ist = datetime.now(IST)
        current_bucket = now_ist.strftime("%Y-%m-%d %H:") + f"{(now_ist.minute // 5) * 5:02d}"
        should_log_history = current_bucket != last_snapshot_bucket

        try:
            df = fetch_and_compute(uni)
            if not df.empty:
                upsert_live_state(df, log_history=should_log_history)
                if should_log_history:
                    last_snapshot_bucket = current_bucket
                bull = int((df["breadth"] == "BULL").sum())
                bear = int((df["breadth"] == "BEAR").sum())
                print(
                    f"[{now_ist.strftime('%H:%M:%S IST')}] "
                    f"Stocks: {len(df)} | Bulls: {bull} | Bears: {bear} | "
                    f"5m L/S: {(df['orb5_signal']=='LONG_5M').sum()}/{(df['orb5_signal']=='SHORT_5M').sum()} | "
                    f"15m L/S: {(df['orb15_signal']=='LONG_15M').sum()}/{(df['orb15_signal']=='SHORT_15M').sum()}"
                    + (" [SNAPSHOT LOGGED]" if should_log_history else "")
                )
        except Exception as e:
            print(f"[ERROR] Scan cycle failed: {e}")

        elapsed = time.time() - start
        time.sleep(max(1.0, POLL_SECONDS - elapsed))

if __name__ == "__main__":
    main()
