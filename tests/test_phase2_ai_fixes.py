import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from ai_provider import AIProviderTelemetry, BithumbGeminiProvider
from groq_provider import GroqProvider
from local_llm_provider import LocalLLMProvider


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

        provider = BithumbGeminiProvider(api_key="dummy-test-key")
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"models": [{"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]}]}
        with patch("ai_provider.requests.get", return_value=mock_resp) as mock_get:
            models = provider._discover_models()
        self.assertEqual(models, ["gemini-3.5-flash-lite"])
        called_url = mock_get.call_args[0][0]
        called_headers = mock_get.call_args[1]["headers"]
        self.assertNotIn("?key=", called_url)
        self.assertEqual(called_headers.get("x-goog-api-key"), "dummy-test-key")

    def test_local_llm_unavailable_when_no_models_installed(self):
        """Ollama에 설치된 모델이 0개이면 is_available이 False를 반환하는지 검증."""
        llm = LocalLLMProvider(enabled=True, model="qwen3.5:9b")
        mock_resp = MagicMock(status_code=200, ok=True)
        mock_resp.json.return_value = {"models": []}
        with patch("local_llm_provider.requests.get", return_value=mock_resp):
            self.assertFalse(llm.is_available(force_check=True))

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
