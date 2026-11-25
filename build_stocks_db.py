"""
Build / update the SQLite database `stocks.db` with daily close prices for the
US + Korean ticker universe.

Behaviour
---------
1. Creates the schema (`tickers`, `prices`, with a `market` column) if missing.
2. Seeds history from `stock_close_prices_202601.csv` (if present), mapping the
   old `RT` column onto the valid `RTX` symbol.
3. Registers the default Korean universe and backfills it from 2019-01-01.
4. Incrementally downloads any newer data from yfinance and upserts it,
   resuming each ticker from its own last stored date (handles the KR/US
   time difference where the Korean bar is one calendar day behind).

Usage
-----
    python build_stocks_db.py                 # seed CSV + KR universe + catch up
    python build_stocks_db.py --no-download   # seed from CSV only
    python build_stocks_db.py --start 2026-01-03 --end 2026-02-03
    python build_stocks_db.py --seed-kr       # register/backfill KR from 2019
    python build_stocks_db.py --reset         # delete DB and rebuild
"""

from __future__ import annotations

import argparse

import stock_data as sd


def seed_from_csv(db_path) -> None:
    """Seed the DB from the wide CSV, mapping the legacy `RT` column to `RTX`."""
    import pandas as pd
    from pathlib import Path

    csv_path = Path(db_path).parent / sd.CSV_PATH.name
    if not csv_path.exists():
        print(f"[info] seed CSV not found ({csv_path.name}); skipping seed")
        return

    df = pd.read_csv(csv_path, index_col="Date", parse_dates=True)
    records = []
    for col in df.columns:
        # Legacy CSV used "RT"; the correct symbol is "RTX".
        ticker = "RTX" if col == "RT" else col
        if ticker not in sd.TICKERS:
            continue
        for date, close in df[col].dropna().items():
            records.append((ticker, date, close))

    written = sd.upsert_prices(records, db_path)
    print(f"[info] seeded {written} rows from {csv_path.name} "
          f"(RT -> RTX remap applied)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(sd.DB_PATH),
                        help="path to the SQLite database (default: stocks.db)")
    parser.add_argument("--start", default=None,
                        help="download start date YYYY-MM-DD "
                             "(default: day after last stored date)")
    parser.add_argument("--end", default=None,
                        help="download end date YYYY-MM-DD, inclusive "
                             "(default: today)")
    parser.add_argument("--no-download", action="store_true",
                        help="only seed from CSV; do not call yfinance")
    parser.add_argument("--seed-kr", action="store_true",
                        help="register + backfill the default Korean universe "
                             "from 2019-01-01 and exit")
    parser.add_argument("--reset", action="store_true",
                        help="delete an existing DB before building")
    parser.add_argument("--add", action="append", metavar="TICKER", default=[],
                        help="add a new ticker (repeatable), e.g. --add AAPL")
    parser.add_argument("--remove", action="append", metavar="TICKER", default=[],
                        help="remove a ticker and its prices (repeatable)")
    parser.add_argument("--list", action="store_true",
                        help="list the tickers currently registered and exit")
    args = parser.parse_args()

    if args.reset:
        from pathlib import Path
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(args.db) + suffix)
            if p.exists():
                p.unlink()
                print(f"[info] removed {p.name}")

    sd.init_db(args.db)

    # `--seed-kr`: register + backfill the Korean universe, then exit.
    if args.seed_kr:
        summary = sd.seed_kr_tickers(args.db, start=sd.FULL_START)
        print(f"[info] KR universe seeded ({len(summary['registered'])} tickers): "
              f"{summary['rows']} rows ({summary['start']} -> {summary['end']})")
        _print_report(args.db)
        return

    # `--list`: just show what is registered, then exit.
    if args.list:
        _print_report(args.db)
        return

    # Only seed the *default* universe on a fresh (empty) DB; otherwise keep
    # whatever the user has already registered.
    existing = sd.registered_tickers(args.db) if _has_tickers(args.db) else None
    if existing is None:
        sd.upsert_tickers(sd.ALL_TICKERS, args.db)
        print(f"[info] schema ready at {args.db} (default US+KR universe seeded)")
    else:
        print(f"[info] schema ready at {args.db} "
              f"({len(existing)} tickers already registered)")

    if existing is None:
        seed_from_csv(args.db)
        # Fresh DB: register + backfill the Korean universe.
        kr = sd.seed_kr_tickers(args.db, start=sd.FULL_START) \
            if not args.no_download else None
        if kr is not None:
            print(f"[info] KR universe backfilled: {kr['rows']} rows")

    # Handle --add / --remove before the bulk refresh.
    for t in args.remove:
        try:
            res = sd.remove_ticker(t, db_path=args.db)
            print(f"[info] removed {res['ticker']} "
                  f"({res['prices_deleted']} price rows)")
        except ValueError as exc:
            print(f"[warn] {exc}", file=sys.stderr)

    for t in args.add:
        try:
            res = sd.add_ticker(t, db_path=args.db)
            print(f"[info] added {res['ticker']} ({res['name']}): "
                  f"{res['rows']} rows ({res['start']} -> {res['end']})")
        except ValueError as exc:
            print(f"[warn] {exc}", file=sys.stderr)

    if not args.no_download:
        # Convert the inclusive user-facing --end into yfinance's exclusive end.
        end_exclusive = None
        if args.end:
            import pandas as pd
            end_exclusive = (pd.Timestamp(args.end)
                             + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        summary = sd.update_db(start=args.start, end=end_exclusive,
                               db_path=args.db)
        print(f"[info] upserted {summary['rows']} rows "
              f"({summary['start']} -> {summary['end']})")

    _print_report(args.db)


def _has_tickers(db_path) -> bool:
    """Return True if any ticker is registered in the DB."""
    try:
        with sd.connect(db_path) as conn:
            return conn.execute("SELECT 1 FROM tickers LIMIT 1").fetchone() is not None
    except Exception:  # noqa: BLE001
        return False


def _print_report(db_path) -> None:
    lo, hi = sd.get_date_range(db_path)
    with sd.connect(db_path) as conn:
        n_rows = conn.execute("SELECT COUNT(*) AS c FROM prices").fetchone()["c"]
        n_tickers = conn.execute(
            "SELECT COUNT(DISTINCT ticker) AS c FROM prices").fetchone()["c"]
        per = conn.execute(
            """
            SELECT t.ticker, t.name, t.market, COUNT(p.date) AS n,
                   MIN(p.date) AS lo, MAX(p.date) AS hi
            FROM tickers t
            LEFT JOIN prices p ON p.ticker = t.ticker
            GROUP BY t.ticker ORDER BY t.market, n DESC, t.ticker
            """
        ).fetchall()

    print("\n" + "=" * 78)
    print(f"stocks.db ready: {n_rows} price rows, {n_tickers} tickers, "
          f"range {lo} -> {hi}")
    print("=" * 78)
    print(f"{'TICKER':<12}{'MKT':<5}{'NAME':<24}{'ROWS':>6}  "
          f"{'FIRST':<12}{'LAST':<12}")
    print("-" * 78)
    for r in per:
        print(f"{r['ticker']:<12}{(r['market'] or 'US'):<5}"
              f"{(r['name'] or ''):<24}{r['n']:>6}  "
              f"{str(r['lo'] or '-'):<12}{str(r['hi'] or '-'):<12}")
    print("=" * 78)


if __name__ == "__main__":
    main()
