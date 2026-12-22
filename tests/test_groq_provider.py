import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from groq_provider import DEFAULT_GROQ_MODELS, GroqProvider
from groq_telemetry import GroqTelemetry


class TestGroqProvider(unittest.TestCase):
    def setUp(self):
        # 환경변수·텔레메트리·쿨다운 영속 경로 격리 (운영 data/upbit 오염 방지)
        self._orig_groq = os.environ.get("GROQ_API_KEY")
        self._orig_bt_groq = os.environ.get("BITHUMB_GROQ_API_KEY")
        self._orig_up_groq = os.environ.get("UPBIT_GROQ_API_KEY")
        for k in ["GROQ_API_KEY", "BITHUMB_GROQ_API_KEY", "UPBIT_GROQ_API_KEY"]:
            os.environ.pop(k, None)

        self._tmpdir = tempfile.TemporaryDirectory()
        self._telemetry_path = os.path.join(self._tmpdir.name, "groq_usage_daily.json")
        self._cooldown_path = os.path.join(self._tmpdir.name, "groq_model_cooldowns.json")
        GroqTelemetry.reset_for_tests("upbit", storage_path=self._telemetry_path)
        GroqProvider.configure_cooldown_store(self._cooldown_path)
        GroqProvider.clear_cooldowns()

    def tearDown(self):
        GroqProvider.clear_cooldowns()
        GroqProvider.configure_cooldown_store(None)
        GroqTelemetry.configure_storage("upbit", None, reset_memory=True)
        self._tmpdir.cleanup()

        for k, v in [
            ("GROQ_API_KEY", self._orig_groq),
            ("BITHUMB_GROQ_API_KEY", self._orig_bt_groq),
            ("UPBIT_GROQ_API_KEY", self._orig_up_groq),
        ]:
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def test_availability_and_key_resolution(self):
        # 키 없을 때
        provider = GroqProvider(exchange_scope="upbit")
        self.assertFalse(provider.is_available)
        res = provider.complete_json("test prompt")
        self.assertFalse(res.success)
        self.assertEqual(res.error_kind, "API_KEY_MISSING")

        # 업비트 전용 키 확인
        os.environ["UPBIT_GROQ_API_KEY"] = "gsk_upbit_key"
        up_provider2 = GroqProvider(exchange_scope="upbit")
        self.assertTrue(up_provider2.is_available)
        self.assertEqual(up_provider2._api_key, "gsk_upbit_key")

        # 공용 GROQ_API_KEY가 설정되어 있어도 거래소 전용 키가 없으면 격리 원칙에 따라 비활성(False)
        for k in ["BITHUMB_GROQ_API_KEY", "UPBIT_GROQ_API_KEY"]:
            os.environ.pop(k, None)
        os.environ["GROQ_API_KEY"] = "gsk_shared_legacy_key"
        self.assertFalse(GroqProvider(exchange_scope="upbit").is_available)
        self.assertFalse(GroqProvider(exchange_scope="bithumb").is_available)

    @patch("requests.post")
    def test_complete_json_success(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"regime": "NORMAL", "risk_score": 40, "recommended_cash_ratio": 0.3, "market_summary": "정상 안정세", "action_guideline": "분할 매매"}'
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="bithumb")
        schema = {
            "required": ["regime", "risk_score", "recommended_cash_ratio", "market_summary", "action_guideline"]
        }
        result = provider.complete_json("analyze btc", schema=schema)

        self.assertTrue(result.success)
        self.assertIsInstance(result.value, dict)
        self.assertEqual(result.value["regime"], "NORMAL")
        self.assertEqual(result.value["risk_score"], 40)
        self.assertEqual(result.model, DEFAULT_GROQ_MODELS[0])
        self.assertEqual(provider.success_calls, 1)

    @patch("requests.post")
    def test_model_fallback_on_429(self, mock_post):
        # 첫 번째 모델 429 -> 두 번째 모델 성공 및 첫 번째 모델 쿨다운 등록
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.headers = {"Retry-After": "90"}
        resp_429.json.return_value = {"error": {"code": "rate_limit_exceeded", "message": "RPM exceeded"}}

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "choices": [{"message": {"content": '{"regime": "BULL_TREND"}'}}]
        }

        mock_post.side_effect = [resp_429, resp_200]

        provider = GroqProvider(api_key="gsk_dummy_key")
        result = provider.complete_json("prompt", models=["model-1", "model-2"])

        self.assertTrue(result.success)
        self.assertEqual(result.model, "model-2")
        self.assertEqual(result.value.get("regime"), "BULL_TREND")
        self.assertEqual(provider.total_calls, 2)
        self.assertEqual(provider.failed_calls, 1)
        self.assertEqual(provider.success_calls, 1)
        self.assertTrue(provider.is_model_cooling_down("model-1"))

    @patch("requests.post")
    def test_complete_json_max_tokens_and_error_logging(self, mock_post):
        """payload에 max_tokens 2048이 포함되고 400 에러 시 safe error detail이 추출되는지 검증"""
        resp_400 = MagicMock()
        resp_400.status_code = 400
        resp_400.json.return_value = {
            "error": {"code": "json_validate_failed", "message": "Failed to validate JSON"}
        }
        mock_post.return_value = resp_400

        provider = GroqProvider(api_key="gsk_dummy_key")
        result = provider.complete_json("prompt", models=["test-model"])

        self.assertFalse(result.success)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.error_kind, "HTTP_400")

        # 전송된 payload의 max_tokens 검증
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["max_tokens"], 2048)

    def test_default_models_resilience(self):
        """기본 Groq 모델 목록에 유효한 성능순 모델들이 포함되어 있는지 검증"""
        self.assertIn("openai/gpt-oss-120b", DEFAULT_GROQ_MODELS)
        self.assertIn("qwen/qwen3.8-27b", DEFAULT_GROQ_MODELS)
        self.assertIn("openai/gpt-oss-20b", DEFAULT_GROQ_MODELS)
        self.assertNotIn("groq/compound", DEFAULT_GROQ_MODELS)
        self.assertNotIn("groq/compound-mini", DEFAULT_GROQ_MODELS)
        self.assertNotIn("llama-3.3-70b-versatile", DEFAULT_GROQ_MODELS)
        self.assertNotIn("llama-3.1-8b-instant", DEFAULT_GROQ_MODELS)
        self.assertEqual(DEFAULT_GROQ_MODELS[0], "openai/gpt-oss-120b")
        self.assertEqual(DEFAULT_GROQ_MODELS[1], "qwen/qwen3.8-27b")
        self.assertGreaterEqual(len(DEFAULT_GROQ_MODELS), 3)

    def test_session_pooling_reuses_single_session_and_closes(self):
        """프로덕션 경로(requests.post 미모킹)에서 단일 Session과 HTTPAdapter 커넥션 풀을 재사용한다."""
        provider = GroqProvider(api_key="gsk_dummy_key", pool_maxsize=12)

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

        fake_session = requests.Session()
        with patch.object(requests, "Session", return_value=fake_session) as mock_session_cls:
            with patch.object(fake_session, "post", return_value=resp_200) as mock_session_post:
                r1 = provider.complete_json("p1", models=["openai/gpt-oss-120b"], task="screener_rank")
                r2 = provider.complete_text("p2", models=["openai/gpt-oss-120b"], task="market_briefing")

        self.assertTrue(r1.success)
        self.assertTrue(r2.success)
        # 두 번 호출해도 Session은 1회만 생성되어 재사용되어야 한다.
        mock_session_cls.assert_called_once()
        self.assertEqual(mock_session_post.call_count, 2)
        adapter = fake_session.get_adapter("https://api.groq.com")
        self.assertEqual(adapter._pool_maxsize, 12)

        provider.close()
        self.assertIsNone(provider._http_session)

    def test_cooldown_persistence_across_restart_and_exponential_backoff(self):
        """재시작(메모리 초기화) 후에도 쿨다운·연속 실패 횟수가 복원되고 5xx/Timeout 지수 백오프가 동작한다."""
        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")

        # 5xx 지수 백오프: 180 -> 360 -> 720 -> 1440 -> 1800(상한)
        observed = [
            provider._compute_transient_backoff(
                "openai/gpt-oss-120b",
                base_sec=GroqProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
            )
            for _ in range(5)
        ]
        self.assertEqual(
            observed,
            [(180.0, 1), (360.0, 2), (720.0, 3), (1440.0, 4), (1800.0, 5)],
        )
        provider.set_model_cooldown(
            "openai/gpt-oss-120b",
            duration_sec=180.0,
            reason="HTTP 503 서버 일시 장애 (연속 5회)",
        )
        self.assertTrue(os.path.exists(self._cooldown_path))

        # 재시작 시뮬레이션: 디스크 유지, 메모리 캐시 초기화
        GroqProvider.clear_cooldowns(clear_persisted=False)
        GroqProvider._COOLDOWN_LOADED_PATHS.clear()

        restarted = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")
        self.assertTrue(restarted.is_model_cooling_down("openai/gpt-oss-120b"))
        next_dur, next_failures = restarted._compute_transient_backoff(
            "openai/gpt-oss-120b",
            base_sec=GroqProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
        )
        self.assertEqual((next_dur, next_failures), (1800.0, 6))

        # 성공 시 연속 실패 카운터 초기화
        restarted._reset_model_failure_count("openai/gpt-oss-120b")
        reset_dur, reset_failures = restarted._compute_transient_backoff(
            "openai/gpt-oss-120b",
            base_sec=GroqProvider.SERVER_ERROR_BASE_COOLDOWN_SEC,
        )
        self.assertEqual((reset_dur, reset_failures), (180.0, 1))

    @patch("requests.post")
    def test_cooling_down_model_skipped_and_timeout_backoff_registered(self, mock_post):
        """쿨다운 중인 모델은 HTTP 호출 없이 건너뛰고, Timeout 시 지수 백오프가 기록된다."""
        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")

        # 1차 호출: 1번 모델 Timeout -> 2번 모델 성공
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        mock_post.side_effect = [requests.Timeout("read timed out"), resp_200]

        res1 = provider.complete_json("prompt", models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertTrue(res1.success)
        self.assertEqual(res1.model, "qwen/qwen3.8-27b")
        self.assertTrue(provider.is_model_cooling_down("openai/gpt-oss-120b"))

        with open(self._cooldown_path, "r", encoding="utf-8") as fp:
            saved = json.load(fp)
        entry = saved["cooldowns"]["upbit"]["openai/gpt-oss-120b"]
        self.assertEqual(entry["consecutive_failures"], 1)
        remaining = entry["expire_at"] - time.time()
        self.assertGreater(remaining, 280.0)
        self.assertLessEqual(remaining, 305.0)

        # 2차 호출: 1번 모델은 HTTP 호출 없이 스킵되고 바로 2번 모델만 호출되어야 한다.
        mock_post.reset_mock()
        mock_post.side_effect = [resp_200]
        res2 = provider.complete_json("prompt", models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertTrue(res2.success)
        self.assertEqual(res2.model, "qwen/qwen3.8-27b")
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(mock_post.call_args[1]["json"]["model"], "qwen/qwen3.8-27b")

        # 모든 모델이 쿨다운이면 HTTP 호출 없이 ALL_MODELS_COOLING_DOWN 반환
        provider.set_model_cooldown("qwen/qwen3.8-27b", duration_sec=60.0, reason="429 Rate Limit")
        mock_post.reset_mock()
        res3 = provider.complete_json("prompt", models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertFalse(res3.success)
        self.assertEqual(res3.error_kind, "ALL_MODELS_COOLING_DOWN")
        self.assertEqual(res3.latency_sec, 0.0)
        mock_post.assert_not_called()

    @patch("requests.post")
    def test_daily_429_sets_utc_midnight_cooldown(self, mock_post):
        """TPD/RPD 일일 한도 429 응답은 일반 60초가 아닌 UTC 자정까지 쿨다운을 등록한다."""
        resp_daily_429 = MagicMock(status_code=429, headers={})
        resp_daily_429.json.return_value = {
            "error": {
                "code": "rate_limit_exceeded",
                "message": "Rate limit reached for tokens per day (TPD)",
            }
        }
        mock_post.return_value = resp_daily_429

        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")
        res = provider.complete_json("prompt", models=["openai/gpt-oss-120b"])
        self.assertFalse(res.success)
        self.assertEqual(res.error_kind, "RATE_LIMIT_EXCEEDED")

        with open(self._cooldown_path, "r", encoding="utf-8") as fp:
            saved = json.load(fp)
        reason = saved["cooldowns"]["upbit"]["openai/gpt-oss-120b"]["reason"]
        self.assertIn("일일 쿼터", reason)

    @patch("requests.post")
    def test_proactive_tpd_and_rpd_quota_guard(self, mock_post):
        """TPD/RPD 안전선(평시 95%, 긴급 98%) 도달 시 HTTP 호출 전 차순위 모델로 자동 승격한다."""
        # 1번 모델 TPD 190,000 (95% 안전선 도달) 시뮬레이션
        GroqTelemetry.record_call(
            exchange_scope="upbit",
            model="openai/gpt-oss-120b",
            success=True,
            latency_sec=0.5,
            task="market_intelligence",
            status_code=200,
            total_tokens=190000,
        )
        self.assertFalse(GroqTelemetry.can_call_model("openai/gpt-oss-120b", "upbit"))
        # 긴급 호출(98% = 196,000)은 여전히 허용
        self.assertTrue(GroqTelemetry.can_call_model("openai/gpt-oss-120b", "upbit", for_emergency=True))

        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "choices": [{"message": {"content": '{"regime": "NORMAL"}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }
        mock_post.return_value = resp_200

        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")
        # 평시 호출: 1번 모델은 HTTP 호출 없이 스킵되고 2번 모델(qwen3.8-27b) 호출
        res = provider.complete_json(
            "prompt",
            models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
            task="market_intelligence",
        )
        self.assertTrue(res.success)
        self.assertEqual(res.model, "qwen/qwen3.8-27b")
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(mock_post.call_args[1]["json"]["model"], "qwen/qwen3.8-27b")

        # 긴급 호출(for_emergency=True): 1번 모델의 사전 차단 쿨다운이 해제되며 호출 허용
        mock_post.reset_mock()
        res_emerg = provider.complete_json(
            "urgent",
            models=["openai/gpt-oss-120b"],
            task="holding_eval",
            for_emergency=True,
        )
        self.assertTrue(res_emerg.success)
        self.assertEqual(res_emerg.model, "openai/gpt-oss-120b")
        self.assertEqual(mock_post.call_count, 1)

        # 모든 모델이 TPD 안전선 초과 시 HTTP 호출 없이 QUOTA_EXHAUSTED 반환
        GroqTelemetry.record_call(
            exchange_scope="upbit",
            model="qwen/qwen3.8-27b",
            success=True,
            latency_sec=0.5,
            status_code=200,
            total_tokens=195000,
        )
        mock_post.reset_mock()
        res_exhausted = provider.complete_json(
            "prompt",
            models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        )
        self.assertFalse(res_exhausted.success)
        self.assertEqual(res_exhausted.error_kind, "QUOTA_EXHAUSTED")
        mock_post.assert_not_called()

    @patch("requests.post")
    def test_task_reasoning_effort_mapping_and_400_retry_fallback(self, mock_post):
        """태스크별 reasoning_effort 주입, 모델별 호환 변환, 400 미지원 시 자동 제거 재시도를 검증한다."""
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "choices": [{"message": {"content": '{"rankings": []}'}}],
        }
        mock_post.return_value = resp_200

        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")

        # 1) 경량 태스크(screener_rank) -> low
        provider.complete_json("p", models=["openai/gpt-oss-120b"], task="screener_rank")
        self.assertEqual(mock_post.call_args[1]["json"].get("reasoning_effort"), "low")

        # 2) 심층 태스크(entry_eval) -> medium
        provider.complete_json("p", models=["openai/gpt-oss-120b"], task="entry_eval")
        self.assertEqual(mock_post.call_args[1]["json"].get("reasoning_effort"), "medium")

        # 3) 명시 오버라이드(high) 우선 적용
        provider.complete_json(
            "p",
            models=["openai/gpt-oss-120b"],
            task="screener_rank",
            reasoning_effort="high",
        )
        self.assertEqual(mock_post.call_args[1]["json"].get("reasoning_effort"), "high")

        # 4) none 요청: gpt-oss는 low로 안전 매핑, qwen3는 none 유지
        provider.complete_json("p", models=["openai/gpt-oss-120b"], reasoning_effort="none")
        self.assertEqual(mock_post.call_args[1]["json"].get("reasoning_effort"), "low")
        provider.complete_json("p", models=["qwen/qwen3.8-27b"], reasoning_effort="none")
        self.assertEqual(mock_post.call_args[1]["json"].get("reasoning_effort"), "none")

        # 5) 미지원 모델 패밀리는 reasoning_effort 미포함
        provider.complete_json("p", models=["llama-custom-model"], task="entry_eval")
        self.assertNotIn("reasoning_effort", mock_post.call_args[1]["json"])

        # 6) reasoning_effort 관련 HTTP 400 시 파라미터 제거 후 1회 재시도해 성공
        resp_400_reasoning = MagicMock(status_code=400)
        resp_400_reasoning.json.return_value = {
            "error": {
                "code": "invalid_request_error",
                "message": "reasoning_effort is not supported for this model",
            }
        }
        mock_post.reset_mock()
        mock_post.side_effect = [resp_400_reasoning, resp_200]
        res_retry = provider.complete_json("p", models=["qwen/qwen3.8-27b"], task="entry_eval")
        self.assertTrue(res_retry.success)
        self.assertEqual(mock_post.call_count, 2)
        self.assertIn("reasoning_effort", mock_post.call_args_list[0][1]["json"])
        self.assertNotIn("reasoning_effort", mock_post.call_args_list[1][1]["json"])

    @patch("requests.post")
    def test_complete_text_404_503_cooldown_and_get_available_models(self, mock_post):
        """complete_text에서 404/503 쿨다운, reasoning_effort 주입 및 get_available_models 필터링을 검증한다."""
        resp_404 = MagicMock(status_code=404)
        resp_404.json.return_value = {"error": {"code": "model_not_found", "message": "not found"}}
        resp_503 = MagicMock(status_code=503)
        resp_503.json.return_value = {"error": {"code": "service_unavailable", "message": "busy"}}
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "choices": [{"message": {"content": "시황 브리핑 본문"}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 40, "total_tokens": 90},
        }
        mock_post.side_effect = [resp_404, resp_503, resp_200]

        provider = GroqProvider(api_key="gsk_dummy_key", exchange_scope="upbit")
        res = provider.complete_text(
            "브리핑 생성",
            models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
            task="market_briefing",
        )
        self.assertTrue(res.success)
        self.assertEqual(res.model, "openai/gpt-oss-20b")
        self.assertEqual(res.value, "시황 브리핑 본문")
        self.assertEqual(mock_post.call_args_list[2][1]["json"].get("reasoning_effort"), "low")

        # 404/503 실패 모델은 제외되고 정상 모델만 가용 목록에 남아야 한다.
        available = provider.get_available_models()
        self.assertEqual(available, ["openai/gpt-oss-20b"])


if __name__ == "__main__":
    unittest.main()
