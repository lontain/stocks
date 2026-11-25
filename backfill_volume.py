"""One-off helper: backfill the `prices.volume` column from yfinance.

Run:  ./.venv/bin/python backfill_volume.py
"""
import stock_data as sd


def main() -> None:
    sd.init_db()
    tickers = sd.registered_tickers()
    lo, hi = sd.get_date_range()
    print(f"Backfilling volume for {len(tickers)} tickers ({lo} -> {hi})")

    end_excl = (sd.pd.Timestamp(hi) + sd.pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    close, volume = sd.fetch_ohlcv(tickers, lo, end_excl)

    records = []
    for ticker in close.columns:
        if ticker not in volume.columns:
            continue
        vols = volume[ticker]
        for date, v in vols.items():
            if sd.pd.isna(v):
                continue
            c = close[ticker].get(date)
            if c is None or sd.pd.isna(c):
                continue
            records.append((ticker, date, c, v))

    written = sd.upsert_prices(records)
    print(f"upserted {written} rows with volume")

    with sd.connect() as conn:
        n_vol = conn.execute(
            "SELECT COUNT(*) FROM prices WHERE volume IS NOT NULL").fetchone()[0]
        n_all = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
    print(f"volume coverage: {n_vol}/{n_all} rows")


if __name__ == "__main__":
    main()
