"""Gemini 모델 쿨다운 영속화, 5xx/타임아웃 지수 백오프 및 우선순위 통일 단위 테스트."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from ai_provider import AIProviderTelemetry, BaseGeminiProvider, GeminiProvider
from gemini_analyzer import GeminiAnalyzer
from gemini_telemetry import GeminiTelemetry


class TestGeminiCooldownPersistenceAndBackoff(unittest.TestCase):
    """모델 쿨다운 디스크 영속화 및 5xx/타임아웃 지수 백오프를 검증합니다."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.cooldown_path = os.path.join(self.temp_dir, "gemini_model_cooldowns.json")
        GeminiTelemetry.configure(data_dir=self.temp_dir)
        GeminiTelemetry.reset(persist=True)
        AIProviderTelemetry.configure(data_dir=self.temp_dir, storage_filename="ai_telemetry_test.json")
        AIProviderTelemetry.reset(persist=True)
        BaseGeminiProvider.configure_cooldown_store(self.cooldown_path)
        BaseGeminiProvider.clear_cooldowns()
        GeminiAnalyzer.clear_caches()

    def tearDown(self) -> None:
        BaseGeminiProvider.clear_cooldowns()
        BaseGeminiProvider.configure_cooldown_store(None)
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        GeminiTelemetry.configure(data_dir=os.path.join(project_root, "data"))
        AIProviderTelemetry.configure(
            data_dir=os.path.join(project_root, "data"),
            storage_filename="gemini_bithumb_telemetry.json",
        )
        GeminiAnalyzer.clear_caches()

    def test_model_priority_centers_on_flash_lite_3_5(self) -> None:
        """TRADING은 구체 Flash-Lite(3.5/3.1) 우선 후 latest 최후 폴백, MACRO/BRIEFING은 Flash-Lite 2종 통일 검증."""
        expected = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
        ]
        self.assertEqual(list(BaseGeminiProvider.CONCRETE_TRADING_MODELS), expected)
        self.assertEqual(BaseGeminiProvider.TRADING_MODELS, [*expected, "gemini-flash-lite-latest"])
        self.assertEqual(BaseGeminiProvider.MACRO_FALLBACK_MODELS, expected)
        self.assertEqual(BaseGeminiProvider.BRIEFING_FALLBACK_MODELS, expected)
        self.assertEqual(GeminiAnalyzer.FALLBACK_MODELS, expected)
        self.assertEqual(GeminiAnalyzer.MACRO_FALLBACK_MODELS, expected)
        self.assertEqual(GeminiAnalyzer.BRIEFING_FALLBACK_MODELS, expected)

    def test_cooldown_persists_across_memory_reset(self) -> None:
        """재시작(메모리 초기화) 후에도 만료 전 쿨다운과 연속 실패 횟수가 복원되는지 검증."""
        provider = GeminiProvider(api_key="test-key")
        backoff_sec, failures = provider._compute_transient_backoff(
            "gemini-3.8-flash", base_sec=BaseGeminiProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
        )
        self.assertEqual(failures, 1)
        self.assertEqual(backoff_sec, 300.0)
        provider.set_model_cooldown(
            "gemini-3.8-flash", duration_sec=backoff_sec, reason="HTTP 503 서버 일시 장애 (연속 1회)",
        )
        self.assertTrue(os.path.exists(self.cooldown_path))

        # 프로세스 재시작 시뮬레이션: 디스크 파일은 유지하고 메모리 캐시만 비운다.
        BaseGeminiProvider.clear_cooldowns(clear_persisted=False)
        BaseGeminiProvider._COOLDOWN_LOADED_PATH = ""

        restarted = GeminiProvider(api_key="test-key")
        self.assertTrue(restarted.is_model_cooling_down("gemini-3.8-flash"))

        # 다음 503 실패 시 1회가 아니라 2회째(600초) 백오프로 이어져야 한다.
        next_backoff, next_failures = restarted._compute_transient_backoff(
            "gemini-3.8-flash", base_sec=BaseGeminiProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
        )
        self.assertEqual(next_failures, 2)
        self.assertEqual(next_backoff, 600.0)

    def test_server_error_exponential_backoff_and_cap_and_reset(self) -> None:
        """5xx 연속 실패 시 300 -> 600 -> 1200 -> 1800(상한) 증가 후 HTTP 200 성공 시 초기화 검증."""
        provider = GeminiProvider(api_key="test-key")
        observed: list[tuple[float, int]] = []
        for _ in range(5):
            observed.append(
                provider._compute_transient_backoff(
                    "gemini-3.5-flash-lite",
                    base_sec=BaseGeminiProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
                )
            )
        self.assertEqual(
            observed,
            [(300.0, 1), (600.0, 2), (1200.0, 3), (1800.0, 4), (1800.0, 5)],
        )

        # 성공 시 연속 실패 카운터 초기화
        provider._reset_model_failure_count("gemini-3.5-flash-lite")
        reset_sec, reset_failures = provider._compute_transient_backoff(
            "gemini-3.5-flash-lite",
            base_sec=BaseGeminiProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
        )
        self.assertEqual((reset_sec, reset_failures), (300.0, 1))

    @patch("ai_provider.requests.post")
    def test_complete_json_503_and_timeout_backoff_and_200_reset(self, mock_post: MagicMock) -> None:
        """complete_json에서 503/Timeout 시 지수 백오프가 등록되고 200 응답 시 카운터가 초기화되는지 검증."""
        provider = GeminiProvider(api_key="test-key")

        # 1차: 503 -> 300초 쿨다운
        resp_503 = MagicMock(status_code=503, headers={})
        resp_503.json.return_value = {"error": {"status": "UNAVAILABLE"}}
        resp_503.text = '{"error":{"status":"UNAVAILABLE"}}'
        mock_post.side_effect = [resp_503]

        provider.complete_json(
            prompt="test",
            models=["gemini-3.6-flash"],
            schema={"type": "object"},
            context="macro_regime",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertTrue(provider.is_model_cooling_down("gemini-3.6-flash"))
        with open(self.cooldown_path, "r", encoding="utf-8") as file:
            data = json.load(file)
        entry = data["cooldowns"]["upbit"]["gemini-3.6-flash"]
        self.assertEqual(entry["consecutive_failures"], 1)
        remaining = entry["expire_at"] - time.time()
        self.assertGreater(remaining, 280.0)
        self.assertLessEqual(remaining, 305.0)

        # 쿨다운만 강제 만료시키고 연속 실패 횟수는 유지한 채 타임아웃 발생 -> 600 * 2^(2-1) = 1200초
        provider.clear_model_cooldown("gemini-3.6-flash")
        mock_post.side_effect = [requests.exceptions.Timeout("timeout")]
        provider.complete_json(
            prompt="test",
            models=["gemini-3.6-flash"],
            schema={"type": "object"},
            context="macro_regime",
            timeout=5.0,
            max_tokens=100,
        )
        with open(self.cooldown_path, "r", encoding="utf-8") as file:
            data2 = json.load(file)
        entry2 = data2["cooldowns"]["upbit"]["gemini-3.6-flash"]
        self.assertEqual(entry2["consecutive_failures"], 2)
        remaining2 = entry2["expire_at"] - time.time()
        self.assertGreater(remaining2, 1180.0)
        self.assertLessEqual(remaining2, 1205.0)

        # 쿨다운 해제 후 200 성공 -> 연속 실패 카운터 초기화
        provider.clear_model_cooldown("gemini-3.6-flash")
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]
        }
        mock_post.side_effect = [resp_200]
        res_ok = provider.complete_json(
            prompt="test",
            models=["gemini-3.6-flash"],
            schema={"type": "object"},
            context="macro_regime",
            timeout=5.0,
            max_tokens=100,
        )
        self.assertEqual(res_ok.value, {"ok": True})
        with open(self.cooldown_path, "r", encoding="utf-8") as file:
            data3 = json.load(file)
        self.assertNotIn("gemini-3.6-flash", data3["cooldowns"].get("upbit", {}))


if __name__ == "__main__":
    unittest.main()
