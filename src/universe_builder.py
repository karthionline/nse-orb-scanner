import io
import os
import requests
import pandas as pd
import yfinance as yf

NSE_INDICES = {
    "NIFTY50": "https://archives.nseindia.com/content/indices/ind_nifty50list.csv",
    "NIFTYNEXT50": "https://archives.nseindia.com/content/indices/ind_niftynext50list.csv",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/csv,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

FALLBACK_SYMBOLS = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "SBIN", "ITC",
    "LT", "AXISBANK", "KOTAKBANK", "BHARTIARTL", "NTPC", "POWERGRID",
    "ONGC", "COALINDIA", "TATASTEEL", "HINDALCO", "BPCL", "IOC", "GAIL",
    "BEL", "BANKBARODA", "PNB", "CANBK", "JINDALSTEL", "VEDL", "TATAPOWER",
    "DLF", "AMBUJACEM", "DABUR", "MARICO", "ZOMATO", "IRCTC", "BHEL",
    "RECLTD", "PFC", "SAIL", "INDUSTOWER", "MOTHERSON", "FEDERALBNK",
]

def fetch_nse_constituents() -> list[str]:
    symbols = set()
    for name, url in NSE_INDICES.items():
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            resp.raise_for_status()
            df = pd.read_csv(io.StringIO(resp.text))
            if "Symbol" in df.columns:
                symbols.update(df["Symbol"].dropna().str.strip().tolist())
        except Exception as e:
            print(f"[WARN] Could not fetch {name} CSV ({e}); using fallback list.")
    return sorted(symbols) if symbols else FALLBACK_SYMBOLS

def build_full_universe(output_path: str = "data/today_universe.csv") -> pd.DataFrame:
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    raw_symbols = fetch_nse_constituents()
    yf_tickers = [f"{sym}.NS" for sym in raw_symbols]
    print(f"Building baseline universe for {len(yf_tickers)} NSE stocks (no price filter)...")

    data = yf.download(
        tickers=yf_tickers,
        period="10d",
        interval="1d",
        group_by="ticker",
        threads=True,
        progress=False,
        auto_adjust=True,
    )

    universe_rows = []
    for sym in raw_symbols:
        ticker = f"{sym}.NS"
        try:
            df = data[ticker].dropna()
            if len(df) < 6:
                continue

            last_close = float(df["Close"].iloc[-1])
            hist_5d = df.iloc[-6:-1] if len(df) >= 6 else df.iloc[-5:]
            avg_vol_5d = float(hist_5d["Volume"].mean())
            atr_5d = float((hist_5d["High"] - hist_5d["Low"]).mean())

            universe_rows.append({
                "symbol": sym,
                "yf_ticker": ticker,
                "prev_close": round(last_close, 2),
                "avg_vol_5d": int(avg_vol_5d),
                "atr_5d": round(atr_5d, 2),
            })
        except Exception:
            continue

    universe_df = pd.DataFrame(universe_rows).sort_values("avg_vol_5d", ascending=False)
    universe_df.to_csv(output_path, index=False)
    print(f"[SUCCESS] Saved {len(universe_df)} stocks to {output_path}")
    return universe_df

if __name__ == "__main__":
    df = build_full_universe()
    print(df.head(10).to_string(index=False))
