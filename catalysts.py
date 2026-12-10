# catalysts.py (기존 파일 전체를 아래 코드로 교체해도 호환됩니다)
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import stock_data as sd
import themes as th

# ── Configuration ────────────────────────────────────────────────────────────
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36"
)

GOOGLE_NEWS_URL = "https://news.google.com/rss/search"
NAVER_STOCK_NEWS_API = "https://m.stock.naver.com/api/news/stock"
NEWS_LOCALE_US = {"hl": "en-US", "gl": "US", "ceid": "US:en"}
NEWS_LOCALE_KR = {"hl": "ko", "gl": "KR", "ceid": "KR:ko"}

CACHE_TTL_SECONDS = 600
HTTP_TIMEOUT = 15
MAX_HEADLINES = 5
MAX_REDDIT = 5
MAX_RATINGS = 6
NAVER_MAX_PAGES = 6  # 50건 x 6페이지 = 최근 300건 내 우선 매칭 후 Google 폴백
THEME_FETCH_TIMEOUT = 15.0

KST = timezone(timedelta(hours=9))
_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()

# 증권사 리포트/목표가 인용 노이즈 판별용 키워드
_REPORT_TERMS = (
    "목표가", "목표주가", "투자의견", "매수의견", "매수 유지", "매수유지",
    "비중확대", "리포트", "컨센서스", "어닝 서프라이즈", "어닝쇼크",
)
_SELF_EVENT_TERMS = (
    "주가", "급등", "급락", "상승", "하락", "강세", "약세", "특징주",
    "자사주", "소각", "공시", "유상증자", "금감원", "제재", "인수", "합병",
    "스페이스x", "청약", "실적발표", "영업이익", "상장",
)
_MAJOR_KR_SOURCES = {
    "연합뉴스", "한국경제", "매일경제", "서울경제", "이데일리", "파이낸셜뉴스",
    "머니투데이", "아시아경제", "헤럴드경제", "조선비즈", "한경비즈니스",
    "뉴스1", "뉴시스", "SBS Biz", "한국경제TV", "연합인포맥스", "이투데이",
}


# ── HTTP helpers ─────────────────────────────────────────────────────────────
def _http_get(url: str, accept: str = "*/*", lang: str = "en-US,en;q=0.9",
              referer: str | None = None) -> bytes:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": lang,
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read()


# ── Subject & noise filtering ────────────────────────────────────────────────
def news_subject(ticker: str) -> str:
    ticker = ticker.strip().upper()
    if sd.market_of(ticker) == "KR":
        name = sd.ticker_name(ticker)
        if name and name != ticker and not name.endswith((".KS", ".KQ")):
            return name
    return ticker


def _subject_aliases(subject: str) -> list[str]:
    """제목 매칭/필터링용 종목명 별칭 목록 (예: 미래에셋증권 -> 미래에셋)."""
    s = subject.strip()
    aliases = [s]
    for suffix in ("증권", "생명", "금융", "지주", "홀딩스", "에어로스페이스", "에너지솔루션"):
        if s.endswith(suffix) and len(s) > len(suffix) + 1:
            aliases.append(s[:-len(suffix)])
    return list(dict.fromkeys(aliases))


def _is_noise_headline(title: str, subject: str, market: str) -> bool:
    """타사 리포트 인용('미래에셋증 "삼성전자 목표가..."') 등 노이즈 제거."""
    if market != "KR":
        return False
    t = title.strip()
    aliases = _subject_aliases(subject)
    stem = aliases[-1] if len(aliases) > 1 else subject

    # 1) "미래에셋증 'OOO 목표가...'" 형태 (증권사 본인이 타사 리포트를 낸 기사)
    quote_prefix_re = re.compile(
        rf"^(?:\[[^\]]+\]\s*)?{re.escape(stem)}(?:증권|투자증권|증|금융|생명)?\s*[\"'“‘\[]"
    )
    if quote_prefix_re.match(t):
        return True

    # 2) 다른 종목의 [특징주] 제목에 참고로만 붙은 경우
    m_feat = re.match(r"^\[특징주\]\s*([^,·\s]+)", t)
    if m_feat and not any(a.lower() in m_feat.group(1).lower() for a in aliases):
        return True

    # 3) 리포트/목표가 용어가 있는데, 해당 종목 자신의 목표가·주가 뉴스가 아닌 경우
    has_report = any(term in t for term in _REPORT_TERMS)
    if has_report:
        self_target = any(
            re.search(rf"{re.escape(a)}\s*(?:주가|실적|공시|자사주|배당|상승|하락|급등|급락)", t)
            or re.search(rf"\"{re.escape(a)}.*(?:목표가|투자의견)", t)
            or re.search(rf"{re.escape(a)}\s*,.*(?:목표가\s*(?:상향|하향)|투자의견)", t)
            for a in aliases
        )
        if not self_target:
            return True

    # 4) 순수 일반 기사라도 다른 회사 목표가 패턴("OOO 목표가↑ -미래에셋") 차단
    if re.search(rf"[-—·]\s*{re.escape(stem)}(?:증권|증)?\s*$", t):
        return True

    return False


def _headline_score(item: dict, subject: str, spike_date: str, market: str) -> tuple:
    """높은 점수 순으로 정렬하기 위한 키 (제목 일치 > 날짜 근접 > 주요 경제지)."""
    title = item.get("title") or ""
    aliases = _subject_aliases(subject)
    in_title = 1 if any(a.lower() in title.lower() for a in aliases) else 0
    has_event = 1 if (market == "KR" and any(k in title.lower() for k in _SELF_EVENT_TERMS)) else 0
    major = 1 if item.get("source") in _MAJOR_KR_SOURCES else 0
    pub_date = item.get("_date")
    if pub_date:
        try:
            diff = abs((datetime.strptime(pub_date, "%Y-%m-%d")
                        - datetime.strptime(spike_date, "%Y-%m-%d")).days)
        except ValueError:
            diff = 9
    else:
        diff = 5
    return (in_title, has_event, -diff, major)


def _norm_title_key(title: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", title).lower()[:40]


def _parse_pub_date_iso(pub: str) -> str | None:
    if not pub:
        return None
    try:
        dt = parsedate_to_datetime(pub)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(KST).strftime("%Y-%m-%d")
    except Exception:
        return None


# ── Source 1A: Naver Stock News JSON (KR primary) ────────────────────────────
def fetch_naver_stock_news(ticker: str, spike_date: str,
                           window: int = 1) -> list[dict]:
    """네이버 증권 종목별 뉴스 JSON에서 종목코드 기준으로 기사 조회."""
    code = ticker.strip().upper().split(".", 1)[0]
    if not (code.isdigit() and len(code) == 6):
        return []

    d = datetime.strptime(spike_date, "%Y-%m-%d").date()
    lo_date = (d - timedelta(days=window)).strftime("%Y-%m-%d")
    hi_date = (d + timedelta(days=window)).strftime("%Y-%m-%d")
    subject = news_subject(ticker)

    out: list[dict] = []
    seen: set[str] = set()

    for page in range(1, NAVER_MAX_PAGES + 1):
        url = f"{NAVER_STOCK_NEWS_API}/{code}?pageSize=50&page={page}"
        raw = _http_get(
            url,
            accept="application/json",
            lang="ko-KR,ko;q=0.9",
            referer=f"https://m.stock.naver.com/domestic/stock/{code}/news",
        )
        data = json.loads(raw.decode("utf-8"))

        # 응답이 클러스터 리스트([{total, items:[...]}])이거나 기사 리스트일 수 있음
        entries = []
        if isinstance(data, list):
            for node in data:
                if isinstance(node, dict) and isinstance(node.get("items"), list):
                    entries.extend(node["items"])
                elif isinstance(node, dict):
                    entries.append(node)
        elif isinstance(data, dict):
            entries = data.get("items") or []

        if not entries:
            break

        oldest_on_page = None
        for it in entries:
            dt_raw = str(it.get("datetime") or "")
            if len(dt_raw) < 8 or not dt_raw[:8].isdigit():
                continue
            art_date = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}"
            if oldest_on_page is None or art_date < oldest_on_page:
                oldest_on_page = art_date

            if not (lo_date <= art_date <= hi_date):
                continue

            title = re.sub(r"<[^>]+>", "", str(it.get("title") or "")).strip()
            if not title or _is_noise_headline(title, subject, "KR"):
                continue

            tkey = _norm_title_key(title)
            if tkey in seen:
                continue
            seen.add(tkey)

            link = (it.get("mobileNewsUrl") or it.get("link") or "").strip()
            if not link and it.get("officeId") and it.get("articleId"):
                link = f"https://n.news.naver.com/mnews/article/{it['officeId']}/{it['articleId']}"

            out.append({
                "title": title,
                "link": link,
                "source": str(it.get("officeName") or "").strip(),
                "published": dt_raw,
                "_date": art_date,
            })

        if oldest_on_page and oldest_on_page < lo_date:
            break

    out.sort(key=lambda x: _headline_score(x, subject, spike_date, "KR"),
             reverse=True)
    return out


# ── Source 1B: Google News RSS (US primary / KR fallback) ────────────────────
def _query_google_news_rss(query: str, ticker: str, subject: str,
                           spike_date: str, market: str) -> list[dict]:
    params = urllib.parse.urlencode({"q": query, **_news_locale(ticker)})
    url = f"{GOOGLE_NEWS_URL}?{params}"
    lang = "ko-KR,ko;q=0.9,en-US;q=0.8" if market == "KR" else "en-US,en;q=0.9"
    raw = _http_get(url, accept="application/rss+xml, application/xml", lang=lang)
    root = ET.fromstring(raw)

    out = []
    for item in root.findall(".//item")[:20]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        src_el = item.find("source")
        source = (src_el.text.strip() if src_el is not None and src_el.text else "")

        if not title:
            continue
        if source and title.endswith(f" - {source}"):
            title = title[:-len(f" - {source}")]

        if _is_noise_headline(title, subject, market):
            continue

        out.append({
            "title": title,
            "link": link,
            "source": source,
            "published": pub,
            "_date": _parse_pub_date_iso(pub),
        })

    out.sort(key=lambda x: _headline_score(x, subject, spike_date, market),
             reverse=True)
    return out


def _news_locale(ticker: str) -> dict:
    return NEWS_LOCALE_KR if sd.market_of(ticker.strip().upper()) == "KR" \
        else NEWS_LOCALE_US


def fetch_google_news(ticker: str, spike_date: str,
                      window: int = 2) -> list[dict]:
    """시장별 맞춤 쿼리 + 2단계 완화 폴백으로 원인 기사를 수집."""
    ticker = ticker.strip().upper()
    market = sd.market_of(ticker)
    subject = news_subject(ticker)
    d = datetime.strptime(spike_date, "%Y-%m-%d")

    collected: list[dict] = []
    seen_keys: set[str] = set()

    def _merge(items: list[dict]) -> None:
        for it in items:
            k = _norm_title_key(it["title"])
            if k in seen_keys:
                continue
            seen_keys.add(k)
            collected.append(it)

    # 1) 한국 종목은 네이버 종목 뉴스 우선 시도 (실패해도 Google RSS로 폴백)
    if market == "KR":
        try:
            _merge(fetch_naver_stock_news(ticker, spike_date, window=1))
        except Exception:
            pass
        if len(collected) >= MAX_HEADLINES:
            return collected[:MAX_HEADLINES]

    after = (d - timedelta(days=1)).strftime("%Y-%m-%d")
    before = (d + timedelta(days=window)).strftime("%Y-%m-%d")

    if market == "KR":
        # 한국어 주가/재료 키워드 사용 (기존 영단어 AND 버그 수정)
        q1 = (
            f'"{subject}" '
            f'(주가 OR 급등 OR 급락 OR 상승 OR 하락 OR 특징주 OR 실적 OR 공시 OR 배당 OR 자사주 OR 수주) '
            f'after:{after} before:{before}'
        )
    else:
        q1 = (
            f'"{subject}" AND '
            f'(why OR shares OR surge OR drop OR analyst OR upgrade OR downgrade) '
            f'after:{after} before:{before}'
        )

    _merge(_query_google_news_rss(q1, ticker, subject, spike_date, market))

    # 2) 중소형/소부장 종목이 1차 키워드 조건에서 누락되면 완화 쿼리로 2차 폴백
    if market == "KR" and len(collected) < 2:
        after2 = (d - timedelta(days=2)).strftime("%Y-%m-%d")
        before2 = (d + timedelta(days=3)).strftime("%Y-%m-%d")
        q2 = f'"{subject}" after:{after2} before:{before2}'
        _merge(_query_google_news_rss(q2, ticker, subject, spike_date, market))

    return collected[:MAX_HEADLINES]


# ── Source 2: Reddit (US only) ───────────────────────────────────────────────
def fetch_reddit(ticker: str, spike_date: str, window: int = 3) -> list[dict]:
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
        source = (src_el.text.strip() if src_el is not None and src_el.text else "Reddit")

        if not title or "reddit" not in (link + source).lower():
            continue
        if source and title.endswith(f" - {source}"):
            title = title[:-len(f" - {source}")]
        out.append({"title": title, "link": link, "source": source, "published": pub})

    return out


# ── Source 3: Wall-Street ratings (US only) ──────────────────────────────────
def fetch_wall_street(ticker: str, spike_date: str, window: int = 2) -> list[dict]:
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
_MARKET_INDEX_SPEC: dict[str, list[tuple[str, str]]] = {
    "KR": [("^KS11", "코스피"), ("^KQ11", "코스닥")],
    "US": [("^GSPC", "S&P500"), ("^IXIC", "나스닥")],
}

_KR_STOCK_THEME_KEYWORDS: dict[str, tuple[str, ...]] = {
    "알테오젠": ("바이오", "제약", "헬스케어", "신약"),
    "셀트리온": ("바이오", "제약", "헬스케어", "신약"),
    "삼성바이오로직스": ("바이오", "제약", "헬스케어", "신약"),
    "시지메드텍": ("바이오", "제약", "헬스케어", "신약"),
    "삼성전자": ("반도체", "HBM", "기판"),
    "SK하이닉스": ("반도체", "HBM", "기판"),
    "HPSP": ("반도체", "HBM", "기판"),
    "브이엠": ("반도체", "HBM", "기판"),
    "코리아써키트": ("반도체", "HBM", "기판"),
    "한화에어로스페이스": ("방산", "우주"),
    "현대로템": ("방산", "우주"),
    "HD현대중공업": ("조선",),
    "한화오션": ("조선",),
    "두산에너빌리티": ("전력", "원전", "변압기"),
    "LS ELECTRIC": ("전력", "원전", "변압기"),
    "클로봇": ("로봇",),
    "LG에너지솔루션": ("2차전지", "배터리"),
    "후성": ("2차전지", "배터리"),
    "대한광통신": ("통신", "광통신", "5G"),
    "RFHIC": ("통신", "광통신", "5G"),
    "범한퓨얼셀": ("수소", "연료전지"),
    "엑스게이트": ("보안", "양자"),
    "미래에셋증권": ("금융", "증권", "보험", "은행"),
    "한화생명": ("금융", "증권", "보험", "은행"),
    "KB금융": ("금융", "증권", "보험", "은행"),
    "신한지주": ("금융", "증권", "보험", "은행"),
    "한국콜마": ("화장품", "뷰티"),
    "현대차": ("자동차", "자율주행"),
    "기아": ("자동차", "자율주행"),
    "NAVER": ("AI", "인터넷", "플랫폼"),
    "카카오": ("AI", "인터넷", "플랫폼"),
    "POSCO홀딩스": ("철강", "리튬", "2차전지"),
}


def _cached_day_themes(day: str, limit: int = th.MAX_THEMES,
                       auto_fetch: bool = True) -> list[dict]:
    """DB(daily_themes)에서 당일 장마감/개장 주도 테마를 조회 (미캐시 시 자동 수집)."""
    close_cached = th.load_themes(day, "close")
    if close_cached and close_cached.get("themes"):
        return close_cached["themes"][:limit]
    open_cached = th.load_themes(day, "open")
    if open_cached and open_cached.get("themes"):
        return open_cached["themes"][:limit]

    # 두 세션 모두 이미 DB에 기록돼 있으면(빈 결과 포함) 재수집하지 않음
    if close_cached is not None and open_cached is not None:
        return []
    if not auto_fetch:
        return []

    resp_holder: dict[str, dict] = {}
    err_holder: dict[str, Exception] = {}

    def _fetch() -> None:
        try:
            resp_holder["res"] = th.build_response(date=day, refresh=False)
        except Exception as exc:  # noqa: BLE001 - skip failed date only
            err_holder["exc"] = exc

    worker = threading.Thread(target=_fetch, daemon=True)
    worker.start()
    worker.join(timeout=THEME_FETCH_TIMEOUT)
    if worker.is_alive():
        print(f"[catalysts] theme fetch timed out for {day}")
        return []
    if "exc" in err_holder:
        print(f"[catalysts] theme fetch failed for {day}: {err_holder['exc']}")
        return []

    # DB 캐시 재조회 (최대 MAX_THEMES=7건 확보)
    for sess in ("close", "open"):
        cached = th.load_themes(day, sess)
        if cached and cached.get("themes"):
            return cached["themes"][:limit]

    # DB가 비어있을 때(테스트 mock 등)는 build_response 반환값에서 폴백 조회
    res = resp_holder.get("res") or {}
    for sess in ("close", "open"):
        themes = (res.get(sess) or {}).get("themes") or []
        if themes:
            return list(themes)[:limit]
    return []


def _select_kr_context_themes(day: str, subject: str) -> tuple[list[str], str | None]:
    """Select up to 3 KR themes: top-2 + 1 stock-related in 3~7th, else top-3."""
    all_themes = _cached_day_themes(day, limit=th.MAX_THEMES, auto_fetch=True)
    if not all_themes:
        return [], None

    ordered_names: list[str] = []
    for t in all_themes:
        tn = str(t.get("theme", "")).strip()
        if tn and tn not in ordered_names:
            ordered_names.append(tn)

    top2 = ordered_names[:2]
    aliases = _subject_aliases(subject)
    alias_norms = {th._norm(a) for a in aliases if th._norm(a)}
    keywords = _KR_STOCK_THEME_KEYWORDS.get(subject, ())

    for item in all_themes[2:7]:
        tname = str(item.get("theme", "")).strip()
        if not tname or tname in top2:
            continue
        leaders = [str(x).strip() for x in (item.get("leaders") or []) if x]
        leader_hit = False
        for leader in leaders:
            ln = th._norm(leader)
            if any(a.lower() in leader.lower() for a in aliases) or (
                ln and any(an == ln or an in ln or ln in an for an in alias_norms)
            ):
                leader_hit = True
                break

        reason = str(item.get("reason", "") or "")
        haystack = f"{tname} {reason}".lower()
        kw_hit = any(kw.lower() in haystack for kw in keywords)

        if leader_hit or kw_hit:
            return top2 + [tname], tname

    return ordered_names[:3], None


def _build_market_context(market: str, subject: str, day: str,
                          index_pct_map: dict[str, dict[str, float]]) -> dict:
    """Build single-line market index & KR theme context for one spike date."""
    day_idx = index_pct_map.get(day, {})
    indices = [
        {"label": label, "pct": day_idx[sym]}
        for sym, label in _MARKET_INDEX_SPEC.get(market, ())
        if sym in day_idx
    ]
    if market == "KR":
        themes, matched = _select_kr_context_themes(day, subject)
    else:
        themes, matched = [], None
    return {
        "indices": indices,
        "themes": themes,
        "matched_theme": matched,
    }


def build_catalysts(ticker: str, start: str, end: str,
                    max_days: int = 7) -> dict:
    ticker = ticker.strip().upper()
    market = sd.ticker_market(ticker)
    display_name = sd.ticker_name(ticker)
    subject = news_subject(ticker)
    spikes = sd.find_spike_days(ticker, start, end, max_days=max_days)

    idx_symbols = [sym for sym, _ in _MARKET_INDEX_SPEC.get(market, ())]
    index_pct_map = sd.get_index_pct_changes(
        idx_symbols, [s["date"] for s in spikes])

    kr = market == "KR"
    sources = {
        "news": {"ok": True, "count": 0, "error": None},
        "reddit": {"ok": True, "count": 0, "error": None,
                   **({"applicable": False} if kr else {})},
        "wallStreet": {"ok": True, "count": 0, "error": None,
                       **({"applicable": False} if kr else {})},
    }

    # 연속 변곡점(예: 07-28, 07-29) 간 동일 기사 중복 방지용 추적기
    seen_links: set[str] = set()
    seen_titles: set[str] = set()
    timeline = []

    for spike in spikes:
        day = spike["date"]

        headlines: list[dict] = []
        try:
            raw_heads = fetch_google_news(ticker, day)
            for h in raw_heads:
                tkey = _norm_title_key(h["title"])
                link = h.get("link") or ""
                if tkey in seen_titles or (link and link in seen_links):
                    continue
                seen_titles.add(tkey)
                if link:
                    seen_links.add(link)
                headlines.append({
                    "title": h["title"],
                    "link": link,
                    "source": h.get("source", ""),
                    "published": h.get("published", ""),
                })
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
        if not kr:
            try:
                reddit_items = fetch_reddit(ticker, day)
                sources["reddit"]["count"] += len(reddit_items)
            except Exception as exc:  # noqa: BLE001
                sources["reddit"]["ok"] = False
                sources["reddit"]["error"] = f"{type(exc).__name__}: {exc}"

        # 미캐시 날짜가 있으면 market_context에서 한 번만 자동 수집·캐시한 뒤
        # market_themes는 DB 캐시만 즉시 조회
        market_context = _build_market_context(market, subject, day, index_pct_map)
        market_themes = (
            _cached_day_themes(day, limit=3, auto_fetch=False)
            if (kr and not headlines) else []
        )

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
            "market_themes": market_themes,
            "market_context": market_context,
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
            headlines = [
                {k: h[k] for k in ("title", "link", "source", "published") if k in h}
                for h in fetch_google_news(symbol, date)[:max_headlines]
            ]
        except Exception as exc:  # noqa: BLE001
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

    items.sort(key=lambda i: abs(i.get("pct_change") or 0), reverse=True)
    return {"date": date, "count": len(items), "items": items}


def get_date_inflections(tickers, date: str, use_cache: bool = True) -> dict:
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
    # 뉴스 수집 자체가 네트워크 오류로 실패한 경우는 캐시에 저장하지 않음
    if result.get("sources", {}).get("news", {}).get("ok", True):
        with _cache_lock:
            _cache[key] = (now, result)
    result = dict(result)
    result["cached"] = False
    return result