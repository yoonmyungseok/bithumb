import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from ai_provider import AIProviderTelemetry, GeminiProvider
from gemini_observer import GeminiObserverProvider
from groq_provider import GroqProvider


class Phase2AIFixesTests(unittest.TestCase):
    def setUp(self):
        AIProviderTelemetry.reset()

    def tearDown(self):
        AIProviderTelemetry.reset()

    def test_daily_quota_and_pacing_budget_reflect_actual_api_calls(self):
        """snapshot의 최상위 api_calls를 읽어 쿼터/페이싱 예산이 정상 축소되는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            AIProviderTelemetry.configure(data_dir=tmpdir, storage_filename="telemetry.json")
            for _ in range(720):
                AIProviderTelemetry.record("gemini", "bithumb", "gemini-3.5-flash-lite", "test", 200, 10.0)

            budget = AIProviderTelemetry.get_daily_quota_budget("bithumb")
            self.assertEqual(budget["api_calls"], 720)
            self.assertTrue(budget["is_tight"])
            self.assertFalse(budget["is_critical"])

            pacing = AIProviderTelemetry.get_pacing_budget("bithumb")
            self.assertLess(pacing["remaining_budget"], 1000)

    def test_entry_block_reason_expires_and_persists_to_source_state(self):
        """max_age_sec 만료 시 복사본이 아닌 원본 _entry_safety 상태가 해제/저장되는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            AIProviderTelemetry.configure(data_dir=tmpdir, storage_filename="telemetry.json")
            AIProviderTelemetry.record_entry_safety(
                "upbit",
                blocked=True,
                reason="rate_limited",
                context="test",
            )
            AIProviderTelemetry._entry_safety["upbit"]["updated_at"] = time.time() - 400.0
            reason = AIProviderTelemetry.get_entry_block_reason("upbit", max_age_sec=300.0)
            self.assertEqual(reason, "")
            # 다시 max_age_sec 없이 조회해도 차단 해제 상태가 유지되어야 한다.
            self.assertEqual(AIProviderTelemetry.get_entry_block_reason("upbit"), "")

    def test_gemini_uses_header_instead_of_query_key_and_no_lock_growth(self):
        """Gemini 요청이 ?key= 대신 x-goog-api-key 헤더를 사용하고 lock 파일이 커지지 않는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = os.path.join(tmpdir, "telemetry.json")
            AIProviderTelemetry.configure(data_dir=tmpdir, storage_filename="telemetry.json")
            AIProviderTelemetry.record("gemini", "bithumb", "gemini-3.5-flash-lite", "test", 200, 10.0)
            AIProviderTelemetry.record("gemini", "bithumb", "gemini-3.5-flash-lite", "test", 200, 10.0)
            lock_size = os.path.getsize(f"{storage}.lock")
            if os.name != "nt":
                self.assertEqual(lock_size, 0)

        provider = GeminiProvider(api_key="dummy-test-key")
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"models": [{"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]}]}
        with patch("ai_provider.requests.get", return_value=mock_resp) as mock_get:
            models = provider._discover_models()
        self.assertEqual(models, ["gemini-3.5-flash-lite"])
        called_url = mock_get.call_args[0][0]
        called_headers = mock_get.call_args[1]["headers"]
        self.assertNotIn("?key=", called_url)
        self.assertEqual(called_headers.get("x-goog-api-key"), "dummy-test-key")

    def test_observer_unavailable_without_api_key(self):
        """Gemini API 키가 없으면 관찰 Provider가 비가용으로 평가되는지 검증."""
        with patch("gemini_observer.get_observer_api_key", return_value=""):
            provider = GeminiObserverProvider(timeout=5.0)
            self.assertFalse(provider.is_available())
            result = provider.complete_json("test", task="observer_test")
            self.assertFalse(result.success)
            self.assertEqual(result.error_kind, "NO_API_KEY")

    def test_observer_skips_gemini_when_quota_tight(self):
        """총 쿼터가 빠듯하면 HTTP 호출 없이 관찰 건너뜀을 반환하는지 검증."""
        with patch("gemini_observer.get_observer_api_key", return_value="dummy-key"), \
             patch("gemini_observer.observer_quota_relaxed", return_value=False), \
             patch("gemini_observer.requests.post") as mock_post:
            provider = GeminiObserverProvider(timeout=5.0)
            self.assertFalse(provider.is_available())
            result = provider.complete_text("test", task="observer_test")
            self.assertFalse(result.success)
            self.assertEqual(result.error_kind, "QUOTA_TIGHT_OBSERVER_SKIP")
            mock_post.assert_not_called()

    def test_groq_schema_validation_checks_type_and_enum(self):
        """GroqProvider 스키마 검증이 필드 존재뿐 아니라 타입과 enum까지 검증하는지 검증."""
        schema = {
            "required": ["regime"],
            "properties": {
                "regime": {"type": "string", "enum": ["RISK_ON", "NORMAL", "RISK_OFF"]},
                "confidence": {"type": "number"},
            },
        }
        self.assertFalse(GroqProvider._validate_schema({"regime": "INVALID"}, schema))
        self.assertFalse(GroqProvider._validate_schema({"regime": "NORMAL", "confidence": "high"}, schema))
        self.assertTrue(GroqProvider._validate_schema({"regime": "NORMAL", "confidence": 0.8}, schema))


if __name__ == "__main__":
    unittest.main()
