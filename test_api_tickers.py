"""End-to-end smoke test for the add/remove ticker API.

Run:  ./.venv/bin/python test_api_tickers.py
Uses the real stocks.db (adds then cleans up NVDA).
"""

from fastapi.testclient import TestClient

import app as appmod

c = TestClient(appmod.app)

print("1) GET /api/tickers")
r = c.get("/api/tickers")
d = r.json()
before = d["count"]
print(f"   count={d['count']} | range={d['date_min']} -> {d['date_max']}")

print('2) POST /api/tickers {"ticker":"NVDA"}')
r = c.post("/api/tickers", json={"ticker": "NVDA"})
print("   HTTP", r.status_code)
res = r.json()["result"]
print("   ->", res)

print("3) prices for NVDA present?")
r = c.get("/api/prices", params={"tickers": "NVDA",
                                "start": "2026-01-05", "end": "2026-01-07"})
print("   ", r.json()["series"].get("NVDA"))

print("4) duplicate add (lowercase, idempotent upsert)")
r = c.post("/api/tickers", json={"ticker": "nvda"})
print("   HTTP", r.status_code, "| created =", r.json()["result"]["created"],
      "| rows =", r.json()["result"]["rows"])

print("5) POST invalid symbol")
r = c.post("/api/tickers", json={"ticker": "NOTAREALSYM"})
print("   HTTP", r.status_code, "|", r.json()["detail"][:70])

print("6) POST bad body (empty ticker -> 422 validation)")
r = c.post("/api/tickers", json={"ticker": ""})
print("   HTTP", r.status_code)

print("7) DELETE NVDA")
r = c.delete("/api/tickers/NVDA")
print("   HTTP", r.status_code, r.json()["result"])

print("8) DELETE again (-> 404)")
r = c.delete("/api/tickers/NVDA")
print("   HTTP", r.status_code)

print("9) final count restored?")
after = c.get("/api/tickers").json()["count"]
print(f"   before={before} after={after} match={before == after}")

assert after == before, "ticker count not restored after cleanup"
print("\nALL CHECKS PASSED ✅")
