"""Smoke test for the 20-day detail + inflection-point catalyst endpoints.

Run:  ./.venv/bin/python test_api_detail_catalysts.py
Uses the real stocks.db (read-only; no data is mutated).
"""

from fastapi.testclient import TestClient

import app as appmod

c = TestClient(appmod.app)

print("1) GET /api/tickers (context)")
r = c.get("/api/tickers")
d = r.json()
first = d["tickers"][0]["ticker"]
print(f"   count={d['count']} | range={d['date_min']} -> {d['date_max']} "
      f"| sample={first}")

print(f"2) GET /api/detail?ticker={first}&days=20")
r = c.get("/api/detail", params={"ticker": first, "end": d["date_max"],
                                 "days": 20})
print("   HTTP", r.status_code)
detail = r.json()
assert r.status_code == 200, detail
assert detail["count"] == 20, detail["count"]
assert len(detail["rows"]) == 20
# Newest-first ordering.
dates = [row["date"] for row in detail["rows"]]
assert dates == sorted(dates, reverse=True), "rows must be newest-first"
# Every row carries the required columns.
for row in detail["rows"]:
    assert set(row) >= {"date", "close", "prev_close", "pct_change"}, row
print(f"   rows={detail['count']} | {dates[0]} -> {dates[-1]}")
print(f"   latest: {detail['rows'][0]['date']} "
      f"close={detail['rows'][0]['close']} "
      f"pct={detail['rows'][0]['pct_change']}")

print("3) GET /api/detail with days=5 respects the cap")
r = c.get("/api/detail", params={"ticker": first, "days": 5})
print("   HTTP", r.status_code, "| rows =", r.json()["count"])
assert r.json()["count"] == 5

print("4) GET /api/detail unknown ticker -> 400")
r = c.get("/api/detail", params={"ticker": "NOTAREALSYM"})
print("   HTTP", r.status_code, "|", r.json()["detail"])
assert r.status_code == 400

print("5) GET /api/detail days=0 -> 422 (validation)")
r = c.get("/api/detail", params={"ticker": first, "days": 0})
print("   HTTP", r.status_code)
assert r.status_code == 422

print(f"6) GET /api/catalysts?ticker={first}")
r = c.get("/api/catalysts", params={"ticker": first,
                                    "start": d["date_min"],
                                    "end": d["date_max"],
                                    "max_days": 3})
print("   HTTP", r.status_code)
cat = r.json()
assert r.status_code == 200, cat
assert set(cat) >= {"ticker", "timeline", "sources", "spike_count"}, cat
print(f"   spikes={cat['spike_count']} | cached={cat['cached']}")
for name, info in cat["sources"].items():
    print(f"   source {name}: ok={info['ok']} count={info['count']} "
          f"err={(info['error'] or '')[:40]}")
for card in cat["timeline"]:
    print(f"   - {card['date']} pct={card['pct_change']} "
          f"volx={card['volume_ratio']} reasons={card['reasons']} "
          f"news={len(card['headlines'])} ratings={len(card['ratings'])} "
          f"reddit={len(card['reddit'])}")
    # Spike days must carry at least one qualifying reason.
    assert card["reasons"], card

print("7) GET /api/catalysts is memoised (second call is cached)")
r2 = c.get("/api/catalysts", params={"ticker": first,
                                     "start": d["date_min"],
                                     "end": d["date_max"],
                                     "max_days": 3})
print("   cached =", r2.json()["cached"])
assert r2.json()["cached"] is True

print("8) GET /api/catalysts?refresh=true bypasses the cache")
r3 = c.get("/api/catalysts", params={"ticker": first, "max_days": 3,
                                     "refresh": "true"})
print("   HTTP", r3.status_code, "| cached =", r3.json()["cached"])
assert r3.json()["cached"] is False

print("9) GET /api/catalysts unknown ticker -> 400")
r = c.get("/api/catalysts", params={"ticker": "NOTAREALSYM"})
print("   HTTP", r.status_code, "|", r.json()["detail"])
assert r.status_code == 400

print("10) GET /api/catalysts without ticker -> 422")
r = c.get("/api/catalysts")
print("   HTTP", r.status_code)
assert r.status_code == 422

print("\nALL DETAIL/CATALYST TESTS PASSED")
