"""
Local web dashboard backend (FastAPI) for the daily close-price database.

Endpoints
---------
GET    /                       -> the dashboard HTML page
GET    /api/tickers            -> available tickers + DB meta (date range)
POST   /api/tickers            -> add a new ticker (validate + backfill history)
DELETE /api/tickers/{ticker}   -> remove a ticker (and its stored prices)
GET    /api/prices             -> closes for chosen tickers/date range (wide form)
GET    /api/summary            -> per-ticker change metrics for a date range
GET    /api/detail             -> last N trading days for one ticker (detail view)
GET    /api/ohlcv              -> OHLCV candles for one ticker (daily/weekly/monthly)
GET    /api/catalysts          -> inflection-point issue/report timeline
GET    /api/themes             -> daily leading sector/theme summary (open/close)
GET    /api/theme-inflections  -> price inflections + news on a given date
POST   /api/translate          -> free Google Translate (ko) for news headlines
POST   /api/refresh            -> incrementally download latest data from yfinance
GET    /api/refresh-status     -> current refresh state + latest DB date

Run:
    python app.py            # http://localhost:8000
or:
    uvicorn app:app --reload --port 8000
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import stock_data as sd
import catalysts as cx
import themes as th

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

_REFRESH_LOCK = threading.Lock()
_REFRESH_STATE: dict[str, object] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "error": None,
}


def _run_refresh() -> dict:
    """Run ``sd.update_db()`` guarded by ``_REFRESH_LOCK`` to avoid overlap."""
    if not _REFRESH_LOCK.acquire(blocking=False):
        return {"already_running": True, "rows": 0}
    try:
        _REFRESH_STATE["running"] = True
        _REFRESH_STATE["started_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _REFRESH_STATE["error"] = None
        return sd.update_db()
    except Exception as exc:  # noqa: BLE001
        _REFRESH_STATE["error"] = str(exc)
        raise
    finally:
        _REFRESH_STATE["running"] = False
        _REFRESH_STATE["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _REFRESH_LOCK.release()


def _startup_refresh_worker() -> None:
    try:
        _run_refresh()
    except Exception:  # noqa: BLE001 - recorded in _REFRESH_STATE["error"]
        pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Disabled by default so Render free tier avoids startup Yahoo 401/429 blocks
    # (GitHub Actions updates stocks.db daily). Opt in via AUTO_REFRESH_ON_STARTUP=1.
    if os.environ.get("AUTO_REFRESH_ON_STARTUP") == "1":
        t = threading.Thread(target=_startup_refresh_worker, daemon=True)
        t.start()
    yield


app = FastAPI(title="Stock Close Price Dashboard", version="1.2.0",
              lifespan=_lifespan)

# Serve static assets (Chart.js is loaded from a CDN in the HTML page).
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class NewTicker(BaseModel):
    """Request body for adding a ticker."""
    ticker: str = Field(..., min_length=1, max_length=12,
                        description="Yahoo Finance symbol, e.g. AAPL")
    name: str | None = Field(None, max_length=120,
                             description="optional display name")


class TranslateRequest(BaseModel):
    """Request body for batch translation of news headlines."""
    texts: list[str] = Field(default_factory=list,
                             max_length=200,
                             description="headlines / titles to translate to Korean")


# In-memory translation cache (source text -> Korean). Bounded implicitly by the
# variety of headlines; a lock keeps concurrent FastAPI threadpool calls safe.
_TRANSLATE_CACHE: dict[str, str] = {}
_TRANSLATE_LOCK = threading.Lock()
_KOREAN_RE = re.compile(r"[\uac00-\ud7a3]")
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36"
)
_BATCH_SEP = "\n<<<SEP>>>\n"
_BATCH_SEP_RE = re.compile(r"\s*<{2,3}\s*SEP\s*>{2,3}\s*")
_BATCH_MAX_CHARS = 1200


def _is_mostly_korean(text: str) -> bool:
    """True when text already contains substantial Korean (>=4 chars or >=30%)."""
    ko_chars = len(_KOREAN_RE.findall(text))
    if ko_chars >= 4:
        return True
    non_ws = len(re.sub(r"\s+", "", text))
    return non_ws > 0 and (ko_chars / non_ws) >= 0.30


def _translate_via_gtx(text: str) -> str | None:
    """Translate via translate.googleapis.com/translate_a/single."""
    try:
        params = urllib.parse.urlencode(
            {"client": "gtx", "sl": "auto", "tl": "ko", "dt": "t", "q": text})
        url = f"https://translate.googleapis.com/translate_a/single?{params}"
        req = urllib.request.Request(
            url, headers={"User-Agent": _BROWSER_UA, "Accept-Language": "ko-KR,ko;q=0.9"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        parts: list[str] = []
        for seg in (payload[0] or []):
            if seg and seg[0]:
                parts.append(seg[0])
        out = "".join(parts).strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def _translate_via_clients5(text: str) -> str | None:
    """Fallback free translation via clients5.google.com/translate_a/t."""
    try:
        params = urllib.parse.urlencode(
            {"client": "dict-chrome-ex", "sl": "auto", "tl": "ko", "q": text})
        url = f"https://clients5.google.com/translate_a/t?{params}"
        req = urllib.request.Request(
            url, headers={"User-Agent": _BROWSER_UA, "Accept-Language": "ko-KR,ko;q=0.9"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        out = ""
        if isinstance(payload, list):
            parts: list[str] = []
            for item in payload:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, list) and item and isinstance(item[0], str):
                    parts.append(item[0])
            out = "".join(parts).strip()
        elif isinstance(payload, dict) and isinstance(payload.get("sentences"), list):
            out = "".join(str(s.get("trans") or "") for s in payload["sentences"] if isinstance(s, dict)).strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def _translate_raw(text: str) -> str | None:
    """Try primary gtx then clients5 fallback; return None if unchanged or failed."""
    src = text.strip()
    if not src:
        return None
    for fn in (_translate_via_gtx, _translate_via_clients5):
        res = fn(src)
        if res and res.strip() and res.strip() != src:
            return res.strip()
    return None


def _translate_batch(texts: list[str]) -> tuple[list[str], int, int]:
    """Batch-translate unique English texts in chunks (~1200 chars) with fallback."""
    if not texts:
        return [], 0, 0

    with _TRANSLATE_LOCK:
        cached_snap = dict(_TRANSLATE_CACHE)

    pending: list[str] = []
    seen_pending: set[str] = set()
    for orig in texts:
        src = (orig or "").strip()
        if not src or _is_mostly_korean(src) or src in cached_snap or src in seen_pending:
            continue
        seen_pending.add(src)
        pending.append(src)

    # Pack pending texts into chunks of <= _BATCH_MAX_CHARS.
    chunks: list[list[str]] = []
    cur_chunk: list[str] = []
    cur_len = 0
    for item in pending:
        added = len(item) + (len(_BATCH_SEP) if cur_chunk else 0)
        if cur_chunk and (cur_len + added > _BATCH_MAX_CHARS):
            chunks.append(cur_chunk)
            cur_chunk = [item]
            cur_len = len(item)
        else:
            cur_chunk.append(item)
            cur_len += added
    if cur_chunk:
        chunks.append(cur_chunk)

    new_translations: dict[str, str] = {}
    for chunk in chunks:
        if len(chunk) == 1:
            tr = _translate_raw(chunk[0])
            if tr:
                new_translations[chunk[0]] = tr
            continue

        joined = _BATCH_SEP.join(chunk)
        raw_tr = _translate_raw(joined)
        parts = [p.strip() for p in _BATCH_SEP_RE.split(raw_tr)] if raw_tr else []
        if raw_tr and len(parts) == len(chunk) and all(parts):
            for src, part in zip(chunk, parts):
                if part != src:
                    new_translations[src] = part
        else:
            # Separator mismatch or chunk failure -> safely fall back per item.
            for src in chunk:
                tr = _translate_raw(src)
                if tr:
                    new_translations[src] = tr

    if new_translations:
        with _TRANSLATE_LOCK:
            _TRANSLATE_CACHE.update(new_translations)
            cached_snap.update(new_translations)

    out: list[str] = []
    translated_count = 0
    failed_count = 0
    for orig in texts:
        src = (orig or "").strip()
        if not src or _is_mostly_korean(src):
            out.append(orig)
            continue
        tr = cached_snap.get(src)
        if tr and tr != src:
            out.append(tr)
            translated_count += 1
        else:
            out.append(orig)
            failed_count += 1

    return out, translated_count, failed_count


def _translate_one(text: str) -> str:
    """Translate one string to Korean (wrapper over ``_translate_batch``)."""
    out, _, _ = _translate_batch([text])
    return out[0] if out else text


def _parse_tickers(tickers: str | None) -> list[str]:
    """Parse a comma-separated ticker query param into a validated list."""
    if not tickers:
        return sd.registered_tickers()
    requested = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    valid = set(sd.registered_tickers())
    unknown = [t for t in requested if t not in valid]
    if unknown:
        raise HTTPException(status_code=400,
                            detail=f"unknown ticker(s): {', '.join(unknown)}")
    return requested


@app.get("/")
def index() -> FileResponse:
    """Serve the single-page dashboard."""
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=500, detail="index.html not found")
    return FileResponse(str(index_path))


@app.get("/api/search-tickers")
def api_search_tickers(
    q: str = Query("", description="Korean/English stock name or ticker query"),
    limit: int = Query(12, ge=1, le=30, description="max matches to return"),
) -> dict:
    """Search KR (KOSPI/KOSDAQ) and US tickers by name or symbol."""
    query = (q or "").strip()
    if not query:
        return {"query": "", "results": []}
    return {"query": query, "results": sd.search_tickers(query, limit=limit)}


@app.get("/api/tickers")
def api_tickers() -> dict:
    """Return available tickers (with market) and the stored date range."""
    tickers = sd.list_tickers()
    lo, hi = sd.get_date_range()
    mlo, mhi = sd.get_monthly_date_range()
    return {
        "tickers": tickers,
        "date_min": lo,
        "date_max": hi,
        # Most recent trading day in the DB (default End for the dashboard).
        "latest": hi or datetime.now().strftime("%Y-%m-%d"),
        # Full-history monthly store range (drives the monthly chart's Start
        # bound so it is not clamped to the 2019-onward daily minimum).
        "monthly_date_min": mlo,
        "monthly_date_max": mhi,
        "count": len(tickers),
        "markets": {
            "US": sum(1 for t in tickers if t["market"] == "US"),
            "KR": sum(1 for t in tickers if t["market"] == "KR"),
        },
        "align_notice": sd.ALIGN_NOTICE,
    }


@app.post("/api/tickers", status_code=201)
def api_add_ticker(payload: NewTicker) -> dict:
    """Add a new ticker: validate it, fetch its history, and register it."""
    try:
        result = sd.add_ticker(payload.ticker, name=payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - report unexpected failures
        raise HTTPException(status_code=502,
                            detail=f"데이터 수집 실패: {exc}") from exc

    lo, hi = sd.get_date_range()
    return {"result": result, "tickers": sd.list_tickers(),
            "date_min": lo, "date_max": hi}


@app.delete("/api/tickers/{ticker}")
def api_remove_ticker(ticker: str) -> dict:
    """Remove a ticker from the DB together with its stored prices."""
    try:
        result = sd.remove_ticker(ticker)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"result": result, "tickers": sd.list_tickers()}


@app.get("/api/prices")
def api_prices(
    tickers: str | None = Query(None, description="comma-separated symbols"),
    start: str | None = Query(None, description="YYYY-MM-DD (inclusive)"),
    end: str | None = Query(None, description="YYYY-MM-DD (inclusive)"),
    align_tz: bool = Query(True, description="US D -> KR D+1 timezone alignment"),
) -> dict:
    """Return close prices in wide form: {dates: [...], series: {T: [...]}}.

    When ``align_tz`` is True (default) and the selection mixes US and Korean
    stocks, each US trading day ``D`` is shifted onto the X point ``D+1`` so it
    lines up with the following Korean trading day. The response also carries
    ``local_dates`` (each series' original local dates), ``markets`` and
    ``names`` so the chart tooltip can show the true trading day and currency.
    """
    selected = _parse_tickers(tickers)
    data = sd.build_aligned_prices(selected, start=start, end=end,
                                   align_tz=align_tz)

    if not data["dates"]:
        return {"dates": [], "series": {t: [] for t in selected},
                "local_dates": {t: [] for t in selected},
                "markets": data["markets"], "names": data["names"],
                "aligned": data["aligned"], "notice": data["notice"],
                "start": start, "end": end}

    dates = data["dates"]
    series = {}
    for ticker in selected:
        series[ticker] = [None if v is None or v != v else round(float(v), 4)
                          for v in data["series"][ticker]]

    return {
        "dates": dates,
        "series": series,
        "local_dates": data["local_dates"],
        "markets": data["markets"],
        "names": data["names"],
        "aligned": data["aligned"],
        "notice": data["notice"],
        "start": dates[0] if dates else start,
        "end": dates[-1] if dates else end,
    }


@app.get("/api/summary")
def api_summary(
    tickers: str | None = Query(None, description="comma-separated symbols"),
    start: str | None = Query(None, description="YYYY-MM-DD (inclusive)"),
    end: str | None = Query(None, description="YYYY-MM-DD (inclusive)"),
    align_tz: bool = Query(True, description="US D -> KR D+1 timezone alignment"),
) -> dict:
    """Return per-ticker change metrics (first/last/change/pct) for a range.

    Metrics are computed on the same timezone-aligned series the chart uses, so
    the summary table matches the plotted lines. Each row also carries its
    ``market`` (US/KR) and display ``name`` for currency-aware rendering.
    """
    selected = _parse_tickers(tickers)
    markets = {t: sd.ticker_market(t) for t in selected}
    names = {t: sd.ticker_name(t) for t in selected}

    if align_tz and len({markets[t] for t in selected}) > 1:
        aligned = sd.build_aligned_prices(selected, start=start, end=end,
                                          align_tz=True)
        # Rebuild a wide frame from the aligned series for metric computation.
        frame = sd.series_to_frame(aligned["series"], aligned["dates"])
    else:
        frame = sd.query_prices(selected, start=start, end=end)

    summary = sd.build_summary(frame) if not frame.empty else [
        {"ticker": t, "first": None, "last": None, "change": None,
         "pct_change": None, "min": None, "max": None, "points": 0}
        for t in selected
    ]
    for row in summary:
        row["market"] = markets.get(row["ticker"], "US")
        row["name"] = names.get(row["ticker"], row["ticker"])
    return {"summary": summary}


@app.get("/api/detail")
def api_detail(
    ticker: str = Query(..., description="single symbol, e.g. JPM"),
    end: str | None = Query(None, description="end date YYYY-MM-DD (inclusive)"),
    days: int = Query(20, ge=1, le=250, description="number of trading days"),
) -> dict:
    """Return the last `days` trading rows for one ticker up to `end`.

    Powers the dashboard's '20-day detail' view: date, close, and
    day-over-day % change (newest first).
    """
    symbol = ticker.strip().upper()
    if symbol not in set(sd.registered_tickers()):
        raise HTTPException(status_code=400,
                            detail=f"unknown ticker: {symbol}")
    if not end:
        _, end = sd.get_date_range()
    return sd.query_daily_detail(symbol, end=end, n_days=days)


@app.get("/api/ohlcv")
def api_ohlcv(
    ticker: str = Query(..., description="single symbol, e.g. JPM"),
    start: str | None = Query(None, description="start date YYYY-MM-DD"),
    end: str | None = Query(None, description="end date YYYY-MM-DD"),
    interval: str = Query("daily",
                          description="30m | daily | weekly | monthly"),
    warmup: int = Query(sd.MA_WARMUP_BARS, ge=0, le=1000,
                        description="extra bars fetched before `start` so the "
                                    "MA lines (monthly: MA5/MA20/MA60; else "
                                    "MA20/MA50/MA200) are not truncated"),
) -> dict:
    """Return OHLCV candles for one ticker.

    Powers the Korean-style candlestick chart (single selection). Weekly and
    monthly bars are resampled server-side from the stored daily OHLCV rows;
    monthly instead reads the full listing-history store (yfinance
    ``period="max"``); 30-minute bars are fetched live from yfinance (intraday
    range limits).

    `warmup` prepends that many historical bars *before* the requested window
    so the client can compute continuous moving-average lines (monthly:
    MA5/MA20/MA60, which needs >= 60 warm-up bars; otherwise MA20/MA50/MA200)
    and then slice the display window. The response carries ``warmup`` (leading
    buffer-bar count) and ``display_count``.
    """
    symbol = ticker.strip().upper()
    if symbol not in set(sd.registered_tickers()):
        raise HTTPException(status_code=400,
                            detail=f"unknown ticker: {symbol}")
    interval = interval.lower()
    if interval == "30m":
        try:
            return sd.query_intraday(symbol, start=start, end=end,
                                     interval="30m", warmup=warmup)
        except Exception as exc:  # noqa: BLE001 - surface a clean error
            raise HTTPException(status_code=502,
                                detail=f"30분봉 데이터 수집 실패: {exc}") from exc
    if interval not in ("daily", "weekly", "monthly"):
        raise HTTPException(status_code=400,
                            detail=f"invalid interval: {interval}")
    return sd.query_ohlcv(symbol, start=start, end=end, interval=interval,
                          warmup=warmup)


@app.get("/api/catalysts")
def api_catalysts(
    ticker: str = Query(..., description="single symbol, e.g. JPM"),
    start: str | None = Query(None, description="start date YYYY-MM-DD"),
    end: str | None = Query(None, description="end date YYYY-MM-DD"),
    max_days: int = Query(7, ge=1, le=15,
                          description="max inflection-point days to report"),
    refresh: bool = Query(False, description="bypass the 10-minute cache"),
) -> dict:
    """Return the inflection-point catalyst timeline for one ticker.

    Detects spike days (>= +/-3% move or >= 1.5x average volume) inside the
    range, then crawls Google News RSS, Reddit search, and yfinance Wall-Street
    rating changes around each one. Upstream failures are reported per source
    instead of failing the request.
    """
    symbol = ticker.strip().upper()
    if symbol not in set(sd.registered_tickers()):
        raise HTTPException(status_code=400,
                            detail=f"unknown ticker: {symbol}")

    lo, hi = sd.get_date_range()
    start = start or lo
    end = end or hi
    try:
        return cx.get_catalysts(symbol, start, end, max_days=max_days,
                                use_cache=not refresh)
    except Exception as exc:  # noqa: BLE001 - surface a clean error
        raise HTTPException(status_code=502,
                            detail=f"이슈 수집 실패: {exc}") from exc


@app.get("/api/themes")
def api_themes(
    date: str | None = Query(None, description="YYYY-MM-DD; default = latest"),
    refresh: bool = Query(False,
                          description="re-crawl/re-summarise today's sessions"),
) -> dict:
    """Return the daily leading-sector/theme summary (open vs close).

    Built from the Telegram channel ``t.me/s/moneythemestock`` and summarised
    with the free Gemini endpoint (falls back to the channel's own text then
    Naver Finance themes). Cached per ``(date, session)`` in ``stocks.db``;
    ``refresh=1`` re-collects only for the current KST trading day. Any past
    trading day is reachable via the ``?before=`` back walk and cached on first
    access.
    """
    try:
        return th.build_response(date=date, refresh=refresh)
    except Exception as exc:  # noqa: BLE001 - surface a clean error
        raise HTTPException(status_code=502,
                            detail=f"테마 요약 수집 실패: {exc}") from exc


@app.get("/api/theme-inflections")
def api_theme_inflections(
    date: str = Query(..., description="single date YYYY-MM-DD"),
    tickers: str = Query("", description="comma-separated symbols"),
    refresh: bool = Query(False, description="bypass the 10-minute cache"),
) -> dict:
    """Return price inflection points (and news) on ``date`` per ticker.

    Only the given tickers that actually spiked on ``date`` (>= +/-3% move or
    >= 1.5x average volume) are returned, each with Google News RSS headlines.
    An empty ``items`` list means "no detected inflection that day".
    """
    symbols = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not symbols:
        return {"date": date, "count": 0, "items": [], "cached": False}
    valid = set(sd.registered_tickers())
    symbols = [t for t in symbols if t in valid]
    if not symbols:
        return {"date": date, "count": 0, "items": [], "cached": False}
    try:
        return cx.get_date_inflections(symbols, date, use_cache=not refresh)
    except Exception as exc:  # noqa: BLE001 - surface a clean error
        raise HTTPException(status_code=502,
                            detail=f"변곡점 수집 실패: {exc}") from exc


@app.post("/api/translate")
def api_translate(payload: TranslateRequest) -> dict:
    """Translate a batch of headlines to Korean using chunked requests + fallback.

    Groups unique uncached English strings into ~1,200-character chunks to
    avoid per-sentence rate limits, falls back to ``clients5`` if the primary
    endpoint fails or echoes the source, and reports ``translated_count`` /
    ``failed_count`` alongside ``translations``.
    """
    translations, translated_count, failed_count = _translate_batch(payload.texts)
    return {
        "translations": translations,
        "translated_count": translated_count,
        "failed_count": failed_count,
    }


@app.post("/api/refresh")
def api_refresh() -> dict:
    """Incrementally download the latest daily closes and upsert them into the DB.

    The full-history monthly store is intentionally *not* refreshed here: doing
    so re-fetched every ticker on each manual refresh and doubled the number of
    Yahoo Finance requests, triggering 429/401 throttling. Monthly history is
    built separately via ``backfill_monthly`` when needed.
    """
    summary = _run_refresh()
    lo, hi = sd.get_date_range()
    return {"result": summary, "date_min": lo, "date_max": hi}


@app.get("/api/refresh-status")
def api_refresh_status() -> dict:
    """Return current background/manual refresh status and latest stored date."""
    _, hi = sd.get_date_range()
    return {
        "running": bool(_REFRESH_STATE["running"]),
        "date_max": hi,
        "latest": hi or datetime.now().strftime("%Y-%m-%d"),
        "error": _REFRESH_STATE["error"],
    }


if __name__ == "__main__":
    import uvicorn

    print("Dashboard running at http://localhost:8000")
    uvicorn.run(app, host="127.0.0.1", port=8000)
