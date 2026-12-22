"""
Unit tests for macro_regime timeout safety, thinking budget control, and entry gating isolation.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from ai_provider import AIProviderTelemetry, GeminiProvider
from gemini_analyzer import MACRO_JSON_SCHEMA, GeminiAnalyzer
from gemini_telemetry import GeminiTelemetry


class MacroRegimeTimeoutSafetyTests(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="test_macro_safety_")
        AIProviderTelemetry.configure(data_dir=self.test_dir, storage_filename="ai_telemetry_test.json")
        AIProviderTelemetry.reset(persist=True)
        GeminiAnalyzer.clear_caches()
        GeminiTelemetry.reset_for_test()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    @patch("ai_provider.requests.post")
    def test_macro_regime_timeout_does_not_block_upbit_entry(self, mock_post):
        """거시 레짐(macro_regime) 진단 타임아웃 실패 시 신규 BUY 진입 게이트가 차단되지 않는다."""
        import requests
        mock_post.side_effect = requests.exceptions.Timeout("Gemini API timeout")

        provider = GeminiProvider("upbit-test-key")
        result = provider.complete_json(
            "거시 진단 프롬프트",
            ["gemini-3.8-flash", "gemini-3.7-flash"],
            MACRO_JSON_SCHEMA,
            context="macro_regime",
            timeout=15.0,
            max_tokens=500,
        )

        self.assertIsNone(result.value)
        self.assertEqual(result.error_kind, "timeout")
        # macro_regime 컨텍스트 실패는 신규 BUY 진입 게이트를 오염시키지 않아야 한다.
        self.assertEqual(AIProviderTelemetry.get_entry_block_reason("upbit"), "")

    @patch("ai_provider.requests.post")
    def test_trading_timeout_strictly_blocks_upbit_entry(self, mock_post):
        """신규 BUY 직접 판정(trading) 타임아웃은 엄격하게 신규 BUY를 fail-closed 차단한다."""
        import requests
        mock_post.side_effect = requests.exceptions.Timeout("Gemini API timeout")

        provider = GeminiProvider("upbit-test-key")
        result = provider.complete_json(
            "종목 매수 분석",
            ["gemini-3.5-flash-lite"],
            {"type": "object"},
            context="trading",
            timeout=15.0,
            max_tokens=500,
        )

        self.assertIsNone(result.value)
        self.assertEqual(result.error_kind, "timeout")
        block_reason = AIProviderTelemetry.get_entry_block_reason("upbit")
        self.assertIn("업비트 Gemini 분석 장애(timeout, trading)로 신규 BUY를 차단합니다.", block_reason)

    @patch("ai_provider.requests.post")
    def test_screener_rank_timeout_does_not_block_entry(self, mock_post):
        """스크리너 배치 랭킹(screener_rank) 실패는 로컬 순위 폴백이 있어 전역 BUY 게이트를 닫지 않는다."""
        import requests
        mock_post.side_effect = requests.exceptions.Timeout("Gemini API timeout")

        provider = GeminiProvider("bithumb-test-key")
        result = provider.complete_json(
            "후보 랭킹",
            ["gemini-3.1-flash-lite"],
            {"type": "object"},
            context="screener_rank",
            timeout=15.0,
            max_tokens=500,
        )

        self.assertIsNone(result.value)
        self.assertEqual(result.error_kind, "timeout")
        self.assertEqual(AIProviderTelemetry.get_entry_block_reason("bithumb"), "")
        self.assertFalse(AIProviderTelemetry.snapshot("bithumb")["entry_safety"]["entry_blocked"])

    def test_legacy_screener_rank_block_cleared_on_read(self):
        """과거 screener_rank 실패로 고착된 entry_safety는 조회 시 자동 해제·영속 정리한다."""
        with AIProviderTelemetry._lock:
            AIProviderTelemetry._ensure_configured_locked()
            AIProviderTelemetry._entry_safety["bithumb"] = AIProviderTelemetry._normalize_entry_safety({
                "entry_blocked": True,
                "status": "BLOCKED",
                "reason": "timeout",
                "context": "screener_rank",
                "model": "gemini-3.1-flash-lite",
                "updated_at": time.time(),
            })
            AIProviderTelemetry._save_state_locked()
        self.assertEqual(AIProviderTelemetry.get_entry_block_reason("bithumb"), "")
        self.assertFalse(AIProviderTelemetry.snapshot("bithumb")["entry_safety"]["entry_blocked"])

    @patch("ai_provider.requests.post")
    def test_thinking_budget_zero_injected_for_reasoning_models(self, mock_post):
        """gemini-3.7-flash 등 추론 모델 호출 시 thinkingBudget: 0 설정이 주입되어 불필요한 생각 지연을 차단한다."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": '{"regime": "NORMAL", "risk_score": 35, "recommended_cash_ratio": 0.3, "summary": "정상", "action_guideline": "운용"}'
                    }]
                }
            }]
        }
        mock_post.return_value = mock_resp

        provider = GeminiProvider("upbit-test-key")
        result = provider.complete_json(
            "프롬프트",
            ["gemini-3.7-flash"],
            MACRO_JSON_SCHEMA,
            context="macro_regime",
            timeout=15.0,
            max_tokens=500,
        )

        self.assertIsNotNone(result.value)
        call_kwargs = mock_post.call_args.kwargs
        payload = call_kwargs.get("json", {})
        gen_config = payload.get("generationConfig", {})
        self.assertIn("thinkingConfig", gen_config)
        self.assertEqual(gen_config["thinkingConfig"].get("thinkingBudget"), 0)

    def test_get_macro_candidate_models_includes_flash_lite_fallback(self):
        """get_macro_candidate_models(limit=3) 호출 시 일반 Flash뿐만 아니라 신속 폴백용 Flash-Lite가 포함된다."""
        analyzer = GeminiAnalyzer(api_key="test-key")
        candidates = analyzer.get_macro_candidate_models(limit=3)

        self.assertLessEqual(len(candidates), 3)
        # 상위 1, 2순위는 안정 Flash-Lite (3.5, 3.1)
        self.assertEqual(candidates[:2], ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
        # 순차 폴백 목록에 flash-lite가 포함되어 타임아웃 연쇄 발생을 방지
        self.assertTrue(any("flash-lite" in m for m in candidates))

    @patch("ai_provider.requests.post")
    def test_macro_regime_reaches_third_model_within_budget_after_two_failures(self, mock_post):
        """상위 2개 모델이 타임아웃과 503으로 연속 실패해도 폴백 시간 예산 내에 3순위 모델에 도달해 정상 JSON 응답을 반환한다."""
        import requests

        resp_503 = MagicMock(status_code=503, text="Service Unavailable")
        resp_503.json.return_value = {"error": {"code": 503, "message": "Service Unavailable", "status": "UNAVAILABLE"}}

        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": '{"regime": "NORMAL", "risk_score": 38, "recommended_cash_ratio": 0.3, "summary": "3순위 폴백 정상 응답", "action_guideline": "표준 매매 유지"}'
                    }]
                }
            }]
        }

        # 1순위 타임아웃, 2순위 503, 3순위 정상 응답
        mock_post.side_effect = [
            requests.exceptions.Timeout("first model timeout"),
            resp_503,
            ok_resp,
        ]

        # time.monotonic을 가짜로 진행시켜 1순위가 8초, 2순위가 2초를 소비해도 28초 예산 내 3순위에 도달함을 검증
        monotonic_values = iter([100.0, 100.0, 108.0, 108.0, 108.0, 110.0, 110.0, 110.0, 111.0])
        with patch("ai_provider.time.monotonic", side_effect=lambda: next(monotonic_values, 112.0)):
            provider = GeminiProvider("upbit-test-key")
            result = provider.complete_json(
                "거시 진단 프롬프트",
                ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash"],
                MACRO_JSON_SCHEMA,
                context="macro_regime",
                timeout=8.0,
                max_tokens=500,
            )

        self.assertIsNotNone(result.value)
        self.assertEqual(result.model, "gemini-3.6-flash")
        self.assertEqual(result.value["regime"], "NORMAL")
        self.assertEqual(mock_post.call_count, 3)

    def test_macro_fallback_models_deprioritize_hydrogen(self):
        """MACRO_FALLBACK_MODELS에서 장애 전패 모델(3.8-flash, 3.6-flash, 4-hydrogen)이 제거되고 안정 Flash-Lite만 유지된다."""
        from ai_provider import BaseGeminiProvider
        expected = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
        self.assertEqual(BaseGeminiProvider.MACRO_FALLBACK_MODELS, expected)
        self.assertEqual(GeminiAnalyzer.MACRO_FALLBACK_MODELS, expected)
        for excluded in ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"):
            self.assertNotIn(excluded, BaseGeminiProvider.MACRO_FALLBACK_MODELS)
            self.assertNotIn(excluded, GeminiAnalyzer.MACRO_FALLBACK_MODELS)


if __name__ == "__main__":
    unittest.main()
