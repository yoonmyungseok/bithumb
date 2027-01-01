"""[전략 분석] 읽기 전용 로컬 AI 진단기 및 GET /api/analytics/advisor 단위 테스트."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from typing import Any

from analytics_advisor import (
    ADVISOR_ALLOWED_KEYS,
    StrategyAnalyticsAdvisor,
    build_advisor_prompt,
    build_sanitized_advisor_payload,
    validate_advisor_output,
)
from dashboard_server import UnifiedDashboardServer


class _FakeObserverProvider:
    def __init__(self, *, available: bool = True, result: Any = None, exc: Exception | None = None):
        self._available = available
        self._result = result
        self._exc = exc
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return self._available

    def complete_json(self, prompt: str, **kwargs):
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        if self._exc is not None:
            raise self._exc
        return self._result


class _FakeResult:
    def __init__(self, *, success: bool, value=None, model: str = "gemini-3.5-flash-lite", error_kind: str = ""):
        self.success = success
        self.value = value
        self.model = model
        self.error_kind = error_kind


class _FakeAnalyticsService:
    def __init__(self, funnel: dict[str, Any], kpi: dict[str, Any]):
        self._funnel = funnel
        self._kpi = kpi

    def get_entry_funnel(self, days: int = 14) -> dict[str, Any]:
        return dict(self._funnel, days=days)

    def get_kpi_matrix(self, days: int = 90) -> dict[str, Any]:
        return dict(self._kpi, days=days)


def _sample_funnel(total_scans: int = 120) -> dict[str, Any]:
    return {
        "success": True,
        "exchange": "upbit",
        "days": 14,
        "total_scans": total_scans,
        "buy_executed": 4,
        "stages": [
            {"key": "total_scans", "label": "전체 후보 스캔", "count": total_scans, "pct": 100.0},
            {"key": "buy_executed", "label": "최종 매수 승인/제출", "count": 4, "pct": 3.33},
        ],
        "top_block_reasons": [
            {"label": "호가 잔량비 미달", "count": 50, "pct": 41.7, "hint": "orderbook"},
        ],
        "generated_at": 1700000000.0,
    }


def _sample_kpi(total_trades: int = 12) -> dict[str, Any]:
    return {
        "success": True,
        "exchange": "upbit",
        "days": 14,
        "summary": {
            "total_trades": total_trades,
            "win_trades": 5,
            "win_rate_pct": 41.7,
            "total_pnl_krw": -12345.0,
            "avg_pnl_pct": -0.45,
            "profit_factor": 0.82,
        },
        "by_exit_reason": [
            {"label": "TRAILING_STOP", "count": 7, "win_rate_pct": 57.1, "avg_pnl_pct": 0.7, "total_pnl_krw": 4000.0},
        ],
        "by_regime": [
            {"label": "RISK_OFF", "count": 9, "win_rate_pct": 33.3, "avg_pnl_pct": -0.8, "total_pnl_krw": -9000.0},
        ],
        "by_hold_duration": [],
        "by_hour_block": [],
        "generated_at": 1700000001.0,
    }


class TestStrategyAnalyticsAdvisor(unittest.TestCase):
    def setUp(self):
        self.current_params = {
            "TRAILING_START_PCT": 0.05,
            "TRAILING_STOP_PCT": 0.045,
            "MAX_ALT_ALLOC_PCT": 0.30,
            "MIN_ALT_ALLOC_PCT": 0.20,
            "MAX_TOTAL_EXPOSURE_PCT": 0.90,
        }

    def test_allowed_keys_match_backtest_and_schema(self):
        self.assertEqual(
            set(ADVISOR_ALLOWED_KEYS),
            {
                "TRAILING_START_PCT",
                "TRAILING_STOP_PCT",
                "MAX_ALT_ALLOC_PCT",
                "MIN_ALT_ALLOC_PCT",
                "MAX_TOTAL_EXPOSURE_PCT",
            },
        )

    def test_sanitized_payload_omits_absolute_krw(self):
        payload = build_sanitized_advisor_payload(
            exchange="upbit",
            days=14,
            funnel=_sample_funnel(),
            kpi=_sample_kpi(),
            current_params=self.current_params,
        )
        prompt = build_advisor_prompt(payload)
        self.assertNotIn("-12345", prompt)
        self.assertNotIn("total_pnl_krw", prompt)
        self.assertIn("TRAILING_START_PCT", prompt)

    def test_validate_output_filters_invalid_out_of_range_and_conflict(self):
        raw = {
            "summary": "트레일링 조기 청산 비중이 높습니다.\n확인 권장.",
            "bottlenecks": [
                {"area": "exit", "title": "트레일링 조기 청산", "evidence": "7건 평균 +0.7%"},
                {"area": "unknown", "title": "기타", "evidence": "근거"},
            ],
            "proposed_changes": [
                # 허용 + 유효
                {"key": "TRAILING_START_PCT", "proposed_value": 0.06, "reason": "추세 추종 여유 확보", "confidence": "HIGH"},
                # 미허용 키 -> 폐기
                {"key": "ALPHA_BUY_THRESHOLD", "proposed_value": 65, "reason": "미지원", "confidence": "HIGH"},
                # 범위 초과 -> 폐기
                {"key": "TRAILING_STOP_PCT", "proposed_value": 0.99, "reason": "범위 초과", "confidence": "HIGH"},
                # 현재값과 동일 -> 폐기
                {"key": "MAX_TOTAL_EXPOSURE_PCT", "proposed_value": 0.90, "reason": "동일", "confidence": "LOW"},
                # MIN > MAX 충돌 (현재 MAX=0.30) -> 폐기
                {"key": "MIN_ALT_ALLOC_PCT", "proposed_value": 0.34, "reason": "충돌", "confidence": "MEDIUM"},
            ],
            "observation_only_hints": ["호가 잔량비 필터 관측 필요"],
        }
        validated = validate_advisor_output(raw, self.current_params)
        self.assertIsNotNone(validated)
        self.assertNotIn("\n", validated["summary"])
        self.assertEqual([p["key"] for p in validated["proposed_changes"]], ["TRAILING_START_PCT"])
        self.assertEqual(validated["bottlenecks"][1]["area"], "entry")

    def test_insufficient_data_skips_llm(self):
        fake_llm = _FakeObserverProvider(result=_FakeResult(success=True, value={}))
        advisor = StrategyAnalyticsAdvisor(local_provider=fake_llm)
        svc = _FakeAnalyticsService(_sample_funnel(total_scans=5), _sample_kpi(total_trades=1))
        res = advisor.diagnose(svc, exchange="upbit", days=7, current_params=self.current_params)
        self.assertEqual(res["status"], "insufficient_data")
        self.assertEqual(len(fake_llm.calls), 0)

    def test_llm_success_cache_and_fallback(self):
        good_value = {
            "summary": "트레일링 시작 수익률을 높여 비교 검증하세요.",
            "bottlenecks": [{"area": "exit", "title": "조기 청산", "evidence": "7건 평균 +0.7%"}],
            "proposed_changes": [
                {"key": "TRAILING_START_PCT", "proposed_value": 0.065, "reason": "수익 폭 확장 검증", "confidence": "MEDIUM"}
            ],
            "observation_only_hints": ["호가 잔량비 차단은 관측 전용입니다."],
        }
        fake_llm = _FakeObserverProvider(result=_FakeResult(success=True, value=good_value, model="gemini-3.5-flash-lite"))
        advisor = StrategyAnalyticsAdvisor(local_provider=fake_llm, cache_ttl_sec=300.0, refresh_cooldown_sec=30.0)
        svc = _FakeAnalyticsService(_sample_funnel(), _sample_kpi())

        first = advisor.diagnose(svc, exchange="upbit", days=14, current_params=self.current_params)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["source"], "gemini")
        self.assertFalse(first["cached"])
        self.assertEqual(first["candidate_params"], {"TRAILING_START_PCT": 0.065})
        self.assertEqual(len(fake_llm.calls), 1)
        self.assertEqual(fake_llm.calls[0]["kwargs"]["task"], "analytics_advisor")

        # 동일 캐시 키 -> 재호출 없음
        second = advisor.diagnose(svc, exchange="upbit", days=14, current_params=self.current_params)
        self.assertTrue(second["cached"])
        self.assertEqual(len(fake_llm.calls), 1)

        # 관찰 Gemini 미가동 -> 결정론적 폴백
        down_llm = _FakeObserverProvider(available=False)
        advisor_fb = StrategyAnalyticsAdvisor(local_provider=down_llm)
        fb = advisor_fb.diagnose(svc, exchange="upbit", days=14, current_params=self.current_params)
        self.assertEqual(fb["status"], "fallback")
        self.assertEqual(fb["source"], "rule_fallback")
        self.assertEqual(fb["proposed_changes"], [])
        self.assertIn("호가 잔량비 미달", fb["bottlenecks"][0]["title"])

    def test_dashboard_http_endpoint_advisor(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server = UnifiedDashboardServer(
                upbit_api_url="http://127.0.0.1:17980",
                alert_log_dir=tmpdir,
                reports_dir=tmpdir,
                analysis_24h_dir=tmpdir,
                enabled_exchanges=["upbit"],
            )
            server._analytics_services["upbit"] = _FakeAnalyticsService(_sample_funnel(), _sample_kpi())
            server.analytics_advisor = StrategyAnalyticsAdvisor(
                local_provider=_FakeObserverProvider(available=False)
            )
            server.port = 0
            httpd = server.create_http_server() if hasattr(server, "create_http_server") else None
            if httpd is None:
                # create_http_server가 없는 경우 직접 메서드 계약 검증
                res = server.get_analytics_advisor(exchange="upbit", days=14, refresh=False)
                self.assertTrue(res["success"])
                self.assertEqual(res["status"], "fallback")
                return
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/analytics/advisor?exchange=upbit&days=14",
                    timeout=3,
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(data["success"])
                    self.assertEqual(data["status"], "fallback")
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
