"""실제 거래 없이 손절 정책과 주문 저장 상태를 검증한다."""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from db_manager import DatabaseManager
from ai_provider import GeminiProvider
from realtime_engine import RealtimeRiskEngine
from risk_controls import estimate_cost_adjusted_reward_risk
from strategy_engine import calculate_position_stop
from trading_runtime import MarketStopLossInputs, TradingCycleEngine


class StopOrderConsistencyTests(unittest.TestCase):
    def test_cost_adjusted_reward_risk_uses_order_price_and_costs(self):
        # 실제 TRAC 주문가격에 비용 가정을 적용한 관측값과 오류 입력을 확인한다.
        planned = estimate_cost_adjusted_reward_risk(344, 395.6, 325.08, 0.0005, 0.001)
        submitted = estimate_cost_adjusted_reward_risk(349, 395.6, 325.08, 0.0005, 0.001)
        self.assertGreater(planned, submitted)
        self.assertAlmostEqual(submitted, (395.6 * .999 * .9995 - 349 * 1.0005) / (349 * 1.0005 - 325.08 * .999 * .9995))
        self.assertIsNone(estimate_cost_adjusted_reward_risk(349, 325, 340, 0.0005, 0.001))
        self.assertIsNone(estimate_cost_adjusted_reward_risk(float('nan'), 400, 320, 0.0005, 0.001))

    def test_ai_instruction_preserves_rest_confirmation_and_price_limit(self):
        # AI 판단이 주문 상한과 REST 확정 원칙을 오해하지 않도록 확인한다.
        self.assertIn("계획 진입가", GeminiProvider.SYSTEM_INSTRUCTION)
        self.assertIn("REST 대사", GeminiProvider.SYSTEM_INSTRUCTION)

    def test_cycle_stop_uses_swing_threshold_in_mock_execution(self):
        # 합성 가격으로 실제 사이클 청산 함수가 손절가 도달 때만 주문하는지 확인한다.
        engine = TradingCycleEngine.__new__(TradingCycleEngine)
        engine.buy_profile = Mock(enable_cycle_stop_loss=True, render_stop_loss_chart=False)
        engine.config = Mock(min_order_krw=5000)
        engine.context = Mock()
        engine.context.order_journal.has_active_exit_order.return_value = False
        engine.context.trailing_tracker.acquire_exit_lock.return_value = True
        inputs = MarketStopLossInputs(exchange=Mock(), market="KRW-TEST", korean_name="모의", coin_available=100,
                                      avg_buy_price=349, current_price=339, coin_value=33900,
                                      stop_loss=calculate_position_stop(349, True, False, False),
                                      target_price=400, reason="모의", candles_5m=[])
        self.assertFalse(engine.process_cycle_stop_loss(inputs))
        engine.context.order_executor.submit.assert_not_called()
        inputs.current_price = 329
        self.assertTrue(engine.process_cycle_stop_loss(inputs))
        engine.context.order_executor.submit.assert_called_once()

    def test_stop_profiles_and_observed_cases(self):
        # 두 손절 사례는 스윙 기준에서 기존 5분 손절 시점에 미도달한다.
        self.assertAlmostEqual(calculate_position_stop(349, True, False, False), 329.805)
        self.assertGreater(339, calculate_position_stop(349, True, False, False))
        self.assertAlmostEqual(calculate_position_stop(0.541, True, False, False), 0.511245)
        self.assertGreater(0.530, calculate_position_stop(0.541, True, False, False))
        self.assertAlmostEqual(calculate_position_stop(100, False, True, False), 97.5)
        self.assertAlmostEqual(calculate_position_stop(100, False, False, True), 96.5)
        self.assertAlmostEqual(calculate_position_stop(100, False, False, False), 98.2)

    def test_requote_never_exceeds_planned_price(self):
        # 모의 주문으로 상한 초과와 계획가 누락 시 정정이 차단되는지 확인한다.
        exchange = Mock()
        exchange.get_open_orders.return_value = [{"side": "bid", "uuid": "test", "market": "KRW-TEST", "price": 100, "volume": 10, "created_at": (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat()}]
        exchange.get_current_price.return_value = 100.5
        exchange.adjust_price_to_tick.return_value = 100.5
        engine = RealtimeRiskEngine.__new__(RealtimeRiskEngine)
        engine.get_exchange = lambda: exchange
        engine.order_journal = Mock()
        engine.order_journal.is_managed_order.return_value = True
        engine.order_journal.get_order_by_uuid.return_value = {"entry_strategy_snapshot": {"planned_entry_price": 100}}
        self.assertEqual(engine.requote_pending_orders(), 0)
        engine.order_journal.get_order_by_uuid.return_value = {"entry_strategy_snapshot": {}}
        self.assertEqual(engine.requote_pending_orders(), 0)
        exchange.cancel_order.assert_not_called()

    def test_journal_status_is_not_replaced_by_wait(self):
        # 운영 DB와 완전히 분리된 임시 DB에서 상태 갱신만 확인한다.
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "test.db")
            db = DatabaseManager(path)
            try:
                order = {"client_order_id": "test", "market": "KRW-TEST", "side": "bid", "status": "RECONCILIATION_PENDING"}
                db.upsert_order("upbit", order)
                with sqlite3.connect(path) as conn:
                    self.assertEqual(conn.execute("select state from orders").fetchone()[0], "reconciliation_pending")
                order.update(status="FILLED", executed_volume=2, avg_price=10, fee=0.01)
                db.upsert_order("upbit", order)
                with sqlite3.connect(path) as conn:
                    self.assertEqual(conn.execute("select state, filled_volume, executed_funds from orders").fetchone(), ("filled", 2.0, 0.0))
            finally:
                db.dispose()


if __name__ == "__main__":
    unittest.main()
