"""
Unit tests for Gemini AI 429 Cooldown & Dynamic Priority Promotion.
Verifies that 429 or quota-exhausted models are skipped without HTTP requests,
and secondary models (e.g. gemini-3.1-flash-lite) are directly called.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from ai_provider import AIProviderTelemetry, BaseGeminiProvider, GeminiProvider
from gemini_analyzer import GeminiAnalyzer
from gemini_telemetry import GeminiTelemetry


class TestGeminiModelCooldown(unittest.TestCase):
    """Gemini 429 수신 시 자동 쿨다운 등록 및 차순위 모델 자동 승격 검증"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        GeminiTelemetry.configure(data_dir=self.temp_dir)
        GeminiTelemetry.reset(persist=True)
        AIProviderTelemetry.configure(data_dir=self.temp_dir, storage_filename="ai_telemetry_test.json")
        AIProviderTelemetry.reset(persist=True)
        GeminiAnalyzer.clear_caches()
        BaseGeminiProvider.clear_cooldowns()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        GeminiTelemetry.configure(data_dir=os.path.join(project_root, "data"))
        AIProviderTelemetry.configure(data_dir=os.path.join(project_root, "data"), storage_filename="gemini_bithumb_telemetry.json")
        GeminiAnalyzer.clear_caches()
        BaseGeminiProvider.clear_cooldowns()

    @patch("requests.post")
    def test_429_triggers_cooldown_and_skips_on_next_call(self, mock_post):
        """
        3.5 모델에서 429 수신 시 즉시 쿨다운 등록되고,
        다음 complete_json 호출 시 3.5에 대한 HTTP 요청을 건너뛰고 3.1로 다이렉트 호출되는지 검증
        """
        provider = GeminiProvider(api_key="test-key")

        # 1차 호출: 3.5 호출 시 429 에러 -> 3.1 폴백 성공
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "60"})
        resp_429.json.return_value = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}
        resp_429.text = '{"error": {"code": 429, "message": "Quota exceeded"}}'

        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": '{"action": "BUY", "confidence": 0.85, "reason": "3.1 fallback"}'}]}}
            ]
        }
        mock_post.side_effect = [resp_429, resp_200]

        res1 = provider.complete_json(
            prompt="analyze",
            models=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
            schema={"type": "object", "properties": {"action": {"type": "string"}}},
            context="trading",
            timeout=5.0,
            max_tokens=100,
        )

        # 3.1 모델로 정상 성공 확인
        self.assertIsNotNone(res1.value)
        self.assertEqual(res1.model, "gemini-3.1-flash-lite")
        self.assertEqual(mock_post.call_count, 2)

        # 3.5 모델이 쿨다운 상태로 등록되었는지 확인
        self.assertTrue(provider.is_model_cooling_down("gemini-3.5-flash-lite"))

        # 2차 호출: 3.5는 쿨다운 중이므로 HTTP 요청을 아예 건너뛰고 3.1로 즉시 1회만 호출해야 함
        mock_post.reset_mock()
        mock_post.side_effect = [resp_200]

        res2 = provider.complete_json(
            prompt="analyze2",
            models=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
            schema={"type": "object", "properties": {"action": {"type": "string"}}},
            context="trading",
            timeout=5.0,
            max_tokens=100,
        )

        # 3.1 모델로 즉시 성공하였고, HTTP 호출은 단 1회(3.1만 호출)여야 함
        self.assertIsNotNone(res2.value)
        self.assertEqual(res2.model, "gemini-3.1-flash-lite")
        self.assertEqual(mock_post.call_count, 1)
        first_call_url = mock_post.call_args_list[0][0][0]
        self.assertIn("gemini-3.1-flash-lite", first_call_url)
        self.assertNotIn("gemini-3.5-flash-lite", first_call_url)

    def test_quota_exhausted_skips_model_in_models_for(self):
        """
        GeminiTelemetry에서 3.5 모델 쿼터가 95%(475회)에 도달하면,
        models_for("trading")에서 3.5가 사전 제외되고 3.1만 반환되는지 검증
        """
        provider = GeminiProvider(api_key="test-key")
        provider._models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

        # 3.5 모델의 호출 횟수를 475회로 기록 (95% 임계값)
        for _ in range(475):
            GeminiTelemetry.record_api_success("gemini-3.5-flash-lite", "trading")

        # models_for 호출 시 3.5는 제외되고 3.1만 1순위로 반환되어야 함
        active_models = provider.models_for("trading", for_emergency_exit=False)
        self.assertEqual(active_models, ["gemini-3.1-flash-lite"])

    def test_all_models_quota_exhausted_returns_empty_and_fails_closed(self):
        """
        3.5와 3.1 모두 쿼터 소진 시 models_for("trading")이 빈 리스트 []를 반환하여
        신규 BUY가 안전하게 차단되는지 검증
        """
        provider = GeminiProvider(api_key="test-key")
        provider._models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

        # 3.5 및 3.1 모델 모두 475회 소진
        for _ in range(475):
            GeminiTelemetry.record_api_success("gemini-3.5-flash-lite", "trading")
            GeminiTelemetry.record_api_success("gemini-3.1-flash-lite", "trading")

        active_models = provider.models_for("trading", for_emergency_exit=False)
        self.assertEqual(active_models, [])

        # analyzer의 신규 BUY 분석 호출 시 fail-closed 차단 확인
        analyzer = GeminiAnalyzer(provider=provider)
        candle = {
            "opening_price": 100000000.0,
            "high_price": 100000000.0,
            "low_price": 100000000.0,
            "trade_price": 100000000.0,
            "candle_acc_trade_volume": 10.0,
        }
        res = analyzer.analyze(
            market="KRW-BTC",
            current_price=100000000,
            candles=[candle],
            krw_balance=1000000,
            coin_balance=0.0,
            avg_buy_price=0.0,
        )
        self.assertEqual(res["action"], "HOLD")
        self.assertEqual(res["status"], "PAUSE")
        self.assertTrue("가용 모델 없음" in res["reason"] or "쿼터" in res["reason"])
        self.assertIn("차단", res["reason"])

    def test_upbit_providers_share_cooldown_per_model(self):
        """업비트 Provider 인스턴스는 같은 모델의 쿨다운을 공유한다."""
        primary_provider = GeminiProvider(api_key="test-key")
        recovery_provider = GeminiProvider(api_key="test-key")
        model = "gemini-3.5-flash-lite"

        self.assertTrue(recovery_provider.can_call_model_safety(model))
        primary_provider.set_model_cooldown(model, duration_sec=300.0, reason="429 Rate Limit")

        self.assertTrue(primary_provider.is_model_cooling_down(model))
        self.assertTrue(recovery_provider.is_model_cooling_down(model))
        self.assertFalse(recovery_provider.can_call_model_safety(model))
        self.assertTrue(recovery_provider.can_call_model_safety("gemini-3.1-flash-lite"))

        recovery_provider.clear_model_cooldown(model)
        self.assertTrue(primary_provider.can_call_model_safety(model))

    def test_cooldown_expiration(self):
        """쿨다운 시간이 지나면 자동으로 해제되어 정상 복귀하는지 검증"""
        provider = GeminiProvider(api_key="test-key")

        # 0.05초 쿨다운 설정
        provider.set_model_cooldown("gemini-3.5-flash-lite", duration_sec=0.05, reason="Short cooldown")
        self.assertTrue(provider.is_model_cooling_down("gemini-3.5-flash-lite"))

        # 0.1초 대기 후 만료 확인
        time.sleep(0.1)
        self.assertFalse(provider.is_model_cooling_down("gemini-3.5-flash-lite"))

    @patch("ai_provider.logger.warning")
    def test_duplicate_cooldown_registration_suppresses_redundant_logging(self, mock_warning):
        """업비트 Provider가 같은 모델을 재확인해도 원인별 최초 경고만 기록한다."""
        provider = GeminiProvider(api_key="test-key")
        recovery_provider = GeminiProvider(api_key="test-key")
        model = "gemini-3.5-flash-lite"

        provider.set_model_cooldown(model, duration_sec=300.0, reason="429 Rate Limit")
        mock_warning.assert_called_once()
        recovery_provider.set_model_cooldown(model, duration_sec=300.0, reason="429 Rate Limit")
        mock_warning.assert_called_once()

        # 첫 쿼터 차단은 경고하고, 두 인스턴스의 이후 호출은 같은 차단을 재사용한다.
        BaseGeminiProvider.clear_cooldowns()
        mock_warning.reset_mock()
        for _ in range(475):
            GeminiTelemetry.record_api_success(model, "trading")

        self.assertFalse(provider.can_call_model_safety(model))
        self.assertTrue(recovery_provider.is_model_cooling_down(model))
        mock_warning.assert_called_once()
        for _ in range(5):
            self.assertFalse(provider.can_call_model_safety(model))
            self.assertFalse(recovery_provider.can_call_model_safety(model))
        mock_warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()

