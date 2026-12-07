import tempfile
import time
import types
import unittest
from unittest.mock import MagicMock

from order_safety import OrderFillProcessor, OrderJournal, OrderStatus
from realtime_engine import RealtimeRiskEngine
from risk_manager import TrailingStopTracker
from strategy_engine import StrategyPolicy


class Phase1SafetyFixesTests(unittest.TestCase):
    def test_trailing_reconcile_clears_strategy_modes_and_breakeven(self):
        """청산된 마켓 정리 시 strategy_modes와 auto_breakeven_active가 함께 제거되는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            tracker.set_strategy_mode("KRW-XRP", "SWING")
            tracker.auto_breakeven_active["KRW-XRP"] = True
            tracker.peaks["KRW-XRP"] = 1200.0
            tracker.set_strategy_mode("KRW-BTC", "SCALP")
            tracker.peaks["KRW-BTC"] = 90000000.0

            tracker.reconcile_markets(["KRW-BTC"])

            self.assertNotIn("KRW-XRP", tracker.strategy_modes)
            self.assertNotIn("KRW-XRP", tracker.auto_breakeven_active)
            self.assertNotIn("KRW-XRP", tracker.peaks)
            self.assertIn("KRW-BTC", tracker.strategy_modes)

    def test_order_journal_record_intent_save_failure_raises_fail_closed(self):
        """주문 저널 _save() 실패 시 record_intent가 예외를 발생시켜 주문을 차단하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(f"{tmpdir}/order_journal.json", exchange_scope="bithumb")
            journal._save = MagicMock(return_value=False)
            with self.assertRaises(RuntimeError):
                journal.record_intent(
                    market="KRW-BTC",
                    side="bid",
                    ord_type="limit",
                    volume=0.01,
                    price=100_000_000.0,
                )
            self.assertEqual(len(journal.orders), 0)

    def test_order_journal_reconcile_open_orders_rejects_ambiguous_or_mismatched(self):
        """reconcile_open_orders가 수량 불일치·복수 후보 시 오귀속을 차단하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(f"{tmpdir}/order_journal.json", exchange_scope="upbit")
            cid = journal.record_intent(
                market="KRW-ETH",
                side="bid",
                ord_type="limit",
                volume=1.0,
                price=4_000_000.0,
            )
            # 수량이 크게 다른 수동 주문은 매칭하지 않음
            matched = journal.reconcile_open_orders([
                {"uuid": "manual-uuid-1", "market": "KRW-ETH", "side": "bid", "ord_type": "limit", "volume": "5.0", "price": "4000000"},
            ])
            self.assertEqual(matched, 0)

            # 동일 조건 복수 후보는 fail-closed 보류
            matched_dup = journal.reconcile_open_orders([
                {"uuid": "u1", "market": "KRW-ETH", "side": "bid", "ord_type": "limit", "volume": "1.0", "price": "4000000"},
                {"uuid": "u2", "market": "KRW-ETH", "side": "bid", "ord_type": "limit", "volume": "1.0", "price": "4000000"},
            ])
            self.assertEqual(matched_dup, 0)

            # 유일 1건 일치 시에만 매칭
            matched_ok = journal.reconcile_open_orders([
                {"uuid": "u1", "market": "KRW-ETH", "side": "bid", "ord_type": "limit", "volume": "1.0", "price": "4000000"},
            ])
            self.assertEqual(matched_ok, 1)
            self.assertEqual(journal.get_order_by_client_id(cid)["exchange_uuid"], "u1")

    def test_realtime_engine_uses_injected_fill_processor_and_reconciles_cancel(self):
        """RealtimeRiskEngine이 공용 fill_processor를 사용하고 취소 시 REST 대사로 확정하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(f"{tmpdir}/order_journal.json", exchange_scope="bithumb")
            cid = journal.record_intent(market="KRW-SOL", side="bid", ord_type="limit", volume=2.0, price=200_000.0)
            journal.mark(cid, OrderStatus.OPEN, exchange_uuid="sol-uuid-1")

            custom_fp = OrderFillProcessor(order_journal=journal)
            fake_exchange = types.SimpleNamespace(
                get_open_orders=lambda market=None: [{"uuid": "sol-uuid-1", "market": "KRW-SOL", "side": "bid"}],
                cancel_order=lambda oid: {"uuid": oid},
                get_order=lambda oid: {
                    "uuid": oid,
                    "state": "cancel",
                    "executed_volume": "0.5",
                    "remaining_volume": "1.5",
                    "price": "200000",
                    "paid_fee": "50",
                },
            )
            engine = RealtimeRiskEngine(
                exchange_factory=lambda: fake_exchange,
                order_executor=MagicMock(),
                order_journal=journal,
                risk_manager=MagicMock(),
                cooldown_manager=MagicMock(),
                trade_memory=MagicMock(),
                trailing_tracker=MagicMock(),
                telegram=MagicMock(),
                fill_processor=custom_fp,
            )
            self.assertIs(engine.fill_processor, custom_fp)
            canceled = engine.cancel_bot_open_orders("KRW-SOL")
            self.assertEqual(canceled, 1)
            order = journal.get_order_by_client_id(cid)
            self.assertEqual(order["status"], OrderStatus.CANCELED)
            # 취소 직전 부분 체결(0.5)이 누락되지 않고 반영되었는지 확인
            self.assertAlmostEqual(float(order["executed_volume"]), 0.5)

    def test_macro_shock_clear_isolated_by_scope(self):
        """clear_macro_shock이 다른 스코프/global 상태를 교차 삭제하지 않는지 검증."""
        StrategyPolicy.set_macro_shock("bithumb", time.time() + 600, "bithumb shock")
        StrategyPolicy.set_macro_shock("global", time.time() + 600, "global shock")
        try:
            self.assertTrue(StrategyPolicy.clear_macro_shock("bithumb"))
            active_g, _, _ = StrategyPolicy.is_macro_shock_active("global")
            self.assertTrue(active_g)
        finally:
            StrategyPolicy.clear_macro_shock("bithumb")
            StrategyPolicy.clear_macro_shock("global")


if __name__ == "__main__":
    unittest.main()
