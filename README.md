# NSE Breadth & Dual ORB Scanner (5-Min & 15-Min)

Zero-broker-login real-time NSE intraday scanner covering the full **Nifty 50 + Nifty Next 50** liquid universe (no price filter).

## Architecture
- **Market Data:** NSE Archives constituent CSVs + batched 1-minute `yfinance` intraday candles (zero broker credentials or static IP required).
- **Backend Worker (`scanner_engine.py`):** Runs in GitHub Codespaces during morning hours (9:15 AM – 11:15 AM IST), computes VWAP, Relative Volume, Market Breadth, 5-Min ORB (9:15–9:19 AM), and 15-Min ORB (9:15–9:29 AM), and writes to Neon PostgreSQL.
- **Database:** Neon Serverless PostgreSQL (`ap-southeast-1` Singapore).
- **Frontend (`app.py`):** Deployed on Streamlit Community Cloud, auto-refreshing every 5 seconds.

## Setup
1. Add `DATABASE_URL` in `.env` (for Codespaces) and in Streamlit Community Cloud **Secrets** (`DATABASE_URL = "..."`).
2. Install packages: `pip install -r requirements.txt`
3. Build morning baselines: `python src/universe_builder.py`
4. Start live scanner: `python scanner_engine.py`
5. Launch dashboard locally: `streamlit run app.py`
