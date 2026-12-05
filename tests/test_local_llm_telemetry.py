"""로컬 LLM 일일 사용량 텔레메트리 및 대시보드 모니터링 연동 단위 테스트."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from src.dashboard_server import UnifiedDashboardServer
from src.local_llm_provider import LocalLLMProvider
from src.local_llm_telemetry import LocalLLMTelemetry


class LocalLLMTelemetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._storage_path = os.path.join(self._tmp_dir.name, "local_llm_usage_daily.json")
        LocalLLMTelemetry.reset_for_tests(self._storage_path)

    def tearDown(self):
        LocalLLMTelemetry.reset_for_tests()
        self._tmp_dir.cleanup()

    def test_record_call_and_disk_persistence(self):
        """성공·실패 호출이 용도별·오류별·지연시간과 함께 기록되고 파일에 영속화된다."""
        LocalLLMTelemetry.record_call(
            model="qwen3.5:9b",
            success=True,
            latency_sec=1.5,
            task="external_briefing",
            prompt_chars=400,
            response_chars=120,
        )
        LocalLLMTelemetry.record_call(
            model="qwen3.5:9b",
            success=False,
            latency_sec=4.5,
            task="daily_report",
            error_kind="TIMEOUT",
            prompt_chars=800,
            response_chars=0,
        )

        snap = LocalLLMTelemetry.get_snapshot(refresh_from_disk=False)
        self.assertEqual(snap["total_calls"], 2)
        self.assertEqual(snap["success_calls"], 1)
        self.assertEqual(snap["failed_calls"], 1)
        self.assertEqual(snap["success_rate_pct"], 50.0)
        self.assertAlmostEqual(snap["avg_latency_sec"], 3.0, places=3)
        self.assertAlmostEqual(snap["last_latency_sec"], 4.5, places=3)
        self.assertAlmostEqual(snap["max_latency_sec"], 4.5, places=3)
        self.assertEqual(snap["prompt_chars_total"], 1200)
        self.assertEqual(snap["response_chars_total"], 120)
        self.assertEqual(snap["by_task"]["external_briefing"]["success"], 1)
        self.assertEqual(snap["by_task"]["daily_report"]["failed"], 1)
        self.assertEqual(snap["by_error"]["TIMEOUT"], 1)

        # 파일 재적재 시 동일 상태 복원 확인
        LocalLLMTelemetry.configure_storage(self._storage_path, reset_memory=True)
        reloaded = LocalLLMTelemetry.get_snapshot(refresh_from_disk=False)
        self.assertEqual(reloaded["total_calls"], 2)
        self.assertEqual(reloaded["by_error"]["TIMEOUT"], 1)

    @patch("src.local_llm_provider.requests.post")
    @patch("src.local_llm_provider.requests.get")
    def test_provider_records_telemetry_and_exposes_monitoring_status(self, mock_get, mock_post):
        """LocalLLMProvider 호출 시 텔레메트리가 자동 기록되고 모니터링 스냅샷이 반환된다."""
        tags_resp = MagicMock()
        tags_resp.status_code = 200
        tags_resp.ok = True
        tags_resp.json.return_value = {"models": [{"name": "qwen3.5:9b"}]}
        mock_get.return_value = tags_resp

        chat_resp = MagicMock()
        chat_resp.status_code = 200
        chat_resp.json.return_value = {
            "message": {
                "content": json.dumps({
                    "mood": "NEUTRAL",
                    "summary_ko": "김프 안정세",
                    "watch_point_ko": "환율 변동 유의",
                })
            }
        }
        mock_post.return_value = chat_resp

        provider = LocalLLMProvider(enabled=True, model="qwen3.5:9b")
        res = provider.complete_json("테스트 프롬프트", task="external_briefing")
        self.assertTrue(res.success)

        status = provider.get_monitoring_status(check_health=True)
        self.assertTrue(status["enabled"])
        self.assertTrue(status["available"])
        self.assertEqual(status["model"], "qwen3.5:9b")
        self.assertEqual(status["total_calls"], 1)
        self.assertEqual(status["success_calls"], 1)
        self.assertEqual(status["by_task"]["external_briefing"]["calls"], 1)

    def test_dashboard_server_exposes_local_llm_monitoring_in_status(self):
        """UnifiedDashboardServer.get_aggregated_status가 local_llm 모니터링 필드를 포함한다."""
        with patch.object(UnifiedDashboardServer, "fetch_exchange_status", return_value={
            "online": False,
            "exchange": "upbit",
            "api_usage": {"exchange": {}, "gemini": {}},
        }):
            server = UnifiedDashboardServer(
                port=0,
                host="127.0.0.1",
                enabled_exchanges=["upbit"],
                alert_log_dir=self._tmp_dir.name,
                reports_dir=self._tmp_dir.name,
                analysis_24h_dir=self._tmp_dir.name,
            )
            with patch.object(server, "get_local_llm_status", return_value={
                "enabled": True,
                "available": True,
                "model": "qwen3.5:9b",
                "total_calls": 3,
                "success_calls": 3,
                "failed_calls": 0,
                "success_rate_pct": 100.0,
            }):
                combined = server.get_aggregated_status()

        self.assertIn("local_llm", combined)
        self.assertEqual(combined["local_llm"]["model"], "qwen3.5:9b")
        self.assertEqual(combined["combined"]["api_usage"]["local_llm"]["total_calls"], 3)


if __name__ == "__main__":
    unittest.main()
