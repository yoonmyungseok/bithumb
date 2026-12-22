"""2단계: screener_rank·evaluate_holding_position Groq 1순위(Gemini 폴백) 라우팅,
Gemini 전패 폴백 모델 정리 및 cache_hits 텔레메트리/TTL 개선 단위 테스트."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from ai_provider import AIProviderTelemetry, BaseGeminiProvider, GeminiProvider
from gemini_analyzer import GeminiAnalyzer
from gemini_telemetry import GeminiTelemetry
from groq_provider import GroqProvider
from groq_telemetry import GroqTelemetry


class TestGroqCoreRoutingAndCache(unittest.TestCase):
    """Groq 1순위 라우팅, Gemini 폴백 정리 및 캐시 적중 계측/TTL을 검증한다."""

    def setUp(self) -> None:
        self._orig_upbit_groq = os.environ.get("UPBIT_GROQ_API_KEY")
        self._orig_shared_groq = os.environ.get("GROQ_API_KEY")
        self._orig_entry_cache = os.environ.get("GEMINI_ENTRY_CACHE_SEC")
        for key in ("UPBIT_GROQ_API_KEY", "GROQ_API_KEY", "GEMINI_ENTRY_CACHE_SEC"):
            os.environ.pop(key, None)

        self.temp_dir = tempfile.mkdtemp()
        self.groq_telemetry_path = os.path.join(self.temp_dir, "groq_usage_daily.json")
        self.groq_cooldown_path = os.path.join(self.temp_dir, "groq_model_cooldowns.json")
        self.gemini_cooldown_path = os.path.join(self.temp_dir, "gemini_model_cooldowns.json")

        self._orig_ai_path = AIProviderTelemetry._storage_path
        self._orig_ai_configured = AIProviderTelemetry._configured
        self._orig_gem_path = GeminiTelemetry._storage_path
        self._orig_gem_configured = GeminiTelemetry._configured

        GeminiTelemetry.configure(data_dir=self.temp_dir)
        GeminiTelemetry.reset(persist=True)
        AIProviderTelemetry.configure(data_dir=self.temp_dir, storage_filename="gemini_entry_safety_test.json")
        AIProviderTelemetry.reset(persist=True)
        BaseGeminiProvider.configure_cooldown_store(self.gemini_cooldown_path)
        BaseGeminiProvider.clear_cooldowns()
        GroqTelemetry.reset_for_tests("upbit", storage_path=self.groq_telemetry_path)
        GroqProvider.configure_cooldown_store(self.groq_cooldown_path)
        GroqProvider.clear_cooldowns()
        GeminiAnalyzer.clear_caches()

    def tearDown(self) -> None:
        GeminiAnalyzer.clear_caches()
        GroqProvider.clear_cooldowns()
        GroqProvider.configure_cooldown_store(None)
        GroqTelemetry.configure_storage("upbit", None, reset_memory=True)
        BaseGeminiProvider.clear_cooldowns()
        BaseGeminiProvider.configure_cooldown_store(None)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

        # 운영 data/upbit/ 파일로 재바인딩하지 않고 setUp 이전 상태로 복원한다.
        GeminiTelemetry._storage_path = self._orig_gem_path
        GeminiTelemetry._configured = self._orig_gem_configured
        AIProviderTelemetry._storage_path = self._orig_ai_path
        AIProviderTelemetry._configured = self._orig_ai_configured

        for key, val in (
            ("UPBIT_GROQ_API_KEY", self._orig_upbit_groq),
            ("GROQ_API_KEY", self._orig_shared_groq),
            ("GEMINI_ENTRY_CACHE_SEC", self._orig_entry_cache),
        ):
            if val is not None:
                os.environ[key] = val
            else:
                os.environ.pop(key, None)

    @patch("groq_provider.requests.post")
    def test_rank_candidate_markets_prefers_groq_before_gemini(self, mock_groq_post: MagicMock) -> None:
        """UPBIT_GROQ_API_KEY 설정 시 screener_rank는 Groq(low reasoning)를 우선 호출하고 Gemini를 호출하지 않는다."""
        os.environ["UPBIT_GROQ_API_KEY"] = "gsk_upbit_dummy"
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "choices": [{
                "message": {
                    "content": (
                        '{"rankings": ['
                        '{"market": "KRW-BBB", "rank": 1, "tier": "TIER_1", "score": 94, "reason": "거래대금 급증 주도주"},'
                        '{"market": "KRW-AAA", "rank": 2, "tier": "TIER_2", "score": 78, "reason": "안정적 추세"}'
                        ']}'
                    )
                }
            }],
            "usage": {"prompt_tokens": 120, "completion_tokens": 60, "total_tokens": 180},
        }
        mock_groq_post.return_value = resp_200

        analyzer = GeminiAnalyzer(api_key="dummy-gemini-key")
        candidates = [
            {"market": "KRW-AAA", "trade_price": 1000.0, "change_rate": 0.03, "acc_trade_price_24h": 10_000_000_000, "relative_strength": 0.01},
            {"market": "KRW-BBB", "trade_price": 2000.0, "change_rate": 0.06, "acc_trade_price_24h": 50_000_000_000, "relative_strength": 0.03},
        ]
        with patch.object(analyzer, "_call_gemini_json") as mock_gemini:
            ranked = analyzer.rank_candidate_markets(candidates, btc_regime="NORMAL", btc_change_rate=0.01)

        mock_gemini.assert_not_called()
        self.assertEqual(mock_groq_post.call_count, 1)
        self.assertEqual(mock_groq_post.call_args[1]["json"].get("reasoning_effort"), "low")
        self.assertEqual(ranked[0]["market"], "KRW-BBB")
        self.assertEqual(ranked[0]["ai_tier"], "TIER_1")
        snap = GroqTelemetry.snapshot("upbit")
        self.assertEqual(snap["by_task"]["screener_rank"]["calls"], 1)

    @patch("groq_provider.requests.post")
    def test_rank_candidate_markets_falls_back_to_gemini_when_groq_fails(self, mock_groq_post: MagicMock) -> None:
        """Groq 랭킹 호출이 모두 실패하면 기존 Gemini 폴백 경로가 정상 동작한다."""
        os.environ["UPBIT_GROQ_API_KEY"] = "gsk_upbit_dummy"
        resp_503 = MagicMock(status_code=503)
        resp_503.json.return_value = {"error": {"code": "service_unavailable", "message": "busy"}}
        mock_groq_post.return_value = resp_503

        analyzer = GeminiAnalyzer(api_key="dummy-gemini-key")
        candidates = [
            {"market": "KRW-AAA", "trade_price": 1000.0},
            {"market": "KRW-BBB", "trade_price": 2000.0},
        ]
        gemini_payload = {
            "rankings": [
                {"market": "KRW-AAA", "rank": 1, "tier": "TIER_1", "score": 90, "reason": "Gemini 폴백 1위"},
                {"market": "KRW-BBB", "rank": 2, "tier": "TIER_2", "score": 70, "reason": "Gemini 폴백 2위"},
            ]
        }
        with patch.object(analyzer, "_call_gemini_json", return_value=gemini_payload) as mock_gemini:
            ranked = analyzer.rank_candidate_markets(candidates, btc_regime="NORMAL")

        mock_gemini.assert_called_once()
        self.assertEqual(ranked[0]["market"], "KRW-AAA")
        self.assertEqual(ranked[0]["ai_reason"], "Gemini 폴백 1위")

    @patch("groq_provider.requests.post")
    def test_shared_groq_key_is_never_used_for_upbit_routing(self, mock_groq_post: MagicMock) -> None:
        """공용 GROQ_API_KEY만 있고 UPBIT_GROQ_API_KEY가 없으면 격리 원칙상 Groq를 호출하지 않는다."""
        os.environ["GROQ_API_KEY"] = "gsk_shared_forbidden"
        analyzer = GeminiAnalyzer(api_key="dummy-gemini-key")
        candidates = [
            {"market": "KRW-AAA", "trade_price": 1000.0},
            {"market": "KRW-BBB", "trade_price": 2000.0},
        ]
        with patch.object(analyzer, "_call_gemini_json", return_value={"rankings": [{"market": "KRW-AAA", "rank": 1, "tier": "TIER_1", "score": 88, "reason": "ok"}]}) as mock_gemini:
            analyzer.rank_candidate_markets(candidates)

        mock_groq_post.assert_not_called()
        mock_gemini.assert_called_once()

    @patch("groq_provider.requests.post")
    def test_evaluate_holding_position_prefers_groq_even_when_gemini_quota_exhausted(
        self,
        mock_groq_post: MagicMock,
    ) -> None:
        """보유 포지션 평가는 Groq 1순위로 동작하며 Gemini 일일 쿼터가 소진돼도 EMERGENCY_EXIT 판단이 가능하다."""
        os.environ["UPBIT_GROQ_API_KEY"] = "gsk_upbit_dummy"
        # Gemini 비상 쿼터 완전 소진 시뮬레이션
        GeminiTelemetry._api_calls = 1000

        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "choices": [{
                "message": {
                    "content": (
                        '{"ACTION": "EMERGENCY_EXIT", "REASON": "장대음봉 및 매도벽 급증", '
                        '"ADJUSTED_TARGET_PRICE": 0, "ADJUSTED_STOP_LOSS": 0, "CONFIDENCE": 92}'
                    )
                }
            }],
            "usage": {"prompt_tokens": 180, "completion_tokens": 70, "total_tokens": 250},
        }
        mock_groq_post.return_value = resp_200

        analyzer = GeminiAnalyzer(api_key="dummy-gemini-key")
        candles = [
            {
                "candle_date_time_utc": "2026-12-22T07:00:00",
                "opening_price": 100000.0,
                "high_price": 100500.0,
                "low_price": 94500.0,
                "trade_price": 95000.0,
                "candle_acc_trade_volume": 500.0,
            }
            for _ in range(25)
        ]
        with patch.object(analyzer, "_call_gemini_json") as mock_gemini:
            res = analyzer.evaluate_holding_position(
                market="KRW-ETH",
                current_price=95000.0,
                avg_buy_price=100000.0,
                candles=candles,
            )

        mock_gemini.assert_not_called()
        self.assertEqual(res["action"], "EMERGENCY_EXIT")
        self.assertEqual(res["confidence"], 92)
        self.assertEqual(mock_groq_post.call_args[1]["json"].get("reasoning_effort"), "medium")
        snap = GroqTelemetry.snapshot("upbit")
        self.assertEqual(snap["by_task"]["holding_eval"]["calls"], 1)

    @patch("requests.get")
    def test_discover_and_fetch_models_exclude_zero_success_hydrogen(self, mock_get: MagicMock) -> None:
        """ListModels 동적 탐색에서도 전패 모델(gemini-4-hydrogen)을 배제하고 Flash-Lite만 선별한다."""
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "models": [
                {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.6-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.1-flash-lite", "supportedGenerationMethods": ["generateContent"]},
            ]
        }
        mock_get.return_value = resp

        fetched = GeminiAnalyzer.fetch_available_models(api_key="dummy-key")
        self.assertEqual(fetched, ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])

        provider = GeminiProvider("dummy-key")
        with patch("ai_provider.requests.get", return_value=resp):
            self.assertEqual(provider.models_for("trading"), ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
            self.assertEqual(provider.models_for("macro"), ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
            self.assertEqual(provider.models_for("briefing"), ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])

    @patch("ai_provider.requests.post")
    def test_cache_hit_updates_both_telemetries_and_survives_5m_cycle_boundary(
        self,
        mock_post: MagicMock,
    ) -> None:
        """안정 HOLD 캐시가 5분 사이클 경계(305초 경과)에서도 적중하고 양쪽 텔레메트리에 기록된다."""
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": (
                            '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,'
                            '"TARGET_PRICE":1050,"STOP_LOSS":980,"ALLOC_PCT":0.0,'
                            '"ALPHA_SCORE":60,"REASON":"안정 관망"}'
                        )
                    }]
                }
            }]
        }
        mock_post.return_value = resp_200

        analyzer = GeminiAnalyzer(provider=GeminiProvider("dummy-gemini-key"))
        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 998.0,
                "high_price": 1005.0,
                "low_price": 995.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-12-22T07:00:00",
            }
            for _ in range(30)
        ]
        book = {"total_bid_size": 100.0, "total_ask_size": 100.0, "orderbook_units": [{"bid_price": 999.0, "ask_price": 1001.0}]}

        # 1차 호출: Gemini 1회 호출 및 캐시 저장
        with patch.object(analyzer.provider, "models_for", return_value=["gemini-3.5-flash-lite"]):
            res1 = analyzer.analyze("KRW-BTC", 1000.0, candles, 1_000_000.0, 0.0, 0.0, orderbook=book)
        self.assertEqual(res1["action"], "HOLD")
        self.assertEqual(mock_post.call_count, 1)

        # 5분 사이클 경계 + 실행 지연(305초 경과) 시뮬레이션: 기본 600초 TTL 내이므로 캐시 적중
        for key, entry in analyzer._analysis_cache.items():
            entry["cached_at"] = time.time() - 305.0

        next_candles = [dict(candles[0], candle_date_time_utc="2026-12-22T07:05:00"), *candles[1:]]
        with patch.object(analyzer.provider, "models_for", return_value=["gemini-3.5-flash-lite"]):
            res2 = analyzer.analyze("KRW-BTC", 1002.0, next_candles, 1_000_000.0, 0.0, 0.0, orderbook=book)

        self.assertEqual(res2["action"], "HOLD")
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(GeminiTelemetry.snapshot().cache_hits, 1)
        obs = AIProviderTelemetry.snapshot("upbit")["observability"]
        self.assertEqual(obs["cache_hits"], 1)

        # 605초 경과 시(600초 TTL 만료) 재분석 수행
        for key, entry in analyzer._analysis_cache.items():
            entry["cached_at"] = time.time() - 605.0
        with patch.object(analyzer.provider, "models_for", return_value=["gemini-3.5-flash-lite"]):
            analyzer.analyze("KRW-BTC", 1002.0, next_candles, 1_000_000.0, 0.0, 0.0, orderbook=book)
        self.assertEqual(mock_post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
