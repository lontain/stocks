"""One-off helper: backfill full OHLCV history (2019-01-01 -> latest).

Run:  ./.venv/bin/python backfill_history.py
Adds open/high/low columns if missing and downloads daily OHLCV for every
registered ticker from `stock_data.FULL_START` up to the latest US session.
"""
from __future__ import annotations

import stock_data as sd


def main() -> None:
    sd.init_db()
    tickers = sd.registered_tickers()
    print(f"Backfilling OHLCV for {len(tickers)} tickers "
          f"({sd.FULL_START} -> latest)")

    summary = sd.update_db(tickers, start=sd.FULL_START, full=True)

    with sd.connect() as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(prices)")]
        n_all = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        n_ohlc = conn.execute(
            "SELECT COUNT(*) FROM prices WHERE open IS NOT NULL "
            "AND high IS NOT NULL AND low IS NOT NULL").fetchone()[0]
        lo, hi = conn.execute(
            "SELECT MIN(date), MAX(date) FROM prices").fetchone()

    print(f"columns            : {cols}")
    print(f"rows written       : {summary['rows']}")
    print(f"empty tickers      : {summary['empty']}")
    print(f"date range         : {lo} -> {hi}")
    print(f"OHLC coverage      : {n_ohlc}/{n_all} rows")


if __name__ == "__main__":
    main()
