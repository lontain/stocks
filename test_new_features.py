"""Unit tests for market_context, themes limit, /api/translate, and /api/refresh-status.

Run:  ./.venv/bin/python test_new_features.py
Uses temporary SQLite databases and mocks network calls so tests are fast and offline-safe.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as appmod
import catalysts as cx
import stock_data as sd
import themes as th


class TestMarketIndicesAndContext(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        sd.init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_market_indices_upsert_and_pct_changes(self) -> None:
        with sd.connect(self.db_path) as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(market_indices)")}
        self.assertEqual(cols, {"symbol", "date", "close"})

        rows = [
            ("^KS11", "2026-11-04", 2500.0),
            ("^KS11", "2026-11-05", 2440.0),
            ("^KQ11", "2026-11-04", 750.0),
            ("^KQ11", "2026-11-05", 726.6),
            ("^GSPC", "2026-11-04", 5800.0),
            ("^GSPC", "2026-11-05", 5916.0),
            ("^IXIC", "2026-11-04", 18500.0),
            ("^IXIC", "2026-11-05", 18130.0),
        ]
        written = sd.upsert_market_indices(rows, db_path=self.db_path)
        self.assertEqual(written, 8)
        self.assertEqual(sd.get_index_last_date("^KS11", db_path=self.db_path), "2026-11-05")

        pct_map = sd.get_index_pct_changes(
            ["^KS11", "^KQ11", "^GSPC", "^IXIC"],
            ["2026-11-05"],
            db_path=self.db_path,
        )
        self.assertIn("2026-11-05", pct_map)
        self.assertAlmostEqual(pct_map["2026-11-05"]["^KS11"], -2.4, places=2)
        self.assertAlmostEqual(pct_map["2026-11-05"]["^KQ11"], -3.12, places=2)
        self.assertAlmostEqual(pct_map["2026-11-05"]["^GSPC"], 2.0, places=2)
        self.assertAlmostEqual(pct_map["2026-11-05"]["^IXIC"], -2.0, places=2)

    def test_build_catalysts_kr_and_us_market_context(self) -> None:
        sd.upsert_tickers(["005930.KS", "196170.KQ", "AAPL"], db_path=self.db_path)
        sd.upsert_prices(
            [
                ("005930.KS", "2026-11-04", 60000, 60000, 60000, 60000, 1000),
                ("005930.KS", "2026-11-05", 62400, 62400, 62400, 62400, 2000),
                ("196170.KQ", "2026-11-04", 300000, 300000, 300000, 300000, 1000),
                ("196170.KQ", "2026-11-05", 315000, 315000, 315000, 315000, 2000),
                ("196170.KQ", "2026-11-06", 330000, 330000, 330000, 330000, 2000),
                ("AAPL", "2026-11-04", 220.0, 220.0, 220.0, 220.0, 1000),
                ("AAPL", "2026-11-05", 228.8, 228.8, 228.8, 228.8, 2000),
            ],
            db_path=self.db_path,
        )
        sd.upsert_market_indices(
            [
                ("^KS11", "2026-11-04", 2500.0),
                ("^KS11", "2026-11-05", 2440.0),
                ("^KQ11", "2026-11-04", 750.0),
                ("^KQ11", "2026-11-05", 726.6),
                ("^GSPC", "2026-11-04", 5800.0),
                ("^GSPC", "2026-11-05", 5695.6),
                ("^IXIC", "2026-11-04", 18500.0),
                ("^IXIC", "2026-11-05", 18037.5),
            ],
            db_path=self.db_path,
        )
        sample_themes = [
            {"theme": "방산", "leaders": ["한화에어로스페이스"], "reason": "수주 확대"},
            {"theme": "전력기기", "leaders": ["HD현대일렉트릭"], "reason": "북미 변압기"},
            {"theme": "조선", "leaders": ["HD현대중공업"], "reason": "선가 상승"},
            {"theme": "신약개발", "leaders": ["리가켐바이오"], "reason": "글로벌 기술이전 바이오 기대감"},
            {"theme": "메모리", "leaders": ["삼성전자", "SK하이닉스"], "reason": "HBM 수요"},
            {"theme": "로봇", "leaders": ["클로봇"], "reason": "휴머노이드"},
            {"theme": "금융", "leaders": ["KB금융"], "reason": "밸류업"},
        ]
        th.save_themes("2026-11-05", "close", sample_themes, "gemini", db_path=self.db_path)

        orig_connect = sd.connect
        with patch.object(sd, "connect", side_effect=lambda _p=None: orig_connect(self.db_path)), \
             patch.object(cx, "fetch_google_news", return_value=[]), \
             patch.object(cx, "fetch_reddit", return_value=[]), \
             patch.object(cx, "fetch_wall_street", return_value=[]):
            # 1) Leader match in 5th rank (삼성전자 -> 메모리)
            res_sam = cx.build_catalysts("005930.KS", "2026-11-04", "2026-11-06")
            ctx_sam = res_sam["timeline"][0]["market_context"]
            self.assertEqual(ctx_sam["indices"], [
                {"label": "코스피", "pct": -2.4},
                {"label": "코스닥", "pct": -3.12},
            ])
            self.assertEqual(ctx_sam["themes"], ["방산", "전력기기", "메모리"])
            self.assertEqual(ctx_sam["matched_theme"], "메모리")

            # 2) Keyword match in 4th rank (알테오젠 -> 신약개발 via reason '바이오') + uncached date 2026-11-06
            res_alt = cx.build_catalysts("196170.KQ", "2026-11-04", "2026-11-06")
            by_date = {item["date"]: item["market_context"] for item in res_alt["timeline"]}
            self.assertEqual(by_date["2026-11-05"]["themes"], ["방산", "전력기기", "신약개발"])
            self.assertEqual(by_date["2026-11-05"]["matched_theme"], "신약개발")
            self.assertEqual(by_date["2026-11-06"]["themes"], [])
            self.assertIsNone(by_date["2026-11-06"]["matched_theme"])

            # 3) US stock: S&P500 / 나스닥 and empty themes
            res_us = cx.build_catalysts("AAPL", "2026-11-04", "2026-11-06")
            ctx_us = res_us["timeline"][0]["market_context"]
            self.assertEqual(ctx_us["indices"], [
                {"label": "S&P500", "pct": -1.8},
                {"label": "나스닥", "pct": -2.5},
            ])
            self.assertEqual(ctx_us["themes"], [])
            self.assertIsNone(ctx_us["matched_theme"])


class TestThemesLimit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "themes.db"
        sd.init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_db_stores_7_themes_but_response_displays_5(self) -> None:
        self.assertEqual(th.MAX_THEMES, 7)
        self.assertEqual(th.DISPLAY_THEMES, 5)
        self.assertIn("5~7개", th.GEMINI_SYSTEM_PROMPT)

        raw = json.dumps([
            {"theme": f"테마{i}", "leaders": [f"종목{i}"], "reason": f"사유{i}"}
            for i in range(1, 9)
        ], ensure_ascii=False)
        parsed = th.parse_themes_json(raw)
        self.assertEqual(len(parsed), 7)

        th.save_themes("2026-11-05", "open", parsed, "gemini", db_path=self.db_path)
        th.save_themes("2026-11-05", "close", parsed, "gemini", db_path=self.db_path)

        cached = th.load_themes("2026-11-05", "close", db_path=self.db_path)
        self.assertEqual(len(cached["themes"]), 7)

        resp = th.build_response(date="2026-11-05", db_path=self.db_path)
        self.assertEqual(len(resp["open"]["themes"]), 5)
        self.assertEqual(len(resp["close"]["themes"]), 5)


class _DummyHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TestTranslateAndRefreshEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(appmod.app)
        with appmod._TRANSLATE_LOCK:
            appmod._TRANSLATE_CACHE.clear()

    def test_translate_endpoint_korean_cache_and_fallback(self) -> None:
        calls = {"n": 0}

        def fake_urlopen(req, timeout=10):  # noqa: ARG001
            calls["n"] += 1
            return _DummyHTTPResponse(json.dumps([[["애플 주가 상승", "Apple stock rises"]]]).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r1 = self.client.post("/api/translate", json={
                "texts": ["이미 한국어", "   ", "Apple stock rises", "Apple stock rises"]
            })
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(
                r1.json()["translations"],
                ["이미 한국어", "   ", "애플 주가 상승", "애플 주가 상승"],
            )
            # Only 1 network call for the repeated English string; Korean & blank skipped
            self.assertEqual(calls["n"], 1)

            # Cached on subsequent request
            r2 = self.client.post("/api/translate", json={"texts": ["Apple stock rises"]})
            self.assertEqual(r2.json()["translations"], ["애플 주가 상승"])
            self.assertEqual(calls["n"], 1)

        # Network error -> return original text without raising HTTP 500
        with patch("urllib.request.urlopen", side_effect=OSError("timeout")):
            r3 = self.client.post("/api/translate", json={"texts": ["Uncached headline"]})
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.json()["translations"], ["Uncached headline"])

    def test_refresh_status_and_lock_guard(self) -> None:
        r_status = self.client.get("/api/refresh-status")
        self.assertEqual(r_status.status_code, 200)
        body = r_status.json()
        self.assertIn("running", body)
        self.assertIn("date_max", body)
        self.assertIn("latest", body)
        self.assertIn("error", body)
        self.assertFalse(body["running"])

        # Simulate an in-flight refresh holding _REFRESH_LOCK
        acquired = appmod._REFRESH_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            r_dup = self.client.post("/api/refresh")
            self.assertEqual(r_dup.status_code, 200)
            self.assertTrue(r_dup.json()["result"].get("already_running"))
        finally:
            appmod._REFRESH_LOCK.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)
