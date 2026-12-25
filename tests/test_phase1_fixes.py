"""Phase 1 안정화 수정(P1-1 ~ P1-4) 회귀 테스트."""

from __future__ import annotations

import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from analysis_24h_generator import Analysis24hGenerator
from daily_quant_reporter import DailyQuantReportGenerator, fetch_btc_macro
from dashboard_server import UnifiedDashboardServer
from external_macro_briefing import fetch_exchange_btc_krw_price
from market_intelligence import MarketIntelligenceService
from order_safety.risk_off_loss_reentry import qualifies_risk_off_loss_reentry_record
from sheets.manual_position_collector import ManualPositionCollector


class Phase1FixesTests(unittest.TestCase):
    def test_p1_1_risk_off_loss_reentry_recognizes_realtime_stop_labels(self):
        """실시간 웹소켓 손절/하드스탑/스윙 추세 이탈 라벨이 재진입 차단 조건에 집계되는지 검증."""
        self.assertTrue(qualifies_risk_off_loss_reentry_record("STOP_LOSS: 0.1초 실시간 웹소켓 손절 실행", -500.0))
        self.assertTrue(qualifies_risk_off_loss_reentry_record("HARD_STOP: 0.1초 실시간 웹소켓 절대 하드스탑(Hard-Stop) 실행", -1000.0))
        self.assertTrue(qualifies_risk_off_loss_reentry_record("0.1초 실시간 웹소켓 절대 하드스탑(Hard-Stop) 실행", -1000.0))
        self.assertTrue(qualifies_risk_off_loss_reentry_record("SWING_TREND_STOP", -800.0))
        self.assertFalse(qualifies_risk_off_loss_reentry_record("STOP_LOSS: 본전 익절", 100.0))

    def test_p1_2_daily_quant_reporter_month_start_and_no_fake_btc_fallback(self):
        """매월 1일/2일 ValueError 크래시가 없고 시세 실패 시 가짜 가격을 반환하지 않는지 검증."""
        with patch("daily_quant_reporter.urllib.request.urlopen", side_effect=OSError("offline")):
            macro = fetch_btc_macro(datetime.datetime(2026, 12, 1, 9, 0, 0), datetime.datetime(2026, 12, 2, 8, 59, 59))
            self.assertFalse(macro.get("available"))
            self.assertIsNone(macro.get("close"))

        gen = DailyQuantReportGenerator()
        real_dt = datetime.datetime
        fake_now = real_dt(2026, 12, 1, 9, 0, 30)
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("daily_quant_reporter.datetime.datetime") as mock_dt, \
                 patch("daily_quant_reporter.REPORTS_DIR", tmpdir), \
                 patch("daily_quant_reporter.fetch_btc_macro", return_value={"available": False, "close": None, "summary": "실패"}), \
                 patch("daily_quant_reporter.analyze_exchange_data", return_value=None), \
                 patch.object(gen, "_call_groq", return_value=(None, "")), \
                 patch.object(gen, "_call_gemini_flash", return_value=(None, "")), \
                 patch.object(gen, "_call_local_llm", return_value=(None, "")):
                mock_dt.now.return_value = fake_now
                mock_dt.side_effect = lambda *args, **kw: real_dt(*args, **kw)
                # ValueError 없이 정상 종료되어야 한다.
                outcome = gen.generate()
                self.assertIsNotNone(outcome)
                self.assertEqual(outcome.used_provider, "template")

    def test_p1_2_analysis_24h_empty_positions_returns_two_tuple(self):
        """수동 보유 종목이 0개일 때 run_with_failures()가 2-튜플([], [])을 반환하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            gen = Analysis24hGenerator(output_dir=tmpdir, exchange_scope="upbit")
            with patch.object(gen, "get_target_positions", return_value=[]):
                saved, failed = gen.run_with_failures()
                self.assertEqual(saved, [])
                self.assertEqual(failed, [])

    def test_p1_2_external_macro_briefing_handles_request_exception_without_nameerror(self):
        """공개 BTC 시세 조회 예외 시 미정의 변수 scope로 인한 NameError가 발생하지 않는지 검증."""
        with patch("external_macro_briefing.requests.get", side_effect=ValueError("bad json")):
            self.assertIsNone(fetch_exchange_btc_krw_price("upbit"))

    def test_p1_2_market_intelligence_skips_when_unavailable(self):
        """Groq API 미설정 시 is_available()가 False로 평가되어 스레드/업데이트를 시작하지 않는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_provider = MagicMock()
            fake_provider.is_available = False
            svc = MarketIntelligenceService(exchange_scope="upbit", data_dir=tmpdir)
            svc.groq_provider = fake_provider
            self.assertFalse(svc.is_available())
            self.assertIsNone(svc.update_intelligence(background=True))
            svc.start_periodic_updater(interval_sec=60.0)
            self.assertIsNone(svc._periodic_thread)

    def test_p1_3_combined_excludes_inactive_bithumb_for_feed_private_ws_and_quota(self):
        """업비트 단독 활성화 시 combined의 feed/private_ws/Gemini 한도에 비활성 bithumb이 포함되지 않는지 검증."""
        server = UnifiedDashboardServer(port=17997, host="127.0.0.1", enabled_exchanges=["upbit"])
        upbit_payload = {
            "online": True,
            "total_equity": 1_000_000,
            "krw_available": 500_000,
            "safety": {
                "entry_ready": True,
                "entry_block_reasons": [],
                "entry_blocking_markets": [],
                "order_status_counts": {},
                "feed": {"is_healthy": True, "status": "DATA_AVAILABLE"},
                "private_ws": {"is_connected": True, "is_running": True, "status": "CONNECTED", "pending_order_events": 0},
            },
            "api_usage": {
                "gemini": {
                    "api_calls": 200,
                    "quota_limit": 1000,
                    "models": {
                        "gemini-3.5-flash-lite": {"calls": 100, "quota_limit": 500, "success": 100, "rate_limited": 0},
                        "gemini-3.1-flash-lite": {"calls": 100, "quota_limit": 500, "success": 100, "rate_limited": 0},
                    },
                }
            },
        }
        with patch.object(server, "fetch_exchange_status", return_value=upbit_payload), \
             patch.object(server, "get_local_llm_status", return_value={}):
            status = server.get_aggregated_status()
            combined = status["combined"]
            self.assertTrue(combined["safety"]["feed"]["is_healthy"])
            self.assertEqual(combined["safety"]["feed"]["status"], "DATA_AVAILABLE")
            self.assertNotIn("bithumb", combined["safety"]["feed"]["by_exchange"])
            self.assertTrue(combined["safety"]["private_ws"]["is_connected"])
            self.assertNotIn("bithumb", combined["safety"]["private_ws"]["by_exchange"])
            self.assertEqual(combined["api_usage"]["gemini"]["quota_limit"], 1000)
            self.assertAlmostEqual(combined["api_usage"]["gemini"]["quota_used_pct"], 20.0)

    def test_p1_4_manual_position_collector_reloads_journal_readonly_each_cycle(self):
        """ManualPositionCollector가 기동 후 추가된 봇 매수 체결을 다음 주기에 즉시 반영해 제외하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = os.path.join(tmpdir, "order_journal.json")
            with open(journal_path, "w", encoding="utf-8") as f:
                json.dump({"orders": []}, f)

            collector = ManualPositionCollector(min_eval_krw=1000.0, exchange_scope="upbit")
            collector.data_dir_upbit = tmpdir
            collector.upbit_journal = None
            collector.upbit_journal_path = journal_path
            fake_api = MagicMock()
            fake_api.get_balances.return_value = {
                "KRW": {"balance": 100_000.0, "locked": 0.0, "avg_buy_price": 0.0},
                "BTC": {"balance": 0.1, "locked": 0.0, "avg_buy_price": 100_000_000.0},
            }
            fake_api.get_current_price.return_value = 100_000_000.0
            collector.upbit_api = fake_api

            # 초기에는 저널이 비어 있어 수동 종목으로 분류됨
            self.assertEqual(len(collector.collect_upbit_manual_positions()), 1)

            # 이후 봇이 BTC를 매수 체결 -> 다음 주기 재조회 시 즉시 제외되어야 함
            with open(journal_path, "w", encoding="utf-8") as f:
                json.dump({
                    "orders": [{
                        "market": "KRW-BTC",
                        "side": "bid",
                        "processed_executed_volume": 0.1,
                    }]
                }, f)
            self.assertEqual(len(collector.collect_upbit_manual_positions()), 0)


if __name__ == "__main__":
    unittest.main()
