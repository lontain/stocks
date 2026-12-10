"""One-off backfill script to populate ``daily_themes`` in ``stocks.db``.

Crawls ``t.me/s/moneythemestock`` linearly backwards from the newest page
until the earliest missing Korean trading day (from ``--start`` onward), then
summarises and saves every missing ``(date, session)`` pair into ``stocks.db``.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import requests

import stock_data as sd
import themes as th


def kr_trading_days(start_date: str, db_path: Path | str) -> list[str]:
    """Return sorted KR trading dates >= ``start_date`` present in ``stocks.db``."""
    with sd.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT p.date
            FROM prices p
            JOIN tickers t ON p.ticker = t.ticker
            WHERE t.market = 'KR' AND p.date >= ?
            ORDER BY p.date ASC
            """,
            (start_date,),
        ).fetchall()
    return [r["date"] for r in rows]


def _fetch_page_with_retry(url: str, sess: requests.Session,
                           retries: int = 3) -> list[dict] | None:
    """Fetch a Telegram preview page with small backoff retries on transient failure."""
    for attempt in range(retries):
        msgs = th._tg_get(url, sess)
        if msgs is not None:
            return msgs
        if attempt + 1 < retries:
            time.sleep(0.5 * (attempt + 1))
    return None


def crawl_until(earliest_date: str, delay: float = 0.25,
                max_pages: int = 400) -> tuple[list[dict], int, bool]:
    """Crawl Telegram channel backwards until messages predate ``earliest_date``.

    Returns ``(messages, pages_crawled, ok)`` where ``ok`` is False if a
    transport failure aborted the crawl before reaching ``earliest_date``.
    """
    sess = requests.Session()
    collected: dict[int, dict] = {}
    url = th.TELEGRAM_URL
    pages = 0

    for page_idx in range(max_pages):
        if page_idx > 0 and delay > 0:
            time.sleep(delay)
        msgs = _fetch_page_with_retry(url, sess)
        pages += 1
        if msgs is None:
            print(f"[backfill] stopping early: transport failure on {url}")
            return sorted(collected.values(), key=lambda m: m["id"]), pages, False
        if not msgs:
            break

        th._remember(msgs)
        for m in msgs:
            collected[m["id"]] = m

        min_date = min(m["date"] for m in msgs)
        min_id = min(m["id"] for m in msgs)
        if min_date < earliest_date or min_id <= 1:
            break
        url = f"{th.TELEGRAM_URL}?before={min_id}"

    return sorted(collected.values(), key=lambda m: m["id"]), pages, True


def run_backfill(start_date: str, delay: float, force: bool,
                 db_path: Path | str) -> int:
    """Backfill missing ``daily_themes`` sessions for KR trading days."""
    th.ensure_table(db_path)
    dates = kr_trading_days(start_date, db_path)
    if not dates:
        print(f"No KR trading days found in {db_path} since {start_date}.")
        return 0

    missing_by_date: dict[str, list[str]] = {}
    skipped_sessions = 0
    for d in dates:
        needed: list[str] = []
        for sess in th.SESSIONS:
            if not force and th.load_themes(d, sess, db_path) is not None:
                skipped_sessions += 1
            else:
                needed.append(sess)
        if needed:
            missing_by_date[d] = needed

    print(f"KR trading days ({dates[0]} ~ {dates[-1]}): {len(dates)} days")
    print(f"Already-cached sessions skipped: {skipped_sessions}")
    if not missing_by_date:
        print("Nothing to backfill.")
        return 0

    earliest_needed = min(missing_by_date)
    print(f"Dates needing backfill: {len(missing_by_date)} "
          f"(earliest={earliest_needed}, latest={max(missing_by_date)})")
    print(f"Crawling {th.TELEGRAM_URL} linearly (delay={delay}s)...")

    messages, pages, ok = crawl_until(earliest_needed, delay=delay)
    print(f"Crawled {pages} pages, collected {len(messages)} messages (ok={ok}).")
    if not ok:
        print("Aborting backfill without saving empty markers due to crawl failure.")
        return 1

    grouped = th.group_sessions(messages)
    today = th.now_kst().strftime("%Y-%m-%d")

    filled_dates: list[str] = []
    filled_open = 0
    filled_close = 0
    empty_sessions = 0

    for d in sorted(missing_by_date):
        day = grouped.get(d) or {s: [] for s in th.SESSIONS}
        parts: list[str] = []
        date_had_write = False
        for sess in missing_by_date[d]:
            texts = day.get(sess) or []
            if texts:
                items, source = th._build_session(sess, texts, d, today)
                th.save_themes(d, sess, items, source, db_path)
                date_had_write = True
                if items:
                    if sess == "open":
                        filled_open += 1
                    else:
                        filled_close += 1
                    parts.append(f"{sess}={len(items)}({source})")
                else:
                    empty_sessions += 1
                    parts.append(f"{sess}=0({source})")
            elif d != today:
                th.save_themes(d, sess, [], "none", db_path)
                date_had_write = True
                empty_sessions += 1
                parts.append(f"{sess}=0(none)")
            else:
                parts.append(f"{sess}=skipped(today)")

        if date_had_write:
            filled_dates.append(d)
        print(f"  {d}: " + ", ".join(parts))

    print("\n=== Backfill Summary ===")
    print(f"Total KR trading days in range : {len(dates)}")
    print(f"Pages crawled / messages       : {pages} / {len(messages)}")
    print(f"Already-cached sessions skipped: {skipped_sessions}")
    print(f"Newly filled dates             : {len(filled_dates)}")
    print(f"Newly filled sessions w/ themes: open={filled_open}, close={filled_close}")
    print(f"Empty (none) sessions saved    : {empty_sessions}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Backfill daily_themes in stocks.db from Telegram history."
    )
    parser.add_argument(
        "--start", default="2026-10-23",
        help="Earliest KR trading date to backfill (YYYY-MM-DD, default: 2026-10-23)",
    )
    parser.add_argument(
        "--delay", type=float, default=0.25,
        help="Delay in seconds between Telegram page requests (default: 0.25)",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Overwrite existing cached rows instead of skipping them",
    )
    parser.add_argument(
        "--db", default=str(sd.DB_PATH),
        help="Path to SQLite database (default: stocks.db)",
    )
    args = parser.parse_args()
    return run_backfill(args.start, args.delay, args.force, args.db)


if __name__ == "__main__":
    raise SystemExit(main())
