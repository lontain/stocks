"""
Fetch daily closing prices for a list of US stocks over a given period
and save them as a CSV file (rows = Date, columns = tickers).

Usage:
    python fetch_stock_close_prices.py
"""

import os
import shutil
import sys
from pathlib import Path

import pandas as pd
import yfinance as yf

# ── Configuration ────────────────────────────────────────────────────────────
TICKERS = [
    "JPM", "GS", "CHKP", "MRNA", "ABBV", "UNH", "XOM", "CEG", "VST",
    "CAT", "GEV", "RT", "WMT", "MCD", "FCX", "PLD", "CRWD", "PANW",
    "NVO", "LMT", "NKE", "BA", "COIN", "RKLB", "OKLO", "CRWV",
]

# yfinance treats `end` as exclusive, so use the day after the requested end
# date to make 2026-02-02 inclusive.
START_DATE = "2026-01-03"
END_DATE = "2026-02-03"          # exclusive end -> includes 2026-02-02
OUTPUT_CSV = "stock_close_prices_202601.csv"


def clear_yfinance_cache():
    """Remove yfinance's local timezone/cookie cache. A stale or locked cache
    can cause spurious 'database is locked' / 'possibly delisted' failures."""
    cache_dir = Path.home() / "Library" / "Caches" / "py-yfinance"
    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)


def fetch_one_ticker(ticker, start, end, max_retries=4):
    """Fetch raw (unadjusted) Close series for one ticker, with retries.
    Returns a pandas Series indexed by date (may be empty for bad symbols)."""
    import time

    for attempt in range(1, max_retries + 1):
        try:
            # Disable yfinance's on-disk tz cache to avoid SQLite
            # "database is locked" errors, then fetch a single ticker.
            hist = yf.Ticker(ticker).history(
                start=start,
                end=end,
                interval="1d",
                auto_adjust=False,
                actions=False,
                raise_errors=False,
            )
            if hist is None or hist.empty or "Close" not in hist.columns:
                return pd.Series(dtype="float64", name=ticker)
            series = hist["Close"].copy()
            series.index = pd.to_datetime(series.index).tz_localize(None)
            series.name = ticker
            return series
        except Exception as exc:  # noqa: BLE001 - report and retry
            print(f"[warn] {ticker} attempt {attempt}/{max_retries} failed: {exc}",
                  file=sys.stderr)
            time.sleep(1.5 * attempt)
    # Give up on this ticker but keep going with the rest.
    return pd.Series(dtype="float64", name=ticker)


def download_close_prices(tickers, start, end):
    """Download daily Close prices for `tickers` between `start` (inclusive)
    and `end` (exclusive). Returns a Date x ticker DataFrame with rows sorted
    by date and columns in the same order as `tickers`."""
    os.environ.setdefault("YF_DISABLE_CACHE", "1")
    clear_yfinance_cache()

    series_list = [fetch_one_ticker(t, start, end) for t in tickers]

    # Align all series on a common (union of) date index.
    close = pd.concat(series_list, axis=1)
    close = close.reindex(columns=tickers)          # keep request order
    close = close.sort_index()
    close.index = pd.to_datetime(close.index)
    close.index.name = "Date"
    return close


def main():
    clear_yfinance_cache()
    print(f"Downloading {len(TICKERS)} tickers from {START_DATE} to "
          f"2026-02-02 (inclusive) ...")

    close = download_close_prices(TICKERS, START_DATE, END_DATE)

    missing = [t for t in TICKERS if close[t].isna().all()]
    if missing:
        print(f"[warn] no data returned for: {', '.join(missing)}", file=sys.stderr)

    # Drop rows where every ticker is missing (non-trading days).
    close = close.dropna(how="all")

    close.to_csv(OUTPUT_CSV, index=True, index_label="Date",
                 float_format="%.4f")

    print(f"\nSaved {close.shape[0]} rows x {close.shape[1]} columns to "
          f"'{OUTPUT_CSV}'")
    print("\nFirst 5 rows:")
    with pd.option_context("display.width", 200,
                           "display.max_columns", 40):
        print(close.head(5))


if __name__ == "__main__":
    main()
