"""Gemini 리포트 용도별 성공/실패 집계 단위 테스트 (대시보드 노출용)."""

import shutil
import tempfile
import unittest

from gemini_telemetry import GeminiTelemetry


class TestGeminiReportContexts(unittest.TestCase):
    """리포트 2종 집계·영속화·리셋 검증."""

    def setUp(self):
        GeminiTelemetry.reset_for_test()

    def tearDown(self):
        GeminiTelemetry.reset_for_test()

    def test_report_contexts_exclude_trading_calls(self):
        """리포트 2종만 집계되고 시장명 등 트레이딩 컨텍스트는 제외되는지 검증."""
        GeminiTelemetry.record_http_attempt("gemini-3.5-flash-lite", "daily_report", "generate_content", 200)
        GeminiTelemetry.record_http_attempt("gemini-3.5-flash-lite", "daily_report", "generate_content", 429)
        GeminiTelemetry.record_http_attempt("gemini-3.1-flash-lite", "market_context_report", "generate_content", 500)
        GeminiTelemetry.record_http_attempt("gemini-3.5-flash-lite", "KRW-BTC", "generate_content", 200)

        contexts = GeminiTelemetry.snapshot().to_dict()["contexts"]
        daily = contexts["daily_report"]
        self.assertEqual((daily["calls"], daily["success"], daily["failed"]), (2, 1, 1))
        self.assertEqual(daily["rate_limited"], 1)
        self.assertAlmostEqual(daily["failure_rate_pct"], 50.0)
        market = contexts["market_context_report"]
        self.assertEqual((market["calls"], market["success"], market["failed"]), (1, 0, 1))
        self.assertEqual(market["errors"], 1)
        self.assertAlmostEqual(market["failure_rate_pct"], 100.0)
        self.assertNotIn("KRW-BTC", contexts)

    def test_report_contexts_persist_and_reset(self):
        """용도별 집계가 재시작 후 복원되고 영속 리셋 시 초기화되는지 검증."""
        temp_dir = tempfile.mkdtemp()
        try:
            GeminiTelemetry.configure(data_dir=temp_dir)
            GeminiTelemetry.reset()
            GeminiTelemetry.record_api_success("gemini-3.5-flash-lite", "daily_report")
            GeminiTelemetry.record_rate_limited("gemini-3.1-flash-lite", "market_context_report")

            with GeminiTelemetry._lock:
                GeminiTelemetry._api_calls = 0
                GeminiTelemetry._by_model = {}
                GeminiTelemetry._by_context = {}
            GeminiTelemetry.configure(data_dir=temp_dir)
            contexts = GeminiTelemetry.snapshot().to_dict()["contexts"]
            self.assertEqual(contexts["daily_report"]["calls"], 1)
            self.assertEqual(contexts["market_context_report"]["rate_limited"], 1)

            GeminiTelemetry.reset(persist=True)
            cleared = GeminiTelemetry.snapshot().to_dict()["contexts"]
            self.assertEqual(cleared["daily_report"]["calls"], 0)
            self.assertEqual(cleared["market_context_report"]["calls"], 0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            GeminiTelemetry.reset_for_test()


if __name__ == "__main__":
    unittest.main()
