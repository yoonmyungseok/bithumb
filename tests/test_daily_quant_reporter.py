"""일일 퀀트 성과 분석 보고서 생성기 및 폴백/재시도 단위 테스트."""

import datetime
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.daily_quant_reporter import (
    GEMINI_FLASH_CANDIDATE_MODELS,
    DailyQuantReportGenerator,
    request_gemini_flash_text,
)

from gemini_telemetry import GeminiTelemetry


class TestDailyQuantReportGenerator(unittest.TestCase):
    """DailyQuantReportGenerator 단위 테스트."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.output_dir = Path(self.tmp_dir.name)
        self.start_dt = datetime.datetime(2026, 11, 6, 9, 0, 0)
        self.end_dt = datetime.datetime(2026, 11, 7, 8, 59, 59)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_candidate_list_synced_with_trading_flash_lite_models(self):
        """후보 목록이 트레이딩 경로의 안정 Flash-Lite 2종과 일치하는지 검증."""
        self.assertEqual(
            list(GEMINI_FLASH_CANDIDATE_MODELS),
            ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        )
        for model in GEMINI_FLASH_CANDIDATE_MODELS:
            self.assertNotIn("pro", model.lower(), f"Pro 모델이 포함되어 있습니다: {model}")
            self.assertIn("flash-lite", model.lower(), f"Flash-Lite 계열이 아닙니다: {model}")

    @patch("src.daily_quant_reporter.analyze_exchange_data")
    @patch("src.daily_quant_reporter.fetch_btc_macro")
    @patch.object(DailyQuantReportGenerator, "_call_gemini_flash")
    def test_gemini_flash_success(self, mock_gemini, mock_btc, mock_ex):
        """1단계: Gemini Flash 성공 시 보고서 저장 및 성공 반환 검증."""
        mock_btc.return_value = {"open": 100, "close": 101, "change_pct": 1.0, "summary": "안정"}
        mock_ex.return_value = {
            "start_equity": 1000000.0,
            "total_trades": 2,
            "win_trades": 2,
            "loss_trades": 0,
            "even_trades": 0,
            "win_rate": 100.0,
            "total_pnl": 5000.0,
            "pnl_pct_on_equity": 0.5,
            "rr_ratio": 2.0,
            "total_fee": 100.0,
            "mdd_pct": 0.1,
            "mdd_krw": 1000.0,
        }
        mock_gemini.return_value = ("# 암호화폐 퀀트 매매 성과 분석 보고서 (24시간 롤링)\nGemini Flash 분석 내용", "gemini-3.5-flash")

        generator = DailyQuantReportGenerator(output_dir=self.output_dir, groq_api_key="")
        outcome = generator.generate(start_dt=self.start_dt, end_dt=self.end_dt)

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.used_provider, "gemini_flash")
        self.assertEqual(outcome.used_model, "gemini-3.5-flash")
        self.assertFalse(outcome.needs_retry)
        self.assertTrue(os.path.exists(outcome.report_filepath))
        with open(outcome.report_filepath, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertIn("Gemini Flash 분석 내용", content)

    @patch("src.daily_quant_reporter.analyze_exchange_data")
    @patch("src.daily_quant_reporter.fetch_btc_macro")
    @patch.object(DailyQuantReportGenerator, "_call_gemini_flash")
    @patch.object(DailyQuantReportGenerator, "_call_groq")
    def test_gemini_fail_groq_fallback_success(self, mock_groq, mock_gemini, mock_btc, mock_ex):
        """2단계: Gemini Flash 실패 시 Groq 폴백 호출 성공 검증."""
        mock_btc.return_value = {"open": 100, "close": 101, "change_pct": 1.0, "summary": "안정"}
        mock_ex.return_value = None
        mock_gemini.return_value = (None, "GEMINI_FLASH_FAILED")
        mock_groq.return_value = ("# 암호화폐 퀀트 매매 성과 분석 보고서 (24시간 롤링)\nGroq 폴백 분석 내용", "openai/gpt-oss-120b")

        generator = DailyQuantReportGenerator(output_dir=self.output_dir)
        outcome = generator.generate(start_dt=self.start_dt, end_dt=self.end_dt)

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.used_provider, "groq")
        self.assertEqual(outcome.used_model, "openai/gpt-oss-120b")
        self.assertFalse(outcome.needs_retry)
        self.assertTrue(os.path.exists(outcome.report_filepath))
        with open(outcome.report_filepath, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertIn("Groq 폴백 분석 내용", content)

    @patch("src.daily_quant_reporter.analyze_exchange_data")
    @patch("src.daily_quant_reporter.fetch_btc_macro")
    @patch.object(DailyQuantReportGenerator, "_call_gemini_flash")
    @patch.object(DailyQuantReportGenerator, "_call_groq")
    @patch.object(DailyQuantReportGenerator, "_call_local_llm")
    def test_all_llm_fail_template_fallback_and_retry(self, mock_local_llm, mock_groq, mock_gemini, mock_btc, mock_ex):
        """4단계: Gemini Flash, Groq 및 로컬 LLM 모두 실패 시 팩트 템플릿 발행 및 30분 재시도 플래그 설정 검증."""
        mock_btc.return_value = {"open": 100, "close": 101, "change_pct": 1.0, "summary": "안정"}
        mock_ex.return_value = {
            "start_equity": 1000000.0,
            "total_trades": 0,
            "win_trades": 0,
            "loss_trades": 0,
            "even_trades": 0,
            "win_rate": 0.0,
            "total_pnl": 0.0,
            "pnl_pct_on_equity": 0.0,
            "rr_ratio": 0.0,
            "total_fee": 0.0,
            "mdd_pct": 0.0,
            "mdd_krw": 0.0,
        }
        mock_gemini.return_value = (None, "GEMINI_FLASH_FAILED")
        mock_groq.return_value = (None, "GROQ_FAILED")
        mock_local_llm.return_value = (None, "LOCAL_LLM_UNAVAILABLE")

        generator = DailyQuantReportGenerator(output_dir=self.output_dir)
        outcome = generator.generate(start_dt=self.start_dt, end_dt=self.end_dt)

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.used_provider, "template")
        self.assertTrue(outcome.needs_retry)
        self.assertEqual(outcome.retry_delay_minutes, 30)
        self.assertTrue(os.path.exists(outcome.report_filepath))
        with open(outcome.report_filepath, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertIn("정량 팩트 데이터 기반 템플릿", content)

    @patch("src.daily_quant_reporter.analyze_exchange_data")
    @patch("src.daily_quant_reporter.fetch_btc_macro")
    @patch.object(DailyQuantReportGenerator, "_call_gemini_flash")
    @patch.object(DailyQuantReportGenerator, "_call_groq")
    @patch.object(DailyQuantReportGenerator, "_call_local_llm")
    def test_single_enabled_exchange_upbit_excludes_bithumb(
        self, mock_local_llm, mock_groq, mock_gemini, mock_btc, mock_ex
    ):
        """ENABLED_EXCHANGES=upbit일 때 빗썸 DB 조회·프롬프트·템플릿에서 빗썸이 제외되는지 검증."""
        mock_btc.return_value = {"open": 100, "close": 101, "change_pct": 1.0, "summary": "안정"}
        mock_ex.return_value = {
            "start_equity": 1000000.0,
            "total_trades": 1,
            "win_trades": 1,
            "loss_trades": 0,
            "even_trades": 0,
            "win_rate": 100.0,
            "total_pnl": 3000.0,
            "pnl_pct_on_equity": 0.3,
            "rr_ratio": 999.0,
            "total_fee": 75.0,
            "mdd_pct": 0.0,
            "mdd_krw": 0.0,
        }
        captured_prompts = []

        def _capture_prompt(prompt, timeout=20.0):
            captured_prompts.append(prompt)
            return None, "GEMINI_FLASH_FAILED"

        mock_gemini.side_effect = _capture_prompt
        mock_groq.return_value = (None, "GROQ_FAILED")
        mock_local_llm.return_value = (None, "LOCAL_LLM_UNAVAILABLE")

        with patch.dict(os.environ, {"ENABLED_EXCHANGES": "upbit"}):
            generator = DailyQuantReportGenerator(output_dir=self.output_dir, groq_api_key="")
            outcome = generator.generate(start_dt=self.start_dt, end_dt=self.end_dt)

        self.assertTrue(outcome.success)
        # 업비트 DB만 1회 호출되고 빗썸 DB는 호출되지 않아야 함
        self.assertEqual(mock_ex.call_count, 1)
        called_db_path = str(mock_ex.call_args[0][0])
        self.assertIn("upbit", called_db_path)

        # 프롬프트 검증
        self.assertEqual(len(captured_prompts), 1)
        prompt = captured_prompts[0]
        self.assertIn("### [업비트 (Upbit)]", prompt)
        self.assertNotIn("### [빗썸 (Bithumb)]", prompt)
        self.assertNotIn("빗썸 통계:", prompt)
        self.assertIn("업비트 단독 운영", prompt)

        # 템플릿 폴백 결과 검증
        self.assertIn("### [업비트 (Upbit)]", outcome.content)
        self.assertNotIn("빗썸", outcome.content)


class TestGeminiFlashCallGuards(unittest.TestCase):
    """리포트 Gemini 호출의 헤더 인증·쿼터 가드·시도 기록 검증."""

    def setUp(self):
        GeminiTelemetry.reset_for_test()

    @staticmethod
    def _ok_response(text, finish="STOP"):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [{"finishReason": finish, "content": {"parts": [{"text": text}]}}]
        }
        return mock_resp

    def test_uses_header_auth_and_records_attempt(self):
        """API 키를 쿼리스트링 대신 헤더로 전달하고 시도를 기록하는지 검증."""
        before = GeminiTelemetry.snapshot().api_calls
        with patch("src.daily_quant_reporter.requests.post") as mock_post:
            mock_post.return_value = self._ok_response("x" * 250)
            text, finish = request_gemini_flash_text(
                "dummy-key", "gemini-3.5-flash-lite", "prompt", 5.0, "daily_report"
            )
        self.assertEqual(text, "x" * 250)
        self.assertEqual(finish, "STOP")
        url = mock_post.call_args.args[0]
        self.assertNotIn("key=", url)
        self.assertEqual(mock_post.call_args.kwargs.get("headers"), {"x-goog-api-key": "dummy-key"})
        self.assertEqual(GeminiTelemetry.snapshot().api_calls, before + 1)

    def test_quota_exhausted_model_skips_http(self):
        """쿼터 소진 모델은 HTTP 호출 없이 건너뛰는지 검증."""
        with patch.object(GeminiTelemetry, "can_call_model", return_value=False):
            with patch("src.daily_quant_reporter.requests.post") as mock_post:
                text, finish = request_gemini_flash_text(
                    "dummy-key", "gemini-3.5-flash-lite", "prompt", 5.0, "daily_report"
                )
        self.assertIsNone(text)
        self.assertEqual(finish, "")
        mock_post.assert_not_called()

    def test_daily_gate_rejects_short_response(self):
        """일일 리포트 200자 미달 응답을 다음 후보 없이 실패로 처리하는지 검증."""
        with tempfile.TemporaryDirectory() as tmp:
            generator = DailyQuantReportGenerator(
                output_dir=tmp, gemini_api_key="dummy-key", groq_api_key=""
            )
            with patch(
                "src.daily_quant_reporter.request_gemini_flash_text",
                return_value=("too short", "STOP"),
            ):
                content, error = generator._call_gemini_flash("prompt", timeout=5.0)
        self.assertIsNone(content)
        self.assertEqual(error, "GEMINI_FLASH_FAILED")


if __name__ == "__main__":
    unittest.main()
