"""
'Inflection-point catalyst' collector for the dashboard.

Given a ticker and a date window it:
  1. Detects spike days (see `stock_data.find_spike_days`): days where the
     daily move is >= +/-3% or volume is >= 1.5x its 20-day average.
  2. For each spike day (window +/-2 days) crawls multiple sources:
       * Google News RSS search   -> cause-analysis headlines + links
       * Google News RSS (reddit) -> top reaction threads (title + link)
       * yfinance upgrades_downgrades -> Wall-Street rating/target changes
  3. Returns a timeline of per-spike-day catalyst cards.

External calls are best-effort: any source that fails (network error, 403,
rate limit) is reported in the card's `sources` map rather than raising.

Results are memoised in-process with a short TTL to avoid hammering the
upstream services on repeated dashboard refreshes.
"""

from __future__ import annotations

import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import stock_data as sd

# ── Configuration ────────────────────────────────────────────────────────────
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/121.0.0.0 Safari/537.36")

GOOGLE_NEWS_URL = "https://news.google.com/rss/search"

# Google News locale params. US = English/US, KR = Korean/Korea.
NEWS_LOCALE_US = {"hl": "en-US", "gl": "US", "ceid": "US:en"}
NEWS_LOCALE_KR = {"hl": "ko", "gl": "KR", "ceid": "KR:ko"}

CACHE_TTL_SECONDS = 600          # 10 minutes
HTTP_TIMEOUT = 15
MAX_HEADLINES = 5
MAX_REDDIT = 5
MAX_RATINGS = 6
_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


# ── Small HTTP helper ────────────────────────────────────────────────────────
def _http_get(url: str, accept: str = "*/*") -> bytes:
    """GET `url` with a browser-like UA. Raises on non-2xx."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read()


# ── Source 1: Google News RSS ────────────────────────────────────────────────
def news_subject(ticker: str) -> str:
    """Choose the Google News query term for `ticker`.

    Korean stocks (``market == 'KR'``) use their stored Korean name (e.g.
    ``삼성전자``) instead of the raw Yahoo symbol (``005930.KS``), which would
    return nothing in Google News.
    """
    ticker = ticker.strip().upper()
    if sd.market_of(ticker) == "KR":
        name = sd.ticker_name(ticker)
        # Skip when the stored name is just the symbol (no real Korean name).
        if name and name != ticker and not name.endswith(".KS") \
                and not name.endswith(".KQ"):
            return name
    return ticker


def _news_locale(ticker: str) -> dict:
    """Return the Google News locale params for `ticker`'s market."""
    return NEWS_LOCALE_KR if sd.market_of(ticker.strip().upper()) == "KR" \
        else NEWS_LOCALE_US


def fetch_google_news(ticker: str, spike_date: str,
                      window: int = 2) -> list[dict]:
    """Search Google News for cause-analysis articles around `spike_date`.

    Uses the query from the spec (US market):
      "{ticker}" AND (why OR shares OR surge OR drop OR analyst OR upgrade
                      OR downgrade) after:{date-1} before:{date+2}

    For Korean stocks the query term becomes the Korean company name and the
    Google News locale switches to Korean/Korea (``hl=ko&gl=KR&ceid=KR:ko``).

    Returns a list of {title, link, source, published} dicts (may be empty).
    """
    d = datetime.strptime(spike_date, "%Y-%m-%d")
    after = (d - timedelta(days=1)).strftime("%Y-%m-%d")
    before = (d + timedelta(days=window)).strftime("%Y-%m-%d")

    subject = news_subject(ticker)
    query = (f'"{subject}" AND '
             f'(why OR shares OR surge OR drop OR analyst OR upgrade OR downgrade) '
             f'after:{after} before:{before}')
    params = urllib.parse.urlencode({"q": query, **_news_locale(ticker)})
    url = f"{GOOGLE_NEWS_URL}?{params}"

    raw = _http_get(url, accept="application/rss+xml, application/xml")
    root = ET.fromstring(raw)

    out = []
    for item in root.findall(".//item")[:MAX_HEADLINES]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        src_el = item.find("source")
        source = (src_el.text.strip()
                  if src_el is not None and src_el.text else "")
        if not title:
            continue
        # Google appends " - Publisher" to titles; strip it from the headline.
        if source and title.endswith(f" - {source}"):
            title = title[: -len(f" - {source}")]
        out.append({"title": title, "link": link, "source": source,
                    "published": pub})
    return out


# ── Source 2: Reddit reactions (via Google News RSS, avoids HTTP 403) ─────────
def fetch_reddit(ticker: str, spike_date: str,
                 window: int = 3) -> list[dict]:
    """Collect popular Reddit thread titles/links around `spike_date`.

    Reddit now blocks unauthenticated server-side requests to its search JSON
    API with HTTP 403. Instead we search **Google News RSS**, restricted to the
    main investing subreddits, for the ticker within a date window:

        "{ticker}" site:reddit.com/r/stocks
                   OR site:reddit.com/r/investing
                   OR site:reddit.com/r/wallstreetbets
                   after:{date-2} before:{date+3}

    Returns a list of {title, link, source, published} dicts (may be empty).
    """
    d = datetime.strptime(spike_date, "%Y-%m-%d")
    after = (d - timedelta(days=2)).strftime("%Y-%m-%d")
    before = (d + timedelta(days=window)).strftime("%Y-%m-%d")

    query = (
        f'"{news_subject(ticker)}" site:reddit.com/r/stocks '
        f'OR site:reddit.com/r/investing '
        f'OR site:reddit.com/r/wallstreetbets '
        f"after:{after} before:{before}"
    )
    params = urllib.parse.urlencode({"q": query, **_news_locale(ticker)})
    url = f"{GOOGLE_NEWS_URL}?{params}"

    raw = _http_get(url, accept="application/rss+xml, application/xml")
    root = ET.fromstring(raw)

    out = []
    for item in root.findall(".//item"):
        if len(out) >= MAX_REDDIT:
            break
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        src_el = item.find("source")
        source = (src_el.text.strip()
                  if src_el is not None and src_el.text else "Reddit")
        if not title or "reddit" not in (link + source).lower():
            continue
        # Google appends " - Publisher" to titles; strip it from the headline.
        if source and title.endswith(f" - {source}"):
            title = title[: -len(f" - {source}")]
        out.append({"title": title, "link": link, "source": source,
                    "published": pub})
    return out


# ── Source 3: Wall-Street ratings (yfinance upgrades_downgrades) ─────────────
def fetch_wall_street(ticker: str, spike_date: str,
                      window: int = 2) -> list[dict]:
    """Return investment-bank rating / price-target changes near `spike_date`.

    Reads `yfinance.Ticker.upgrades_downgrades`, which is indexed by
    GradeDate and carries Firm / Action / ToGrade / price targets.
    """
    import yfinance as yf

    try:
        ratings = yf.Ticker(ticker).upgrades_downgrades
    except Exception:
        return []
    if ratings is None or len(ratings) == 0:
        return []

    d = datetime.strptime(spike_date, "%Y-%m-%d").date()
    lo = d - timedelta(days=window)
    hi = d + timedelta(days=window)

    out = []
    for grade_date, row in ratings.iterrows():
        try:
            day = grade_date.date()
        except AttributeError:
            day = datetime.strptime(str(grade_date)[:10], "%Y-%m-%d").date()
        if not (lo <= day <= hi):
            continue

        def _val(key):
            v = row.get(key)
            try:
                if v is None or sd.pd.isna(v):
                    return None
            except (TypeError, ValueError):
                pass
            return v

        target = _val("currentPriceTarget")
        prior = _val("priorPriceTarget")
        if target is not None and float(target) == 0.0:
            target = None
        if prior is not None and float(prior) == 0.0:
            prior = None

        out.append({
            "date": day.strftime("%Y-%m-%d"),
            "firm": str(_val("Firm") or ""),
            "action": str(_val("Action") or ""),
            "from_grade": str(_val("FromGrade") or ""),
            "to_grade": str(_val("ToGrade") or ""),
            "target": None if target is None else float(target),
            "prior_target": None if prior is None else float(prior),
        })

    out.sort(key=lambda r: r["date"], reverse=True)
    return out[:MAX_RATINGS]


# ── Timeline assembly ────────────────────────────────────────────────────────
def build_catalysts(ticker: str, start: str, end: str,
                    max_days: int = 7) -> dict:
    """Build the inflection-point catalyst timeline for `ticker` in [start, end].

    Never raises for upstream failures: per-source status is reported in
    `sources` so the UI can show what was reachable.
    """
    ticker = ticker.strip().upper()
    market = sd.ticker_market(ticker)
    display_name = sd.ticker_name(ticker)
    spikes = sd.find_spike_days(ticker, start, end, max_days=max_days)

    sources = {
        "news": {"ok": True, "count": 0, "error": None},
        "reddit": {"ok": True, "count": 0, "error": None},
        "wallStreet": {"ok": True, "count": 0, "error": None},
    }
    # Wall-Street ratings come from yfinance and are only meaningful for US
    # listings; mark the source as not-applicable for Korean stocks.
    kr = market == "KR"
    if kr:
        sources["wallStreet"] = {"ok": True, "count": 0, "error": None,
                                 "applicable": False}

    # Reddit reactions are now date-scoped (Google News RSS over reddit sites),
    # so they are fetched per spike day inside the timeline loop below.

    timeline = []
    for spike in spikes:
        day = spike["date"]

        headlines: list[dict] = []
        try:
            headlines = fetch_google_news(ticker, day)
            sources["news"]["count"] += len(headlines)
        except Exception as exc:  # noqa: BLE001
            sources["news"]["ok"] = False
            sources["news"]["error"] = f"{type(exc).__name__}: {exc}"

        ratings: list[dict] = []
        if not kr:
            try:
                ratings = fetch_wall_street(ticker, day)
                sources["wallStreet"]["count"] += len(ratings)
            except Exception as exc:  # noqa: BLE001
                sources["wallStreet"]["ok"] = False
                sources["wallStreet"]["error"] = f"{type(exc).__name__}: {exc}"

        reddit_items: list[dict] = []
        try:
            reddit_items = fetch_reddit(ticker, day)
            sources["reddit"]["count"] += len(reddit_items)
        except Exception as exc:  # noqa: BLE001
            sources["reddit"]["ok"] = False
            sources["reddit"]["error"] = f"{type(exc).__name__}: {exc}"

        timeline.append({
            "date": day,
            "close": spike["close"],
            "pct_change": spike["pct_change"],
            "volume": spike["volume"],
            "volume_ratio": spike["volume_ratio"],
            "reasons": spike["reasons"],
            "headlines": headlines,
            "ratings": ratings,
            "reddit": reddit_items,
        })

    return {
        "ticker": ticker,
        "market": market,
        "name": display_name,
        "start": start,
        "end": end,
        "spike_count": len(spikes),
        "sources": sources,
        "timeline": timeline,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def build_date_inflections(tickers, date: str, max_headlines: int = 3) -> dict:
    """Inflection points on *exactly* ``date`` for each given ticker + news.

    Reuses :func:`stock_data.find_spike_days` with a single-day window, then
    (only for tickers that actually spiked that day) pulls Google News RSS
    headlines. Tickers without an inflection are omitted, so an empty result
    is the normal "no inflection that day" signal.
    """
    items: list[dict] = []
    for raw in tickers:
        symbol = str(raw).strip().upper()
        if not symbol:
            continue
        spikes = sd.find_spike_days(symbol, date, date, max_days=1)
        if not spikes:
            continue
        spike = spikes[0]
        headlines: list[dict] = []
        try:
            headlines = fetch_google_news(symbol, date)[:max_headlines]
        except Exception as exc:  # noqa: BLE001 - news is best-effort
            print(f"[catalysts] news for {symbol} {date} failed: {exc}")

        items.append({
            "ticker": symbol,
            "name": sd.ticker_name(symbol),
            "market": sd.ticker_market(symbol),
            "date": date,
            "close": spike["close"],
            "pct_change": spike["pct_change"],
            "volume_ratio": spike["volume_ratio"],
            "reasons": spike["reasons"],
            "headlines": headlines,
        })

    # Strongest moves first.
    items.sort(key=lambda i: abs(i.get("pct_change") or 0), reverse=True)
    return {"date": date, "count": len(items), "items": items}


def get_date_inflections(tickers, date: str, use_cache: bool = True) -> dict:
    """Memoised single-date inflection lookup (TTL = CACHE_TTL_SECONDS)."""
    tickers = [str(t).strip().upper() for t in tickers if str(t).strip()]
    key = f"inflections|{date}|{','.join(sorted(tickers))}"
    now = time.time()
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECONDS:
            result = dict(hit[1])
            result["cached"] = True
            return result

    result = build_date_inflections(tickers, date)
    with _cache_lock:
        _cache[key] = (now, result)
    result = dict(result)
    result["cached"] = False
    return result


def get_catalysts(ticker: str, start: str, end: str, max_days: int = 7,
                  use_cache: bool = True) -> dict:
    """Cached wrapper around `build_catalysts` (TTL = CACHE_TTL_SECONDS)."""
    key = f"{ticker.strip().upper()}|{start}|{end}|{max_days}"
    now = time.time()
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECONDS:
            result = dict(hit[1])
            result["cached"] = True
            return result

    result = build_catalysts(ticker, start, end, max_days=max_days)
    with _cache_lock:
        _cache[key] = (now, result)
    result = dict(result)
    result["cached"] = False
    return result


