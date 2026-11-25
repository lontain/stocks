"""Smoke test for the daily leading-theme summary feature (``themes.py``).

Run:  ./.venv/bin/python test_api_themes.py

Covers the offline helpers (session split, JSON parsing, status mapping, raw
Telegram-text fallback), the live ``GET /api/themes`` endpoint (including deep
past dates reached by the binary-search back walk + DB caching), and
``GET /api/theme-inflections``. Network access is required for the Telegram /
Google-News parts; the free Gemini quota is *not* required because the module
falls back to the channel's own text (and Naver themes for today).
"""

from datetime import datetime, timezone, timedelta

from fastapi.testclient import TestClient

import app as appmod
import themes as th

KST = timezone(timedelta(hours=9))

print("1) .env / API key loading")
key = th.api_key()
env = th.load_env()
print(f"   key present = {bool(key)} | keys in .env = {sorted(env)}")
assert "GEMINI_FREE_API_KEY" in env or key, "key must be in .env or os.environ"

print("2) KST session split boundaries")
cases = [
    ("2026-11-16T09:00:00+09:00", "open"),
    ("2026-11-16T10:30:00+09:00", "open"),
    ("2026-11-16T10:31:00+09:00", None),
    ("2026-11-16T15:20:00+09:00", "close"),
    ("2026-11-16T17:30:00+09:00", "close"),
    ("2026-11-16T17:31:00+09:00", None),
    ("2026-11-16T12:00:00+09:00", None),
]
for iso, expected in cases:
    got = th.session_of(datetime.fromisoformat(iso))
    print(f"   {iso[11:16]} -> {got} (expected {expected})")
    assert got == expected, (iso, got, expected)

print("3) UTC -> KST conversion used by fetch_messages")
# 02:10 UTC == 11:10 KST (outside both windows); 00:10 UTC == 09:10 KST (open).
assert th.session_of(
    datetime.fromisoformat("2026-11-16T02:10:00+00:00").astimezone(KST)) is None
assert th.session_of(
    datetime.fromisoformat("2026-11-16T00:10:00+00:00").astimezone(KST)) == "open"
print("   ok")

print("4) parse_themes_json tolerates code fences and bad rows")
raw = ('```json\n[{"theme": "카메라", "leaders": ["세코닉스", "나무가"], '
       '"reason": "부품 수요 급증"}, {"reason": "no theme"}, '
       '"junk"]\n```')
parsed = th.parse_themes_json(raw)
print("   parsed =", parsed)
assert parsed == [{"theme": "카메라", "leaders": ["세코닉스", "나무가"],
                   "reason": "부품 수요 급증"}]
assert th.parse_themes_json("not json") is None

print("5) annotate_status maps open <-> close tags")
op = [{"theme": "카메라", "leaders": ["세코닉스"], "reason": "x"},
      {"theme": "정보 보안", "leaders": ["지슨"], "reason": "y"}]
cl = [{"theme": "카메라", "leaders": ["나무가"], "reason": "x"},
      {"theme": "AI(인공지능)", "leaders": ["M83"], "reason": "z"}]
oa, ca = th.annotate_status(op, cl)
statuses = {x["theme"]: x["status"] for x in oa + ca}
print("   ", statuses)
assert statuses["카메라"] == "유지"           # matched (same theme name)
assert statuses["정보 보안"] == "장초반 반락"  # open-only -> faded
assert statuses["AI(인공지능)"] == "오후 신규"  # close-only -> new

print("6) group_sessions buckets by date + session")
msgs = [
    {"date": "2026-11-13", "session": "open", "text": "a"},
    {"date": "2026-11-13", "session": "open", "text": "b"},
    {"date": "2026-11-13", "session": "close", "text": "c"},
    {"date": "2026-11-13", "session": None, "text": "drop"},
    {"date": "2026-11-14", "session": "close", "text": ""},
]
grouped = th.group_sessions(msgs)
print("   ", {d: {k: len(v) for k, v in s.items()} for d, s in grouped.items()})
assert grouped["2026-11-13"]["open"] == ["a", "b"]
assert grouped["2026-11-13"]["close"] == ["c"]
assert "2026-11-14" not in grouped        # empty text dropped

print("7) fetch_messages crawls the live channel (KST dates)")
messages = th.fetch_messages(days=3)
print(f"   collected {len(messages)} messages")
assert messages, "expected at least one message"
for msg in messages:
    assert msg["dt"].tzinfo is not None
    assert msg["date"] == msg["dt"].strftime("%Y-%m-%d")
    if msg["session"] is not None:
        assert msg["session"] in ("open", "close")
print(f"   newest = {messages[-1]['date']} {messages[-1]['dt'].strftime('%H:%M')}"
      f" id={messages[-1]['id']} session={messages[-1]['session']}")

print("8) build_response shape")
res = th.build_response()
assert set(res) >= {"date", "today_kst", "is_today", "available_dates",
                    "session_windows", "fallback_used", "has_records",
                    "open", "close"}, res
for sess in ("open", "close"):
    block = res[sess]
    assert set(block) >= {"themes", "source", "updated_at", "cached",
                          "window"}, block
    assert isinstance(block["themes"], list)
print(f"   date={res['date']} today={res['today_kst']} "
      f"fallback={res['fallback_used']} "
      f"open={len(res['open']['themes'])} close={len(res['close']['themes'])}")
print(f"   sources: open={res['open']['source']} close={res['close']['source']}")

print("9) GET /api/themes (default = latest cached date)")
client = TestClient(appmod.app)
r = client.get("/api/themes")
print("   HTTP", r.status_code)
data = r.json()
assert r.status_code == 200, data
assert set(data) >= {"date", "open", "close", "available_dates",
                     "session_windows"}, data
print(f"   date={data['date']} | open={len(data['open']['themes'])} "
      f"close={len(data['close']['themes'])}")

print("10) caching: a second identical call is served from the DB")
r2 = client.get("/api/themes", params={"date": data["date"]})
d2 = r2.json()
print("   cached flags =",
      {s: d2[s]["cached"] for s in ("open", "close")})
assert r2.status_code == 200

print("11) explicit past date (2026-11-13) with both sessions")
r3 = client.get("/api/themes", params={"date": "2026-11-13"})
d3 = r3.json()
assert r3.status_code == 200, d3
print(f"   open={len(d3['open']['themes'])} close={len(d3['close']['themes'])}")
if d3["open"]["themes"] and d3["close"]["themes"]:
    for t in d3["close"]["themes"][:3]:
        print("   close:", t.get("status"), "|", t["theme"], "|", t["leaders"])

print("12) refresh=1 is accepted (today only)")
r4 = client.get("/api/themes", params={"refresh": "1"})
print("   HTTP", r4.status_code)
assert r4.status_code == 200

print("13) telegram_fallback parses the channel's own ranking block")
block = (
    "📊\n정규장 테마·대장주\n11/12 09:09 기준 · 거래대금(누적)\n"
    "1. AI(인공지능) | +23.96%\n"
    "- 코난테크놀로지 | +29.95% | 3.1억 원\n"
    "- 비큐AI | +29.90% | 7.8억 원\n"
    "2. OLED(유기발광다이오드) | +11.39%\n"
    "- 예선테크 | +29.98% | 1.2억 원"
)
tg_items = th.telegram_fallback([block])
print("   ", tg_items)
assert tg_items and tg_items[0]["theme"] == "AI(인공지능)"
assert tg_items[0]["leaders"] == ["코난테크놀로지", "비큐AI"]
# '[관련 종목]' news posts are used when no ranking block is present.
news_block = ("지니언스, 3분기 영업이익 253% 증가\nhttps://example.com/x\n"
              "[관련 종목]\n지니언스\n(+16.22% · 30,100원)")
news_items = th.telegram_fallback([news_block])
assert news_items and news_items[0]["theme"] == "지니언스"

print("14) past date older than the recent window (binary-search back walk)")
old = "2026-10-28"
old_msgs = th.fetch_messages_for_date(old)
print(f"   {len(old_msgs)} messages on {old}")
assert old_msgs, f"expected channel messages on {old}"
assert all(m["date"] == old for m in old_msgs)
print(f"   sessions = "
      f"{sorted({m['session'] for m in old_msgs if m['session']})}")

print("15) build_response for a deep past date uses telegram_fallback")
r5 = th.build_response(date=old)
print(f"   date={r5['date']} has_records={r5['has_records']} "
      f"open={len(r5['open']['themes'])}({r5['open']['source']}) "
      f"close={len(r5['close']['themes'])}({r5['close']['source']})")
assert r5["date"] == old and r5["has_records"]
assert r5["open"]["source"] in ("gemini", "telegram_fallback")

print("16) GET /api/themes for a deep past date is cached after first build")
r6 = client.get("/api/themes", params={"date": old})
d6 = r6.json()
assert r6.status_code == 200, d6
print("   cached flags =", {s: d6[s]["cached"] for s in ("open", "close")})
assert d6["date"] == old and d6["has_records"]

print("17) GET /api/theme-inflections for a spike day")
r7 = client.get("/api/theme-inflections",
                params={"date": "2026-11-05", "tickers": "005930.KS,035720.KS"})
print("   HTTP", r7.status_code)
d7 = r7.json()
assert r7.status_code == 200, d7
print(f"   count={d7['count']} | cached={d7.get('cached')}")
for item in d7["items"]:
    print(f"   - {item['ticker']} {item['pct_change']}% "
          f"news={len(item['headlines'])}")
assert d7["count"] >= 1
assert all(it["date"] == "2026-11-05" for it in d7["items"])

print("18) GET /api/theme-inflections edge cases")
r8 = client.get("/api/theme-inflections", params={"date": "2026-11-05"})
assert r8.status_code == 200 and r8.json()["count"] == 0
r9 = client.get("/api/theme-inflections",
                params={"date": "2026-11-05", "tickers": "NOTAREALSYM"})
assert r9.status_code == 200 and r9.json()["count"] == 0
r10 = client.get("/api/theme-inflections")
print("   missing date -> HTTP", r10.status_code)
assert r10.status_code == 422

print("\nALL THEME TESTS PASSED")
