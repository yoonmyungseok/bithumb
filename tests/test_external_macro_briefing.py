"""읽기 전용 로컬 LLM Provider 및 외부 거시·김치 프리미엄 브리핑 테스트."""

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
    EXTERNAL_BRIEFING_LLM_SCHEMA,
    ExternalMacroBriefingService,
    calculate_kimchi_premium_pct,
    classify_kimchi_premium_status,
    evaluate_macro_calendar,
)
from local_llm_provider import LocalLLMProvider, LocalLLMResult, strip_thinking_and_fences


class LocalLLMProviderTests(unittest.TestCase):
    def test_strip_thinking_and_fences_removes_think_blocks_and_markdown(self):
        raw = '<think>내부 추론 내용</think>\n```json\n{"mood": "NEUTRAL", "summary_ko": "요약"}\n```'
        cleaned = strip_thinking_and_fences(raw)
        self.assertEqual(json.loads(cleaned), {"mood": "NEUTRAL", "summary_ko": "요약"})

    @patch("local_llm_provider.requests.post")
    def test_complete_json_sends_schema_and_think_false(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "message": {
                "content": json.dumps(
                    {
                        "mood": "CAUTION",
                        "summary_ko": "김프가 6%대로 과열 경계 구간입니다.",
                        "watch_point_ko": "국내 프리미엄 축소 변동성에 유의하세요.",
                    },
                    ensure_ascii=False,
                )
            }
        }
        mock_post.return_value = mock_resp

        provider = LocalLLMProvider(enabled=True, model="qwen3.5:9b", base_url="http://127.0.0.1:11434")
        res = provider.complete_json("테스트 프롬프트", schema=EXTERNAL_BRIEFING_LLM_SCHEMA)

        self.assertTrue(res.success)
        self.assertEqual(res.model, "qwen3.5:9b")
        self.assertIsInstance(res.value, dict)
        self.assertEqual(res.value["mood"], "CAUTION")

        called_payload = mock_post.call_args.kwargs["json"]
        self.assertFalse(called_payload["think"])
        self.assertEqual(called_payload["format"], EXTERNAL_BRIEFING_LLM_SCHEMA)
        self.assertEqual(called_payload["options"]["num_ctx"], 8192)

    @patch("local_llm_provider.requests.post")
    def test_complete_json_fails_safely_on_invalid_schema(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"message": {"content": '{"mood": "INVALID_MOOD", "summary_ko": "ok"}'}}
        mock_post.return_value = mock_resp

        provider = LocalLLMProvider(enabled=True, model="qwen3.5:9b")
        res = provider.complete_json("테스트", schema=EXTERNAL_BRIEFING_LLM_SCHEMA)

        self.assertFalse(res.success)
        self.assertEqual(res.error_kind, "SCHEMA_VALIDATION_FAILED")
        self.assertIsNone(res.value)

    @patch("local_llm_provider.requests.post", side_effect=OSError("connection refused"))
    def test_complete_json_handles_network_error_fail_open(self, _mock_post):
        import requests

        with patch("local_llm_provider.requests.post", side_effect=requests.ConnectionError("offline")):
            provider = LocalLLMProvider(enabled=True, model="qwen3.5:9b")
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
        cal_active = evaluate_macro_calendar(now_utc=now_active, calendar_path=self.calendar_path)
        self.assertTrue(cal_active["available"])
        self.assertTrue(cal_active["event_window_active"])
        self.assertEqual(cal_active["active_event"]["name"], "미국 CPI 발표")

        # 발표 5시간 전 -> 주의 구간 비활성, 24시간 내 임박
        now_before = datetime(2026, 12, 10, 8, 30, 0, tzinfo=timezone.utc)
        cal_before = evaluate_macro_calendar(now_utc=now_before, calendar_path=self.calendar_path)
        self.assertFalse(cal_before["event_window_active"])
        self.assertTrue(cal_before["upcoming_24h"])
        self.assertEqual(cal_before["hours_to_next_event"], 5.0)

    def test_briefing_service_uses_local_llm_and_preserves_exchange_isolation(self):
        fake_llm = MagicMock(spec=LocalLLMProvider)
        fake_llm.is_available.return_value = True
        fake_llm.complete_json.return_value = LocalLLMResult(
            value={
                "mood": "CAUTION",
                "summary_ko": "빗썸 김치 프리미엄이 +6.00%로 다소 높습니다.",
                "watch_point_ko": "국내 프리미엄 축소 변동성에 유의하세요.",
            },
            model="qwen3.5:9b",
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

    def test_briefing_service_falls_back_to_numeric_summary_when_ollama_offline(self):
        fake_llm = MagicMock(spec=LocalLLMProvider)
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
    """트레이딩 실행 코어가 로컬 LLM 및 외부 거시 브리핑 모듈을 절대 import하지 않음을 AST로 강제 검증한다."""

    FORBIDDEN_MODULES = {"local_llm_provider", "external_macro_briefing"}

    def test_trading_core_files_do_not_import_local_llm_or_external_briefing(self):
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

        self.assertEqual(violations, [], f"실매매 코어가 읽기 전용 로컬 LLM 모듈을 참조함: {violations}")


class ReporterLocalLLMFallbackTests(unittest.TestCase):
    @patch("daily_quant_reporter.analyze_exchange_data", return_value=None)
    @patch("daily_quant_reporter.fetch_btc_macro", return_value={"open": 100, "close": 102, "high": 105, "low": 99, "change_pct": 2.0, "summary": "안정"})
    def test_daily_quant_reporter_uses_local_llm_as_third_fallback(self, _mock_btc, _mock_ex):
        from daily_quant_reporter import DailyQuantReportGenerator

        temp_out = tempfile.mkdtemp(prefix="test_daily_rep_")
        try:
            reporter = DailyQuantReportGenerator(output_dir=temp_out)
            fake_report = "# 암호화폐 퀀트 매매 성과 분석 보고서 (24시간 롤링)\n" + ("분석 내용입니다. " * 30)
            with (
                patch.object(reporter, "_call_gemini_flash", return_value=(None, "GEMINI_FLASH_FAILED")),
                patch.object(reporter, "_call_groq", return_value=(None, "GROQ_FAILED")),
                patch.object(reporter, "_call_local_llm", return_value=(fake_report, "qwen3.5:9b")),
            ):
                outcome = reporter.generate(
                    start_dt=datetime(2026, 12, 4, 9, 0, 0),
                    end_dt=datetime(2026, 12, 5, 8, 59, 59),
                )
            self.assertTrue(outcome.success)
            self.assertEqual(outcome.used_provider, "local_llm")
            self.assertEqual(outcome.used_model, "qwen3.5:9b")
            self.assertFalse(outcome.needs_retry)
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
