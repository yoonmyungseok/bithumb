"""GroqTelemetry 일일 누적, 토큰 파싱, 거래소 격리 및 대시보드 연동 단위 테스트."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(PROJECT_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from groq_provider import GroqProvider
from groq_telemetry import GroqTelemetry


class TestGroqTelemetry(unittest.TestCase):
    """GroqTelemetry의 스코프 격리, 토큰 집계, 영속화 및 롤오버를 검증한다."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.upbit_path = os.path.join(self.tmpdir.name, "upbit_groq.json")
        self.bithumb_path = os.path.join(self.tmpdir.name, "bithumb_groq.json")
        self.cooldown_path = os.path.join(self.tmpdir.name, "groq_model_cooldowns.json")
        GroqTelemetry.reset_for_tests("upbit", storage_path=self.upbit_path)
        GroqTelemetry.reset_for_tests("bithumb", storage_path=self.bithumb_path)
        GroqProvider.configure_cooldown_store(self.cooldown_path)
        GroqProvider.clear_cooldowns()

    def tearDown(self) -> None:
        GroqProvider.clear_cooldowns()
        GroqProvider.configure_cooldown_store(None)
        GroqTelemetry.configure_storage("upbit", None, reset_memory=True)
        self.tmpdir.cleanup()

    def test_scope_isolation_and_persistence(self) -> None:
        """업비트 단독 운영에서 모든 스코프가 upbit으로 정규화되고 호출·토큰·오류 통계가 파일로 영속화된다."""
        GroqTelemetry.reset_for_tests("upbit", storage_path=self.upbit_path)
        GroqTelemetry.record_call(
            exchange_scope="upbit",
            model="openai/gpt-oss-120b",
            success=True,
            latency_sec=0.45,
            task="market_intelligence",
            status_code=200,
            prompt_tokens=300,
            completion_tokens=120,
            total_tokens=420,
        )
        # 업비트 단독 운영: bithumb 스코프 입력도 upbit 단일 스코프로 정규화된다.
        GroqTelemetry.record_call(
            exchange_scope="bithumb",
            model="qwen/qwen3.8-27b",
            success=False,
            latency_sec=1.2,
            task="analysis_24h",
            error_kind="RATE_LIMIT_EXCEEDED",
            status_code=429,
        )

        up_snap = GroqTelemetry.snapshot("upbit")
        bt_snap = GroqTelemetry.snapshot("bithumb")

        self.assertEqual(up_snap["total_calls"], 2)
        self.assertEqual(up_snap["success_calls"], 1)
        self.assertEqual(up_snap["failed_calls"], 1)
        self.assertEqual(up_snap["rate_limited"], 1)
        self.assertEqual(up_snap["last_error"], "RATE_LIMIT_EXCEEDED")
        self.assertEqual(up_snap["total_tokens"], 420)
        self.assertEqual(up_snap["models"]["openai/gpt-oss-120b"]["total_tokens"], 420)
        self.assertEqual(up_snap["by_task"]["market_intelligence"]["calls"], 1)
        self.assertEqual(up_snap["by_task"]["analysis_24h"]["calls"], 1)
        self.assertEqual(bt_snap["total_calls"], up_snap["total_calls"])

        # 디스크 재적재 후에도 누적 유지 확인
        GroqTelemetry.configure_storage("upbit", self.upbit_path, reset_memory=True)
        reloaded = GroqTelemetry.snapshot("upbit", refresh_from_disk=False)
        self.assertEqual(reloaded["total_calls"], 2)
        self.assertEqual(reloaded["total_tokens"], 420)

    def test_groq_provider_records_tokens_and_errors(self) -> None:
        """GroqProvider 호출 시 성공 토큰과 429 폴백 오류가 GroqTelemetry에 기록된다."""
        provider = GroqProvider(api_key="dummy-groq-key", exchange_scope="upbit")

        resp_429 = MagicMock()
        resp_429.status_code = 429

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "choices": [{"message": {"content": '{"regime": "NORMAL"}'}}],
            "usage": {"prompt_tokens": 150, "completion_tokens": 50, "total_tokens": 200},
        }

        with patch("groq_provider.requests.post", side_effect=[resp_429, resp_200]):
            result = provider.complete_json("테스트 프롬프트", task="market_intelligence")

        self.assertTrue(result.success)
        snap = GroqTelemetry.snapshot("upbit")
        self.assertEqual(snap["total_calls"], 2)
        self.assertEqual(snap["success_calls"], 1)
        self.assertEqual(snap["failed_calls"], 1)
        self.assertEqual(snap["rate_limited"], 1)
        self.assertEqual(snap["total_tokens"], 200)
        self.assertEqual(snap["last_error"], "")

    def test_utc_date_rollover_resets_counters(self) -> None:
        """UTC 기준 날짜가 바뀌면 일일 호출·토큰 카운터가 초기화된다."""
        with patch("groq_telemetry.get_groq_quota_date_str", return_value="2026-12-11"):
            GroqTelemetry.reset_for_tests("upbit", storage_path=self.upbit_path)
            GroqTelemetry.record_call(
                exchange_scope="upbit",
                model="openai/gpt-oss-120b",
                success=True,
                latency_sec=0.3,
                total_tokens=500,
            )
            self.assertEqual(GroqTelemetry.snapshot("upbit")["total_tokens"], 500)

        with patch("groq_telemetry.get_groq_quota_date_str", return_value="2026-12-12"):
            snap = GroqTelemetry.snapshot("upbit")
            self.assertEqual(snap["quota_date"], "2026-12-12")
            self.assertEqual(snap["total_calls"], 0)
            self.assertEqual(snap["total_tokens"], 0)

    def test_market_briefing_prefers_groq_before_gemini(self) -> None:
        """generate_market_briefing이 Groq 성공 시 Gemini를 호출하지 않고 Groq 결과를 반환한다."""
        from gemini_analyzer import GeminiAnalyzer

        analyzer = GeminiAnalyzer(api_key="dummy-gemini-key")
        mock_groq_resp = MagicMock()
        mock_groq_resp.status_code = 200
        mock_groq_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": "• [거시 시황]: BTC 횡보 안정\n• [계좌 진단]: 현금 비중 양호\n• [전략 제언]: 분할 접근 유지"
                    }
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 60, "total_tokens": 160},
        }
        with patch.dict(os.environ, {"UPBIT_GROQ_API_KEY": "dummy-groq-key"}):
            with patch("groq_provider.requests.post", return_value=mock_groq_resp):
                with patch.object(analyzer.provider, "complete_text") as mock_gemini_text:
                    briefing = analyzer.generate_market_briefing(
                        exchange_name="업비트",
                        total_equity=1000000.0,
                        daily_pnl_krw=10000.0,
                        daily_pnl_pct=1.0,
                        held_positions_desc="없음",
                        macro_diag={"regime": "NORMAL", "risk_score": 40, "summary": "안정"},
                        fng_desc="중립",
                    )

        self.assertIn("[거시 시황]", briefing)
        mock_gemini_text.assert_not_called()
        snap = GroqTelemetry.snapshot("upbit")
        self.assertEqual(snap["by_task"]["market_briefing"]["calls"], 1)
        self.assertEqual(snap["total_tokens"], 160)

    def test_rpd_and_tpd_quota_guard_thresholds(self) -> None:
        """모델별 RPD(95%/98%) 및 TPD(95%/98%) 안전선 판정과 estimated_tokens 반영을 검증한다."""
        for _ in range(950):
            GroqTelemetry.record_call(
                exchange_scope="upbit",
                model="openai/gpt-oss-20b",
                success=True,
                latency_sec=0.1,
                total_tokens=10,
            )

        normal = GroqTelemetry.get_model_quota_status("openai/gpt-oss-20b", "upbit")
        self.assertFalse(normal["allowed"])
        self.assertEqual(normal["reason"], "RPD_LIMIT_REACHED")

        emerg = GroqTelemetry.get_model_quota_status(
            "openai/gpt-oss-20b",
            "upbit",
            for_emergency=True,
        )
        self.assertTrue(emerg["allowed"])

        # estimated_tokens가 TPD 안전선을 넘으면 사전 차단
        GroqTelemetry.record_call(
            exchange_scope="upbit",
            model="qwen/qwen3.8-27b",
            success=True,
            latency_sec=0.2,
            total_tokens=188000,
        )
        self.assertTrue(GroqTelemetry.can_call_model("qwen/qwen3.8-27b", "upbit", estimated_tokens=1000))
        self.assertFalse(GroqTelemetry.can_call_model("qwen/qwen3.8-27b", "upbit", estimated_tokens=3000))


if __name__ == "__main__":
    unittest.main()
