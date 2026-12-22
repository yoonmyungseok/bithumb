"""스윙 4시간봉 EMA20 청산 및 데이터 불능 보호 테스트."""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from strategy_engine import (
    StrategyPolicy,
    evaluate_swing_trend_entry,
    evaluate_swing_trend_exit,
    has_confirmed_swing_trend_candles,
    should_force_swing_data_unavailable_exit,
)
from trading_runtime import ExchangeExitProfile, MarketExitInputs, TradingCycleEngine


class SwingFourHourSafetyTests(unittest.TestCase):
    """1H가 아닌 4H 확정봉과 데이터 불능 시 보호 경계를 검증한다."""

    def test_swing_buffer_constants(self):
        """스윙 진입 및 청산 버퍼 비율 상수가 올바르게 정의되어 있는지 검증한다."""
        self.assertEqual(StrategyPolicy.SWING_ENTRY_EMA20_BUFFER_RATIO, 1.005)
        self.assertEqual(StrategyPolicy.SWING_TREND_EXIT_BUFFER_RATIO, 0.985)

    def test_swing_trend_entry_requires_ema20_support(self):
        """스윙 진입은 4H EMA20 상단 지지(>= 100%)가 확인될 때만 허용하고, 미달 시 차단한다."""
        candles_4h = [{"trade_price": 100.0} for _ in range(21)]
        # 1. EMA20(100.0) 미달 (97.0원: -3.0%) -> 차단
        allowed, reason = evaluate_swing_trend_entry(candles_4h, current_price=97.0)
        self.assertFalse(allowed)
        self.assertIn("4H EMA20 지지선 미달", reason)

        # 2. EMA20(100.0) 소폭 미달 (99.0원: -1.0%) -> 차단 (진입 기준 1.000 미달)
        allowed, reason = evaluate_swing_trend_entry(candles_4h, current_price=99.0)
        self.assertFalse(allowed)
        self.assertIn("4H EMA20 지지선 미달", reason)

        # 3. EMA20(100.0) 상단 지지 (101.0원: +1.0%) -> 승인
        allowed, reason = evaluate_swing_trend_entry(candles_4h, current_price=101.0)
        self.assertTrue(allowed)
        self.assertIn("4H EMA20 추세 지지 확인", reason)

    def test_swing_trend_entry_blocks_on_insufficient_candles(self):
        """4H 확정봉이 20개 미만이면 진입을 Fail-Closed로 차단한다."""
        candles_4h = [{"trade_price": 100.0} for _ in range(15)]
        allowed, reason = evaluate_swing_trend_entry(candles_4h, current_price=105.0)
        self.assertFalse(allowed)
        self.assertIn("4H 확정봉 부족", reason)

        allowed, reason = evaluate_swing_trend_entry([], current_price=105.0)
        self.assertFalse(allowed)
        self.assertIn("4H 확정봉 부족", reason)

    def test_only_confirmed_four_hour_candles_enable_ema20_trend_exit(self):
        """진행 중 첫 봉을 제외한 20개 4H 봉이 있을 때만 EMA20 이탈을 판정한다."""
        candles_4h = [{"trade_price": 100.0} for _ in range(21)]
        self.assertTrue(has_confirmed_swing_trend_candles(candles_4h))
        is_exit, reason = evaluate_swing_trend_exit(candles_4h, current_price=97.0)
        self.assertTrue(is_exit)
        self.assertIn("4H EMA20", reason)

    def test_missing_four_hour_data_blocks_new_buy_and_uses_bounded_protection_fallback(self):
        """4H 부족은 진입을 위한 확정봉 검증을 실패시키고 12시간 뒤에만 보호 청산한다."""
        self.assertFalse(has_confirmed_swing_trend_candles([{"trade_price": 100.0}] * 20))
        is_exit, reason = evaluate_swing_trend_exit([], current_price=100.0)
        self.assertFalse(is_exit)
        self.assertIn("신규 BUY 차단", reason)
        self.assertFalse(should_force_swing_data_unavailable_exit(
            StrategyPolicy.SWING_4H_DATA_UNAVAILABLE_MAX_HOLD_SECONDS - 1,
        ))
        self.assertTrue(should_force_swing_data_unavailable_exit(
            StrategyPolicy.SWING_4H_DATA_UNAVAILABLE_MAX_HOLD_SECONDS,
        ))


class SwingRuntimeExitTests(unittest.TestCase):
    def setUp(self):
        self.tracker = Mock()
        self.tracker.get_entry_time.return_value = 1_000_000.0
        self.tracker.is_swing_position.return_value = True
        self.tracker.check_position.return_value = (None, 0.0, 0.0, 0.0, 0.0)
        self.tracker.acquire_exit_lock.return_value = True
        self.tracker.get_dynamic_stop_loss.return_value = None
        self.journal = Mock()
        self.journal.has_active_exit_order.return_value = False
        self.order_executor = Mock()
        config = SimpleNamespace(
            profile=SimpleNamespace(exchange_key="upbit"),
            exit_profile=ExchangeExitProfile(),
            entry_profile=None,
            buy_profile=None,
            analyzer_factory=None,
            gemini_api_key="",
            min_order_krw=5000.0,
        )
        self.engine = TradingCycleEngine(config, SimpleNamespace(
            logger=Mock(),
            trailing_tracker=self.tracker,
            order_journal=self.journal,
            order_executor=self.order_executor,
            cancel_bot_open_orders=Mock(return_value=0),
        ))
        self.inputs = MarketExitInputs(
            exchange=Mock(), market="KRW-TEST", korean_name="테스트",
            coin_available=100.0, avg_buy_price=100.0, current_price=103.0,
            coin_value=10300.0, candles_5m=[{"trade_price": 103.0}],
            btc_regime="NORMAL", now_str="2026-12-21 10:00:00",
            candles_4h=[{"trade_price": 100.0} for _ in range(21)],
        )
        ownership = patch.object(self.engine, "_is_bot_managed_position", return_value=True)
        ownership.start()
        self.addCleanup(ownership.stop)

    @patch("trading_runtime.time.time", return_value=2_000_000.0)
    @patch("trading_runtime.time.monotonic")
    def test_outage_uses_observed_duration_instead_of_position_age(self, clock, wall_clock):
        self.inputs.candles_4h = []
        limit = StrategyPolicy.SWING_4H_DATA_UNAVAILABLE_MAX_HOLD_SECONDS
        clock.return_value = 100.0
        self.assertFalse(self.engine.process_priority_exits(self.inputs))
        wall_clock.return_value += 7 * 86400.0
        clock.return_value = 100.0 + limit - 1
        self.assertFalse(self.engine.process_priority_exits(self.inputs))
        self.order_executor.submit.assert_not_called()
        clock.return_value += 1
        self.assertTrue(self.engine.process_priority_exits(self.inputs))
        self.assertEqual(self.order_executor.submit.call_args.kwargs["exit_reason"], "SWING_TREND_STOP")

    @patch("trading_runtime.time.monotonic")
    def test_recovery_during_active_exit_and_new_entry_reset_outage(self, clock):
        healthy = self.inputs.candles_4h
        limit = StrategyPolicy.SWING_4H_DATA_UNAVAILABLE_MAX_HOLD_SECONDS
        self.inputs.candles_4h = []
        clock.return_value = 100.0
        self.assertFalse(self.engine.process_priority_exits(self.inputs))
        clock.return_value += limit - 1
        self.inputs.candles_4h = healthy
        self.journal.has_active_exit_order.return_value = True
        self.assertFalse(self.engine.process_priority_exits(self.inputs))

        clock.return_value += 1
        self.inputs.candles_4h = []
        self.journal.has_active_exit_order.return_value = False
        self.assertFalse(self.engine.process_priority_exits(self.inputs))
        clock.return_value += limit
        self.tracker.get_entry_time.return_value += 10.0
        self.assertFalse(self.engine.process_priority_exits(self.inputs))
        self.order_executor.submit.assert_not_called()
        clock.return_value += limit
        self.assertTrue(self.engine.process_priority_exits(self.inputs))

    def test_available_four_hour_trend_exit_has_no_outage_wait(self):
        self.inputs.current_price = 97.0
        self.inputs.coin_value = 9700.0
        self.assertTrue(self.engine.process_priority_exits(self.inputs))
        self.assertEqual(self.order_executor.submit.call_args.kwargs["exit_reason"], "SWING_TREND_STOP")

    def test_ai_stop_actions_share_profit_gap_and_price_bounds(self):
        self.inputs.analyzer = Mock()
        with patch.dict(os.environ, {"UPBIT_EVENT_DRIVEN_HOLDING_EVAL_ENABLED": "false"}):
            for action in ("TIGHTEN_STOP", "RUNNER_HOLD"):
                self.inputs.analyzer.evaluate_holding_position.return_value = {
                    "action": action, "adjusted_stop_loss": 102.9, "adjusted_target_price": 108.0,
                }
                for price, gap in ((101.99, 0.015), (102.0, 0.015), (103.0, 0.03)):
                    with self.subTest(action=action, price=price, gap=gap):
                        self.inputs.current_price = price
                        self.tracker.update_dynamic_exit.reset_mock()
                        with patch.object(StrategyPolicy, "MIN_TRAILING_GAP_PCT", gap):
                            self.assertFalse(self.engine.process_priority_exits(self.inputs))
                        self.tracker.update_dynamic_exit.assert_not_called()

                self.inputs.current_price = 103.0
                for proposed, expected in ((102.9, 103.0 * 0.985), (99.0, 100.0 * 1.005)):
                    with self.subTest(action=action, proposed=proposed):
                        self.inputs.analyzer.evaluate_holding_position.return_value["adjusted_stop_loss"] = proposed
                        self.tracker.update_dynamic_exit.reset_mock()
                        self.assertFalse(self.engine.process_priority_exits(self.inputs))
                        self.tracker.update_dynamic_exit.assert_called_once_with(
                            "KRW-TEST", target_price=108.0, stop_loss=expected,
                            runner_mode=(action == "RUNNER_HOLD"),
                        )
        self.order_executor.submit.assert_not_called()

    def test_blocked_runner_does_not_disable_existing_stop(self):
        self.inputs.current_price = 101.0
        self.inputs.analyzer = Mock()
        self.inputs.analyzer.evaluate_holding_position.return_value = {"action": "RUNNER_HOLD"}
        self.tracker.get_dynamic_stop_loss.return_value = 102.0
        self.assertTrue(self.engine.process_priority_exits(self.inputs))
        self.tracker.update_dynamic_exit.assert_not_called()
        self.assertEqual(self.order_executor.submit.call_args.kwargs["exit_reason"], "AI_TIGHTENED_STOP")


if __name__ == "__main__":
    unittest.main()
