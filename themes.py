"""
Daily 'leading sector / theme' summary for the dashboard.

Data source
-----------
Telegram public channel preview: https://t.me/s/moneythemestock
  * Messages are parsed with `requests` + BeautifulSoup together with their
    ``<time datetime="...">`` stamps and converted to Korean time (KST, UTC+9).
  * ``?before=<message_id>`` pagination backfills the last few trading days.
  * Each day's messages are split into two sessions by their KST timestamp:
      - ``open``  : 09:00 ~ 10:30 KST  (market open; [특징주]/[관련 종목] flow)
      - ``close`` : 15:20 ~ 17:30 KST  (market close; [KRX 상승률 TOP10] wrap-up)

Summarisation (free only)
-------------------------
Each session's raw text is sent to the *free* Gemini REST endpoint
(``gemini-3.1-flash-lite``) via plain `requests` (no heavy SDK). When the key
is missing, the free quota is exhausted (403/429), or the call fails for any
other reason, the module degrades gracefully in this order:

  1. ``telegram_fallback``  - parse the channel's own '📊 테마·대장주' ranking
     block / '[관련 종목]' news posts straight from the raw text (no LLM);
  2. ``naver_fallback``     - Naver Finance theme ranking, used only for the
     live (today) view since it is real-time.

Past dates are reached by binary-searching the ``?before=<id>`` id space and
walking back to the requested KST day (see ``fetch_messages_for_date``), so any
trading day - not just the recent window - can be summarised on demand.

Results are cached in ``stocks.db`` table ``daily_themes``: a cached
``(date, session)`` is served straight from SQLite. ``refresh=1`` is only
honoured for the current KST trading day, so historical days never re-hit the
LLM / upstream services.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import stock_data as sd

# ── Configuration ────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

KST = timezone(timedelta(hours=9))

TELEGRAM_CHANNEL = "moneythemestock"
TELEGRAM_URL = f"https://t.me/s/{TELEGRAM_CHANNEL}"

GEMINI_MODEL = "gemini-3.1-flash-lite"
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              f"{GEMINI_MODEL}:generateContent")
GEMINI_429_COOLDOWN_SECONDS = 600

NAVER_THEME_URL = "https://finance.naver.com/sise/theme.naver"
NAVER_THEME_API = "https://m.stock.naver.com/api/stocks/theme"

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/121.0.0.0 Safari/537.36")

HTTP_TIMEOUT = 20
MAX_THEMES = 7
DISPLAY_THEMES = 5
# Calendar days of channel history to crawl when (date, session) is not cached.
LOOKBACK_DAYS = 9
MAX_PAGES = 60           # ?before= pagination safety cap (~20 msgs / page)

# KST session windows, expressed in minutes-from-midnight.
OPEN_WINDOW = (9 * 60, 10 * 60 + 30)          # 09:00 ~ 10:30
CLOSE_WINDOW = (15 * 60 + 20, 17 * 60 + 30)   # 15:20 ~ 17:30

SESSIONS = ("open", "close")
SESSION_LABELS = {
    "open": "개장 직후 (09:00~10:30)",
    "close": "장마감 (15:20~17:30)",
}
SESSION_WINDOWS = {
    "open": "09:00~10:30",
    "close": "15:20~17:30",
}


def now_kst() -> datetime:
    """Return the current timezone-aware KST datetime."""
    return datetime.now(KST)


# ── Environment loading ──────────────────────────────────────────────────────
def load_env(path: Path | str = ENV_PATH) -> dict[str, str]:
    """Minimal ``.env`` reader (no third-party dependency).

    Returns the key/value pairs found in the file. ``api_key`` prefers the
    real process environment over these file values, so callers can override
    the key without editing the file.
    """
    env: dict[str, str] = {}
    p = Path(path)
    if p.exists():
        for raw in p.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            env[key.strip()] = val.strip().strip('"').strip("'")
    return env


_GEMINI_ENV_VARS = (
    "GEMINI_FREE_API_KEYS",
    "GEMINI_FREE_API_KEY",
    "GEMINI_API_KEY",
)


def _split_keys(raw: str | None) -> list[str]:
    """Split a comma-separated key string into cleaned non-empty tokens."""
    if not raw:
        return []
    out: list[str] = []
    for part in raw.split(","):
        token = part.strip().strip('"').strip("'").strip()
        if token:
            out.append(token)
    return out


def api_keys(path: Path | str = ENV_PATH) -> list[str]:
    """Return deduplicated Gemini API keys in priority order.

    Reads ``GEMINI_FREE_API_KEYS`` (comma-separated), ``GEMINI_FREE_API_KEY``,
    and ``GEMINI_API_KEY``, preferring ``os.environ`` over ``.env`` for each
    variable.
    """
    env_file = load_env(path)
    seen: set[str] = set()
    ordered: list[str] = []
    for var in _GEMINI_ENV_VARS:
        raw = os.environ.get(var)
        if not raw or not raw.strip():
            raw = env_file.get(var)
        for token in _split_keys(raw):
            if token not in seen:
                seen.add(token)
                ordered.append(token)
    return ordered


def api_key(path: Path | str = ENV_PATH) -> str | None:
    """Return the primary Gemini API key (``os.environ`` first, then ``.env``)."""
    keys = api_keys(path)
    return keys[0] if keys else None


# ── Telegram channel collection ──────────────────────────────────────────────
def session_of(dt_kst: datetime) -> str | None:
    """Classify a KST datetime into an ``open`` / ``close`` session (or None)."""
    minutes = dt_kst.hour * 60 + dt_kst.minute
    if OPEN_WINDOW[0] <= minutes <= OPEN_WINDOW[1]:
        return "open"
    if CLOSE_WINDOW[0] <= minutes <= CLOSE_WINDOW[1]:
        return "close"
    return None


_TG_HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "ko,en;q=0.8"}


def _parse_channel_page(html: str) -> list[dict]:
    """Parse one ``t.me/s/`` preview page into message dicts (unsorted)."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []
    for node in soup.select(".tgme_widget_message"):
        post = node.get("data-post", "")
        if "/" not in post:
            continue
        raw_id = post.rsplit("/", 1)[-1]
        if not raw_id.isdigit():
            continue
        stamp = node.select_one("time")
        iso = stamp.get("datetime") if stamp else None
        if not iso:
            continue
        try:
            dt = datetime.fromisoformat(
                iso.replace("Z", "+00:00")).astimezone(KST)
        except ValueError:
            continue
        txt_el = node.select_one(".tgme_widget_message_text")
        text = txt_el.get_text("\n", strip=True) if txt_el else ""
        out.append({
            "id": int(raw_id),
            "dt": dt,
            "date": dt.strftime("%Y-%m-%d"),
            "session": session_of(dt),
            "text": text,
        })
    return out


def _tg_get(url: str, session: requests.Session) -> list[dict] | None:
    """Fetch one preview page.

    Returns the parsed messages, an empty list for a valid-but-empty page
    (ids below the channel start), or ``None`` on a transport error - so
    callers can tell a real failure from "no messages here".
    """
    try:
        resp = session.get(url, headers=_TG_HEADERS, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - report and signal failure
        print(f"[themes] telegram fetch failed: {exc}")
        return None
    return _parse_channel_page(resp.text)


# Module-wide message index keyed by message id, so a ◀/▶ walk back through
# recent trading days reuses already-downloaded pages instead of re-crawling.
_MSG_INDEX: dict[int, dict] = {}
_MSG_INDEX_MAX = 6000


def _remember(messages: list[dict]) -> None:
    """Store messages in the module index (bounded)."""
    if not messages:
        return
    for m in messages:
        _MSG_INDEX[m["id"]] = m
    if len(_MSG_INDEX) > _MSG_INDEX_MAX:
        for mid in sorted(_MSG_INDEX)[: len(_MSG_INDEX) - _MSG_INDEX_MAX]:
            _MSG_INDEX.pop(mid, None)


def fetch_messages(days: int = LOOKBACK_DAYS,
                   max_pages: int = MAX_PAGES,
                   session: requests.Session | None = None) -> list[dict]:
    """Crawl the public channel preview, newest-first, then backfill a window.

    Uses ``?before=<message_id>`` pagination until either the oldest collected
    message is older than ``days`` calendar days or there are no more pages.
    Returns a list of ``{id, dt, date, session, text}`` dicts sorted by id.
    """
    sess = session or requests.Session()
    earliest_limit = now_kst() - timedelta(days=days)

    collected: dict[int, dict] = {}
    url = TELEGRAM_URL
    for _ in range(max_pages):
        msgs = _tg_get(url, sess)
        _remember(msgs)
        if not msgs:
            break
        for m in msgs:
            collected[m["id"]] = m

        min_id = min(m["id"] for m in msgs)
        # Stop once the oldest message we hold predates the lookback window.
        if min(collected.values(), key=lambda m: m["dt"])["dt"] <= earliest_limit:
            break
        url = f"{TELEGRAM_URL}?before={min_id}"

    return sorted(collected.values(), key=lambda m: m["id"])


def group_sessions(messages: list[dict]) -> dict[str, dict[str, list[str]]]:
    """Group messages into ``{date: {"open": [text, ...], "close": [...]}}``."""
    out: dict[str, dict[str, list[str]]] = {}
    for msg in messages:
        sess = msg.get("session")
        text = (msg.get("text") or "").strip()
        if sess not in SESSIONS or not text:
            continue
        bucket = out.setdefault(msg["date"], {s: [] for s in SESSIONS})
        bucket[sess].append(text)
    return out


# Short-lived in-process cache so repeated page loads within a couple of
# minutes do not re-crawl the channel page-by-page.
_FETCH_TTL_SECONDS = 120
_fetch_cache: dict = {"ts": 0.0, "days": None, "data": None}


def fetch_messages_cached(days: int = LOOKBACK_DAYS) -> list[dict]:
    """``fetch_messages`` with a small TTL cache (default 2 minutes)."""
    now = time.time()
    if (_fetch_cache["data"] is not None
            and _fetch_cache["days"] == days
            and now - _fetch_cache["ts"] < _FETCH_TTL_SECONDS):
        return _fetch_cache["data"]
    data = fetch_messages(days=days)
    _fetch_cache.update(ts=now, days=days, data=data)
    return data


# Dates for which a full backward walk has been completed (so the in-memory
# index holds *all* of that day's messages and can be served without crawling).
_COVERED_DATES: set[str] = set()

# ``before_id -> (min_date, max_date)`` for every page already fetched, so the
# binary search can be skipped/narrowed on subsequent (older) dates.
_PAGE_HINTS: dict[int, tuple[str | None, str | None]] = {}
_PAGE_HINTS_MAX = 800


def _record_page(before_id: int, msgs: list[dict]) -> None:
    """Remember the date span of a fetched page (bounded)."""
    dates = [m["date"] for m in msgs]
    _PAGE_HINTS[before_id] = (min(dates), max(dates)) if dates else (None, None)
    if len(_PAGE_HINTS) > _PAGE_HINTS_MAX:
        for bid in list(_PAGE_HINTS)[: len(_PAGE_HINTS) - _PAGE_HINTS_MAX]:
            _PAGE_HINTS.pop(bid, None)


def _indexed_for_date(date: str) -> list[dict]:
    """Messages currently held in the module index for ``date``."""
    return sorted((m for m in _MSG_INDEX.values() if m["date"] == date),
                  key=lambda m: m["id"])


def _newest_message_id(session: requests.Session) -> int | None:
    """Newest message id on the channel's first preview page (or None)."""
    msgs = _tg_get(TELEGRAM_URL, session)
    if not msgs:
        return None
    _remember(msgs)
    return max((m["id"] for m in msgs), default=None)


def _binary_search_start(target: str, session: requests.Session) -> int | None:
    """Find a ``?before=`` id whose page reaches back to (or past) ``target``.

    ``min_date(page(?before=id))`` is non-decreasing in ``id`` for ids above the
    channel's first message, so we binary search for the *largest* such ``id``
    with ``min_date <= target`` - i.e. the newest page that still touches the
    target day. Walking backward from there covers the requested day within a
    couple of pages. Ids below the channel start yield empty pages and are
    skipped by moving the low bound up. Previously fetched pages are reused to
    narrow the search.
    """
    high = _newest_message_id(session)
    if high is None:
        return None
    lo, hi, best = 1, high + 1, None
    # Narrow the range with cached page bounds (safe monotonic bounds).
    for bid, (mn, _mx) in _PAGE_HINTS.items():
        if mn is None:
            lo = max(lo, bid + 1)          # empty page -> id below start
        elif mn <= target:
            lo = max(lo, bid)              # answer is >= this id
        else:
            hi = min(hi, bid - 1)          # answer is < this id

    while lo <= hi:
        mid = (lo + hi) // 2
        msgs = _tg_get(f"{TELEGRAM_URL}?before={mid}", session)
        if msgs is None:                   # transport error -> abort cleanly
            return best
        _remember(msgs)
        _record_page(mid, msgs)
        mn = min((m["date"] for m in msgs), default=None)
        if mn is None:            # page below the channel start -> search up
            lo = mid + 1
        elif mn <= target:        # reaches back to/through the target day
            best = mid
            lo = mid + 1
        else:                     # entirely newer than target -> search down
            hi = mid - 1
    return best


def fetch_messages_for_date(target: str,
                            max_pages: int = 40,
                            session: requests.Session | None = None
                            ) -> list[dict]:
    """Collect every channel message whose KST date equals ``target``.

    Strategy: reuse the in-memory index when the date has already been fully
    walked, otherwise binary-search the ``?before=`` id space to jump next to
    the target day, then paginate backwards until the page predates it. This
    makes *arbitrary* past dates reachable without crawling from today.
    """
    if target in _COVERED_DATES:
        return _indexed_for_date(target)

    sess = session or requests.Session()
    start = _binary_search_start(target, sess)
    if start is None:
        return []

    before: int | None = start
    walked = 0
    complete = False
    while before is not None and walked < max_pages:
        walked += 1
        msgs = _tg_get(f"{TELEGRAM_URL}?before={before}", sess)
        if msgs is None:                 # transport error -> stop, not complete
            break
        _remember(msgs)
        _record_page(before, msgs)
        if not msgs:
            complete = True
            break

        dates = [m["date"] for m in msgs]
        if min(dates) < target:
            complete = True          # reached past the target day
            break
        min_id = min(m["id"] for m in msgs)
        if min_id <= 1:
            complete = True
            break
        before = min_id

    # Any messages from the target day now sit in the module index.
    if complete:
        _COVERED_DATES.add(target)
    return _indexed_for_date(target)


# ── Free Gemini summarisation ────────────────────────────────────────────────
GEMINI_SYSTEM_PROMPT = (
    "너는 한국 주식시장의 당일 주도 업종·테마를 정리하는 애널리스트다. "
    "아래 텔레그램 메시지 원문에서 그날 주도 업종/테마 상위 5~7개를 뽑아 "
    "JSON 배열로만 답하라. 각 항목은 다음 형식이다: "
    '{"theme": "테마명", "leaders": ["대장주1", "대장주2"], "reason": "상승 재료 한 줄 요약"}. '
    "reason 은 40자 이내의 한국어 한 줄로 요약하고, leaders 는 종목명만 넣는다. "
    "설명이나 코드블록 없이 JSON 배열만 출력하라."
)

GEMINI_RESPONSE_SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "theme": {"type": "STRING"},
            "leaders": {"type": "ARRAY", "items": {"type": "STRING"}},
            "reason": {"type": "STRING"},
        },
        "required": ["theme", "leaders", "reason"],
    },
}

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def parse_themes_json(raw: str | None) -> list[dict] | None:
    """Parse a Gemini JSON reply into a clean list of theme dicts (or None)."""
    if not raw:
        return None
    text = _FENCE_RE.sub("", raw.strip()).strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < 0 or end < start:
        return None
    try:
        arr = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(arr, list):
        return None

    out: list[dict] = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        theme = str(item.get("theme", "")).strip()
        if not theme:
            continue
        leaders = item.get("leaders") or []
        if isinstance(leaders, str):
            leaders = [leaders]
        leaders = [str(x).strip() for x in leaders if str(x).strip()][:3]
        out.append({
            "theme": theme,
            "leaders": leaders,
            "reason": str(item.get("reason", "")).strip(),
        })
    return out[:MAX_THEMES] or None


_GEMINI_KEY_LOCK = threading.Lock()
_GEMINI_DISABLED_KEYS: set[str] = set()
_GEMINI_COOLDOWN_UNTIL: dict[str, float] = {}


def reset_gemini_key_state() -> None:
    """Clear in-memory disabled and cooldown state for all Gemini API keys."""
    with _GEMINI_KEY_LOCK:
        _GEMINI_DISABLED_KEYS.clear()
        _GEMINI_COOLDOWN_UNTIL.clear()


def _mask_key(key: str) -> str:
    """Return a masked representation of an API key for safe logging."""
    return f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "***"


def _is_key_available(key: str) -> bool:
    """Return True if ``key`` is neither permanently disabled nor cooling down."""
    with _GEMINI_KEY_LOCK:
        if key in _GEMINI_DISABLED_KEYS:
            return False
        until = _GEMINI_COOLDOWN_UNTIL.get(key)
        if until is not None:
            if time.monotonic() < until:
                return False
            _GEMINI_COOLDOWN_UNTIL.pop(key, None)
        return True


def _disable_key(key: str) -> None:
    """Permanently disable ``key`` for the remainder of the process."""
    with _GEMINI_KEY_LOCK:
        _GEMINI_DISABLED_KEYS.add(key)
        _GEMINI_COOLDOWN_UNTIL.pop(key, None)


def _cooldown_key(key: str,
                  seconds: float = GEMINI_429_COOLDOWN_SECONDS) -> None:
    """Put ``key`` into an in-memory cooldown for ``seconds`` seconds."""
    with _GEMINI_KEY_LOCK:
        _GEMINI_COOLDOWN_UNTIL[key] = time.monotonic() + seconds


def summarize_with_gemini(texts: list[str],
                          session: str) -> list[dict] | None:
    """Summarise one session's raw texts via the free Gemini REST endpoint.

    Tries each configured API key in order with failover on HTTP 403/429/5xx
    and network/timeout errors. Returns a list of theme dicts, or ``None`` if
    no key succeeds so the caller can fall back to the raw parser / Naver.
    """
    if not texts:
        return None
    keys = api_keys()
    if not keys:
        return None

    prompt = (f"{GEMINI_SYSTEM_PROMPT}\n\n"
              f"세션: {SESSION_LABELS.get(session, session)}\n\n"
              + "\n\n---\n\n".join(texts))
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
            "temperature": 0.2,
        },
    }

    for idx, key in enumerate(keys, start=1):
        if not _is_key_available(key):
            continue
        masked = _mask_key(key)
        try:
            resp = requests.post(
                GEMINI_URL,
                headers={"x-goog-api-key": key,
                         "Content-Type": "application/json"},
                json=body,
                timeout=HTTP_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 - fail over on transport/timeout errors
            print(f"[themes] gemini key #{idx} ({masked}) request failed: {exc}")
            continue

        status = resp.status_code
        if status == 403:
            _disable_key(key)
            print(f"[themes] gemini key #{idx} ({masked}) disabled on HTTP 403: "
                  f"{resp.text[:160]}")
            continue
        if status == 429:
            _cooldown_key(key)
            print(f"[themes] gemini key #{idx} ({masked}) cooling down "
                  f"{GEMINI_429_COOLDOWN_SECONDS}s on HTTP 429: {resp.text[:160]}")
            continue
        if status >= 500:
            print(f"[themes] gemini key #{idx} ({masked}) HTTP {status}, "
                  f"trying next key: {resp.text[:160]}")
            continue
        if status != 200:
            print(f"[themes] gemini key #{idx} ({masked}) HTTP {status}: "
                  f"{resp.text[:160]}")
            return None

        try:
            data = resp.json()
            parts = data["candidates"][0]["content"]["parts"]
            raw = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            print(f"[themes] gemini response parse failed: {exc}")
            return None
        return parse_themes_json(raw)

    return None


# ── Telegram raw-text fallback (used when Gemini is unavailable) ─────────────
# Only parse structured theme/sector ranking blocks ('📊 테마·대장주',
# '주도 테마', etc.). Individual stock/news posts ('[관련 종목]', '[특징주]',
# 'KRX 상승률 TOP10') are intentionally ignored so stock names never pollute
# theme lists.
_THEME_LINE_RE = re.compile(r"^\s*\d+\.\s*(.+?)\s*\|\s*([+-]?\d+(?:\.\d+)?)\s*%")
_LEADER_LINE_RE = re.compile(r"^\s*-\s*(.+?)\s*\|\s*([+-]?\d+(?:\.\d+)?)\s*%")
_THEME_HEADER_MARKERS = (
    "테마·대장주",
    "테마 대장주",
    "테마/대장주",
    "주도 테마",
    "주도테마",
    "섹터·대장주",
    "섹터 대장주",
)
_NON_THEME_MARKERS = (
    "[관련 종목]",
    "[특징주]",
    "상승률 top",
    "하락률 top",
    "거래대금 top",
    "종목 시황",
)


def _is_theme_summary_post(text: str) -> bool:
    """Return True only when ``text`` is a structured theme/sector summary post."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    full_lower = "\n".join(lines).lower()
    if any(marker in full_lower for marker in _NON_THEME_MARKERS):
        return False
    header = " ".join(lines[:4])
    if any(marker in header for marker in _THEME_HEADER_MARKERS):
        return True
    return "📊" in header and ("테마" in header or "섹터" in header)


def _parse_theme_blocks(texts: list[str]) -> list[dict]:
    """Parse structured '📊 테마·대장주' ranking blocks into theme dicts."""
    parsed: list[dict] = []
    seen: set[str] = set()
    for text in texts:
        if not _is_theme_summary_post(text):
            continue
        current: dict | None = None
        for raw in text.splitlines():
            line = raw.strip()
            theme_match = _THEME_LINE_RE.match(line)
            if theme_match:
                name = theme_match.group(1).strip()
                pct = theme_match.group(2)
                # Guard against non-name fragments.
                if not re.search(r"[가-힣A-Za-z]", name):
                    current = None
                    continue
                key = _norm(name)
                if not key or key in seen:
                    current = None
                    continue
                seen.add(key)
                current = {
                    "theme": name,
                    "leaders": [],
                    "reason": f"텔레그램 실시간 테마 · {pct}%",
                }
                parsed.append(current)
                continue
            leader_match = _LEADER_LINE_RE.match(line)
            if leader_match and current is not None:
                leader = leader_match.group(1).strip()
                if leader and len(current["leaders"]) < 3:
                    current["leaders"].append(leader)

    # Require at least one leader stock and reject single self-named stock rows.
    filtered = [
        item for item in parsed
        if item["leaders"]
        and not (
            len(item["leaders"]) == 1
            and _norm(item["leaders"][0]) == _norm(item["theme"])
        )
    ]
    return filtered[:MAX_THEMES]


def telegram_fallback(texts: list[str]) -> list[dict] | None:
    """Extract structured theme summaries from raw channel text (no LLM)."""
    if not texts:
        return None
    items = _parse_theme_blocks(texts)
    return items or None


# ── Naver Finance theme fallback ─────────────────────────────────────────────
def _naver_get(url: str, **params) -> requests.Response | None:
    """Small GET helper with a single retry; returns None on failure."""
    for attempt in range(2):
        try:
            resp = requests.get(url, params=params or None,
                                headers={"User-Agent": USER_AGENT},
                                timeout=HTTP_TIMEOUT)
            if resp.ok:
                return resp
        except Exception as exc:  # noqa: BLE001
            print(f"[themes] naver fetch failed: {exc}")
        time.sleep(0.6 * (attempt + 1))
    return None


_PCT_RE = re.compile(r"[+-]?\d+\.\d+")


def _parse_naver_theme_html(html: str, top: int) -> list[dict]:
    """Parse the legacy ``theme.naver`` table (top themes + leaders)."""
    soup = BeautifulSoup(html, "html.parser")
    items: list[dict] = []
    for table in soup.select("table"):
        for tr in table.select("tr"):
            tds = tr.select("td")
            if len(tds) < 4:
                continue
            name = tds[0].get_text(" ", strip=True)
            if not name or name in {"테마명", "전일대비"}:
                continue
            row_text = tr.get_text(" ", strip=True)
            pct_match = _PCT_RE.search(row_text)
            pct = pct_match.group(0) if pct_match else None
            # Representative stocks are the links in the row (skip the theme
            # name link itself by ignoring the first cell's text).
            leaders = []
            for a in tr.select("a"):
                txt = a.get_text(" ", strip=True)
                if txt and txt != name and txt not in leaders:
                    leaders.append(txt)
            leaders = [x for x in leaders if not x.endswith("%")][:3]
            reason = (f"네이버 증권 주도 테마"
                      + (f" · 평균 등락률 {pct}%" if pct else ""))
            items.append({"theme": name, "leaders": leaders,
                          "reason": reason})
            if len(items) >= top:
                return items
    return items


def _naver_theme_leaders(no, limit: int = 3) -> list[str]:
    """Return the top ``limit`` stock names of a Naver theme (by no)."""
    resp = _naver_get(f"{NAVER_THEME_API}/{no}",
                      page=1, pageSize=limit)
    if resp is None:
        return []
    try:
        stocks = resp.json().get("stocks") or []
    except ValueError:
        return []
    names = [s.get("stockName") for s in stocks if s.get("stockName")]
    return names[:limit]


def _fetch_naver_theme_api(top: int) -> list[dict]:
    """Fallback via the mobile Naver theme JSON API (used when HTML is empty)."""
    resp = _naver_get(NAVER_THEME_API, page=1, pageSize=max(top * 3, 15))
    if resp is None:
        return []
    try:
        groups = resp.json().get("groups") or []
    except ValueError:
        return []

    def _rate(g: dict) -> float:
        try:
            return float(g.get("changeRate") or 0)
        except (TypeError, ValueError):
            return 0.0

    groups = sorted(groups, key=_rate, reverse=True)[:top]
    items: list[dict] = []
    for g in groups:
        name = g.get("name")
        if not name:
            continue
        rate = g.get("changeRate")
        leaders = _naver_theme_leaders(g.get("no"))
        items.append({
            "theme": name,
            "leaders": leaders,
            "reason": ("네이버 증권 주도 테마"
                       + (f" · 평균 등락률 {rate}%" if rate is not None else "")),
        })
    return items


def fallback_themes(top: int = MAX_THEMES) -> list[dict]:
    """Naver Finance theme ranking, used when Gemini is unavailable.

    Tries the legacy ``finance.naver.com/sise/theme.naver`` HTML table first
    (as specified), then the mobile JSON API, and finally returns an empty list
    so the caller can still respond gracefully.
    """
    resp = _naver_get(NAVER_THEME_URL)
    if resp is not None:
        try:
            resp.encoding = resp.apparent_encoding or "euc-kr"
        except Exception:  # noqa: BLE001 - encoding best effort
            pass
        html_items = _parse_naver_theme_html(resp.text, top)
        if html_items:
            return html_items

    return _fetch_naver_theme_api(top)


# ── DB cache (stocks.db: daily_themes) ───────────────────────────────────────
def ensure_table(db_path: Path | str = sd.DB_PATH) -> None:
    """Create the ``daily_themes`` cache table if it does not exist yet."""
    with sd.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_themes (
                date        TEXT NOT NULL,
                session     TEXT NOT NULL,
                themes_json TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                PRIMARY KEY (date, session)
            )
            """
        )


def save_themes(date: str, session: str, themes: list[dict], source: str,
                db_path: Path | str = sd.DB_PATH) -> str:
    """Upsert a session's summarised themes; returns the ``updated_at`` stamp."""
    ensure_table(db_path)
    updated_at = now_kst().isoformat(timespec="seconds")
    payload = json.dumps({"source": source, "themes": themes},
                         ensure_ascii=False)
    with sd.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO daily_themes (date, session, themes_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(date, session) DO UPDATE SET
                themes_json = excluded.themes_json,
                updated_at  = excluded.updated_at
            """,
            (date, session, payload, updated_at),
        )
    return updated_at


def load_themes(date: str, session: str,
                db_path: Path | str = sd.DB_PATH) -> dict | None:
    """Return a cached ``{themes, source, updated_at}`` for (date, session)."""
    ensure_table(db_path)
    with sd.connect(db_path) as conn:
        row = conn.execute(
            "SELECT themes_json, updated_at FROM daily_themes "
            "WHERE date = ? AND session = ?",
            (date, session),
        ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["themes_json"])
    except (ValueError, TypeError):
        return None
    if isinstance(payload, list):        # tolerate a bare-list legacy value
        payload = {"source": "cache", "themes": payload}
    return {
        "themes": payload.get("themes") or [],
        "source": payload.get("source") or "cache",
        "updated_at": row["updated_at"],
    }


def available_dates(db_path: Path | str = sd.DB_PATH) -> list[str]:
    """Return cached dates (newest first)."""
    ensure_table(db_path)
    with sd.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT date FROM daily_themes ORDER BY date DESC"
        ).fetchall()
    return [r["date"] for r in rows]


def cleanup_invalid_cached_themes(db_path: Path | str = sd.DB_PATH) -> int:
    """Delete ``telegram_fallback`` rows corrupted by non-theme/stock-only items."""
    ensure_table(db_path)
    to_delete: list[tuple[str, str]] = []
    with sd.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT date, session, themes_json FROM daily_themes"
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["themes_json"])
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict) or payload.get("source") != "telegram_fallback":
                continue
            items = payload.get("themes") or []
            if not isinstance(items, list):
                continue
            corrupted = False
            for item in items:
                if not isinstance(item, dict):
                    corrupted = True
                    break
                leaders = item.get("leaders") or []
                tname = item.get("theme") or ""
                reason = str(item.get("reason") or "")
                if (
                    not leaders
                    or (len(leaders) == 1 and _norm(leaders[0]) == _norm(tname))
                    or not reason.startswith("텔레그램 실시간 테마")
                ):
                    corrupted = True
                    break
            if corrupted:
                to_delete.append((row["date"], row["session"]))
        if to_delete:
            conn.executemany(
                "DELETE FROM daily_themes WHERE date = ? AND session = ?",
                to_delete,
            )
    return len(to_delete)


# ── open <-> close status mapping ────────────────────────────────────────────
def _norm(name: str) -> str:
    """Normalise a theme / stock name for fuzzy matching."""
    text = re.sub(r"\(.*?\)", "", str(name or ""))
    text = re.sub(r"[^0-9A-Za-z가-힣]", "", text)
    return text.lower()


def _same_theme(a: dict, b: dict) -> bool:
    """True when two theme items refer to the same theme (name or leaders)."""
    ka, kb = _norm(a.get("theme")), _norm(b.get("theme"))
    if ka and kb and (ka == kb or ka in kb or kb in ka):
        return True
    la = {_norm(x) for x in a.get("leaders", []) if x}
    lb = {_norm(x) for x in b.get("leaders", []) if x}
    la.discard("")
    lb.discard("")
    return bool(la & lb)


def annotate_status(open_items: list[dict], close_items: list[dict]
                    ) -> tuple[list[dict], list[dict]]:
    """Add status tags by comparing the open and close theme lists.

    * ``close`` items -> ``"유지"`` (kept from the open) or ``"오후 신규"``.
    * ``open`` items  -> ``"마감 유지"`` (held to the close) or
      ``"장초반 반락"``.
    """
    open_out = [dict(x) for x in (open_items or [])]
    close_out = [dict(x) for x in (close_items or [])]
    for c in close_out:
        c["status"] = "유지" if any(_same_theme(c, o) for o in open_out) \
            else "오후 신규"
    for o in open_out:
        o["status"] = "마감 유지" if any(_same_theme(o, c) for c in close_out) \
            else "장초반 반락"
    return open_out, close_out


# ── Orchestration ────────────────────────────────────────────────────────────
def _build_session(session: str, texts: list[str], date: str,
                   today: str) -> tuple[list[dict], str]:
    """Summarise one session: Telegram structured blocks -> Gemini -> Naver (today)."""
    tg_themes = telegram_fallback(texts)
    if tg_themes:
        return tg_themes, "telegram_fallback"
    themes = summarize_with_gemini(texts, session)
    if themes:
        return themes, "gemini"
    # Naver's theme ranking is real-time, so it is only a sensible fallback
    # for the live (today) view; a historical day returns empty instead of a
    # misleading current-day ranking.
    if date == today:
        fb = fallback_themes()
        return fb, ("naver_fallback" if fb else "none")
    return [], "none"


def _load_cached_sessions(date: str, refresh: bool, today: str,
                          db_path: Path | str) -> dict:
    """Load the cached sessions for ``date`` (skipped when refreshing today)."""
    out: dict = {}
    for sess in SESSIONS:
        if refresh and date == today:
            continue
        cached = load_themes(date, sess, db_path)
        if cached is not None:
            out[sess] = {**cached, "cached": True}
    return out


def build_response(date: str | None = None,
                   refresh: bool = False,
                   db_path: Path | str = sd.DB_PATH) -> dict:
    """Return the daily leading-theme summary for ``GET /api/themes``.

    Cached ``(date, session)`` rows are served from SQLite. Only a missing row
    (or ``refresh=1`` on the current KST day) triggers a Telegram crawl and a
    (free) Gemini call. Past dates are reached with the binary-search back walk
    in :func:`fetch_messages_for_date` and cached per ``(date, session)``.
    """
    ensure_table(db_path)
    today = now_kst().strftime("%Y-%m-%d")
    cached_dates = available_dates(db_path)
    # Default target: the most recent trading day in the price DB, then the
    # newest cached theme date, then today.
    resolved = date or sd.latest_trading_day(db_path) \
        or (cached_dates[0] if cached_dates else today)

    session_data = _load_cached_sessions(resolved, refresh, today, db_path)
    missing = [s for s in SESSIONS if s not in session_data]

    if missing:
        # Recent days are cheapest to reach through the TTL bulk crawl; older
        # dates are located precisely with the binary-search back walk.
        safe_lo = (now_kst() - timedelta(days=max(LOOKBACK_DAYS - 2, 1))
                   ).strftime("%Y-%m-%d")
        if resolved >= safe_lo:
            bulk = fetch_messages_cached(LOOKBACK_DAYS)
            day_msgs = [m for m in bulk if m["date"] == resolved]
        else:
            day_msgs = fetch_messages_for_date(resolved)

        day = group_sessions(day_msgs).get(resolved) or {s: [] for s in SESSIONS}
        for sess in missing:
            texts = day.get(sess) or []
            if texts:
                themes, source = _build_session(sess, texts, resolved, today)
                updated_at = save_themes(resolved, sess, themes, source,
                                         db_path)
                session_data[sess] = {"themes": themes, "source": source,
                                      "updated_at": updated_at,
                                      "cached": False}
            elif resolved != today:
                # Past day with no messages for this session -> persist an
                # empty marker so we never re-crawl it again.
                updated_at = save_themes(resolved, sess, [], "none", db_path)
                session_data[sess] = {"themes": [], "source": "none",
                                      "updated_at": updated_at,
                                      "cached": False}
            else:
                # Today: no messages yet. Keep it uncached (in-process TTL
                # only) so a later load can still pick up the session.
                session_data[sess] = {"themes": [], "source": "none",
                                      "updated_at": None, "cached": False}

    open_items = session_data.get("open", {}).get("themes") or []
    close_items = session_data.get("close", {}).get("themes") or []
    if open_items and close_items:
        open_ann, close_ann = annotate_status(open_items, close_items)
    else:
        open_ann = [dict(x) for x in open_items]
        close_ann = [dict(x) for x in close_items]

    def _pack(sess: str, themes: list[dict]) -> dict:
        info = session_data.get(sess, {})
        return {
            "themes": themes,
            "source": info.get("source"),
            "updated_at": info.get("updated_at"),
            "cached": bool(info.get("cached")),
            "window": SESSION_WINDOWS[sess],
            "label": SESSION_LABELS[sess],
        }

    fallback_used = any(d.get("source") in ("naver_fallback", "telegram_fallback")
                        for d in session_data.values())
    has_records = bool(open_items or close_items)
    return {
        "date": resolved,
        "today_kst": today,
        "is_today": resolved == today,
        "available_dates": available_dates(db_path),
        "session_windows": SESSION_WINDOWS,
        "fallback_used": fallback_used,
        "has_records": has_records,
        "open": _pack("open", open_ann[:DISPLAY_THEMES]),
        "close": _pack("close", close_ann[:DISPLAY_THEMES]),
    }


# Backwards-friendly alias.
get_daily_themes = build_response





