"""미체결 주문의 REST 대사와 재정정 안전 경계를 검증한다."""
import datetime
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from order_safety import OrderFillProcessor, OrderJournal, OrderStatus
from realtime_engine import RealtimeRiskEngine


def test_unfilled_cancel_saves_remote_state_without_fill_warning():
    # 체결이 없는 주문의 가격 차이는 체결 슬리피지가 아니다.
    with tempfile.TemporaryDirectory() as path:
        journal = OrderJournal(data_dir=path, exchange_scope="upbit")
        cid = journal.record_intent("KRW-BTC", "bid", 1, 100, "limit", expected_price=110, exchange="upbit")
        journal.mark(cid, OrderStatus.RECONCILIATION_PENDING, exchange_uuid="test")
        processor = OrderFillProcessor(journal)
        remote = {"state": "cancel", "executed_volume": "0", "remaining_volume": "1", "price": "100", "paid_fee": "0"}
        with patch("order_safety.fill_processor.logger.warning") as warning:
            assert journal.reconcile_client_order(cid, lambda _: remote, fill_processor=processor)
        order = journal.get_order_by_client_id(cid)
        assert order["status"] == OrderStatus.CANCELED
        assert order["exchange_state"] == "cancel"
        assert order["executed_volume"] == 0
        assert order.get("slippage_bps", 0) == 0
        warning.assert_not_called()


def test_uuid_mark_save_failure_preserves_state_and_blocks_entry():
    # UUID 경로에서도 저장 실패가 메모리상의 취소 진행으로 숨겨지면 안 된다.
    with tempfile.TemporaryDirectory() as path:
        journal = OrderJournal(data_dir=path, exchange_scope="upbit")
        cid = journal.record_intent("KRW-BTC", "bid", 1, 100, "limit", exchange="upbit")
        journal.mark(cid, OrderStatus.OPEN, exchange_uuid="test")
        with patch.object(journal, "_save", return_value=False), pytest.raises(RuntimeError):
            journal.mark_by_uuid("test", OrderStatus.RECONCILIATION_PENDING)
        assert journal.get_order_by_client_id(cid)["status"] == OrderStatus.OPEN
        assert journal.reconciliation_state == "PENDING"


@pytest.mark.parametrize("remote_state,gate_ok,expected", [("cancel", True, 1), ("wait", True, 0), ("cancel", False, 0)])
@patch("realtime_engine.evaluate_buy_orderbook_impact", return_value=(True, "OK", {}))
@patch("realtime_engine.evaluate_pre_buy_submit_gate", return_value=(True, "OK", "OK", {}))
def test_requote_only_after_confirmed_cancel(_gate, _impact, remote_state, gate_ok, expected):
    # 5분 지난 주문도 계획가 이내에서만 정정하고 취소가 미확정이면 재주문하지 않는다.
    with tempfile.TemporaryDirectory() as path:
        journal = OrderJournal(data_dir=path, exchange_scope="upbit")
        cid = journal.record_intent("KRW-BTC", "bid", 100, 100, "limit", exchange="upbit", entry_strategy_snapshot={"planned_entry_price": 101})
        journal.mark(cid, OrderStatus.OPEN, exchange_uuid="test")
        exchange = MagicMock()
        exchange.key = "upbit"
        exchange.get_open_orders.return_value = [{"uuid": "test", "market": "KRW-BTC", "side": "bid", "price": 100, "volume": 100, "created_at": (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=305)).isoformat()}]
        exchange.get_current_price.return_value = 100.5
        exchange.adjust_price_to_tick.return_value = 100.5
        exchange.round_volume.side_effect = lambda _, volume: volume
        exchange.get_order.return_value = {"state": remote_state, "executed_volume": "0", "remaining_volume": "100", "price": "100", "paid_fee": "0"}
        executor = MagicMock()
        engine = RealtimeRiskEngine(lambda: exchange, executor, journal, *[MagicMock() for _ in range(5)], fill_processor=OrderFillProcessor(journal))
        engine.ws_client = MagicMock()
        _gate.return_value = (gate_ok, "차단", "검증 실패", {})
        assert engine.requote_pending_orders() == expected
        assert executor.submit.call_count == expected
        if expected:
            assert executor.submit.call_args.kwargs["entry_strategy_snapshot"]["requote_attempted"] is True
        elif remote_state == "wait":
            assert journal.get_order_by_client_id(cid)["status"] == OrderStatus.RECONCILIATION_PENDING
