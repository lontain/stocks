"""
Shared stock data helpers.

Contains the ticker universe, a SQLite store for daily close prices, and a
robust (per-ticker, retrying) yfinance downloader reused by both the batch
loader (`build_stocks_db.py`) and the web dashboard backend (`app.py`).

Schema
------
table `tickers`(ticker TEXT PRIMARY KEY, name TEXT, market TEXT, updated_at TEXT)
table `prices` (ticker TEXT, date TEXT, open REAL, high REAL, low REAL,
                close REAL, volume REAL, PRIMARY KEY (ticker, date))
table `monthly_prices` (ticker TEXT, date TEXT, open REAL, high REAL, low REAL,
                close REAL, volume REAL, PRIMARY KEY (ticker, date))
table `daily_themes` (date TEXT, session TEXT, themes_json TEXT,
                updated_at TEXT, PRIMARY KEY (date, session))

`date` is stored as an ISO string 'YYYY-MM-DD'. `open`/`high`/`low`/`close`
are the raw (unadjusted) daily OHLC prices. `volume` is the daily share
volume (NULL when unknown). `market` is 'US' or 'KR' (self-migrated and
backfilled from the symbol suffix). Self-migrations add the OHLC / volume /
market columns to older databases.

`monthly_prices` mirrors `prices` but stores the *full listing history*
monthly OHLCV bars (fetched from yfinance with ``period="max"``, dated at
month-end). It is an additive table: the daily `prices` table and all existing
data stay untouched, so the monthly chart can span the whole listing period
(and provide a MA5/MA20/MA60 warm-up buffer) without breaking DB compatibility.
"""

from __future__ import annotations

import html as _html
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pandas as pd
import yfinance as yf

# ── Configuration ────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "stocks.db"
CSV_PATH = BASE_DIR / "stock_close_prices_202601.csv"

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36"
)
_SEARCH_TIMEOUT = 4.5
_KR_CODE_NAME_RE = re.compile(r"^\d{6}(?:\.(?:KS|KQ))?$")

# Integrated default US universe (deduplicated). Includes the AAPL/NVDA pair
# used by the dashboard's default comparison selection.
TICKERS: list[str] = [
    "SPY", "QQQ", "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA",
    "AVGO", "JPM", "GS", "BRK-B", "LLY", "UNH", "ABBV", "CEG", "VST",
    "GEV", "CAT", "LMT", "RTX", "WMT", "COST", "MCD", "NFLX", "CRWD",
    "PLTR", "COIN", "NOK",
]

# Korean (KRX) headline universe. Symbols carry the Yahoo Finance exchange
# suffix: `.KS` = KOSPI, `.KQ` = KOSDAQ.
KR_TICKERS: list[str] = [
    "005930.KS",  # 삼성전자
    "000660.KS",  # SK하이닉스
    "373220.KS",  # LG에너지솔루션
    "005380.KS",  # 현대차
    "000270.KS",  # 기아
    "207940.KS",  # 삼성바이오로직스
    "068270.KS",  # 셀트리온
    "105560.KS",  # KB금융
    "035420.KS",  # NAVER
    "035720.KS",  # 카카오
    "005490.KS",  # POSCO홀딩스
    "034020.KS",  # 두산에너빌리티
    "012450.KS",  # 한화에어로스페이스
    "329180.KS",  # HD현대중공업
    "064350.KS",  # 현대로템
    "196170.KQ",  # 알테오젠
    "055550.KS",  # 신한지주
    "006800.KS",  # 미래에셋증권
    "042660.KS",  # 한화오션
    "403870.KQ",  # HPSP
    "088350.KS",  # 한화생명
    "218410.KQ",  # RFHIC
    "089970.KQ",  # 브이엠
    "010120.KS",  # LS ELECTRIC
    "161890.KS",  # 한국콜마
    "356680.KQ",  # 엑스게이트
    "382900.KQ",  # 범한퓨얼셀
    "093370.KS",  # 후성
    "466100.KQ",  # 클로봇
    "007810.KS",  # 코리아써키트
    "010170.KQ",  # 대한광통신
    "056090.KQ",  # 시지메드텍
]

# Combined default universe (US first, then KR) used when a fresh DB is seeded.
ALL_TICKERS: list[str] = TICKERS + KR_TICKERS

# Market benchmark indices stored independently in `market_indices` so they
# persist even if ETFs like SPY/QQQ are removed from `tickers`.
MARKET_INDICES: list[str] = ["^KS11", "^KQ11", "^GSPC", "^IXIC"]

# Friendly display names (falls back to the symbol when unknown).
TICKER_NAMES: dict[str, str] = {
    "SPY": "SPDR S&P 500 ETF",
    "QQQ": "Invesco QQQ Trust",
    "AAPL": "Apple",
    "MSFT": "Microsoft",
    "NVDA": "NVIDIA",
    "GOOGL": "Alphabet",
    "AMZN": "Amazon",
    "META": "Meta Platforms",
    "TSLA": "Tesla",
    "AVGO": "Broadcom",
    "JPM": "JPMorgan Chase & Co.",
    "GS": "Goldman Sachs Group",
    "BRK-B": "Berkshire Hathaway",
    "LLY": "Eli Lilly",
    "UNH": "UnitedHealth Group",
    "ABBV": "AbbVie",
    "CEG": "Constellation Energy",
    "VST": "Vistra Corp.",
    "GEV": "GE Vernova",
    "CAT": "Caterpillar",
    "LMT": "Lockheed Martin",
    "RTX": "RTX Corporation",
    "WMT": "Walmart",
    "COST": "Costco Wholesale",
    "MCD": "McDonald's",
    "NFLX": "Netflix",
    "CRWD": "CrowdStrike",
    "PLTR": "Palantir Technologies",
    "COIN": "Coinbase Global",
    "NOK": "Nokia",
}

# Korean display names (stored in the DB and shown in the UI).
KR_TICKER_NAMES: dict[str, str] = {
    "005930.KS": "삼성전자",
    "000660.KS": "SK하이닉스",
    "373220.KS": "LG에너지솔루션",
    "005380.KS": "현대차",
    "000270.KS": "기아",
    "207940.KS": "삼성바이오로직스",
    "068270.KS": "셀트리온",
    "105560.KS": "KB금융",
    "035420.KS": "NAVER",
    "035720.KS": "카카오",
    "005490.KS": "POSCO홀딩스",
    "034020.KS": "두산에너빌리티",
    "012450.KS": "한화에어로스페이스",
    "329180.KS": "HD현대중공업",
    "064350.KS": "현대로템",
    "196170.KQ": "알테오젠",
    "055550.KS": "신한지주",
    "006800.KS": "미래에셋증권",
    "042660.KS": "한화오션",
    "403870.KQ": "HPSP",
    "088350.KS": "한화생명",
    "218410.KQ": "RFHIC",
    "089970.KQ": "브이엠",
    "010120.KS": "LS ELECTRIC",
    "161890.KS": "한국콜마",
    "356680.KQ": "엑스게이트",
    "382900.KQ": "범한퓨얼셀",
    "093370.KS": "후성",
    "466100.KQ": "클로봇",
    "007810.KS": "코리아써키트",
    "010170.KQ": "대한광통신",
    "056090.KQ": "시지메드텍",
}

# All known display names (US + KR).
TICKER_NAMES.update(KR_TICKER_NAMES)


def market_of(ticker: str) -> str:
    """Classify a symbol as ``KR`` (`.KS`/`.KQ` suffix) or ``US``.

    Korean Yahoo Finance symbols (KOSPI/KOSDAQ) always carry a `.KS`/`.KQ`
    exchange suffix; everything else is treated as a US listing.
    """
    sym = ticker.strip().upper()
    if sym.endswith(".KS") or sym.endswith(".KQ"):
        return "KR"
    return "US"


# Initial seed range (matches the CSV produced by fetch_stock_close_prices.py).
SEED_START = "2026-01-03"
SEED_END = "2026-02-03"          # exclusive -> includes 2026-02-02

# Full-history backfill start (spec: 2019-01-01 -> latest US trading day).
FULL_START = "2019-01-01"


# ── Database helpers ─────────────────────────────────────────────────────────
@contextmanager
def connect(db_path: Path | str = DB_PATH):
    """Yield a SQLite connection with sensible pragmas and auto-commit."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | str = DB_PATH) -> None:
    """Create tables (and indexes) if they do not exist yet.

    Also migrates older databases that lack the `prices.volume` /
    `prices.open|high|low` columns or the `tickers.market` column. The
    `monthly_prices` table is added on first run (additive, DB-compatible).
    """
    with connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tickers (
                ticker     TEXT PRIMARY KEY,
                name       TEXT,
                market     TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS prices (
                ticker TEXT NOT NULL,
                date   TEXT NOT NULL,
                open   REAL,
                high   REAL,
                low    REAL,
                close  REAL NOT NULL,
                volume REAL,
                PRIMARY KEY (ticker, date),
                FOREIGN KEY (ticker) REFERENCES tickers(ticker)
            );

            CREATE INDEX IF NOT EXISTS idx_prices_date ON prices(date);

            CREATE TABLE IF NOT EXISTS monthly_prices (
                ticker TEXT NOT NULL,
                date   TEXT NOT NULL,
                open   REAL,
                high   REAL,
                low    REAL,
                close  REAL NOT NULL,
                volume REAL,
                PRIMARY KEY (ticker, date),
                FOREIGN KEY (ticker) REFERENCES tickers(ticker)
            );

            CREATE INDEX IF NOT EXISTS idx_monthly_prices_date
                ON monthly_prices(date);

            CREATE TABLE IF NOT EXISTS daily_themes (
                date        TEXT NOT NULL,
                session     TEXT NOT NULL,
                themes_json TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                PRIMARY KEY (date, session)
            );

            CREATE TABLE IF NOT EXISTS market_indices (
                symbol TEXT NOT NULL,
                date   TEXT NOT NULL,
                close  REAL NOT NULL,
                PRIMARY KEY (symbol, date)
            );
            """
        )
        # Self-migration: add the columns that older databases lack.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(prices)")}
        if "volume" not in cols:
            conn.execute("ALTER TABLE prices ADD COLUMN volume REAL")
        for col in ("open", "high", "low"):
            if col not in cols:
                conn.execute(f"ALTER TABLE prices ADD COLUMN {col} REAL")

        # `tickers.market` (US / KR) was added for the KRX universe support.
        tcols = {r["name"] for r in conn.execute("PRAGMA table_info(tickers)")}
        if "market" not in tcols:
            conn.execute("ALTER TABLE tickers ADD COLUMN market TEXT")
        # Backfill `market` for rows that still lack it (existing 26 US rows).
        conn.execute(
            "UPDATE tickers SET market = CASE "
            "  WHEN ticker LIKE '%.KS' OR ticker LIKE '%.KQ' THEN 'KR' "
            "  ELSE 'US' END "
            "WHERE market IS NULL OR market = ''"
        )
    sanitize_zero_ohlc(db_path)


def _sanitize_ohlc_values(opn, high, low, close) -> tuple[float | None, float | None, float | None, float | None]:
    """Repair missing or <= 0 Open/High/Low values when Close > 0."""
    def _num(v):
        return None if v is None or pd.isna(v) else float(v)

    o = _num(opn)
    h = _num(high)
    l = _num(low)
    c = _num(close)
    if c is None or c <= 0:
        return o, h, l, c
    if o is None or o <= 0:
        o = c
    if l is None or l <= 0:
        l = min(o, c)
    if h is None or h <= 0:
        h = max(o, c)
    l = min(l, o, c)
    h = max(h, o, c)
    return o, h, l, c


def _sanitize_ohlc_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Vectorized OHLC sanitization for DataFrames with open/high/low/close columns."""
    if df is None or df.empty:
        return df
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    valid_close = out["close"].notna() & (out["close"] > 0)
    if not valid_close.any():
        return out
    bad_open = valid_close & (out["open"].isna() | (out["open"] <= 0))
    out.loc[bad_open, "open"] = out.loc[bad_open, "close"]
    oc_min = out[["open", "close"]].min(axis=1)
    oc_max = out[["open", "close"]].max(axis=1)
    bad_low = valid_close & (out["low"].isna() | (out["low"] <= 0))
    out.loc[bad_low, "low"] = oc_min.loc[bad_low]
    bad_high = valid_close & (out["high"].isna() | (out["high"] <= 0))
    out.loc[bad_high, "high"] = oc_max.loc[bad_high]
    out.loc[valid_close, "low"] = out.loc[valid_close, ["low", "open", "close"]].min(axis=1)
    out.loc[valid_close, "high"] = out.loc[valid_close, ["high", "open", "close"]].max(axis=1)
    return out


def sanitize_zero_ohlc(db_path: Path | str = DB_PATH) -> dict:
    """Repair invalid (NULL / <= 0 / out-of-bounds) OHLC values in prices and monthly_prices."""
    counts = {"prices": 0, "monthly_prices": 0}
    with connect(db_path) as conn:
        for table in ("prices", "monthly_prices"):
            rows = conn.execute(
                f"""
                SELECT ticker, date, open, high, low, close
                FROM {table}
                WHERE close > 0
                  AND (
                    open IS NULL OR open <= 0
                    OR high IS NULL OR high <= 0
                    OR low IS NULL OR low <= 0
                    OR low > MIN(open, close)
                    OR high < MAX(open, close)
                  )
                """
            ).fetchall()
            if not rows:
                continue
            updates = []
            for r in rows:
                o, h, l, _c = _sanitize_ohlc_values(
                    r["open"], r["high"], r["low"], r["close"]
                )
                updates.append((o, h, l, r["ticker"], r["date"]))
            conn.executemany(
                f"UPDATE {table} SET open = ?, high = ?, low = ? "
                f"WHERE ticker = ? AND date = ?",
                updates,
            )
            counts[table] = len(updates)
    counts["total"] = counts["prices"] + counts["monthly_prices"]
    return counts


def upsert_tickers(tickers, db_path: Path | str = DB_PATH,
                   backfill_market: bool = True) -> None:
    """Register tickers (with display names + market) in the `tickers` table.

    Existing *names* are preserved (``COALESCE`` on the DB value) so that a
    dynamically added ticker keeps the company name resolved at add-time even
    when it is not present in the built-in ``TICKER_NAMES`` map. The ``market``
    column is (re)classified from the symbol suffix.
    """
    now = pd.Timestamp.now().isoformat(timespec="seconds")
    rows = [(t, TICKER_NAMES.get(t, t), market_of(t), now) for t in tickers]
    with connect(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO tickers (ticker, name, market, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                name       = COALESCE(NULLIF(tickers.name, ''), excluded.name),
                market     = excluded.market,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        if backfill_market:
            conn.execute(
                "UPDATE tickers SET market = CASE "
                "  WHEN ticker LIKE '%.KS' OR ticker LIKE '%.KQ' THEN 'KR' "
                "  ELSE 'US' END "
                "WHERE market IS NULL OR market = ''"
            )


def upsert_prices(records, db_path: Path | str = DB_PATH) -> int:
    """Upsert price rows. Returns number of rows written.

    Each record is a tuple of:
        (ticker, date, close)
        (ticker, date, close, volume)
        (ticker, date, open, high, low, close, volume)
    Rows with a NaN/None close are skipped.
    """
    rows = []
    for rec in records:
        ticker, date = rec[0], rec[1]
        if len(rec) >= 7:
            opn, high, low, close, volume = rec[2], rec[3], rec[4], rec[5], rec[6]
        else:
            opn = high = low = None
            close = rec[2]
            volume = rec[3] if len(rec) > 3 else None
        if close is None or pd.isna(close):
            continue
        if len(rec) >= 7:
            opn, high, low, close = _sanitize_ohlc_values(opn, high, low, close)
        if hasattr(date, "strftime"):
            date = date.strftime("%Y-%m-%d")
        else:
            date = str(date)[:10]

        def _f(v):
            return None if v is None or pd.isna(v) else float(v)

        rows.append((ticker, date, _f(opn), _f(high), _f(low),
                     float(close), _f(volume)))

    if not rows:
        return 0

    with connect(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO prices (ticker, date, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, date) DO UPDATE SET
                open   = COALESCE(excluded.open,   prices.open),
                high   = COALESCE(excluded.high,   prices.high),
                low    = COALESCE(excluded.low,    prices.low),
                close  = excluded.close,
                volume = COALESCE(excluded.volume, prices.volume)
            """,
            rows,
        )
    return len(rows)


def upsert_monthly_prices(records, db_path: Path | str = DB_PATH) -> int:
    """Upsert monthly OHLCV rows into `monthly_prices`. Returns rows written.

    Each record is a 7-tuple ``(ticker, date, open, high, low, close, volume)``
    (dates are stored as 'YYYY-MM-DD', typically month-end). Rows with a
    NaN/None close are skipped. `monthly_prices` mirrors `prices` but holds the
    full listing-history monthly bars, so it never collides with the daily rows
    and keeps the existing DB fully compatible.
    """
    rows = []
    for rec in records:
        ticker, date = rec[0], rec[1]
        opn, high, low, close, volume = rec[2], rec[3], rec[4], rec[5], rec[6]
        if close is None or pd.isna(close):
            continue
        opn, high, low, close = _sanitize_ohlc_values(opn, high, low, close)
        if hasattr(date, "strftime"):
            date = date.strftime("%Y-%m-%d")
        else:
            date = str(date)[:10]

        def _f(v):
            return None if v is None or pd.isna(v) else float(v)

        rows.append((ticker, date, _f(opn), _f(high), _f(low),
                     float(close), _f(volume)))

    if not rows:
        return 0

    with connect(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO monthly_prices
                (ticker, date, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, date) DO UPDATE SET
                open   = COALESCE(excluded.open,   monthly_prices.open),
                high   = COALESCE(excluded.high,   monthly_prices.high),
                low    = COALESCE(excluded.low,    monthly_prices.low),
                close  = excluded.close,
                volume = COALESCE(excluded.volume, monthly_prices.volume)
            """,
            rows,
        )
    return len(rows)


def load_from_csv(csv_path: Path | str = CSV_PATH,
                  db_path: Path | str = DB_PATH) -> int:
    """Seed the DB from the wide CSV (Date index + one column per ticker).

    Only tickers present in TICKERS are imported; unknown columns are skipped.
    Returns the number of price rows written.
    """
    csv_path = Path(csv_path)
    if not csv_path.exists():
        return 0

    df = pd.read_csv(csv_path, index_col="Date", parse_dates=True)
    records = []
    for ticker in df.columns:
        if ticker not in TICKERS:
            continue
        series = df[ticker].dropna()
        for date, close in series.items():
            records.append((ticker, date, close))
    return upsert_prices(records, db_path)


def get_date_range(db_path: Path | str = DB_PATH):
    """Return (min_date, max_date) ISO strings in `prices`, or (None, None)."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT MIN(date) AS lo, MAX(date) AS hi FROM prices"
        ).fetchone()
    if row is None:
        return None, None
    return row["lo"], row["hi"]


def get_monthly_date_range(db_path: Path | str = DB_PATH):
    """Return (min_date, max_date) ISO strings in `monthly_prices`.

    Falls back to (None, None) when the table is empty or missing (the table is
    created by ``init_db`` so it exists once the DB has been initialised).
    """
    try:
        with connect(db_path) as conn:
            row = conn.execute(
                "SELECT MIN(date) AS lo, MAX(date) AS hi FROM monthly_prices"
            ).fetchone()
    except sqlite3.OperationalError:
        return None, None
    if row is None:
        return None, None
    return row["lo"], row["hi"]


# ── Download helpers (shared with fetch_stock_close_prices.py) ───────────────
def clear_yfinance_cache() -> None:
    """Remove yfinance's local tz/cookie cache to avoid SQLite lock errors."""
    cache_dir = Path.home() / "Library" / "Caches" / "py-yfinance"
    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)


def fetch_one_ticker(ticker: str, start: str, end: str,
                     max_retries: int = 4) -> pd.Series:
    """Fetch the raw (unadjusted) Close series for one ticker, with retries.

    Returns a date-indexed pandas Series (empty for invalid/unknown symbols).
    """
    frame = fetch_one_ticker_ohlcv(ticker, start, end, max_retries)
    if frame.empty:
        return pd.Series(dtype="float64", name=ticker)
    series = frame["close"].copy()
    series.name = ticker
    return series


def fetch_one_ticker_ohlcv(ticker: str, start: str | None = None,
                           end: str | None = None,
                           max_retries: int = 4,
                           interval: str = "1d",
                           period: str | None = None) -> pd.DataFrame:
    """Fetch Open/High/Low/Close + Volume for one ticker, with retries.

    Either pass ``start``/``end`` (yfinance convention: ``start`` inclusive,
    ``end`` exclusive) or ``period`` (e.g. ``"max"``) to request the full
    available history; when ``period`` is given it takes precedence over
    ``start``/``end``.

    Returns a date-indexed DataFrame with columns
    `open`, `high`, `low`, `close`, `volume` (empty for invalid/unknown
    symbols). The index is tz-naive.
    """
    empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    for attempt in range(1, max_retries + 1):
        try:
            kwargs: dict = {
                "interval": interval,
                "auto_adjust": False,
                "actions": False,
                "raise_errors": False,
            }
            if period:
                kwargs["period"] = period
            else:
                kwargs["start"] = start
                kwargs["end"] = end
            hist = yf.Ticker(ticker).history(**kwargs)
            if hist is None or hist.empty or "Close" not in hist.columns:
                return empty
            frame = pd.DataFrame({
                "open": hist["Open"].astype("float64") if "Open" in hist else float("nan"),
                "high": hist["High"].astype("float64") if "High" in hist else float("nan"),
                "low": hist["Low"].astype("float64") if "Low" in hist else float("nan"),
                "close": hist["Close"].astype("float64"),
                "volume": (hist["Volume"].astype("float64")
                           if "Volume" in hist.columns else float("nan")),
            })
            frame.index = pd.to_datetime(frame.index)
            if frame.index.tz is not None:
                frame.index = frame.index.tz_localize(None)
            frame = _sanitize_ohlc_frame(frame)
            return frame.sort_index()
        except Exception as exc:  # noqa: BLE001 - report and retry
            print(f"[warn] {ticker} attempt {attempt}/{max_retries} failed: {exc}",
                  file=sys.stderr)
            time.sleep(1.5 * attempt)
    return empty


def fetch_close_prices(tickers, start: str, end: str) -> pd.DataFrame:
    """Download a Date x ticker DataFrame of raw Close prices.

    `start` is inclusive, `end` is exclusive (yfinance convention).
    """
    close, _ = fetch_ohlcv(tickers, start, end)
    return close


def fetch_ohlcv(tickers, start: str, end: str
                ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Download Date x ticker DataFrames of (close, volume).

    `start` is inclusive, `end` is exclusive (yfinance convention).
    Volume values may be NaN when the source does not provide them.
    """
    os.environ.setdefault("YF_DISABLE_CACHE", "1")
    clear_yfinance_cache()

    frames = [fetch_one_ticker_ohlcv(t, start, end) for t in tickers]
    closes, volumes = [], []
    for ticker, frame in zip(tickers, frames):
        if frame.empty:
            closes.append(pd.Series(dtype="float64", name=ticker))
            volumes.append(pd.Series(dtype="float64", name=ticker))
        else:
            closes.append(frame["close"].rename(ticker))
            volumes.append(frame["volume"].rename(ticker))

    close = pd.concat(closes, axis=1).reindex(columns=list(tickers))
    volume = pd.concat(volumes, axis=1).reindex(columns=list(tickers))
    close = close.sort_index()
    volume = volume.reindex(close.index)
    close.index = pd.to_datetime(close.index)
    volume.index = close.index
    close.index.name = "Date"
    volume.index.name = "Date"
    return close, volume


def fetch_ohlcv_frames(tickers, start: str, end: str
                       ) -> dict[str, pd.DataFrame]:
    """Download per-ticker OHLCV DataFrames.

    `start` is inclusive, `end` is exclusive (yfinance convention). Returns a
    dict {ticker: DataFrame[open, high, low, close, volume]} (empty frames for
    symbols with no data).
    """
    os.environ.setdefault("YF_DISABLE_CACHE", "1")
    clear_yfinance_cache()
    return {t: fetch_one_ticker_ohlcv(t, start, end) for t in tickers}


def get_last_date(ticker: str, db_path: Path | str = DB_PATH) -> str | None:
    """Return the most recent stored date (ISO) for a single `ticker`."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT MAX(date) AS hi FROM prices WHERE ticker = ?", (ticker,)
        ).fetchone()
    return row["hi"] if row is not None else None


def update_db(tickers=None, start: str | None = None,
              end: str | None = None, full: bool = False,
              db_path: Path | str = DB_PATH) -> dict:
    """Incrementally update `stocks.db` with fresh OHLCV data from yfinance.

    Because of the KR/US time difference the Korean market closes a calendar
    day earlier than the US market (e.g. the last KR bar is D while the last
    US bar is D+1). A single DB-wide ``MAX(date)`` would therefore leave the
    Korean series stale, so — unless an explicit ``start`` is given — each
    ticker is resumed from *its own* last stored date. When `full` is True it
    backfills the entire history from ``FULL_START`` (2019-01-01). Returns a
    small summary dict.
    """
    tickers = list(tickers or registered_tickers(db_path))
    init_db(db_path)
    upsert_tickers(tickers, db_path)

    _, db_last_date = get_date_range(db_path)

    if end is None:
        # yfinance `end` is exclusive; use tomorrow to include today's close.
        end = (pd.Timestamp.now().normalize()
               + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    summary = {"start": start, "end": end, "rows": 0,
               "tickers": len(tickers), "empty": []}

    # Determine the fetch window for every ticker individually. An explicit
    # `start` (or `full`) overrides the per-ticker resume logic.
    fetch_start: dict[str, str] = {}
    if start is not None:
        for t in tickers:
            fetch_start[t] = start
    elif full:
        for t in tickers:
            fetch_start[t] = FULL_START
    else:
        for t in tickers:
            last = get_last_date(t, db_path)
            if not last:
                fetch_start[t] = FULL_START
            else:
                fetch_start[t] = (pd.Timestamp(last)
                                  + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    pending = [t for t in tickers
               if pd.Timestamp(fetch_start[t]) < pd.Timestamp(end)]

    effective_start = min(fetch_start.values()) if fetch_start else None
    summary["start"] = effective_start
    if not pending:
        print(f"[info] already up to date (db last date {db_last_date}); "
              f"nothing to fetch.")
        try:
            summary["market_indices"] = update_market_indices(db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] market_indices update failed: {exc}",
                  file=sys.stderr)
            summary["market_indices"] = {"error": str(exc)}
        return summary

    print(f"[info] fetching {len(pending)}/{len(tickers)} tickers "
          f"{effective_start} -> {(pd.Timestamp(end) - pd.Timedelta(days=1)).date()}")

    records = []
    for i, ticker in enumerate(pending):
        if i > 0:
            time.sleep(0.5)
        frame = fetch_one_ticker_ohlcv(ticker, fetch_start[ticker], end)
        if frame is None or frame.empty:
            summary["empty"].append(ticker)
            continue
        for date, row in frame.iterrows():
            records.append((
                ticker, date,
                row["open"], row["high"], row["low"], row["close"],
                row["volume"],
            ))

    summary["rows"] = upsert_prices(records, db_path)
    if summary["empty"]:
        print(f"[warn] no data for: {', '.join(summary['empty'])}",
              file=sys.stderr)
    try:
        summary["market_indices"] = update_market_indices(db_path=db_path)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] market_indices update failed: {exc}", file=sys.stderr)
        summary["market_indices"] = {"error": str(exc)}
    return summary


def upsert_market_indices(records, db_path: Path | str = DB_PATH) -> int:
    """Upsert (symbol, date, close) rows into `market_indices`."""
    rows = []
    for rec in records:
        symbol, date, close = rec[0], rec[1], rec[2]
        if close is None or pd.isna(close):
            continue
        date_str = (date.strftime("%Y-%m-%d") if hasattr(date, "strftime")
                    else str(date)[:10])
        rows.append((str(symbol).strip().upper(), date_str, float(close)))
    if not rows:
        return 0
    with connect(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO market_indices (symbol, date, close)
            VALUES (?, ?, ?)
            ON CONFLICT(symbol, date) DO UPDATE SET
                close = excluded.close
            """,
            rows,
        )
    return len(rows)


def get_index_last_date(symbol: str, db_path: Path | str = DB_PATH) -> str | None:
    """Return the most recent stored date (ISO) for one market index symbol."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT MAX(date) AS hi FROM market_indices WHERE symbol = ?",
            (symbol,),
        ).fetchone()
    return row["hi"] if row is not None else None


def update_market_indices(symbols=None, start: str | None = None,
                          end: str | None = None, full: bool = False,
                          db_path: Path | str = DB_PATH) -> dict:
    """Incrementally collect benchmark index closes into `market_indices`."""
    symbols = list(symbols or MARKET_INDICES)
    init_db(db_path)
    if end is None:
        end = (pd.Timestamp.now().normalize()
               + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    fetch_start: dict[str, str] = {}
    if start is not None:
        for sym in symbols:
            fetch_start[sym] = start
    elif full:
        for sym in symbols:
            fetch_start[sym] = FULL_START
    else:
        for sym in symbols:
            last = get_index_last_date(sym, db_path)
            if not last:
                fetch_start[sym] = FULL_START
            else:
                fetch_start[sym] = (pd.Timestamp(last)
                                    + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    pending = [s for s in symbols
               if pd.Timestamp(fetch_start[s]) < pd.Timestamp(end)]
    effective_start = min(fetch_start.values()) if fetch_start else None
    summary = {"start": effective_start, "end": end, "rows": 0,
               "symbols": len(symbols), "empty": []}
    if not pending:
        return summary

    records = []
    for i, sym in enumerate(pending):
        if i > 0:
            time.sleep(0.5)
        frame = fetch_one_ticker_ohlcv(sym, fetch_start[sym], end)
        if frame is None or frame.empty:
            summary["empty"].append(sym)
            continue
        for date, row in frame.iterrows():
            records.append((sym, date, row["close"]))

    summary["rows"] = upsert_market_indices(records, db_path)
    return summary


def get_index_pct_changes(symbols, dates,
                          db_path: Path | str = DB_PATH) -> dict[str, dict[str, float]]:
    """Compute day-over-day % changes for `symbols` on each requested `dates`.

    Returns `{date: {symbol: pct_change}}` from `market_indices`.
    """
    syms = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    target_dates = {str(d)[:10] for d in (dates or []) if d}
    if not syms or not target_dates:
        return {}

    max_date = max(target_dates)
    placeholders = ",".join("?" for _ in syms)
    try:
        with connect(db_path) as conn:
            rows = conn.execute(
                f"SELECT symbol, date, close FROM market_indices "
                f"WHERE symbol IN ({placeholders}) AND date <= ? "
                f"ORDER BY symbol, date",
                (*syms, max_date),
            ).fetchall()
    except sqlite3.OperationalError:
        return {}

    out: dict[str, dict[str, float]] = {}
    prev_by_sym: dict[str, float] = {}
    for row in rows:
        sym = row["symbol"]
        d = row["date"]
        close = row["close"]
        prev = prev_by_sym.get(sym)
        if prev is not None and prev != 0 and close is not None and d in target_dates:
            pct = round((float(close) - float(prev)) / float(prev) * 100.0, 2)
            out.setdefault(d, {})[sym] = pct
        if close is not None:
            prev_by_sym[sym] = float(close)
    return out


def seed_kr_tickers(db_path: Path | str = DB_PATH,
                    start: str = FULL_START,
                    end: str | None = None) -> dict:
    """Register the default Korean universe and backfill its history.

    Backfills from ``start`` (default 2019-01-01) through ``end`` (default
    today). Returns a summary dict with ``registered`` and per-ticker rows.
    """
    init_db(db_path)
    upsert_tickers(KR_TICKERS, db_path)
    if end is None:
        end = (pd.Timestamp.now().normalize()
               + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    summary = update_db(list(KR_TICKERS), start=start, end=end, db_path=db_path)
    summary["registered"] = list(KR_TICKERS)
    return summary


# ── Ticker management (add / remove) ────────────────────────────────────────
def registered_tickers(db_path: Path | str = DB_PATH) -> list[str]:
    """Return the tickers currently registered in the DB (`tickers` table).

    Falls back to the built-in default universe if the table is empty.
    """
    with connect(db_path) as conn:
        rows = [r["ticker"] for r in
                conn.execute("SELECT ticker FROM tickers")]
    return rows or list(TICKERS)


def _http_get_bytes(url: str, accept: str = "application/json, text/plain, */*",
                    timeout: float = _SEARCH_TIMEOUT) -> bytes:
    """Fetch raw bytes with a browser User-Agent and bounded timeout."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _BROWSER_UA,
            "Accept": accept,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def resolve_kr_name(ticker_or_code: str) -> str | None:
    """Resolve an official Korean stock name from Naver Stock APIs / HTML."""
    code = str(ticker_or_code or "").strip().upper().split(".", 1)[0]
    if not (code.isdigit() and len(code) == 6):
        return None

    # 1) Naver mobile stock basic JSON
    try:
        raw = _http_get_bytes(f"https://m.stock.naver.com/api/stock/{code}/basic")
        data = json.loads(raw.decode("utf-8", "replace"))
        name = str((data or {}).get("stockName") or "").strip()
        if name and not _KR_CODE_NAME_RE.match(name.upper()):
            return name
    except Exception:  # noqa: BLE001 - fall back to autocomplete / HTML
        pass

    # 2) Naver stock autocomplete JSON
    try:
        q = urllib.parse.quote(code)
        raw = _http_get_bytes(f"https://ac.stock.naver.com/ac?q={q}&target=stock")
        data = json.loads(raw.decode("utf-8", "replace"))
        for item in (data or {}).get("items") or []:
            if str(item.get("code") or "").strip().upper() == code:
                name = str(item.get("name") or "").strip()
                if name and not _KR_CODE_NAME_RE.match(name.upper()):
                    return name
    except Exception:  # noqa: BLE001 - fall back to HTML title
        pass

    # 3) Naver Finance item HTML <title> fallback
    try:
        req = urllib.request.Request(
            f"https://finance.naver.com/item/main.naver?code={code}",
            headers={"User-Agent": _BROWSER_UA, "Accept-Language": "ko-KR,ko;q=0.9"},
        )
        with urllib.request.urlopen(req, timeout=_SEARCH_TIMEOUT) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "euc-kr"
        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("euc-kr", errors="replace")
        m = re.search(r"<title>(.*?)</title>", text, flags=re.IGNORECASE | re.DOTALL)
        if m:
            title = _html.unescape(m.group(1)).strip()
            candidate = title.split(":", 1)[0].strip()
            if (
                candidate
                and candidate not in {"네이버", "Npay", "네이버 페이", "네이버페이 증권", "네이버 증권"}
                and not _KR_CODE_NAME_RE.match(candidate.upper())
            ):
                return candidate
    except Exception:  # noqa: BLE001
        pass

    return None


def _local_search_matches(query: str, limit: int) -> list[dict]:
    """Return matching entries from the built-in ``TICKER_NAMES`` map."""
    ql = query.lower()
    scored: list[tuple[int, str, dict]] = []
    for sym, nm in TICKER_NAMES.items():
        sl = sym.lower()
        nl = (nm or "").lower()
        if sl == ql or nl == ql:
            rank = 0
        elif sl.startswith(ql) or nl.startswith(ql):
            rank = 1
        elif ql in sl or ql in nl:
            rank = 2
        else:
            continue
        mkt = market_of(sym)
        if sym.endswith(".KS"):
            exch = "KOSPI"
        elif sym.endswith(".KQ"):
            exch = "KOSDAQ"
        else:
            exch = "US"
        scored.append((rank, sym, {
            "ticker": sym,
            "name": nm or sym,
            "market": mkt,
            "exchange": exch,
        }))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _search_yahoo_fallback(query: str, limit: int) -> list[dict]:
    """Fallback ticker search via Yahoo Finance search JSON endpoint."""
    q = urllib.parse.quote(query)
    url = f"https://query1.finance.yahoo.com/v1/finance/search?q={q}&quotesCount={limit}&newsCount=0"
    raw = _http_get_bytes(url)
    data = json.loads(raw.decode("utf-8", "replace"))
    out: list[dict] = []
    for qitem in (data or {}).get("quotes") or []:
        sym = str(qitem.get("symbol") or "").strip().upper()
        if not sym:
            continue
        nm = str(qitem.get("shortname") or qitem.get("longname") or sym).strip()
        if sym.endswith(".KS"):
            mkt, exch = "KR", "KOSPI"
        elif sym.endswith(".KQ"):
            mkt, exch = "KR", "KOSDAQ"
        else:
            mkt = "US"
            exch = str(qitem.get("exchDisp") or qitem.get("exchange") or "US").strip()
        out.append({
            "ticker": sym,
            "name": nm,
            "market": mkt,
            "exchange": exch,
        })
    return out


def search_tickers(query: str, limit: int = 12) -> list[dict]:
    """Search KR (KOSPI/KOSDAQ) and US tickers via Naver autocomplete + local map.

    Returns ``[{"ticker", "name", "market", "exchange"}]`` deduplicated by
    uppercase ticker. Falls back to Yahoo Finance search when Naver is
    unreachable.
    """
    q = (query or "").strip()
    if not q:
        return []
    limit = max(1, min(int(limit), 50))

    results: list[dict] = []
    seen: set[str] = set()

    def _add(entry: dict) -> None:
        sym = str(entry.get("ticker") or "").strip().upper()
        if not sym or sym in seen:
            return
        seen.add(sym)
        results.append({
            "ticker": sym,
            "name": str(entry.get("name") or sym).strip(),
            "market": str(entry.get("market") or market_of(sym)),
            "exchange": str(entry.get("exchange") or "US"),
        })

    for local_item in _local_search_matches(q, limit):
        _add(local_item)

    naver_ok = False
    try:
        url = f"https://ac.stock.naver.com/ac?q={urllib.parse.quote(q)}&target=stock"
        raw = _http_get_bytes(url)
        data = json.loads(raw.decode("utf-8", "replace"))
        naver_ok = True
        for item in (data or {}).get("items") or []:
            code = str(item.get("code") or "").strip().upper()
            name = str(item.get("name") or "").strip()
            type_code = str(item.get("typeCode") or "").strip().upper()
            type_name = str(item.get("typeName") or "").strip()
            nation = str(item.get("nationCode") or "").strip().upper()
            if not code:
                continue
            is_kr = (
                nation == "KOR"
                or "KOSPI" in type_code
                or "KOSDAQ" in type_code
                or "코스피" in type_name
                or "코스닥" in type_name
            )
            if is_kr and code.isdigit() and len(code) == 6:
                if "KOSDAQ" in type_code or "코스닥" in type_name:
                    _add({"ticker": f"{code}.KQ", "name": name or code,
                          "market": "KR", "exchange": "KOSDAQ"})
                elif "KOSPI" in type_code or "코스피" in type_name:
                    _add({"ticker": f"{code}.KS", "name": name or code,
                          "market": "KR", "exchange": "KOSPI"})
            elif nation == "USA" or type_code in ("NASDAQ", "NYSE", "AMEX", "NYSEARCA", "NYSE ARCA"):
                us_sym = code.replace(".", "-")
                _add({"ticker": us_sym, "name": name or us_sym,
                      "market": "US", "exchange": type_code or "US"})
    except Exception:  # noqa: BLE001 - fall back to Yahoo Finance search
        naver_ok = False

    if not naver_ok:
        try:
            for yitem in _search_yahoo_fallback(q, limit):
                _add(yitem)
        except Exception:  # noqa: BLE001
            pass

    return results[:limit]


def resolve_name(ticker: str) -> str | None:
    """Look up a friendly company name for `ticker` via yfinance.

    Returns None when the symbol cannot be resolved.
    """
    try:
        info = yf.Ticker(ticker).info or {}
    except Exception:  # noqa: BLE001 - network/parse issues -> fall back
        return None
    name = (info.get("longName") or info.get("shortName")
            or info.get("displayName"))
    return name.strip() if isinstance(name, str) and name.strip() else None


def probe_ticker(ticker: str, start: str = SEED_START,
                 end: str = SEED_END) -> pd.Series:
    """Fetch a short sample of history to confirm `ticker` exists and is valid.

    Returns the raw Close series (empty when the symbol has no data).
    """
    return fetch_one_ticker(ticker, start, end)


def resolve_kr_symbol(code: str, start: str, end: str) -> str | None:
    """Resolve a bare 6-digit Korean code to its Yahoo symbol.

    Tries the KOSPI suffix (``.KS``) first, then KOSDAQ (``.KQ``). Returns the
    first symbol that returns data, or None when neither does.
    """
    for suffix in (".KS", ".KQ"):
        candidate = f"{code}{suffix}"
        if not fetch_one_ticker_ohlcv(candidate, start, end).empty:
            return candidate
    return None


def add_ticker(ticker: str, name: str | None = None,
               start: str | None = None, end: str | None = None,
               db_path: Path | str = DB_PATH) -> dict:
    """Validate `ticker`, register it, and backfill its price history.

    `start`/`end` default to the DB's stored range start / today so a new
    ticker lines up with the tickers already stored. A bare 6-digit Korean
    code (e.g. ``005930``) is auto-resolved to ``005930.KS`` then
    ``005930.KQ``. Returns a result dict with keys: ticker, name, market,
    rows, start, end, created.
    Raises ValueError when the symbol is invalid or returns no data.
    """
    ticker = ticker.strip().upper()
    if not ticker:
        raise ValueError("ticker must not be empty")

    init_db(db_path)

    # Default the download window to the DB's stored range so the new series
    # is directly comparable with existing tickers.
    lo, hi = get_date_range(db_path)
    if start is None:
        start = lo or FULL_START
    if end is None:
        # `end` is inclusive here; include today so fresh closes are captured.
        end_incl = max(pd.Timestamp(hi) if hi else pd.Timestamp(start),
                       pd.Timestamp.now().normalize())
    else:
        end_incl = pd.Timestamp(end)
    end_excl = (end_incl + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    # Support Korean bare codes: "005930" -> "005930.KS" -> "005930.KQ".
    if ticker.isdigit() and len(ticker) == 6:
        resolved_kr = resolve_kr_symbol(ticker, start, end_excl)
        if resolved_kr is None:
            raise ValueError(
                f"'{ticker}' 코드로 상장 종목을 찾을 수 없습니다 "
                f"(KOSPI/KOSDAQ 심볼을 확인하세요)")
        ticker = resolved_kr

    if not all(c.isalnum() or c in ".-^" for c in ticker) or len(ticker) > 12:
        raise ValueError(f"invalid ticker symbol: {ticker!r}")

    existing = set(registered_tickers(db_path))
    already = ticker in existing

    frame = fetch_one_ticker_ohlcv(ticker, start, end_excl)
    if frame.empty:
        raise ValueError(
            f"'{ticker}' 종목을 찾을 수 없거나 데이터가 없습니다 "
            f"(Yahoo Finance 심볼을 확인하세요)")

    clean_name = name.strip() if isinstance(name, str) and name.strip() else None
    if market_of(ticker) == "KR":
        resolved = (
            clean_name
            or TICKER_NAMES.get(ticker)
            or resolve_kr_name(ticker)
            or resolve_name(ticker)
            or ticker
        )
    else:
        resolved = clean_name or TICKER_NAMES.get(ticker) or resolve_name(ticker) or ticker
    upsert_tickers([ticker], db_path)

    # Override the auto-generated name with the resolved one.
    with connect(db_path) as conn:
        conn.execute("UPDATE tickers SET name = ? WHERE ticker = ?",
                     (resolved, ticker))

    records = []
    for date, row in frame.iterrows():
        records.append((ticker, date, row["open"], row["high"], row["low"],
                        row["close"], row["volume"]))
    rows = upsert_prices(records, db_path)

    new_lo, new_hi = frame.index.min(), frame.index.max()
    return {
        "ticker": ticker,
        "name": resolved,
        "market": market_of(ticker),
        "rows": rows,
        "start": new_lo.strftime("%Y-%m-%d"),
        "end": new_hi.strftime("%Y-%m-%d"),
        "created": not already,
    }


def remove_ticker(ticker: str, drop_prices: bool = True,
                  db_path: Path | str = DB_PATH) -> dict:
    """Unregister `ticker` and (optionally) delete its stored prices.

    Prices are deleted *before* the `tickers` row to satisfy the
    `prices.ticker -> tickers.ticker` foreign key (with foreign_keys=ON). The
    additive `monthly_prices` child table is always cleared as well, otherwise
    the FK check aborts the delete for any ticker with monthly history.
    """
    ticker = ticker.strip().upper()
    init_db(db_path)
    with connect(db_path) as conn:
        deleted = 0
        if drop_prices:
            # Children first (FK is enforced).
            cur2 = conn.execute("DELETE FROM prices WHERE ticker = ?", (ticker,))
            deleted = cur2.rowcount
        conn.execute("DELETE FROM monthly_prices WHERE ticker = ?", (ticker,))
        cur = conn.execute("DELETE FROM tickers WHERE ticker = ?", (ticker,))
        removed_meta = cur.rowcount
    if not removed_meta and not deleted:
        raise ValueError(f"'{ticker}' 는 등록되어 있지 않습니다")
    return {"ticker": ticker, "prices_deleted": deleted,
            "meta_removed": bool(removed_meta)}


def repair_kr_ticker_names(db_path: Path | str = DB_PATH) -> dict:
    """Repair KR rows in `tickers` whose stored name is just a ticker/code."""
    init_db(db_path)
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT ticker, name FROM tickers WHERE market = 'KR'"
        ).fetchall()

    candidates = 0
    changes: list[tuple[str, str]] = []
    for r in rows:
        sym = str(r["ticker"] or "").strip().upper()
        cur = str(r["name"] or "").strip()
        if not cur or cur.upper() == sym or _KR_CODE_NAME_RE.match(cur.upper()):
            candidates += 1
            resolved = TICKER_NAMES.get(sym) or resolve_kr_name(sym)
            if resolved and not _KR_CODE_NAME_RE.match(resolved.strip().upper()):
                changes.append((sym, resolved.strip()))

    if changes:
        with connect(db_path) as conn:
            conn.executemany(
                "UPDATE tickers SET name = ? WHERE ticker = ?",
                [(nm, sym) for sym, nm in changes],
            )
    return {
        "checked": len(rows),
        "candidates": candidates,
        "updated": len(changes),
        "changes": changes,
    }


# ── Query helpers used by the API ────────────────────────────────────────────
def list_tickers(db_path: Path | str = DB_PATH) -> list[dict]:
    """Return registered tickers with their market, US then KR order first.

    Each entry is ``{"ticker", "name", "market"}`` where `market` is ``US``
    or ``KR``. The built-in universe order (US majors, then KR majors) is
    kept first; dynamically added tickers follow alphabetically.
    """
    with connect(db_path) as conn:
        rows = {r["ticker"]: (r["name"], r["market"])
                for r in conn.execute("SELECT ticker, name, market FROM tickers")}
    if not rows:
        rows = {t: (TICKER_NAMES.get(t, t), market_of(t)) for t in ALL_TICKERS}

    def _ordered(universe):
        return [t for t in universe if t in rows]

    known = set(ALL_TICKERS)
    order = (_ordered(TICKERS) + _ordered(KR_TICKERS)
             + [t for t in sorted(rows) if t not in known])
    out = []
    for t in order:
        name, market = rows[t]
        out.append({"ticker": t, "name": name or t,
                    "market": market or market_of(t)})
    return out


def ticker_market(ticker: str, db_path: Path | str = DB_PATH) -> str:
    """Return the stored market ('US'/'KR') for `ticker` (suffix fallback)."""
    sym = ticker.strip().upper()
    with connect(db_path) as conn:
        row = conn.execute("SELECT market FROM tickers WHERE ticker = ?",
                           (sym,)).fetchone()
    if row is not None and row["market"]:
        return row["market"]
    return market_of(sym)


def ticker_name(ticker: str, db_path: Path | str = DB_PATH) -> str:
    """Return the stored display name for `ticker` (falls back to the symbol)."""
    sym = ticker.strip().upper()
    with connect(db_path) as conn:
        row = conn.execute("SELECT name FROM tickers WHERE ticker = ?",
                           (sym,)).fetchone()
    if row is not None and row["name"]:
        return row["name"]
    return TICKER_NAMES.get(sym, sym)


def query_prices(tickers, start: str | None = None, end: str | None = None,
                 db_path: Path | str = DB_PATH) -> pd.DataFrame:
    """Return a Date x ticker DataFrame of closes within [start, end]."""
    tickers = list(tickers)
    if not tickers:
        return pd.DataFrame()

    placeholders = ",".join("?" for _ in tickers)
    sql = f"SELECT date, ticker, close FROM prices WHERE ticker IN ({placeholders})"
    params: list = list(tickers)
    if start:
        sql += " AND date >= ?"
        params.append(start)
    if end:
        sql += " AND date <= ?"
        params.append(end)
    sql += " ORDER BY date"

    with connect(db_path) as conn:
        df = pd.read_sql_query(sql, conn, params=params)

    if df.empty:
        return pd.DataFrame(columns=tickers)

    wide = df.pivot(index="date", columns="ticker", values="close")
    wide = wide.reindex(columns=tickers)
    wide.index = pd.to_datetime(wide.index)
    wide.index.name = "Date"
    return wide.sort_index()


def query_prices_long(tickers, start: str | None = None,
                      end: str | None = None,
                      db_path: Path | str = DB_PATH) -> dict[str, dict[str, float]]:
    """Return {ticker: {date_iso: close}} within [start, end].

    Unlike `query_prices` (which pivots into a wide Date x ticker frame),
    this keeps each ticker's *own* trading dates, which is required for the
    timezone-alignment logic in `/api/prices` (a US day D maps onto a KR
    day D+1, so each market keeps its independent calendar).
    """
    tickers = list(tickers)
    if not tickers:
        return {}

    placeholders = ",".join("?" for _ in tickers)
    sql = f"SELECT date, ticker, close FROM prices WHERE ticker IN ({placeholders})"
    params: list = list(tickers)
    if start:
        sql += " AND date >= ?"
        params.append(start)
    if end:
        sql += " AND date <= ?"
        params.append(end)
    sql += " ORDER BY date"

    with connect(db_path) as conn:
        df = pd.read_sql_query(sql, conn, params=params)

    out: dict[str, dict[str, float]] = {t: {} for t in tickers}
    for _, r in df.iterrows():
        if r["close"] is None or pd.isna(r["close"]):
            continue
        out.setdefault(r["ticker"], {})[str(r["date"])] = round(
            float(r["close"]), 4)
    return out


# ── Timezone-aligned comparison (US day D aligns to KR day D+1) ───────────────
ALIGN_NOTICE = "시차 반영: 미국 D일 = 한국 D+1일"


def _shift_iso(date_iso: str, days: int) -> str:
    """Shift an ISO date string by `days` calendar days."""
    return (pd.Timestamp(date_iso) + pd.Timedelta(days=days)).strftime("%Y-%m-%d")


def build_aligned_prices(tickers, start: str | None = None,
                         end: str | None = None, align_tz: bool = True,
                         db_path: Path | str = DB_PATH) -> dict:
    """Return timezone-aligned close series for a mixed US/KR selection.

    Each ticker keeps its own trading calendar; when ``align_tz`` is True the
    US series is shifted forward by one calendar day so a US close on day ``D``
    sits on the same X point as the Korean close on ``D+1``.

    To avoid dropping the US bar that belongs to the first requested Korean
    day, US data is read from ``start - 1`` and clipped back to ``[start, end]``
    *after* the shift.

    Returns::

        {
          "dates": [...aligned X labels...],
          "series": {ticker: [aligned values]},
          "local_dates": {ticker: [original local date per X point]},
          "markets": {ticker: "US"|"KR"},
          "names": {ticker: display name},
          "aligned": bool,
          "notice": "시차 반영: 미국 D일 = 한국 D+1일",
          "start": ..., "end": ...
        }
    """
    tickers = list(tickers)
    markets = {t: ticker_market(t, db_path) for t in tickers}
    names = {t: ticker_name(t, db_path) for t in tickers}
    # Alignment only matters when US and KR markets are mixed together; a
    # single-market selection keeps its own natural calendar.
    mixed = len({markets[t] for t in tickers}) > 1
    do_align = align_tz and mixed

    if not tickers:
        return {"dates": [], "series": {}, "local_dates": {}, "markets": {},
                "names": {}, "aligned": do_align, "notice": ALIGN_NOTICE,
                "start": start, "end": end}

    us_tickers = [t for t in tickers if markets[t] == "US"] if do_align else []
    us_start = _shift_iso(start, -1) if start else None

    raw_us = (query_prices_long(us_tickers, start=us_start, end=end, db_path=db_path)
              if us_tickers else {})
    raw_other = query_prices_long(
        [t for t in tickers if t not in us_tickers],
        start=start, end=end, db_path=db_path)

    # Build per-ticker {aligned_date: value} and {aligned_date: local_date}.
    aligned_map: dict[str, dict[str, float]] = {}
    local_map: dict[str, dict[str, str]] = {}
    for t in tickers:
        if t in us_tickers:
            shift, src = 1, raw_us.get(t, {})
        else:
            shift, src = 0, raw_other.get(t, {})
        aligned_map[t] = {}
        local_map[t] = {}
        for local_date, val in src.items():
            ad = _shift_iso(local_date, shift) if shift else local_date
            if start and ad < start:
                continue
            if end and ad > end:
                continue
            aligned_map[t][ad] = val
            local_map[t][ad] = local_date

    # The X axis is the sorted union of all aligned dates.
    all_dates = sorted({d for m in aligned_map.values() for d in m})
    series = {t: [aligned_map[t].get(d) for d in all_dates] for t in tickers}
    local_dates = {t: [local_map[t].get(d) for d in all_dates] for t in tickers}

    return {
        "dates": all_dates,
        "series": series,
        "local_dates": local_dates,
        "markets": markets,
        "names": names,
        "aligned": do_align,
        "notice": ALIGN_NOTICE,
        "start": all_dates[0] if all_dates else start,
        "end": all_dates[-1] if all_dates else end,
    }


def series_to_frame(series: dict[str, list], dates: list[str]) -> pd.DataFrame:
    """Rebuild a wide Date x ticker close frame from aligned series lists.

    Mirrors the layout of `query_prices` so `build_summary` can compute metrics
    on timezone-aligned data. Missing points stay NaN (like a normal pivot).
    """
    if not dates:
        return pd.DataFrame()
    idx = pd.to_datetime(dates)
    idx.name = "Date"
    data = {}
    for ticker, vals in series.items():
        data[ticker] = [float("nan") if v is None else v for v in vals]
    frame = pd.DataFrame(data, index=idx)
    return frame.sort_index()


def build_summary(wide: pd.DataFrame) -> list[dict]:
    """Compute change metrics per ticker from a Date x ticker close frame."""
    out = []
    for ticker in wide.columns:
        series = wide[ticker].dropna()
        if series.empty:
            out.append({"ticker": ticker, "first": None, "last": None,
                        "change": None, "pct_change": None,
                        "min": None, "max": None, "points": 0})
            continue
        first, last = float(series.iloc[0]), float(series.iloc[-1])
        change = last - first
        pct = (change / first * 100.0) if first else None
        out.append({
            "ticker": ticker,
            "first": first,
            "last": last,
            "change": change,
            "pct_change": pct,
            "min": float(series.min()),
            "max": float(series.max()),
            "points": int(series.size),
        })
    return out


def query_daily_detail(ticker: str, end: str, n_days: int = 20,
                       db_path: Path | str = DB_PATH) -> dict:
    """Return the last `n_days` trading rows for `ticker` up to and including
    `end`, each with close, previous close and day-over-day pct change.

    Used by the dashboard's "20-day detail" view. Returns
    {"ticker", "end", "market", "name", "rows": [{date, close, prev_close,
    pct_change, volume, volume_ratio}]} newest-first.
    """
    ticker = ticker.strip().upper()
    market = ticker_market(ticker, db_path)
    name = ticker_name(ticker, db_path)
    with connect(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT date, close, volume
            FROM prices
            WHERE ticker = ? AND date <= ?
            ORDER BY date
            """,
            conn, params=(ticker, end or "9999-12-31"),
        )

    if df.empty:
        return {"ticker": ticker, "end": end, "market": market,
                "name": name, "rows": []}

    df["prev_close"] = df["close"].shift(1)
    df["pct_change"] = ((df["close"] - df["prev_close"])
                        / df["prev_close"] * 100.0)
    # Rolling 20-day average volume (inclusive) for context.
    df["vol_avg20"] = df["volume"].rolling(20, min_periods=5).mean()
    df["volume_ratio"] = df["volume"] / df["vol_avg20"]

    tail = df.tail(n_days)

    rows = []
    for _, r in tail.iloc[::-1].iterrows():          # newest first
        def _num(v):
            return None if v is None or pd.isna(v) else round(float(v), 4)
        rows.append({
            "date": str(r["date"]),
            "close": _num(r["close"]),
            "prev_close": _num(r["prev_close"]),
            "pct_change": _num(r["pct_change"]),
            "volume": _num(r["volume"]),
            "volume_ratio": _num(r["volume_ratio"]),
        })
    return {"ticker": ticker, "end": end, "market": market, "name": name,
            "rows": rows, "count": len(rows)}

RESAMPLE_RULES = {"weekly": "W-FRI", "monthly": "ME"}

# Extra historical bars fetched *before* the requested display window so the
# moving averages are fully defined from the first visible candle. Daily/weekly
# keep MA20/MA50/MA200 (MA200 needs 200 warm-up bars); monthly uses MA5/MA20/MA60
# so 60 would suffice, but the shared default of 200 safely covers both.
MA_WARMUP_BARS = 200


def fetch_monthly_ohlcv(ticker: str, max_retries: int = 4) -> pd.DataFrame:
    """Fetch the full listing-history monthly OHLCV bars (yfinance ``period``).

    Uses yfinance ``period="max"`` / ``interval="1mo"`` so the result spans the
    entire listing period — not just the ~95 monthly bars that the 2019-onward
    daily store would resample to. The index is normalised to month-end and
    de-duplicated, matching the ``ME`` resample convention used elsewhere.

    Returns a month-end-indexed DataFrame with columns
    ``open/high/low/close/volume`` (empty for invalid/unknown symbols).
    """
    frame = fetch_one_ticker_ohlcv(ticker, interval="1mo", period="max",
                                   max_retries=max_retries)
    if frame.empty:
        return frame
    frame = frame.copy()
    frame.index = pd.to_datetime(frame.index).to_period("M").to_timestamp("M")
    return frame[~frame.index.duplicated(keep="last")].sort_index()


def backfill_monthly(tickers=None, db_path: Path | str = DB_PATH) -> dict:
    """Backfill the full monthly history (``period="max"``) for `tickers`.

    Registers the tickers if needed, downloads each symbol's entire monthly
    history from yfinance and upserts it into the dedicated `monthly_prices`
    table. The daily `prices` table and all existing data are left untouched
    (DB compatibility). Returns ``{"tickers", "rows", "empty"}``.
    """
    init_db(db_path)
    tickers = list(tickers or registered_tickers(db_path))
    upsert_tickers(tickers, db_path)
    rows = 0
    empty: list[str] = []
    for ticker in tickers:
        frame = fetch_monthly_ohlcv(ticker)
        if frame.empty:
            empty.append(ticker)
            continue
        records = [(ticker, date, r["open"], r["high"], r["low"],
                    r["close"], r["volume"]) for date, r in frame.iterrows()]
        rows += upsert_monthly_prices(records, db_path)
    if empty:
        print(f"[warn] no monthly data for: {', '.join(empty)}", file=sys.stderr)
    return {"tickers": len(tickers), "rows": rows, "empty": empty}


def _load_monthly_bars(ticker: str,
                       db_path: Path | str = DB_PATH) -> pd.DataFrame:
    """Return the stored monthly bars for `ticker` (month-end-indexed).

    Lazily backfills the full listing history via ``fetch_monthly_ohlcv`` when
    the `monthly_prices` table holds no rows for the symbol yet, so the first
    monthly chart request self-populates. Returns an empty frame when neither
    the store nor yfinance has data (the caller then falls back to resampling
    the daily store).
    """

    def _read() -> pd.DataFrame:
        with connect(db_path) as conn:
            return pd.read_sql_query(
                "SELECT date, open, high, low, close, volume "
                "FROM monthly_prices WHERE ticker = ? ORDER BY date",
                conn, params=(ticker,),
            )

    df = _read()
    if df.empty:
        try:
            backfill_monthly([ticker], db_path)
        except Exception as exc:  # noqa: BLE001 - never fail the read
            print(f"[warn] monthly backfill failed for {ticker}: {exc}",
                  file=sys.stderr)
        df = _read()
    if df.empty:
        return pd.DataFrame()
    df["date"] = pd.to_datetime(df["date"])
    return df.set_index("date").sort_index()


def _window_bars(df: pd.DataFrame, ticker: str, interval: str, market: str,
                 name: str, start: str | None, warmup: int) -> dict:
    """Slice an interval-ready OHLCV frame to the display window (+ warm-up).

    `df` must already be at the target interval and bounded by ``end``. The
    first ``warmup`` bars found before ``start`` are prepended as the MA warm-up
    buffer; callers compute the moving averages over the whole window and slice
    off the leading buffer so every line is defined from the first visible bar.
    """
    display_from = int((df.index < pd.Timestamp(start)).sum()) if start else 0
    buf_from = max(0, display_from - warmup) if warmup > 0 else display_from
    warmup_count = display_from - buf_from
    window = df.iloc[buf_from:]

    bars = []
    for date, r in window.iterrows():
        def _num(v):
            return None if v is None or pd.isna(v) else round(float(v), 4)
        o, h, l, c = _sanitize_ohlc_values(r["open"], r["high"], r["low"], r["close"])
        bars.append({
            "date": date.strftime("%Y-%m-%d"),
            "open": _num(o),
            "high": _num(h),
            "low": _num(l),
            "close": _num(c),
            "volume": _num(r["volume"]),
        })
    return {"ticker": ticker, "interval": interval, "market": market,
            "name": name, "bars": bars, "warmup": warmup_count,
            "display_count": max(0, len(bars) - warmup_count)}


def query_ohlcv(ticker: str, start: str | None = None, end: str | None = None,
                interval: str = "daily", warmup: int = 0,
                db_path: Path | str = DB_PATH) -> dict:
    """Return OHLCV bars for one ticker within [start, end].

    `interval` is one of ``daily`` / ``weekly`` / ``monthly``. Weekly bars are
    resampled from the stored daily OHLCV rows (open=first, high=max, low=min,
    close=last, volume=sum). Monthly bars are read from the dedicated
    full-history `monthly_prices` store (yfinance ``period="max"``, lazily
    backfilled on first use) so the monthly chart spans the whole listing
    period; if that store is still empty, the daily rows are resampled as a
    fallback.

    `warmup` (>= 0) prepends that many extra bars found *before* ``start`` so
    callers can compute the moving averages (monthly: MA5/MA20/MA60; other
    intervals: MA20/MA50/MA200) over the longer series and then slice the
    display window — otherwise the MA lines are truncated at the left edge.
    Resampling happens over the whole history up to ``end`` so the bar spanning
    ``start`` is complete.

    Returns {"ticker", "interval", "market", "name", "bars": [{date, open,
    high, low, close, volume}], "warmup": <leading buffer bars>,
    "display_count": <bars in the display window>} ascending by date.
    """
    ticker = ticker.strip().upper()
    market = ticker_market(ticker, db_path)
    name = ticker_name(ticker, db_path)

    if interval == "monthly":
        # Full-history monthly store so the chart spans the whole listing
        # period and the MA5/MA20/MA60 warm-up buffer is available. Falls back
        # to resampling the daily store when the monthly store is still empty.
        df = _load_monthly_bars(ticker, db_path)
        if not df.empty:
            df = _sanitize_ohlc_frame(df)
            if end:
                df = df[df.index <= pd.Timestamp(end)]
            return _window_bars(df, ticker, interval, market, name,
                                start, warmup)

    with connect(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT date, open, high, low, close, volume
            FROM prices
            WHERE ticker = ?
            ORDER BY date
            """,
            conn, params=(ticker,),
        )
    if df.empty:
        return {"ticker": ticker, "interval": interval, "market": market,
                "name": name, "bars": [], "warmup": 0, "display_count": 0}

    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    df = _sanitize_ohlc_frame(df)
    # Keep the full pre-`start` history (needed for the MA warm-up) — only the
    # upper bound is applied here, resampling runs over the complete series.
    if end:
        df = df[df.index <= pd.Timestamp(end)]

    rule = RESAMPLE_RULES.get(interval)
    if rule and not df.empty:
        agg = {"open": "first", "high": "max", "low": "min",
               "close": "last", "volume": "sum"}
        df = df.resample(rule).agg(agg).dropna(subset=["close"])

    return _window_bars(df, ticker, interval, market, name, start, warmup)


def query_intraday(ticker: str, start: str | None = None,
                   end: str | None = None, interval: str = "30m",
                   warmup: int = 0) -> dict:
    """Return intraday OHLCV bars (e.g. 30-minute) fetched live from yfinance.

    yfinance only serves ~60 days of intraday history. `start`/`end` are
    inclusive ISO dates; when omitted they default to the last 14 days ending
    at the latest available session.

    `warmup` (>= 0) fetches that many extra bars *before* ``start`` (≈13
    30-minute bars per US session are budgeted) so the caller can compute
    MA20/MA50/MA200 over the longer series and slice the display window. The
    request window is still clamped to yfinance's ~60-day intraday limit.

    Returns {"ticker", "interval", "bars"} ascending by timestamp (date field
    carries 'YYYY-MM-DD HH:MM') plus "warmup"/"display_count" describing the
    leading buffer bars prepended to the display window.
    """
    ticker = ticker.strip().upper()
    end_date = pd.Timestamp(end).date() if end else pd.Timestamp.now().date()
    # yfinance `end` is exclusive -> add a day; `start` defaults to -14 days.
    if start:
        start_ts = pd.Timestamp(start)
    else:
        start_ts = pd.Timestamp(end_date) - pd.Timedelta(days=14)
    # Extend the fetch window backwards to cover the MA warm-up bars. A US
    # regular session has ~13 thirty-minute bars, so convert bars -> calendar
    # days (x7/5 to skip weekends) with a small safety margin.
    if warmup > 0 and start:
        extra_days = int(warmup / 13 * 7 / 5) + 3
        start_ts = min(start_ts,
                       pd.Timestamp(start) - pd.Timedelta(days=extra_days))
    # Clamp the lookback to yfinance's ~60-day intraday window.
    max_lookback = pd.Timestamp(end_date) - pd.Timedelta(days=59)
    if start_ts < max_lookback:
        start_ts = max_lookback
    end_ts = pd.Timestamp(end_date) + pd.Timedelta(days=1)

    frame = fetch_one_ticker_ohlcv(
        ticker, start_ts.strftime("%Y-%m-%d"), end_ts.strftime("%Y-%m-%d"),
        max_retries=3, interval=interval)

    bars = []
    for ts, r in frame.iterrows():
        def _num(v):
            return None if v is None or pd.isna(v) else round(float(v), 4)
        bars.append({
            "date": pd.Timestamp(ts).strftime("%Y-%m-%d %H:%M"),
            "open": _num(r["open"]),
            "high": _num(r["high"]),
            "low": _num(r["low"]),
            "close": _num(r["close"]),
            "volume": _num(r["volume"]),
        })

    # Index of the first bar that belongs to the display window (>= start
    # calendar day), then prepend up to `warmup` bars before it.
    if start:
        display_from = next(
            (i for i, b in enumerate(bars) if b["date"][:10] >= start),
            len(bars))
    else:
        display_from = 0
    buf_from = max(0, display_from - warmup) if warmup > 0 else display_from
    warmup_count = display_from - buf_from
    window = bars[buf_from:]
    return {"ticker": ticker, "interval": interval, "bars": window,
            "warmup": warmup_count,
            "display_count": max(0, len(window) - warmup_count)}


def latest_trading_day(db_path: Path | str = DB_PATH) -> str | None:
    """Return the most recent stored trading date (ISO string), or None."""
    _, hi = get_date_range(db_path)
    return hi




def find_spike_days(ticker: str, start: str, end: str,
                    max_days: int = 7,
                    pct_threshold: float = 3.0,
                    volume_multiple: float = 1.5,
                    db_path: Path | str = DB_PATH) -> list[dict]:
    """Detect 'inflection point' days for `ticker` within [start, end].

    A day qualifies when either
      * |day-over-day % change| >= `pct_threshold` (default 3%), or
      * volume >= `volume_multiple` x its trailing 20-day average (default 1.5x).

    Returns a list of dicts sorted by date ascending with keys:
    date, close, pct_change, volume, volume_ratio, score, reasons.
    Capped at `max_days`, keeping the highest-scoring days.
    """
    ticker = ticker.strip().upper()
    with connect(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT date, close, volume FROM prices
            WHERE ticker = ? ORDER BY date
            """,
            conn, params=(ticker,),
        )
    if df.empty:
        return []

    df["prev_close"] = df["close"].shift(1)
    df["pct_change"] = ((df["close"] - df["prev_close"])
                        / df["prev_close"] * 100.0)
    df["vol_avg20"] = df["volume"].rolling(20, min_periods=5).mean()
    df["volume_ratio"] = df["volume"] / df["vol_avg20"]

    window = df[(df["date"] >= start) & (df["date"] <= end)].copy()
    if window.empty:
        return []

    candidates = []
    for _, r in window.iterrows():
        pct = None if pd.isna(r["pct_change"]) else float(r["pct_change"])
        ratio = None if pd.isna(r["volume_ratio"]) else float(r["volume_ratio"])
        reasons = []
        score = 0.0
        if pct is not None and abs(pct) >= pct_threshold:
            reasons.append("pct")
            score += abs(pct)
        if ratio is not None and ratio >= volume_multiple:
            reasons.append("volume")
            score += (ratio - 1.0) * 5.0
        if not reasons:
            continue
        candidates.append({
            "date": str(r["date"]),
            "close": round(float(r["close"]), 4),
            "pct_change": None if pct is None else round(pct, 4),
            "volume": None if pd.isna(r["volume"]) else float(r["volume"]),
            "volume_ratio": None if ratio is None else round(ratio, 4),
            "score": round(score, 4),
            "reasons": reasons,
        })

    # Keep the strongest days, then present them chronologically.
    candidates.sort(key=lambda d: d["score"], reverse=True)
    top = candidates[:max_days]
    top.sort(key=lambda d: d["date"])
    return top
