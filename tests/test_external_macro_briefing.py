"""읽기 전용 관찰 Gemini 어댑터 및 외부 거시·김치 프리미엄 브리핑 테스트."""

from __future__ import annotations

import ast
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(PROJECT_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from external_macro_briefing import (
    _REMOTE_CALENDAR_CACHE,
    EXTERNAL_BRIEFING_LLM_SCHEMA,
    ExternalMacroBriefingService,
    calculate_kimchi_premium_pct,
    classify_kimchi_premium_status,
    evaluate_macro_calendar,
    fetch_remote_macro_calendar_events,
    localize_macro_event_title,
)
from gemini_observer import (
    GeminiObserverProvider,
    ObserverResult,
    _extract_json_object,
)


def _fake_telemetry(*, relaxed: bool = True, allowed: bool = True):
    """관찰 Gemini 단위 테스트용 쿼터 가드 스텁을 생성한다."""
    fake = MagicMock()
    fake.get_daily_quota_budget.return_value = {"is_tight": not relaxed}
    fake.can_call_model.return_value = allowed
    return fake


def _gemini_ok_payload(text: str) -> dict:
    return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}]}


class GeminiObserverProviderTests(unittest.TestCase):
    def test_observer_max_quota_pct_default_and_clamp(self):
        import gemini_observer

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_OBSERVER_MAX_QUOTA_PCT", None)
            self.assertEqual(gemini_observer.observer_max_quota_pct(), 0.70)
        with patch.dict(os.environ, {"GEMINI_OBSERVER_MAX_QUOTA_PCT": "0.5"}):
            self.assertEqual(gemini_observer.observer_max_quota_pct(), 0.5)
        with patch.dict(os.environ, {"GEMINI_OBSERVER_MAX_QUOTA_PCT": "0.99"}):
            self.assertEqual(gemini_observer.observer_max_quota_pct(), 0.90)
        with patch.dict(os.environ, {"GEMINI_OBSERVER_MAX_QUOTA_PCT": "0.01"}):
            self.assertEqual(gemini_observer.observer_max_quota_pct(), 0.05)
        with patch.dict(os.environ, {"GEMINI_OBSERVER_MAX_QUOTA_PCT": "nan"}):
            self.assertEqual(gemini_observer.observer_max_quota_pct(), 0.70)
        with patch.dict(os.environ, {"GEMINI_OBSERVER_MAX_QUOTA_PCT": "invalid"}):
            self.assertEqual(gemini_observer.observer_max_quota_pct(), 0.70)

    def test_observer_quota_relaxed_uses_ratio_threshold(self):
        import gemini_observer

        def _budget(calls: int) -> MagicMock:
            fake = MagicMock()
            fake.get_daily_quota_budget.return_value = {"api_calls": calls, "quota_limit": 1000}
            fake.can_call_model.return_value = True
            return fake

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_OBSERVER_MAX_QUOTA_PCT", None)
            with patch.object(gemini_observer, "GeminiTelemetry", _budget(699)):
                self.assertTrue(gemini_observer.observer_quota_relaxed())
            with patch.object(gemini_observer, "GeminiTelemetry", _budget(700)):
                self.assertFalse(gemini_observer.observer_quota_relaxed())

    def test_extract_json_object_strips_fences(self):
        raw = '```json\n{"mood": "NEUTRAL", "summary_ko": "요약"}\n```'
        self.assertEqual(
            _extract_json_object(raw),
            {"mood": "NEUTRAL", "summary_ko": "요약"},
        )
        self.assertIsNone(_extract_json_object("응답 없음"))

    @patch("gemini_observer.requests.post")
    def test_complete_json_uses_header_key_and_quota_guard(self, mock_post):
        import gemini_observer

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _gemini_ok_payload(
            json.dumps(
                {
                    "mood": "CAUTION",
                    "summary_ko": "김프가 6%대로 과열 경계 구간입니다.",
                    "watch_point_ko": "국내 프리미엄 축소 변동성에 유의하세요.",
                },
                ensure_ascii=False,
            )
        )
        mock_post.return_value = mock_resp

        with patch.object(gemini_observer, "GeminiTelemetry", _fake_telemetry()), \
            patch.object(gemini_observer, "get_observer_api_key", return_value="dummy-key"):
            provider = GeminiObserverProvider(timeout=10.0)
            self.assertTrue(provider.is_available())
            res = provider.complete_json("테스트 프롬프트", schema=EXTERNAL_BRIEFING_LLM_SCHEMA)

        self.assertTrue(res.success)
        self.assertEqual(res.model, "gemini-3.5-flash-lite")
        self.assertIsInstance(res.value, dict)
        self.assertEqual(res.value["mood"], "CAUTION")

        called_headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(called_headers.get("x-goog-api-key"), "dummy-key")
        self.assertNotIn("?key=", mock_post.call_args[0][0])

    @patch("gemini_observer.requests.post")
    def test_complete_json_returns_parsed_dict_without_schema_gate(self, mock_post):
        """스키마 검증은 호출자가 담당하므로 어댑터는 파싱된 dict를 그대로 반환한다."""
        import gemini_observer

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _gemini_ok_payload('{"mood": "INVALID_MOOD", "summary_ko": "ok"}')
        mock_post.return_value = mock_resp

        with patch.object(gemini_observer, "GeminiTelemetry", _fake_telemetry()), \
            patch.object(gemini_observer, "get_observer_api_key", return_value="dummy-key"):
            provider = GeminiObserverProvider(timeout=10.0)
            res = provider.complete_json("테스트", schema=EXTERNAL_BRIEFING_LLM_SCHEMA)

        self.assertTrue(res.success)
        self.assertEqual(res.value["mood"], "INVALID_MOOD")

    @patch("gemini_observer.requests.post")
    def test_complete_json_handles_network_error_fail_open(self, mock_post):
        import requests

        import gemini_observer

        mock_post.side_effect = requests.ConnectionError("offline")
        with patch.object(gemini_observer, "GeminiTelemetry", _fake_telemetry()), \
            patch.object(gemini_observer, "get_observer_api_key", return_value="dummy-key"):
            provider = GeminiObserverProvider(timeout=5.0)
            res = provider.complete_json("테스트", schema=EXTERNAL_BRIEFING_LLM_SCHEMA)
            self.assertFalse(res.success)
            self.assertEqual(res.error_kind, "CONNECTION_ERROR")


class ExternalMacroBriefingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_ext_macro_")
        self.calendar_path = os.path.join(self.temp_dir, "macro_events.json")
        with open(self.calendar_path, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "pre_window_minutes": 30,
                    "post_window_minutes": 15,
                    "events": [
                        {
                            "id": "us_cpi_test",
                            "name": "미국 CPI 발표",
                            "impact": "HIGH",
                            "timestamp_utc": "2026-12-10T13:30:00Z",
                        }
                    ],
                },
                fp,
                ensure_ascii=False,
            )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_kimchi_premium_calculation_and_classification(self):
        # 100,000 USD * 1,400 KRW = 140,000,000 KRW -> 국내 148,400,000 KRW = +6.00%
        kp = calculate_kimchi_premium_pct(148_400_000.0, 100_000.0, 1_400.0)
        self.assertEqual(kp, 6.0)
        status, label = classify_kimchi_premium_status(kp)
        self.assertEqual(status, "OVERHEAT_WARN")
        self.assertIn("+6.00%", label)

        self.assertEqual(classify_kimchi_premium_status(8.5)[0], "EXTREME_OVERHEAT")
        self.assertEqual(classify_kimchi_premium_status(-1.5)[0], "REVERSE_PREMIUM")
        self.assertEqual(classify_kimchi_premium_status(1.2)[0], "NORMAL")
        self.assertIsNone(calculate_kimchi_premium_pct(0.0, 100_000.0, 1_400.0))

    def test_macro_calendar_event_window_and_countdown(self):
        # 발표 20분 전 -> 변동성 주의 구간 활성
        now_active = datetime(2026, 12, 10, 13, 10, 0, tzinfo=timezone.utc)
        cal_active = evaluate_macro_calendar(
            now_utc=now_active,
            calendar_path=self.calendar_path,
            include_remote_feed=False,
        )
        self.assertTrue(cal_active["available"])
        self.assertTrue(cal_active["event_window_active"])
        self.assertEqual(cal_active["active_event"]["name"], "미국 CPI 발표")
        self.assertEqual(cal_active["calendar_source"], "local_only")

        # 발표 5시간 전 -> 주의 구간 비활성, 24시간 내 임박
        now_before = datetime(2026, 12, 10, 8, 30, 0, tzinfo=timezone.utc)
        cal_before = evaluate_macro_calendar(
            now_utc=now_before,
            calendar_path=self.calendar_path,
            include_remote_feed=False,
        )
        self.assertFalse(cal_before["event_window_active"])
        self.assertTrue(cal_before["upcoming_24h"])
        self.assertEqual(cal_before["hours_to_next_event"], 5.0)

    @patch("external_macro_briefing.requests.get")
    def test_remote_macro_calendar_sync_filters_caches_and_deduplicates(self, mock_get):
        _REMOTE_CALENDAR_CACHE.update({"events": [], "source": "", "fetched_at": 0.0})
        cache_path = os.path.join(self.temp_dir, "remote_cal_cache.json")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            # 비USD / Low Impact -> 필터링되어야 함
            {"title": "Retail Sales y/y", "country": "JPY", "date": "2026-12-10T01:00:00-05:00", "impact": "Low"},
            {"title": "ECB Press Conference", "country": "EUR", "date": "2026-12-10T08:45:00-05:00", "impact": "High"},
            # 로컬 캘린더(2026-12-10T13:30:00Z = 08:30-05:00)와 동일 시각 CPI -> 중복 제거 + 원격 우선
            {"title": "CPI m/m", "country": "USD", "date": "2026-12-10T08:30:00-05:00", "impact": "High", "forecast": "0.3%", "previous": "0.2%"},
            # 2027년 2월 이후 신규 이벤트 -> 로컬 JSON에 없어도 자동 수집되어야 함
            {"title": "Federal Funds Rate", "country": "USD", "date": "2027-03-17T14:00:00-04:00", "impact": "High", "forecast": "3.75%", "previous": "4.00%"},
        ]
        mock_get.return_value = mock_resp

        events, src = fetch_remote_macro_calendar_events(ttl_sec=21600.0, cache_path=cache_path, force_refresh=True)
        self.assertEqual(src, "remote_feed")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["name"], localize_macro_event_title("CPI m/m"))
        self.assertEqual(events[1]["timestamp_utc"], "2027-03-17T18:00:00Z")
        self.assertTrue(os.path.exists(cache_path))

        # TTL 이내 재호출 시 메모리 캐시 적중 -> HTTP 재요청 없음
        events_cached, src_cached = fetch_remote_macro_calendar_events(ttl_sec=21600.0, cache_path=cache_path)
        self.assertEqual(len(events_cached), 2)
        self.assertEqual(mock_get.call_count, 1)

        # 병합 및 중복 제거 검증 (2026-12-10 13:30Z CPI는 1건만 남아야 함)
        cal_merged = evaluate_macro_calendar(
            now_utc=datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc),
            calendar_path=self.calendar_path,
            include_remote_feed=True,
            remote_cache_path=cache_path,
        )
        self.assertIn("local", cal_merged["calendar_source"])
        self.assertEqual(len(cal_merged["upcoming_events_24h"]), 1)
        self.assertEqual(cal_merged["upcoming_events_24h"][0]["forecast"], "0.3%")

        # 로컬 일정(2027년 1월)이 지난 2027년 3월에도 원격 피드 이벤트가 잡히는지 검증
        cal_2027 = evaluate_macro_calendar(
            now_utc=datetime(2027, 3, 17, 17, 45, 0, tzinfo=timezone.utc),
            calendar_path=self.calendar_path,
            include_remote_feed=True,
            remote_cache_path=cache_path,
        )
        self.assertTrue(cal_2027["event_window_active"])
        self.assertEqual(cal_2027["active_event"]["name"], "미국 FOMC 기준금리 결정")

    @patch("external_macro_briefing.requests.get")
    def test_remote_macro_calendar_falls_back_to_disk_cache_on_http_429(self, mock_get):
        _REMOTE_CALENDAR_CACHE.update({"events": [], "source": "", "fetched_at": 0.0})
        cache_path = os.path.join(self.temp_dir, "disk_fallback_cache.json")
        with open(cache_path, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "fetched_at": 1000.0,  # 만료된 타임스탬프 (7일 이내 조건 테스트용으로 최근 시각 대신 현재-72000 사용)
                    "events": [
                        {
                            "id": "cached_fomc",
                            "name": "미국 FOMC 기준금리 결정",
                            "impact": "HIGH",
                            "timestamp_utc": "2027-03-17T18:00:00Z",
                            "source": "remote_feed",
                        }
                    ],
                },
                fp,
            )
        # 7일 이내 만료 캐시로 재설정
        import time as _time

        with open(cache_path, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "fetched_at": _time.time() - 72000.0,
                    "events": [
                        {
                            "id": "cached_fomc",
                            "name": "미국 FOMC 기준금리 결정",
                            "impact": "HIGH",
                            "timestamp_utc": "2027-03-17T18:00:00Z",
                            "source": "remote_feed",
                        }
                    ],
                },
                fp,
            )

        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_get.return_value = mock_resp

        events, src = fetch_remote_macro_calendar_events(ttl_sec=21600.0, cache_path=cache_path)
        self.assertEqual(src, "remote_cached")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], "cached_fomc")

    def test_briefing_service_uses_observer_gemini_and_preserves_exchange_isolation(self):
        fake_llm = MagicMock(spec=GeminiObserverProvider)
        fake_llm.is_available.return_value = True
        fake_llm.complete_json.return_value = ObserverResult(
            value={
                "mood": "CAUTION",
                "summary_ko": "빗썸 김치 프리미엄이 +6.00%로 다소 높습니다.",
                "watch_point_ko": "국내 프리미엄 축소 변동성에 유의하세요.",
            },
            model="gemini-3.5-flash-lite",
            success=True,
            latency_sec=0.85,
        )

        bt_dir = os.path.join(self.temp_dir, "bithumb")
        up_dir = os.path.join(self.temp_dir, "upbit")

        bt_svc = ExternalMacroBriefingService(
            exchange_scope="bithumb",
            data_dir=bt_dir,
            calendar_path=self.calendar_path,
            llm_provider=fake_llm,
        )
        up_svc = ExternalMacroBriefingService(
            exchange_scope="upbit",
            data_dir=up_dir,
            calendar_path=self.calendar_path,
            llm_provider=fake_llm,
        )

        now_dt = datetime(2026, 12, 10, 8, 30, 0, tzinfo=timezone.utc)
        bt_res = bt_svc.refresh_briefing(
            krw_btc_price=148_400_000.0,
            global_btc_usd=100_000.0,
            usd_krw_rate=1_400.0,
            now_utc=now_dt,
        )
        up_res = up_svc.refresh_briefing(
            krw_btc_price=142_800_000.0,
            global_btc_usd=100_000.0,
            usd_krw_rate=1_400.0,
            now_utc=now_dt,
        )

        self.assertTrue(bt_res["read_only"])
        self.assertFalse(bt_res["affects_trading"])
        self.assertTrue(bt_res["llm_used"])
        self.assertEqual(bt_res["kimchi_premium_pct"], 6.0)
        self.assertEqual(up_res["kimchi_premium_pct"], 2.0)
        self.assertTrue(os.path.exists(os.path.join(bt_dir, "external_macro_briefing.json")))
        self.assertTrue(os.path.exists(os.path.join(up_dir, "external_macro_briefing.json")))

    def test_briefing_service_falls_back_to_numeric_summary_when_gemini_unavailable(self):
        fake_llm = MagicMock(spec=GeminiObserverProvider)
        fake_llm.is_available.return_value = False

        svc = ExternalMacroBriefingService(
            exchange_scope="upbit",
            data_dir=os.path.join(self.temp_dir, "upbit_fb"),
            calendar_path=self.calendar_path,
            llm_provider=fake_llm,
        )
        res = svc.refresh_briefing(
            krw_btc_price=140_000_000.0,
            global_btc_usd=100_000.0,
            usd_krw_rate=1_400.0,
            now_utc=datetime(2026, 12, 10, 13, 15, 0, tzinfo=timezone.utc),
        )
        self.assertFalse(res["llm_used"])
        self.assertEqual(res["llm_provider"], "numeric_fallback")
        self.assertEqual(res["mood"], "EVENT_ALERT")
        self.assertIn("미국 CPI 발표", res["summary_ko"])


class TradingCoreIsolationTests(unittest.TestCase):
    """트레이딩 실행 코어가 관찰 Gemini 어댑터 및 외부 거시 브리핑 모듈을 절대 import하지 않음을 AST로 강제 검증한다."""

    FORBIDDEN_MODULES = {"gemini_observer", "external_macro_briefing"}

    def test_trading_core_files_do_not_import_observer_or_external_briefing(self):
        core_files = [
            os.path.join(SRC_DIR, "trading_runtime.py"),
            os.path.join(SRC_DIR, "trading_orchestrator.py"),
            os.path.join(SRC_DIR, "strategy_engine.py"),
            os.path.join(SRC_DIR, "risk_manager.py"),
            os.path.join(SRC_DIR, "position_guard.py"),
            os.path.join(SRC_DIR, "realtime_engine.py"),
            *glob.glob(os.path.join(SRC_DIR, "order_safety", "*.py")),
        ]

        violations: list[str] = []
        for filepath in core_files:
            if not os.path.exists(filepath):
                continue
            with open(filepath, "r", encoding="utf-8") as fp:
                tree = ast.parse(fp.read(), filename=filepath)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in self.FORBIDDEN_MODULES or alias.name in self.FORBIDDEN_MODULES:
                            violations.append(f"{os.path.basename(filepath)} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = (node.module or "").split(".")[0]
                    full_mod = node.module or ""
                    if mod in self.FORBIDDEN_MODULES or any(f in full_mod for f in self.FORBIDDEN_MODULES):
                        violations.append(f"{os.path.basename(filepath)} imports from {full_mod}")

        self.assertEqual(violations, [], f"실매매 코어가 읽기 전용 관찰 모듈을 참조함: {violations}")


class ReporterTemplateFallbackTests(unittest.TestCase):
    @patch("daily_quant_reporter.analyze_exchange_data", return_value=None)
    @patch("daily_quant_reporter.fetch_btc_macro", return_value={"open": 100, "close": 102, "high": 105, "low": 99, "change_pct": 2.0, "summary": "안정"})
    def test_daily_quant_reporter_falls_back_to_template_when_all_llm_fail(self, _mock_btc, _mock_ex):
        from daily_quant_reporter import DailyQuantReportGenerator

        temp_out = tempfile.mkdtemp(prefix="test_daily_rep_")
        try:
            reporter = DailyQuantReportGenerator(output_dir=temp_out)
            with (
                patch.object(reporter, "_call_gemini_flash", return_value=(None, "GEMINI_FLASH_FAILED")),
                patch.object(reporter, "_call_groq", return_value=(None, "GROQ_FAILED")),
            ):
                outcome = reporter.generate(
                    start_dt=datetime(2026, 12, 4, 9, 0, 0),
                    end_dt=datetime(2026, 12, 5, 8, 59, 59),
                )
            self.assertTrue(outcome.success)
            self.assertEqual(outcome.used_provider, "template")
            self.assertEqual(outcome.used_model, "deterministic_template")
            self.assertTrue(outcome.needs_retry)
        finally:
            shutil.rmtree(temp_out, ignore_errors=True)


class DashboardExternalBriefingIntegrationTests(unittest.TestCase):
    def test_dashboard_status_exposes_isolated_external_briefing(self):
        from dashboard_server import UnifiedDashboardServer

        srv = UnifiedDashboardServer(port=0)
        bt_sample = {"exchange": "bithumb", "read_only": True, "affects_trading": False, "kimchi_premium_pct": 3.5, "mood": "NEUTRAL"}
        up_sample = {"exchange": "upbit", "read_only": True, "affects_trading": False, "kimchi_premium_pct": 2.1, "mood": "NEUTRAL"}

        fake_bt = MagicMock()
        fake_bt.get_latest_briefing.return_value = bt_sample
        fake_up = MagicMock()
        fake_up.get_latest_briefing.return_value = up_sample

        def _get_inst(exchange_scope="bithumb", **_kwargs):
            return fake_up if exchange_scope == "upbit" else fake_bt

        with (
            patch.object(srv, "fetch_exchange_status", side_effect=lambda url, name: {"online": False, "exchange": name}),
            patch("dashboard_server.ExternalMacroBriefingService.get_instance", side_effect=_get_inst),
        ):
            status = srv.get_aggregated_status()

        self.assertEqual(status["bithumb"]["external_macro_briefing"]["kimchi_premium_pct"], 3.5)
        self.assertEqual(status["upbit"]["external_macro_briefing"]["kimchi_premium_pct"], 2.1)
        self.assertEqual(status["combined"]["external_macro_briefing"]["bithumb_kimchi_premium_pct"], 3.5)
        self.assertEqual(status["combined"]["external_macro_briefing"]["upbit_kimchi_premium_pct"], 2.1)
        self.assertEqual(status["external_macro_briefing_bithumb"]["kimchi_premium_pct"], 3.5)
        self.assertEqual(status["external_macro_briefing_upbit"]["kimchi_premium_pct"], 2.1)


if __name__ == "__main__":
    unittest.main()
