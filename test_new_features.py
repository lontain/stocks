"""Unit tests for market_context, themes limit, /api/translate, and /api/refresh-status.

Run:  ./.venv/bin/python test_new_features.py
Uses temporary SQLite databases and mocks network calls so tests are fast and offline-safe.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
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
             patch.object(cx, "fetch_wall_street", return_value=[]), \
             patch.object(th, "build_response", return_value={"open": {"themes": []}, "close": {"themes": []}}) as mock_build:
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
            mock_build.assert_called_with(date="2026-11-06", refresh=False)

            # 3) US stock: S&P500 / 나스닥 and empty themes
            res_us = cx.build_catalysts("AAPL", "2026-11-04", "2026-11-06")
            ctx_us = res_us["timeline"][0]["market_context"]
            self.assertEqual(ctx_us["indices"], [
                {"label": "S&P500", "pct": -1.8},
                {"label": "나스닥", "pct": -2.5},
            ])
            self.assertEqual(ctx_us["themes"], [])
            self.assertIsNone(ctx_us["matched_theme"])

    def test_kr_context_top3_when_unmatched_and_auto_fetch_uncached(self) -> None:
        sd.upsert_tickers(["356680.KQ"], db_path=self.db_path)
        sd.upsert_prices(
            [
                ("356680.KQ", "2026-12-03", 20000, 20500, 19500, 20000, 1000),
                ("356680.KQ", "2026-12-04", 21000, 22000, 20500, 21500, 2000),
                ("356680.KQ", "2026-12-07", 22000, 23500, 21800, 23000, 2500),
            ],
            db_path=self.db_path,
        )
        # 2026-12-04 is uncached; 2026-12-07 raises an error -> skipped cleanly.
        fetched_themes = [
            {"theme": "방산", "leaders": ["한화에어로스페이스"], "reason": "수주"},
            {"theme": "조선", "leaders": ["HD현대중공업"], "reason": "선가"},
            {"theme": "로봇", "leaders": ["클로봇"], "reason": "신제품"},
            {"theme": "전력", "leaders": ["LS ELECTRIC"], "reason": "수출"},
        ]

        def fake_build_response(date=None, refresh=False):  # noqa: ARG001
            if date == "2026-12-04":
                th.save_themes("2026-12-04", "close", fetched_themes, "telegram_fallback", db_path=self.db_path)
                return {"open": {"themes": []}, "close": {"themes": fetched_themes}}
            raise RuntimeError("network error")

        orig_connect = sd.connect
        with patch.object(sd, "connect", side_effect=lambda _p=None: orig_connect(self.db_path)), \
             patch.object(cx, "fetch_google_news", return_value=[]), \
             patch.object(th, "build_response", side_effect=fake_build_response) as mock_br:
            res = cx.build_catalysts("356680.KQ", "2026-12-03", "2026-12-07")
            by_date = {item["date"]: item["market_context"] for item in res["timeline"]}
            self.assertEqual(by_date["2026-12-04"]["themes"], ["방산", "조선", "로봇"])
            self.assertIsNone(by_date["2026-12-04"]["matched_theme"])
            self.assertEqual(by_date["2026-12-07"]["themes"], [])
            self.assertIsNone(by_date["2026-12-07"]["matched_theme"])
            self.assertEqual(mock_br.call_count, 2)


class TestOhlcSanitization(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ohlc.db"
        sd.init_db(self.db_path)
        sd.upsert_tickers(["356680.KQ"], db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_upsert_query_and_sanitize_zero_ohlc(self) -> None:
        # 1) upsert_prices sanitizes incoming 0/NaN OHLC
        sd.upsert_prices(
            [
                ("356680.KQ", "2026-12-04", 31200.0, 33600.0, 30150.0, 31700.0, 1000.0),
                ("356680.KQ", "2026-12-07", 0.0, 0.0, 0.0, 34000.0, 0.0),
                ("356680.KQ", "2026-12-08", float("nan"), 33300.0, 0.0, 32600.0, 100.0),
            ],
            db_path=self.db_path,
        )
        daily = sd.query_ohlcv("356680.KQ", interval="daily", db_path=self.db_path)
        by_date = {b["date"]: b for b in daily["bars"]}
        self.assertEqual(by_date["2026-12-07"]["open"], 34000.0)
        self.assertEqual(by_date["2026-12-07"]["high"], 34000.0)
        self.assertEqual(by_date["2026-12-07"]["low"], 34000.0)
        self.assertEqual(by_date["2026-12-07"]["close"], 34000.0)
        self.assertEqual(by_date["2026-12-08"]["open"], 32600.0)
        self.assertEqual(by_date["2026-12-08"]["low"], 32600.0)
        self.assertEqual(by_date["2026-12-08"]["high"], 33300.0)

        # 2) Simulate legacy corrupted rows directly in SQLite and run sanitize_zero_ohlc
        with sd.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE prices SET open = 0, high = 0, low = 0 "
                "WHERE ticker = '356680.KQ' AND date = '2026-12-07'"
            )
            conn.execute(
                "INSERT INTO monthly_prices (ticker, date, open, high, low, close, volume) "
                "VALUES ('356680.KQ', '2026-12-31', 0, NULL, 0, 34000.0, 500)"
            )
        # Weekly query must sanitize before resampling even before sanitize_zero_ohlc runs
        weekly = sd.query_ohlcv("356680.KQ", interval="weekly", db_path=self.db_path)
        self.assertGreater(weekly["bars"][-1]["low"], 0)

        res = sd.sanitize_zero_ohlc(self.db_path)
        self.assertEqual(res["prices"], 1)
        self.assertEqual(res["monthly_prices"], 1)
        self.assertEqual(res["total"], 2)

        with sd.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT open, high, low, close FROM prices "
                "WHERE ticker = '356680.KQ' AND date = '2026-12-07'"
            ).fetchone()
            self.assertEqual((row["open"], row["high"], row["low"], row["close"]),
                             (34000.0, 34000.0, 34000.0, 34000.0))

    def test_fetch_one_ticker_ohlcv_sanitizes_zero_ohlc(self) -> None:
        import pandas as pd

        df = pd.DataFrame(
            {"Open": [0.0], "High": [0.0], "Low": [0.0], "Close": [34000.0], "Volume": [0.0]},
            index=pd.to_datetime(["2026-12-07"]),
        )
        with patch("yfinance.Ticker") as mock_ticker:
            mock_ticker.return_value.history.return_value = df
            out = sd.fetch_one_ticker_ohlcv("356680.KQ", "2026-12-01", "2026-12-10")
        self.assertEqual(float(out.iloc[0]["open"]), 34000.0)
        self.assertEqual(float(out.iloc[0]["high"]), 34000.0)
        self.assertEqual(float(out.iloc[0]["low"]), 34000.0)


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
    def __init__(self, body: bytes, charset: str = "utf-8") -> None:
        self._buf = io.BytesIO(body)
        self.headers = _DummyHeaders(charset)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _DummyHeaders:
    def __init__(self, charset: str = "utf-8") -> None:
        self._charset = charset

    def get_content_charset(self) -> str:
        return self._charset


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
            b1 = r1.json()
            self.assertEqual(
                b1["translations"],
                ["이미 한국어", "   ", "애플 주가 상승", "애플 주가 상승"],
            )
            self.assertEqual(b1["translated_count"], 2)
            self.assertEqual(b1["failed_count"], 0)
            # Only 1 network call for the repeated English string; Korean & blank skipped
            self.assertEqual(calls["n"], 1)

            # Cached on subsequent request
            r2 = self.client.post("/api/translate", json={"texts": ["Apple stock rises"]})
            self.assertEqual(r2.json()["translations"], ["애플 주가 상승"])
            self.assertEqual(r2.json()["translated_count"], 1)
            self.assertEqual(calls["n"], 1)

        # Network error -> return original text without raising HTTP 500
        with patch("urllib.request.urlopen", side_effect=OSError("timeout")):
            r3 = self.client.post("/api/translate", json={"texts": ["Uncached headline"]})
            self.assertEqual(r3.status_code, 200)
            b3 = r3.json()
            self.assertEqual(b3["translations"], ["Uncached headline"])
            self.assertEqual(b3["translated_count"], 0)
            self.assertEqual(b3["failed_count"], 1)

    def test_translate_batch_chunking_clients5_fallback_and_mixed_korean(self) -> None:
        gtx_calls: list[str] = []
        clients5_calls: list[str] = []

        def fake_urlopen(req, timeout=10):  # noqa: ARG001
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "translate.googleapis.com" in url:
                gtx_calls.append(url)
                # Batch of 3 sentences separated by <<<SEP>>>
                if "%3C%3C%3CSEP%3E%3E%3E" in url:
                    return _DummyHTTPResponse(
                        json.dumps([[["애플 주가 급등\n<<<SEP>>>\n엔비디아 실적 발표\n<<<SEP>>>\n애플 주 오늘 상승", "x"]]]).encode("utf-8")
                    )
                raise OSError("429 rate limit")
            if "clients5.google.com" in url:
                clients5_calls.append(url)
                return _DummyHTTPResponse(json.dumps([["테슬라 랠리"]]).encode("utf-8"))
            raise AssertionError(f"unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # 1) Batch packing + mixed 1-Korean-char English text still translated
            r1 = self.client.post("/api/translate", json={
                "texts": [
                    "이미 한국어 헤드라인입니다",
                    "Apple stock surges",
                    "NVIDIA reports earnings",
                    "Apple 주 rises today",
                ]
            })
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertEqual(b1["translations"], [
                "이미 한국어 헤드라인입니다",
                "애플 주가 급등",
                "엔비디아 실적 발표",
                "애플 주 오늘 상승",
            ])
            self.assertEqual(b1["translated_count"], 3)
            self.assertEqual(b1["failed_count"], 0)
            self.assertEqual(len(gtx_calls), 1)
            self.assertEqual(len(clients5_calls), 0)

            # 2) clients5 fallback when gtx fails
            r2 = self.client.post("/api/translate", json={"texts": ["Tesla rallies"]})
            self.assertEqual(r2.status_code, 200)
            b2 = r2.json()
            self.assertEqual(b2["translations"], ["테슬라 랠리"])
            self.assertEqual(b2["translated_count"], 1)
            self.assertEqual(b2["failed_count"], 0)
            self.assertEqual(len(clients5_calls), 1)

    def test_translate_separator_mismatch_falls_back_individually(self) -> None:
        calls = {"n": 0}

        def fake_urlopen(req, timeout=10):  # noqa: ARG001
            calls["n"] += 1
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "translate.googleapis.com" in url:
                if "%3C%3C%3CSEP%3E%3E%3E" in url:
                    # Simulate mangled separator count
                    return _DummyHTTPResponse(json.dumps([[["하나만 반환됨", "x"]]]).encode("utf-8"))
                if "Alpha" in url:
                    return _DummyHTTPResponse(json.dumps([[["알파 상승", "x"]]]).encode("utf-8"))
                return _DummyHTTPResponse(json.dumps([[["베타 하락", "x"]]]).encode("utf-8"))
            raise OSError("unused")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = self.client.post("/api/translate", json={"texts": ["Alpha up", "Beta down"]})
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertEqual(body["translations"], ["알파 상승", "베타 하락"])
            self.assertEqual(body["translated_count"], 2)
            self.assertEqual(body["failed_count"], 0)
            # 1 batch attempt + 2 individual fallbacks
            self.assertEqual(calls["n"], 3)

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


class TestTickerSearchAndKrName(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "search.db"
        sd.init_db(self.db_path)
        self.client = TestClient(appmod.app)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_search_tickers_naver_merge_and_endpoint(self) -> None:
        self.assertEqual(sd.search_tickers("   "), [])

        naver_payload = {
            "items": [
                {"code": "005930", "name": "삼성전자", "typeCode": "KOSPI", "nationCode": "KOR"},
                {"code": "247540", "name": "에코프로비엠", "typeCode": "KOSDAQ", "nationCode": "KOR"},
                {"code": "BRK.B", "name": "Berkshire Hathaway", "typeCode": "NYSE", "nationCode": "USA"},
            ]
        }

        def fake_urlopen(req, timeout=4.5):  # noqa: ARG001
            url = req.full_url if hasattr(req, "full_url") else str(req)
            self.assertIn("ac.stock.naver.com", url)
            return _DummyHTTPResponse(json.dumps(naver_payload, ensure_ascii=False).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = sd.search_tickers("삼성", limit=10)
            tickers = [r["ticker"] for r in res]
            # Local 삼성전자(005930.KS) deduplicated, Naver 에코프로비엠(247540.KQ) & BRK-B included
            self.assertEqual(tickers.count("005930.KS"), 1)
            self.assertIn("247540.KQ", tickers)
            self.assertIn("BRK-B", tickers)
            eco = next(r for r in res if r["ticker"] == "247540.KQ")
            self.assertEqual(eco, {
                "ticker": "247540.KQ",
                "name": "에코프로비엠",
                "market": "KR",
                "exchange": "KOSDAQ",
            })

            r_ep = self.client.get("/api/search-tickers", params={"q": "삼성"})
            self.assertEqual(r_ep.status_code, 200)
            self.assertTrue(any(x["ticker"] == "247540.KQ" for x in r_ep.json()["results"]))

        r_empty = self.client.get("/api/search-tickers", params={"q": "  "})
        self.assertEqual(r_empty.status_code, 200)
        self.assertEqual(r_empty.json(), {"query": "", "results": []})

    def test_search_tickers_yahoo_fallback_when_naver_fails(self) -> None:
        yahoo_payload = {
            "quotes": [
                {"symbol": "000100.KS", "shortname": "Yuhan", "exchange": "KSC"},
                {"symbol": "PLTR", "shortname": "Palantir Technologies Inc.", "exchDisp": "NASDAQ"},
            ]
        }

        def fake_urlopen(req, timeout=4.5):  # noqa: ARG001
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "ac.stock.naver.com" in url:
                raise OSError("naver down")
            if "query1.finance.yahoo.com" in url:
                return _DummyHTTPResponse(json.dumps(yahoo_payload).encode("utf-8"))
            raise AssertionError(f"unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = sd.search_tickers("Yuhan", limit=10)
            self.assertEqual(res[0], {
                "ticker": "000100.KS",
                "name": "Yuhan",
                "market": "KR",
                "exchange": "KOSPI",
            })

    def test_resolve_kr_name_fallbacks_and_repair_kr_ticker_names(self) -> None:
        # 1) Mobile basic API
        with patch("urllib.request.urlopen", return_value=_DummyHTTPResponse(
            json.dumps({"stockName": "에코프로"}).encode("utf-8")
        )):
            self.assertEqual(sd.resolve_kr_name("086520.KQ"), "에코프로")

        # 2) Autocomplete fallback when mobile basic fails
        def fake_ac_fallback(req, timeout=4.5):  # noqa: ARG001
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/api/stock/" in url:
                raise OSError("basic fail")
            return _DummyHTTPResponse(json.dumps({
                "items": [{"code": "086520", "name": "에코프로"}]
            }).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_ac_fallback):
            self.assertEqual(sd.resolve_kr_name("086520"), "에코프로")

        # 3) HTML <title> euc-kr fallback when both JSON endpoints fail
        def fake_html_fallback(req, timeout=4.5):  # noqa: ARG001
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "finance.naver.com/item/main.naver" in url:
                return _DummyHTTPResponse(
                    "<html><head><title>리노공업 : 네이버페이 증권</title></head></html>".encode("euc-kr"),
                    charset="euc-kr",
                )
            raise OSError("json fail")

        with patch("urllib.request.urlopen", side_effect=fake_html_fallback):
            self.assertEqual(sd.resolve_kr_name("058470.KQ"), "리노공업")

        # 4) add_ticker + repair_kr_ticker_names
        import pandas as pd
        sample_df = pd.DataFrame(
            {"open": [10000.0], "high": [10500.0], "low": [9800.0], "close": [10200.0], "volume": [1000.0]},
            index=pd.to_datetime(["2026-12-09"]),
        )
        with patch.object(sd, "fetch_one_ticker_ohlcv", return_value=sample_df), \
             patch.object(sd, "resolve_kr_name", return_value="에코프로") as mock_rkn:
            added = sd.add_ticker("086520.KQ", db_path=self.db_path)
            self.assertEqual(added["name"], "에코프로")
            mock_rkn.assert_called_with("086520.KQ")

        # Simulate a legacy KR row with code-only name and repair it
        with sd.connect(self.db_path) as conn:
            conn.execute("UPDATE tickers SET name = '086520.KQ' WHERE ticker = '086520.KQ'")
        with patch.object(sd, "resolve_kr_name", return_value="에코프로"):
            rep = sd.repair_kr_ticker_names(self.db_path)
        self.assertEqual(rep["updated"], 1)
        self.assertEqual(sd.ticker_name("086520.KQ", self.db_path), "에코프로")


class TestTelegramThemeParser(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "tg_themes.db"
        sd.init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parses_structured_theme_block_only(self) -> None:
        valid_block = (
            "📊 정규장 테마·대장주\n"
            "07/28 15:30 기준\n"
            "1. AI(인공지능) | +18.20%\n"
            "- 코난테크놀로지 | +29.95% | 3.1억 원\n"
            "- 비큐AI | +21.10% | 7.8억 원\n"
            "2. 로봇 | +12.45%\n"
            "- 클로봇 | +15.30% | 5.2억 원\n"
        )
        items = th.telegram_fallback([valid_block])
        self.assertIsNotNone(items)
        self.assertEqual([t["theme"] for t in items], ["AI(인공지능)", "로봇"])
        self.assertEqual(items[0]["leaders"], ["코난테크놀로지", "비큐AI"])

    def test_rejects_non_theme_and_leaderless_posts(self) -> None:
        related_post = (
            "현대차, 북미 판매 호조\n"
            "https://example.com/1\n"
            "[관련 종목]\n"
            "현대차\n"
            "(+4.10% · 250,000원)"
        )
        feature_post = (
            "[특징주] 삼성전자, HBM 공급 기대감에 강세\n"
            "1. 삼성전자 | +5.10%\n"
            "- 삼성전자 | +5.10%"
        )
        krx_top10 = (
            "📊 KRX 상승률 TOP10\n"
            "1. 현대차 | +12.3%\n"
            "2. 유니켐 | +10.1%\n"
            "3. 삼성전자 | +8.4%"
        )
        leaderless_block = (
            "📊 정규장 테마·대장주\n"
            "1. LG화학 | +6.5%\n"
            "2. 유한양행 | +5.1%"
        )
        for raw in (related_post, feature_post, krx_top10, leaderless_block):
            self.assertIsNone(th.telegram_fallback([raw]))

    def test_past_date_without_theme_post_persists_empty(self) -> None:
        msgs = [
            {
                "id": 100,
                "dt": th.datetime(2026, 7, 28, 15, 40, tzinfo=th.KST),
                "date": "2026-07-28",
                "session": "close",
                "text": "삼성전자 실적 발표\n[관련 종목]\n삼성전자\n(+3.2%)",
            }
        ]
        with patch.object(th, "fetch_messages_for_date", return_value=msgs), \
             patch.object(th, "summarize_with_gemini", return_value=None):
            res = th.build_response(date="2026-07-28", db_path=self.db_path)

        self.assertEqual(res["close"]["themes"], [])
        self.assertEqual(res["close"]["source"], "none")
        cached = th.load_themes("2026-07-28", "close", db_path=self.db_path)
        self.assertEqual(cached["themes"], [])
        self.assertEqual(cached["source"], "none")

    def test_cleanup_invalid_cached_themes(self) -> None:
        th.save_themes(
            "2026-07-28",
            "close",
            [{"theme": "현대차", "leaders": ["현대차"], "reason": "현대차 실적 호조"}],
            "telegram_fallback",
            db_path=self.db_path,
        )
        th.save_themes(
            "2026-07-31",
            "open",
            [{"theme": "LG화학", "leaders": [], "reason": "텔레그램 실시간 테마 · +5.0%"}],
            "telegram_fallback",
            db_path=self.db_path,
        )
        th.save_themes(
            "2026-11-05",
            "close",
            [{"theme": "방산", "leaders": ["한화에어로스페이스"], "reason": "텔레그램 실시간 테마 · +12.0%"}],
            "telegram_fallback",
            db_path=self.db_path,
        )
        deleted = th.cleanup_invalid_cached_themes(self.db_path)
        self.assertEqual(deleted, 2)
        self.assertIsNone(th.load_themes("2026-07-28", "close", db_path=self.db_path))
        self.assertIsNone(th.load_themes("2026-07-31", "open", db_path=self.db_path))
        self.assertIsNotNone(th.load_themes("2026-11-05", "close", db_path=self.db_path))


class TestCatalystNewsFiltering(unittest.TestCase):
    @staticmethod
    def _build_rss(items: list[tuple[str, str, str, str]]) -> bytes:
        rows = []
        for title, link, source, pub in items:
            rows.append(
                f"<item><title>{title}</title><link>{link}</link>"
                f"<pubDate>{pub}</pubDate><source>{source}</source></item>"
            )
        xml = f"<rss><channel>{''.join(rows)}</channel></rss>"
        return xml.encode("utf-8")

    def test_html_unescape_and_source_stripping(self) -> None:
        rss_bytes = self._build_rss([
            (
                "<![CDATA[삼성전자 &quot;HBM4 수주&quot; &amp; &#39;신고가&#39; 기대 - S&amp;P Global]]>",
                "https://news.example/1",
                "<![CDATA[S&amp;P Global]]>",
                "Wed, 05 Nov 2026 09:00:00 +0900",
            ),
        ])
        with patch.object(cx, "_http_get", return_value=rss_bytes):
            res = cx._query_google_news_rss('"삼성전자"', "005930.KS", "삼성전자", "2026-11-05", "KR")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["title"], '삼성전자 "HBM4 수주" & \'신고가\' 기대')
        self.assertEqual(res[0]["source"], "S&P Global")

    def test_spam_and_market_wrap_filtering(self) -> None:
        rss_bytes = self._build_rss([
            ("삼성전자, 씽크풀 AI 매매신호 포착 - 씽크풀", "https://n/1", "씽크풀", "Wed, 05 Nov 2026 09:00:00 +0900"),
            ("[라씨로] 삼성전자 매수 타이밍 및 대응전략", "https://n/2", "라씨로", "Wed, 05 Nov 2026 09:00:00 +0900"),
            ("삼성전자 물량 모아둘 시기?", "https://n/3", "이데일리", "Wed, 05 Nov 2026 09:00:00 +0900"),
            ("[이 시각 시황] 양대 지수 동반 상승 마감", "https://n/4", "연합뉴스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            ("[마감시황] 삼성전자 급등에 코스피 2600 회복", "https://n/5", "한국경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
        ])
        with patch.object(cx, "_http_get", return_value=rss_bytes):
            res = cx._query_google_news_rss('"삼성전자"', "005930.KS", "삼성전자", "2026-11-05", "KR")
        self.assertEqual([r["link"] for r in res], ["https://n/5"])

    def test_scoring_cutoff_sector_keywords_and_cap_4(self) -> None:
        # Subject: 코리아써키트 (sector keywords include 반도체, HBM, 기판, PCB, 소캠)
        rss_bytes = self._build_rss([
            # Generic market only (-5) -> dropped (< 2)
            ("코스피 외국인·기관 순매수에 강세 마감", "https://k/drop1", "연합뉴스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Unrelated (0) -> dropped (< 2)
            ("오늘의 날씨와 환율 동향 안내", "https://k/drop2", "뉴시스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Sector keyword only (+2) -> kept
            ("PCB 및 소캠 수요 확대 전망", "https://k/sec", "매일경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Subject only (+5)
            ("코리아써키트 신제품 양산 개시", "https://k/sub", "한국경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Subject + catalyst (+8)
            ("코리아써키트, 글로벌 AI 가속기 수주 및 실적 개선", "https://k/top1", "서울경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Subject + catalyst + sector (+10)
            ("코리아써키트, 반도체 PCB 기판 공급 계약 체결", "https://k/top0", "연합뉴스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Another subject + catalyst (+8) -> 5th valid item, capped at 4
            ("코리아써키트 목표가 상향 리포트 발간", "https://k/top2", "이데일리", "Wed, 05 Nov 2026 09:00:00 +0900"),
        ])
        with patch.object(cx, "_http_get", return_value=rss_bytes):
            res = cx._query_google_news_rss('"코리아써키트"', "007810.KS", "코리아써키트", "2026-11-05", "KR")
        self.assertEqual(len(res), 4)
        self.assertEqual(
            [r["link"] for r in res],
            ["https://k/top0", "https://k/top1", "https://k/top2", "https://k/sub"],
        )

        # When only 1 qualifying item exists, returns 1 (no padding with irrelevant news)
        sparse_rss = self._build_rss([
            ("코스피 마감 시황 요약", "https://k/s1", "연합뉴스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            ("코리아써키트 PCB 수주 확대", "https://k/s2", "한국경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
        ])
        with patch.object(cx, "_http_get", return_value=sparse_rss):
            sparse = cx._query_google_news_rss('"코리아써키트"', "007810.KS", "코리아써키트", "2026-11-05", "KR")
        self.assertEqual([r["link"] for r in sparse], ["https://k/s2"])

    def test_similarity_dedup_keeps_higher_scored_article(self) -> None:
        rss_bytes = self._build_rss([
            # Lower score (+5): no catalyst word
            ("삼성전자 차세대 메모리 투자 발표", "https://d/low", "뉴시스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Higher score (+8): shares >= 60% words + includes catalyst word '공시'
            ("삼성전자 차세대 메모리 투자 공시 발표", "https://d/high", "연합뉴스", "Wed, 05 Nov 2026 09:00:00 +0900"),
            # Distinct topic (+5) -> kept
            ("삼성전자 임원 인사 단행", "https://d/other", "한국경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
        ])
        with patch.object(cx, "_http_get", return_value=rss_bytes):
            res = cx._query_google_news_rss('"삼성전자"', "005930.KS", "삼성전자", "2026-11-05", "KR")
        self.assertEqual([r["link"] for r in res], ["https://d/high", "https://d/other"])

    def test_fetch_google_news_uses_intitle_and_fallback_query(self) -> None:
        seen_queries: list[str] = []
        rss_first = self._build_rss([
            ("삼성전자 영업이익 급등", "https://q/1", "연합뉴스", "Wed, 05 Nov 2026 09:00:00 +0900"),
        ])
        rss_second = self._build_rss([
            ("삼성전자 HBM 계약 체결", "https://q/2", "한국경제", "Wed, 05 Nov 2026 09:00:00 +0900"),
        ])

        def fake_http_get(url: str, **_kwargs) -> bytes:
            qs = cx.urllib.parse.parse_qs(cx.urllib.parse.urlparse(url).query)
            q = qs["q"][0]
            seen_queries.append(q)
            return rss_first if len(seen_queries) == 1 else rss_second

        with patch.object(cx, "fetch_naver_stock_news", return_value=[]), \
             patch.object(cx, "news_subject", return_value="삼성전자"), \
             patch.object(cx, "_http_get", side_effect=fake_http_get):
            res = cx.fetch_google_news("005930.KS", "2026-11-05")

        self.assertEqual(len(seen_queries), 2)
        self.assertTrue(seen_queries[0].startswith('intitle:"삼성전자"'))
        self.assertIn('"삼성전자"', seen_queries[1])
        # q/2 scores 10 (subject +5, catalyst +3, HBM sector +2) > q/1 score 8
        self.assertEqual([r["link"] for r in res], ["https://q/2", "https://q/1"])


class TestGeminiKeyFailover(unittest.TestCase):
    def setUp(self) -> None:
        th.reset_gemini_key_state()
        self._tmp = tempfile.TemporaryDirectory()
        self.env_path = Path(self._tmp.name) / ".env"
        self.env_path.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        th.reset_gemini_key_state()
        self._tmp.cleanup()

    @staticmethod
    def _mock_resp(status_code: int, payload: dict | None = None, text: str = "") -> MagicMock:
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = text or json.dumps(payload or {}, ensure_ascii=False)
        if payload is not None:
            resp.json.return_value = payload
        return resp

    @staticmethod
    def _gemini_ok_payload(theme: str = "AI(인공지능)") -> dict:
        reply = json.dumps(
            [{"theme": theme, "leaders": ["삼성전자"], "reason": "수요 확대"}],
            ensure_ascii=False,
        )
        return {"candidates": [{"content": {"parts": [{"text": reply}]}}]}

    def test_api_keys_loading_priority_merge_dedup_and_compat(self) -> None:
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("GEMINI_FREE_API_KEYS", "GEMINI_FREE_API_KEY", "GEMINI_API_KEY")
        }

        # 1) Multi-key merge + deduplication + priority order (os.environ)
        with patch.dict(
            os.environ,
            {
                **clean_env,
                "GEMINI_FREE_API_KEYS": ' key1 , "key2", key1 , \'key3\' ',
                "GEMINI_FREE_API_KEY": "key2",
                "GEMINI_API_KEY": "key4",
            },
            clear=True,
        ):
            self.assertEqual(th.api_keys(self.env_path), ["key1", "key2", "key3", "key4"])
            self.assertEqual(th.api_key(self.env_path), "key1")

        # 2) Legacy single GEMINI_FREE_API_KEY compatibility
        with patch.dict(os.environ, {**clean_env, "GEMINI_FREE_API_KEY": "solo_free"}, clear=True):
            self.assertEqual(th.api_keys(self.env_path), ["solo_free"])
            self.assertEqual(th.api_key(self.env_path), "solo_free")

        # 3) Legacy single GEMINI_API_KEY compatibility
        with patch.dict(os.environ, {**clean_env, "GEMINI_API_KEY": "solo_api"}, clear=True):
            self.assertEqual(th.api_keys(self.env_path), ["solo_api"])
            self.assertEqual(th.api_key(self.env_path), "solo_api")

        # 4) .env fallback & os.environ override over .env
        self.env_path.write_text(
            "GEMINI_FREE_API_KEYS=env_k1,env_k2\n"
            "GEMINI_FREE_API_KEY=env_free\n"
            "GEMINI_API_KEY=env_std\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(
                th.api_keys(self.env_path),
                ["env_k1", "env_k2", "env_free", "env_std"],
            )
        with patch.dict(os.environ, {**clean_env, "GEMINI_FREE_API_KEYS": "os_k1"}, clear=True):
            self.assertEqual(
                th.api_keys(self.env_path),
                ["os_k1", "env_free", "env_std"],
            )

        # 5) Empty env and empty .env -> [] / None
        self.env_path.write_text("", encoding="utf-8")
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(th.api_keys(self.env_path), [])
            self.assertIsNone(th.api_key(self.env_path))

    def test_failover_on_429_with_10min_cooldown_and_recovery(self) -> None:
        clock = {"now": 1000.0}
        seen_keys: list[str] = []

        def fake_post(_url: str, headers: dict, **_kwargs) -> MagicMock:
            key = headers["x-goog-api-key"]
            seen_keys.append(key)
            if key == "key-11111111" and clock["now"] < 1600.0:
                return self._mock_resp(429, text="quota exceeded")
            return self._mock_resp(200, payload=self._gemini_ok_payload("반도체"))

        with patch.object(th, "api_keys", return_value=["key-11111111", "key-22222222"]), \
             patch.object(th.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(th.requests, "post", side_effect=fake_post):
            # Call 1: key 1 hits 429 -> immediately fails over to key 2
            res1 = th.summarize_with_gemini(["메시지"], "open")
            self.assertEqual(res1[0]["theme"], "반도체")
            self.assertEqual(seen_keys, ["key-11111111", "key-22222222"])

            # Call 2 within 10-minute cooldown (t + 300s): key 1 is skipped
            seen_keys.clear()
            clock["now"] = 1300.0
            res2 = th.summarize_with_gemini(["메시지"], "open")
            self.assertEqual(res2[0]["theme"], "반도체")
            self.assertEqual(seen_keys, ["key-22222222"])

            # Call 3 after 10-minute cooldown expires (t + 601s): key 1 is retried
            seen_keys.clear()
            clock["now"] = 1601.0
            res3 = th.summarize_with_gemini(["메시지"], "open")
            self.assertEqual(res3[0]["theme"], "반도체")
            self.assertEqual(seen_keys, ["key-11111111"])

    def test_failover_on_403_disables_key_until_reset(self) -> None:
        clock = {"now": 1000.0}
        seen_keys: list[str] = []

        def fake_post(_url: str, headers: dict, **_kwargs) -> MagicMock:
            key = headers["x-goog-api-key"]
            seen_keys.append(key)
            if key == "key-403-aaaa":
                return self._mock_resp(403, text="free tier unsupported")
            return self._mock_resp(200, payload=self._gemini_ok_payload("방산"))

        with patch.object(th, "api_keys", return_value=["key-403-aaaa", "key-22222222"]), \
             patch.object(th.time, "monotonic", side_effect=lambda: clock["now"]), \
             patch.object(th.requests, "post", side_effect=fake_post):
            res1 = th.summarize_with_gemini(["메시지"], "close")
            self.assertEqual(res1[0]["theme"], "방산")
            self.assertEqual(seen_keys, ["key-403-aaaa", "key-22222222"])

            # Even far in the future, 403-disabled key stays disabled for process lifetime
            seen_keys.clear()
            clock["now"] = 99999.0
            res2 = th.summarize_with_gemini(["메시지"], "close")
            self.assertEqual(res2[0]["theme"], "방산")
            self.assertEqual(seen_keys, ["key-22222222"])

    def test_failover_on_5xx_timeout_and_all_failed_returns_none(self) -> None:
        seen_keys: list[str] = []

        def fake_post(_url: str, headers: dict, **_kwargs) -> MagicMock:
            key = headers["x-goog-api-key"]
            seen_keys.append(key)
            if key == "key-503-aaaa":
                return self._mock_resp(503, text="service unavailable")
            if key == "key-timeout-b":
                raise requests.Timeout("timed out")
            if key == "key-ok-cccccc":
                return self._mock_resp(200, payload=self._gemini_ok_payload("로봇"))
            return self._mock_resp(500, text="internal error")

        with patch.object(th, "api_keys", return_value=["key-503-aaaa", "key-timeout-b", "key-ok-cccccc"]), \
             patch.object(th.requests, "post", side_effect=fake_post):
            res = th.summarize_with_gemini(["메시지"], "open")
            self.assertEqual(res[0]["theme"], "로봇")
            self.assertEqual(seen_keys, ["key-503-aaaa", "key-timeout-b", "key-ok-cccccc"])

        # All keys fail -> returns None so caller falls back cleanly
        seen_keys.clear()
        with patch.object(th, "api_keys", return_value=["key-503-aaaa", "key-timeout-b"]), \
             patch.object(th.requests, "post", side_effect=fake_post):
            self.assertIsNone(th.summarize_with_gemini(["메시지"], "open"))
            self.assertEqual(seen_keys, ["key-503-aaaa", "key-timeout-b"])

        # No keys configured -> returns None without calling requests.post
        with patch.object(th, "api_keys", return_value=[]), \
             patch.object(th.requests, "post") as mock_post:
            self.assertIsNone(th.summarize_with_gemini(["메시지"], "open"))
            mock_post.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
