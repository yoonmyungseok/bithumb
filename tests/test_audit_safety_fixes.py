"""운영 위험 점검에서 발견된 주문·대사·보유량 격리 결함 회귀 테스트."""

from __future__ import annotations

import datetime
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests

from bot_controller import BotController
from exchange_adapter import UpbitAdapter
from order_safety import (
    AmbiguousOrderError,
    OrderFillProcessor,
    OrderJournal,
    OrderStatus,
    SafeOrderExecutor,
)
from realtime_engine import RealtimeRiskEngine
from upbit_api import UpbitAPI


class TestAuditSafetyFixes(unittest.TestCase):
    @patch("realtime_engine.evaluate_buy_orderbook_impact", return_value=(True, "OK", {}))
    @patch("realtime_engine.evaluate_pre_buy_submit_gate", return_value=(True, "OK", "OK", {}))
    def test_requote_pending_orders_uses_remaining_volume_after_partial_fill(self, _gate, _impact) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            journal.reconciliation_state = "READY"
            journal.set_valuation_ready(True)
            cid = journal.record_intent("KRW-ETH", "bid", 10.0, 3_000_000.0, "limit", exchange="bithumb", entry_strategy_snapshot={"planned_entry_price": 3_020_000.0})
            journal.mark(cid, OrderStatus.OPEN, exchange_uuid="uuid-eth-1")

            mock_ex = MagicMock()
            mock_ex.key = "bithumb"
            old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)).isoformat()
            mock_ex.get_open_orders.return_value = [
                {
                    "uuid": "uuid-eth-1",
                    "market": "KRW-ETH",
                    "side": "bid",
                    "price": 3_000_000.0,
                    "volume": 10.0,
                    "created_at": old_ts,
                }
            ]
            mock_ex.get_current_price.return_value = 3_010_000.0
            mock_ex.adjust_price_to_tick.return_value = 3_010_000.0
            mock_ex.round_volume.side_effect = lambda _m, v: round(float(v), 8)
            mock_ex.get_order.return_value = {
                "uuid": "uuid-eth-1",
                "state": "cancel",
                "executed_volume": 6.0,
                "remaining_volume": 0.0,
                "price": 3_000_000.0,
                "paid_fee": 100.0,
            }
            mock_ex.create_order.return_value = {"uuid": "uuid-eth-2"}

            fp = OrderFillProcessor(journal)
            executor = SafeOrderExecutor(journal)
            engine = RealtimeRiskEngine(
                lambda: mock_ex,
                executor,
                journal,
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                fill_processor=fp,
            )
            engine.ws_client = MagicMock()

            requoted = engine.requote_pending_orders()
            self.assertEqual(requoted, 1)
            self.assertAlmostEqual(mock_ex.create_order.call_args.args[2], 4.0 * 3_000_000 / 3_010_000, places=7)

    def test_upbit_get_order_raises_on_timeout_and_empty_response_fails_reconcile(self) -> None:
        api = UpbitAPI("k", "s")
        api._request = MagicMock(side_effect=requests.exceptions.Timeout("timeout"))
        with self.assertRaises(requests.exceptions.Timeout):
            api.get_order("uuid-123")

        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="upbit")
            cid = journal.record_intent("KRW-BTC", "bid", 0.01, 100_000_000.0, "limit", exchange="upbit")
            journal.mark(cid, OrderStatus.ACKNOWLEDGED, exchange_uuid="uuid-123")

            ok = journal.reconcile_client_order(cid, get_order=lambda _u: {})
            self.assertFalse(ok)
            self.assertEqual(journal.get_order_by_client_id(cid)["status"], OrderStatus.RECONCILIATION_PENDING)
            self.assertEqual(journal.reconciliation_state, "PENDING")

    def test_exchange_adapter_get_order_by_client_id_delegates_to_get_order(self) -> None:
        client = MagicMock()
        del client.get_order_by_client_id
        client.get_order.return_value = {
            "uuid": "uuid-recovered",
            "state": "done",
            "executed_volume": 1.0,
            "remaining_volume": 0.0,
            "price": 50_000.0,
            "paid_fee": 25.0,
        }
        adapter = UpbitAdapter(client)

        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            cid = journal.record_intent("KRW-XRP", "bid", 1.0, 50_000.0, "limit", exchange="bithumb")
            journal.mark(cid, OrderStatus.UNKNOWN)

            fp = OrderFillProcessor(journal)
            updated = journal.reconcile_exchange_statuses(
                get_order=adapter.get_order,
                get_order_by_client_id=adapter.get_order_by_client_id,
                fill_processor=fp,
            )
            self.assertEqual(updated, 1)
            client.get_order.assert_called_once_with(client_order_id=cid)
            self.assertEqual(journal.get_order_by_client_id(cid)["status"], OrderStatus.FILLED)

    def test_realtime_stop_loss_caps_volume_to_bot_position(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            cid = journal.record_intent("KRW-SOL", "bid", 3.0, 100_000.0, "limit", exchange="bithumb")
            fp = OrderFillProcessor(journal)
            fp.process_order_fill(cid, OrderStatus.FILLED, executed_volume=3.0, avg_price=100_000.0, remaining_volume=0.0)

            mock_ex = MagicMock()
            mock_ex.key = "bithumb"
            mock_ex.get_balances.return_value = {
                "KRW": {"balance": 100_000.0, "locked": 0.0},
                "SOL": {"balance": 10.0, "locked": 0.0, "avg_buy_price": 100_000.0},
            }
            mock_ex.get_korean_name.return_value = "솔라나"
            mock_ex.get_open_orders.return_value = []
            mock_ex.create_order.return_value = {"uuid": "sell-1"}
            mock_ex.get_order.return_value = {
                "uuid": "sell-1",
                "state": "done",
                "executed_volume": 3.0,
                "remaining_volume": 0.0,
                "price": 90_000.0,
                "paid_fee": 100.0,
            }

            tracker = MagicMock()
            tracker.is_exiting.return_value = False
            tracker.acquire_exit_lock.return_value = True
            tracker.is_swing_position.return_value = False
            tracker.is_new_listing_position.return_value = False
            tracker.is_breakeven_active.return_value = False
            tracker.current_btc_regime = "NORMAL"

            engine = RealtimeRiskEngine(
                lambda: mock_ex,
                SafeOrderExecutor(journal),
                journal,
                MagicMock(),
                MagicMock(),
                MagicMock(),
                tracker,
                MagicMock(),
                fill_processor=fp,
            )

            engine.on_price_tick("KRW-SOL", 90_000.0)
            self.assertTrue(mock_ex.create_order.called)
            # 계좌 가용 10.0개 중 봇 매수분 3.0개만 매도해야 한다.
            self.assertEqual(mock_ex.create_order.call_args.args[2], 3.0)

    def test_bot_controller_cancel_bot_open_orders_reconciles_partial_fill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            cid = journal.record_intent("KRW-ADA", "bid", 10.0, 1_000.0, "limit", exchange="bithumb")
            journal.mark(cid, OrderStatus.OPEN, exchange_uuid="ada-1")

            mock_ex = MagicMock()
            mock_ex.get_open_orders.return_value = [{"uuid": "ada-1", "market": "KRW-ADA"}]
            mock_ex.get_order.return_value = {
                "uuid": "ada-1",
                "state": "cancel",
                "executed_volume": 4.0,
                "remaining_volume": 0.0,
                "price": 1_000.0,
                "paid_fee": 2.0,
            }

            controller = BotController(
                exchange_factory=lambda: mock_ex,
                order_executor=SafeOrderExecutor(journal),
                order_journal=journal,
                risk_manager=MagicMock(),
                trailing_tracker=MagicMock(),
                trade_memory=MagicMock(),
                telegram=MagicMock(),
                get_is_paused=lambda: False,
                set_is_paused=lambda _v: None,
            )

            canceled = controller.cancel_bot_open_orders("KRW-ADA")
            self.assertEqual(canceled, 1)
            order = journal.get_order_by_client_id(cid)
            self.assertEqual(order["status"], OrderStatus.CANCELED)
            self.assertEqual(order["executed_volume"], 4.0)

    def test_order_journal_preserves_older_active_and_unresolved_orders_beyond_500(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            fp = OrderFillProcessor(journal)

            # 1) 500건 이전의 활성 장기 보유 포지션 매수
            long_cid = journal.record_intent("KRW-BTC", "bid", 0.5, 50_000_000.0, "limit", exchange="bithumb")
            fp.process_order_fill(long_cid, OrderStatus.FILLED, executed_volume=0.5, avg_price=50_000_000.0, remaining_volume=0.0)

            # 2) 500건 이전의 미해결 UNKNOWN 주문
            unk_cid = journal.record_intent("KRW-DOGE", "bid", 100.0, 200.0, "limit", exchange="bithumb")
            journal.mark(unk_cid, OrderStatus.UNKNOWN)

            # 3) 이후 510건의 종료 주문 생성
            for idx in range(510):
                cid = journal.record_intent("KRW-XRP", "bid", 10.0, 1_000.0, "limit", exchange="bithumb")
                journal.mark(cid, OrderStatus.CANCELED)

            reloaded = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            self.assertTrue(reloaded.has_active_bot_position("KRW-BTC"))
            self.assertTrue(reloaded.has_unknown_market("KRW-DOGE"))

    def test_safe_order_executor_marks_502_504_as_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="bithumb")
            journal.reconciliation_state = "READY"
            journal.set_valuation_ready(True)
            executor = SafeOrderExecutor(journal)

            resp = MagicMock()
            resp.status_code = 504
            http_err = requests.exceptions.HTTPError("504 Gateway Timeout", response=resp)
            mock_ex = MagicMock()
            mock_ex.get_current_price.return_value = 100_000.0
            mock_ex.create_order.side_effect = http_err

            with self.assertRaises(AmbiguousOrderError):
                executor.submit(
                    mock_ex,
                    market="KRW-BTC",
                    side="bid",
                    volume=0.01,
                    price=100_000.0,
                    ord_type="limit",
                    expected_price=100_000.0,
                    exchange_name="bithumb",
                )
            self.assertTrue(journal.has_unknown_market("KRW-BTC"))


if __name__ == "__main__":
    unittest.main()
