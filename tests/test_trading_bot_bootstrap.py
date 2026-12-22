import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from trading_bot_bootstrap import (
    ExchangeBootstrapProfile,
    TradingBootstrapContext,
    TradingBotBootstrap,
    execute_daily_morning_report_shared,
)


def _make_profile(**overrides) -> ExchangeBootstrapProfile:
    defaults = {
        "exchange_key": "bithumb",
        "migration_base_dir": "/tmp/data",
        "data_dir": "/tmp/data",
        "heartbeat_bot_name": "bithumb",
        "internal_port_env_key": "BITHUMB_INTERNAL_PORT",
        "internal_port_default": 17979,
        "internal_api_title": "Bithumb Trading Core API",
        "scheduler_cycle_job_id": "run_trading_cycle",
        "scheduler_morning_job_id": "morning_daily_report",
        "startup_banner_lines": ("  Bithumb AI Pro Quant Trading Bot v5.0 가동 시작",),
        "shutdown_start_message": "shutdown start",
        "shutdown_complete_message": "shutdown complete",
    }
    defaults.update(overrides)
    return ExchangeBootstrapProfile(**defaults)


def _make_context(**overrides) -> TradingBootstrapContext:
    latest_strategies = overrides.pop("latest_strategies", {})
    defaults = {
        "logger": MagicMock(),
        "telegram": MagicMock(),
        "bot_controller": MagicMock(),
        "ws_client": MagicMock(),
        "private_ws": MagicMock(),
        "strategy_cache_manager": MagicMock(),
        "latest_strategies": latest_strategies,
        "interval_minutes": 5,
        "create_exchange_client": MagicMock(),
        "get_held_markets": MagicMock(return_value=["KRW-BTC"]),
        "run_cycle": MagicMock(),
        "send_daily_morning_report": MagicMock(),
        "update_heartbeat": MagicMock(),
    }
    defaults.update(overrides)
    return TradingBootstrapContext(**defaults)


class TradingBotBootstrapTests(unittest.TestCase):
    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    def test_strategy_cache_restore_updates_latest(
        self,
        mock_migrate,
        mock_web_server_cls,
        mock_scheduler_cls,
        mock_register_shutdown,
        mock_main_loop,
    ):
        cached = {"KRW-BTC": {"signal": "BUY", "price": 100.0}}
        latest = {}
        cache_mgr = MagicMock()
        cache_mgr.get_valid_strategies.return_value = (cached, 60.0, True)
        controller = MagicMock()
        exchange = MagicMock()
        exchange.get_balances.return_value = {"KRW": {"balance": 1000.0}}

        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                strategy_cache_manager=cache_mgr,
                latest_strategies=latest,
                bot_controller=controller,
                create_exchange_client=MagicMock(return_value=exchange),
            ),
        )

        bootstrap.run()

        self.assertEqual(latest, cached)
        controller.restore_missing_position_strategies.assert_called_once_with(["KRW-BTC"])
        mock_main_loop.assert_called_once()

    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    def test_smart_cache_defers_first_run(
        self,
        mock_migrate,
        mock_web_server_cls,
        mock_scheduler_cls,
        mock_register_shutdown,
        mock_main_loop,
    ):
        scheduler = MagicMock()
        mock_scheduler_cls.return_value = scheduler
        cache_mgr = MagicMock()
        cache_mgr.get_valid_strategies.return_value = ({"KRW-ETH": {}}, 120.0, True)
        run_cycle = MagicMock()

        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(strategy_cache_manager=cache_mgr, run_cycle=run_cycle),
        )
        bootstrap.run()

        run_cycle.assert_not_called()
        cycle_job_call = scheduler.add_job.call_args_list[0]
        self.assertEqual(cycle_job_call.args[0], run_cycle)
        self.assertIn("next_run_time", cycle_job_call.kwargs)
        self.assertGreaterEqual(cycle_job_call.kwargs.get("misfire_grace_time", 0), 120)

        morning_job_call = scheduler.add_job.call_args_list[1]
        self.assertGreaterEqual(morning_job_call.kwargs.get("misfire_grace_time", 0), 300)

    @patch("trading_bot_bootstrap.sys.exit")
    @patch("trading_bot_bootstrap.signal.signal")
    def test_shutdown_stops_resources_in_order(self, mock_signal, mock_exit):
        telegram = MagicMock()
        ws_client = MagicMock()
        private_ws = MagicMock()
        web_server = MagicMock()
        scheduler = MagicMock()
        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                telegram=telegram,
                ws_client=ws_client,
                private_ws=private_ws,
            ),
        )
        bootstrap._web_server = web_server
        bootstrap._scheduler = scheduler

        bootstrap._handle_exit()

        telegram.stop.assert_called_once()
        ws_client.stop.assert_called_once()
        private_ws.stop.assert_called_once()
        web_server.stop.assert_called_once()
        scheduler.shutdown.assert_called_once_with(wait=False)
        mock_exit.assert_called_once_with(0)

    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    def test_heartbeat_written_on_start(
        self,
        mock_migrate,
        mock_web_server_cls,
        mock_scheduler_cls,
        mock_register_shutdown,
        mock_main_loop,
    ):
        update_heartbeat = MagicMock()
        cache_mgr = MagicMock()
        cache_mgr.get_valid_strategies.return_value = ({}, 0.0, False)

        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                strategy_cache_manager=cache_mgr,
                update_heartbeat=update_heartbeat,
            ),
        )
        bootstrap.run()

        update_heartbeat.assert_called_once()

    @patch("trading_bot_bootstrap.time.sleep", side_effect=KeyboardInterrupt)
    @patch("trading_bot_bootstrap.time.time", return_value=1000.0)
    def test_main_loop_drains_ws_queues(self, mock_time, mock_sleep):
        ws_client = MagicMock()
        private_ws = MagicMock()
        update_heartbeat = MagicMock()
        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                ws_client=ws_client,
                private_ws=private_ws,
                update_heartbeat=update_heartbeat,
            ),
        )

        with self.assertRaises(SystemExit):
            bootstrap._main_loop()

        ws_client.drain_callbacks.assert_called()
        private_ws.drain_order_events.assert_called()
        update_heartbeat.assert_called_once()

    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    def test_cycle_offset_defers_initial_run(
        self,
        mock_migrate,
        mock_web_server_cls,
        mock_scheduler_cls,
        mock_register_shutdown,
        mock_main_loop,
    ):
        scheduler = MagicMock()
        mock_scheduler_cls.return_value = scheduler
        cache_mgr = MagicMock()
        # 캐시 없음 -> should_run_immediate = True
        cache_mgr.get_valid_strategies.return_value = ({}, 0.0, False)
        run_cycle = MagicMock()

        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                strategy_cache_manager=cache_mgr,
                run_cycle=run_cycle,
                cycle_offset_seconds=150,
            ),
        )
        bootstrap.run()

        # 오프셋이 설정되어 있으므로 초기 즉시 실행을 건너뛰어야 함
        run_cycle.assert_not_called()
        cycle_job_call = scheduler.add_job.call_args_list[0]
        self.assertEqual(cycle_job_call.args[0], run_cycle)
        self.assertIn("next_run_time", cycle_job_call.kwargs)

    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    def test_cycle_offset_zero_runs_immediately(
        self,
        mock_migrate,
        mock_web_server_cls,
        mock_scheduler_cls,
        mock_register_shutdown,
        mock_main_loop,
    ):
        scheduler = MagicMock()
        mock_scheduler_cls.return_value = scheduler
        cache_mgr = MagicMock()
        # 캐시 없음 -> should_run_immediate = True
        cache_mgr.get_valid_strategies.return_value = ({}, 0.0, False)
        run_cycle = MagicMock()

        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                strategy_cache_manager=cache_mgr,
                run_cycle=run_cycle,
                cycle_offset_seconds=0,
            ),
        )
        bootstrap.run()

        # 오프셋이 0이므로 초기 즉시 실행이 1회 호출되어야 함
        run_cycle.assert_called_once()

    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    def test_cycle_offset_first_run_time_calculation(
        self,
        mock_migrate,
        mock_web_server_cls,
        mock_scheduler_cls,
        mock_register_shutdown,
        mock_main_loop,
    ):
        from datetime import datetime
        scheduler = MagicMock()
        mock_scheduler_cls.return_value = scheduler
        cache_mgr = MagicMock()
        cache_mgr.get_valid_strategies.return_value = ({}, 0.0, False)

        before = datetime.now()
        bootstrap = TradingBotBootstrap(
            _make_profile(),
            _make_context(
                strategy_cache_manager=cache_mgr,
                cycle_offset_seconds=150,
            ),
        )
        bootstrap.run()
        after = datetime.now()

        cycle_job_call = scheduler.add_job.call_args_list[0]
        next_run = cycle_job_call.kwargs.get("next_run_time")
        self.assertIsNotNone(next_run)
        # next_run_time은 호출 시점의 now() + 150초 사이여야 함
        self.assertGreaterEqual((next_run - before).total_seconds(), 149.0)
        self.assertLessEqual((next_run - after).total_seconds(), 151.0)

    @patch("trading_bot_bootstrap.MarketIntelligenceService.get_instance")
    @patch("trading_bot_bootstrap.sys.exit")
    def test_handle_exit_stops_market_intelligence_updater(self, mock_sys_exit, mock_mi_get_instance):
        mock_mi_service = MagicMock()
        mock_mi_get_instance.return_value = mock_mi_service

        bootstrap = TradingBotBootstrap(
            _make_profile(exchange_key="bithumb"),
            _make_context(),
        )

        bootstrap._handle_exit()

        mock_mi_get_instance.assert_called_once_with(exchange_scope="bithumb")
        mock_mi_service.stop_periodic_updater.assert_called_once()
        mock_sys_exit.assert_called_once_with(0)

    @patch("trading_bot_bootstrap.BackgroundScheduler")
    @patch("trading_bot_bootstrap.DashboardWebServer")
    @patch("trading_bot_bootstrap.migrate_legacy_json_to_sqlite")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._main_loop")
    @patch("trading_bot_bootstrap.TradingBotBootstrap._register_shutdown_handlers")
    def test_start_scheduler_registers_daily_quant_and_market_context_reports(
        self,
        _mock_signals,
        _mock_loop,
        _mock_migrate,
        _mock_web_cls,
        mock_scheduler_cls,
    ):
        scheduler = MagicMock()
        mock_scheduler_cls.return_value = scheduler
        cache_mgr = MagicMock()
        cache_mgr.get_valid_strategies.return_value = ({}, 0.0, False)
        daily_quant_runner = MagicMock(return_value=(True, False, 0))
        market_context_runner = MagicMock(return_value=(True, True, 30))
        ai_recovery = MagicMock()

        bootstrap = TradingBotBootstrap(
            _make_profile(
                exchange_key="upbit",
                scheduler_daily_quant_report_job_id="upbit_daily_quant_report",
                scheduler_market_context_report_job_id="upbit_market_context_report",
            ),
            _make_context(
                strategy_cache_manager=cache_mgr,
                run_daily_quant_report=daily_quant_runner,
                run_market_context_report=market_context_runner,
                retry_ai_entry_safety=ai_recovery,
            ),
        )
        bootstrap.run()
        recovery_job, = [
            call for call in scheduler.add_job.call_args_list
            if call.kwargs.get("id") == "upbit_retry_ai_entry_safety"
        ]
        self.assertEqual(recovery_job.args, (ai_recovery, "interval"))
        self.assertEqual(recovery_job.kwargs["minutes"], 5)
        self.assertEqual(recovery_job.kwargs["max_instances"], 1)

        cron_jobs = {
            call.kwargs.get("id"): call
            for call in scheduler.add_job.call_args_list
            if call.args and len(call.args) >= 2 and call.args[1] == "cron"
        }
        self.assertIn("upbit_daily_quant_report", cron_jobs)
        self.assertEqual(
            (
                cron_jobs["upbit_daily_quant_report"].kwargs.get("hour"),
                cron_jobs["upbit_daily_quant_report"].kwargs.get("minute"),
                cron_jobs["upbit_daily_quant_report"].kwargs.get("second"),
            ),
            (9, 0, 30),
        )
        self.assertIn("upbit_market_context_report", cron_jobs)
        self.assertEqual(
            (
                cron_jobs["upbit_market_context_report"].kwargs.get("hour"),
                cron_jobs["upbit_market_context_report"].kwargs.get("minute"),
                cron_jobs["upbit_market_context_report"].kwargs.get("second"),
            ),
            (9, 1, 0),
        )

        # 폴백 재시도 필요 시 date 잡이 등록되는지 확인
        wrapped_market_runner = cron_jobs["upbit_market_context_report"].args[0]
        wrapped_market_runner()
        retry_calls = [
            call
            for call in scheduler.add_job.call_args_list
            if call.kwargs.get("id") == "upbit_market_context_report_retry"
        ]
        self.assertEqual(len(retry_calls), 1)
        self.assertEqual(retry_calls[0].args[1], "date")


class ExecuteDailyMorningReportSharedTests(unittest.TestCase):
    def test_execute_daily_morning_report_shared_caller_contract(self):
        """main.py 및 main_upbit.py의 호출 시그니처와 정확히 일치하는지 검증"""
        exchange_client = MagicMock()
        exchange_client.get_balances.return_value = {"KRW": {"balance": 1000000.0}}
        exchange_client.get_korean_name.return_value = "비트코인"
        exchange_client.get_candles.return_value = [{"close": 100000000}]

        create_client = MagicMock(return_value=exchange_client)
        risk_mgr = MagicMock()
        risk_mgr.daily_start_equity = 1000000.0
        risk_mgr.realized_pnl_krw = 5000.0
        risk_mgr.total_trades_today = 3
        telegram = MagicMock()
        logger = MagicMock()
        analyzer = MagicMock()
        analyzer.diagnose_macro_regime.return_value = "BULL"
        analyzer.generate_market_briefing.return_value = "시황 브리핑 내용"

        build_analyzer = MagicMock(return_value=analyzer)

        with patch("risk_manager.get_fear_and_greed_index", return_value={"desc": "중립 50"}):
            execute_daily_morning_report_shared(
                exchange_name="업비트",
                create_exchange_client=create_client,
                risk_manager=risk_mgr,
                telegram=telegram,
                build_analyzer=build_analyzer,
                logger=logger,
                web_port=8080,
            )

        create_client.assert_called_once()
        telegram.send_message.assert_called_once()
        sent_text = telegram.send_message.call_args[0][0]
        self.assertIn("업비트", sent_text)
        self.assertIn("09:00 KST", sent_text)
        self.assertIn("손익 집계 기준", sent_text)
        self.assertIn("시황 브리핑 내용", sent_text)

    def test_execute_daily_morning_report_shared_exception_handling(self):
        """클라이언트 호출 중 예외 발생 시 logger.error 기록 및 프로세스 미중단 검증"""
        create_client = MagicMock(side_effect=RuntimeError("API Network Error"))
        logger = MagicMock()
        telegram = MagicMock()

        execute_daily_morning_report_shared(
            exchange_name="빗썸",
            create_exchange_client=create_client,
            risk_manager=MagicMock(),
            telegram=telegram,
            build_analyzer=MagicMock(return_value=None),
            logger=logger,
            web_port=8080,
        )

        logger.error.assert_called_once()
        telegram.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
