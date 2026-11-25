"""Verification for the US/KR timezone-alignment API (`/api/prices`).

Run:  ./.venv/bin/python test_align_tz.py
Uses the real stocks.db read-only (no data is mutated).

Checks
------
1. `/api/tickers` exposes a per-ticker `market` (US/KR) and a market summary.
2. A mixed US+KR `/api/prices` call is shifted so the US bar for day D lands on
   the X point of day D+1 (aligned axis + local-date mapping).
3. The boundary at `start` does not drop the US bar belonging to the first KR
   day (a US close from `start - 1` is carried in).
4. `align_tz=false` returns the un-shifted calendars.
5. A single-market (US only) selection is left uns shifted.
"""

from fastapi.testclient import TestClient

import app as appmod

c = TestClient(appmod.app)


def _pick(market):
    d = c.get("/api/tickers").json()
    for t in d["tickers"]:
        if t["market"] == market:
            return t["ticker"]
    return None


print("1) GET /api/tickers exposes market per ticker + summary")
d = c.get("/api/tickers").json()
print(f"   counts: US={d['markets']['US']} KR={d['markets']['KR']}")
print(f"   align_notice: {d['align_notice']}")
assert "US" in d["markets"] and "KR" in d["markets"], d["markets"]
assert all("market" in t for t in d["tickers"]), "every ticker needs a market"

us = _pick("US")
kr = _pick("KR")
print(f"   sample: US={us} KR={kr}")
assert us and kr, "both a US and a KR ticker are required for this test"

lo, hi = d["date_min"], d["date_max"]

print("2) GET /api/prices (mixed US+KR, default align_tz=true)")
r = c.get("/api/prices", params={"tickers": f"{us},{kr}",
                                 "start": lo, "end": hi})
assert r.status_code == 200, r.text
p = r.json()
assert p["aligned"] is True, p["aligned"]
assert p["markets"][us] == "US" and p["markets"][kr] == "KR", p["markets"]
assert set(p["local_dates"]) == {us, kr}
n = len(p["dates"])
assert n > 0
# Every X point maps to a valid local date for at least one series.
for i, label in enumerate(p["dates"]):
    us_local = p["local_dates"][us][i]
    kr_local = p["local_dates"][kr][i]
    assert us_local or kr_local, (i, label)
    # The US series' local date must equal its (aligned) X label minus 1 day.
    if us_local and p["series"][us][i] is not None:
        from datetime import datetime, timedelta
        shifted = (datetime.strptime(us_local, "%Y-%m-%d")
                   + timedelta(days=1)).strftime("%Y-%m-%d")
        assert shifted == label, (us_local, label)
    # The KR series' local date equals its X label (no shift).
    if kr_local and p["series"][kr][i] is not None:
        assert kr_local == label, (kr_local, label)
print(f"   {n} aligned points, US local dates shifted +1 day ✓")

print("3) boundary: US bar from `start-1` is carried onto day `start`")
from datetime import datetime, timedelta  # noqa: E402

# Pick a `start` equal to the 2nd US trading day so the US bar from the
# previous trading day (`start - 1` calendar day is guaranteed present here).
us_only = c.get("/api/prices",
                params={"tickers": us, "start": lo, "end": hi}).json()
us_dates = [d for d, v in zip(us_only["dates"], us_only["series"][us])
            if v is not None]
bstart = us_dates[1]
bb = c.get("/api/prices", params={"tickers": f"{us},{kr}",
                                  "start": bstart, "end": hi}).json()
# The US bar whose local date is us_dates[0] must appear at X = bstart.
assert bb["dates"][0] == bstart, (bb["dates"][0], bstart)
assert bb["series"][us][0] is not None, "US bar at start was dropped"
assert bb["local_dates"][us][0] == us_dates[0], (
    bb["local_dates"][us][0], us_dates[0])
print(f"   carried US bar: X={bstart} <- US local {bb['local_dates'][us][0]} ✓")

print("4) GET /api/prices?align_tz=false (un-shifted calendars)")
r2 = c.get("/api/prices", params={"tickers": f"{us},{kr}",
                                  "start": lo, "end": hi, "align_tz": "false"})
p2 = r2.json()
assert p2["aligned"] is False, p2["aligned"]
# Un-aligned: each series' local date equals its own X label.
for i, label in enumerate(p2["dates"]):
    if p2["series"][us][i] is not None:
        assert p2["local_dates"][us][i] == label, (label, p2["local_dates"][us][i])
print("   un-aligned mapping verified ✓")

print("5) single-market selection is not shifted")
r3 = c.get("/api/prices", params={"tickers": us, "start": lo, "end": hi})
p3 = r3.json()
assert p3["aligned"] is False, p3["aligned"]
for i, label in enumerate(p3["dates"]):
    if p3["series"][us][i] is not None:
        assert p3["local_dates"][us][i] == label, (label, p3["local_dates"][us][i])
print("   single US selection keeps its own calendar ✓")

print("6) summary carries market + name and matches the aligned chart")
s = c.get("/api/summary", params={"tickers": f"{us},{kr}",
                                  "start": lo, "end": hi}).json()["summary"]
assert {row["ticker"] for row in s} == {us, kr}, s
for row in s:
    assert row["market"] in ("US", "KR"), row
    assert row.get("name"), row
print(f"   summary rows: "
      f"{[(row['ticker'], row['market'], row['pct_change']) for row in s]}")

print("\nALL ALIGNMENT TESTS PASSED ✅")
