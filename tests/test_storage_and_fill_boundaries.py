"""거래소별 DB 격리와 확인 체결 경계를 외부 파일 없이 검증한다."""

import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import db_manager
from order_safety import OrderFillProcessor, OrderJournal, OrderStatus


class _InMemoryJournal:
    """파일 I/O 없이 체결 처리기의 상태 전이를 검증하는 최소 저널이다."""

    def __init__(self):
        self._lock = threading.RLock()
        self.orders = [{
            "client_order_id": "sell-1", "market": "KRW-BTC", "side": "ask",
            "position_id": "position-1", "avg_buy_price": 100.0, "expected_price": 110.0,
            "processed_executed_volume": 0.0, "processed_fee": 0.0,
            "executed_volume": 0.0, "remaining_volume": 1.0, "exit_reason": "STOP_LOSS",
        }]

    def mark(self, client_order_id, status, **fields):
        # 실제 저널과 같이 체결 처리 후 상태와 누적 필드를 갱신한다.
        order = self.orders[0]
        order["status"] = status
        order.update(fields)

    def get_entry_order_for_exit(self, _order):
        return None


class StorageAndFillBoundaryTests(unittest.TestCase):
    def test_journal_save_failure_keeps_previous_fill_watermark(self):
        """실제 저널에서 원자 저장 오류가 나면 재대사 시 체결량을 다시 읽을 수 있다."""
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="upbit")
            fixture = _InMemoryJournal().orders[0]
            fixture["status"] = OrderStatus.OPEN
            journal.orders.append(fixture)
            self.assertTrue(journal._save())
            with patch("order_safety.journal.write_json_atomically", side_effect=OSError("모의 오류")):
                with self.assertRaises(RuntimeError):
                    journal.mark("sell-1", OrderStatus.FILLED, processed_executed_volume=1.0)
            self.assertEqual(journal.orders[0]["processed_executed_volume"], 0)
            self.assertEqual(journal.reconciliation_state, "PENDING")
            restarted = OrderJournal(data_dir=tmp, exchange_scope="upbit")
            self.assertEqual(restarted.orders[0]["status"], OrderStatus.OPEN)
            self.assertEqual(restarted.orders[0]["processed_executed_volume"], 0)

    def test_partial_fill_uses_incremental_price(self):
        """누적 평균 90원과 100원에서 두 번째 실제 체결 단가는 110원이다."""
        journal = _InMemoryJournal()
        processor = OrderFillProcessor(journal)
        processor.process_order_fill("sell-1", OrderStatus.PARTIALLY_FILLED, 1.0,
                                     avg_price=90, fee=0.1, remaining_volume=1.0)
        result = processor.process_order_fill("sell-1", OrderStatus.FILLED, 2.0,
                                              avg_price=100, fee=0.2)
        self.assertAlmostEqual(result["pnl_krw"], 9.9)
        self.assertEqual(journal.orders[0]["avg_price"], 100)

    def test_trade_memory_recovers_sqlite_after_json_write(self):
        """JSON 저장 이후 SQLite 오류가 나도 재시작 후 두 저장소에 각 한 번 남는다."""
        from trade_memory import TradeMemoryManager
        with tempfile.TemporaryDirectory() as tmp:
            journal = _InMemoryJournal()
            memory = TradeMemoryManager(data_dir=tmp, exchange_scope="upbit")
            with patch.object(memory.db, "insert_trade", side_effect=OSError("모의 SQLite 오류")):
                with self.assertRaises(OSError):
                    OrderFillProcessor(journal, trade_memory=memory).process_order_fill(
                        "sell-1", OrderStatus.FILLED, 1.0, avg_price=90, fee=0.1)
            restored = TradeMemoryManager(data_dir=tmp, exchange_scope="upbit")
            OrderFillProcessor(journal, trade_memory=restored).process_order_fill(
                "sell-1", OrderStatus.FILLED, 1.0, avg_price=90, fee=0.1)
            self.assertEqual(len(restored.get_recent_trades()), 1)
            self.assertEqual(len(restored.db.get_trades(exchange="upbit")), 1)

    def test_rest_cost_basis_and_cooldown_recover_after_journal_failure(self):
        """복수 매수, 누적 부분 체결, 분할 매도, 저널 장애를 한 흐름에서 검증한다."""
        from order_safety.cooldown import CooldownManager
        from risk_manager import DailyRiskManager
        from trade_memory import TradeMemoryManager

        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="upbit")
            risk = DailyRiskManager(data_dir=tmp, exchange="upbit")
            cooldown = CooldownManager(data_dir=tmp)
            memory = TradeMemoryManager(data_dir=tmp, exchange_scope="upbit")
            processor = OrderFillProcessor(journal, risk_manager=risk, cooldown_manager=cooldown, trade_memory=memory)
            market, position = "KRW-BTC", "synthetic-position"

            def order(side, qty, reason="", position_id=position):
                return journal.record_intent(market, side, qty, 100, "limit",
                                             position_id=position_id, exit_reason=reason, exchange="upbit")

            buy1 = order("bid", 2)
            processor.process_order_fill(buy1, OrderStatus.PARTIALLY_FILLED, 1, avg_price=100, fee=1,
                                         remaining_volume=1, rest_confirmed=True)
            processor.process_order_fill(buy1, OrderStatus.FILLED, 2, avg_price=110, fee=2, rest_confirmed=True)
            buy2 = order("bid", 1)
            processor.process_order_fill(buy2, OrderStatus.FILLED, 1, avg_price=140, fee=1, rest_confirmed=True)
            sell1 = order("ask", 1, "STOP_LOSS", position_id=market)
            self.assertEqual(journal.get_order_by_client_id(sell1)["position_id"], position)

            original_save = journal._save

            def save_until_final_mark():
                # 원가와 누적량을 확정하는 마지막 저널 쓰기만 실패시킨다.
                if journal.get_order_by_client_id(sell1)["processed_executed_volume"] == 1:
                    return False
                return original_save()

            with patch.object(journal, "_save", side_effect=save_until_final_mark):
                with self.assertRaises(RuntimeError):
                    processor.process_order_fill(sell1, OrderStatus.FILLED, 1, avg_price=112, fee=1,
                                                 rest_confirmed=True)
            journal = OrderJournal(data_dir=tmp, exchange_scope="upbit")
            risk = DailyRiskManager(data_dir=tmp, exchange="upbit")
            cooldown = CooldownManager(data_dir=tmp)
            memory = TradeMemoryManager(data_dir=tmp, exchange_scope="upbit")
            processor = OrderFillProcessor(journal, risk_manager=risk, cooldown_manager=cooldown, trade_memory=memory)
            # 재시작 후 정상 REST 대사 진입점에서 같은 증빙을 재처리한다.
            def synthetic_rest(client_id):
                self.assertEqual(client_id, sell1)
                return {"state": "done", "executed_volume": "1", "remaining_volume": "0",
                        "paid_fee": "1", "trades": [{"price": "112", "volume": "1"}]}

            self.assertEqual(journal.reconcile_exchange_statuses(
                lambda _: {}, get_order_by_client_id=synthetic_rest, fill_processor=processor,
            ), 1)
            self.assertAlmostEqual(risk.realized_pnl_krw, -10.0)
            self.assertEqual(cooldown._daily_loss_counts[market], 1)
            self.assertEqual(len(memory.get_recent_trades()), 1)
            self.assertEqual(risk.total_trades_today, 1)

            sell2 = order("ask", 2, "SWING_TREND_STOP", position_id=market)
            result = processor.process_order_fill(sell2, OrderStatus.FILLED, 2, avg_price=130, fee=2,
                                                  rest_confirmed=True)
            self.assertAlmostEqual(result["pnl_krw"], 16.0)
            self.assertAlmostEqual(risk.realized_pnl_krw, 6.0)
            self.assertEqual(len(memory.db.get_trades(exchange="upbit")), 2)
            self.assertEqual(float(journal.get_fill_cost_checkpoint(market, position)["fill_cost_state"]["volume"]), 0.0)

    def test_upbit_rest_requires_execution_price_and_paid_fee(self):
        """지정가나 누락된 수수료는 체결 증빙으로 사용하지 않는다."""
        local = {"exchange": "upbit", "price": 100, "requested_volume": 1}
        remote = {"state": "done", "executed_volume": 1, "remaining_volume": 0, "price": 100}
        states = {"done": OrderStatus.FILLED}
        self.assertFalse(OrderJournal._parse_and_validate_remote_order(local, remote, states)[0])
        remote.update(trades=[{"price": "110", "volume": "1"}], paid_fee="0")
        valid, parsed = OrderJournal._parse_and_validate_remote_order(local, remote, states)
        self.assertTrue(valid)
        self.assertEqual(parsed["avg_p"], 110.0)
        remote["trades"][0]["volume"] = "0.5"
        self.assertFalse(OrderJournal._parse_and_validate_remote_order(local, remote, states)[0])

    def test_realized_replay_after_midnight_uses_original_day(self):
        """자정 이후 아직 적용하지 못한 전날 체결은 전날 통계만 갱신한다."""
        from datetime import datetime, timedelta, timezone

        from risk_manager import DailyRiskManager

        kst = timezone(timedelta(hours=9))
        cutoff = datetime(2026, 12, 15, tzinfo=kst)
        with tempfile.TemporaryDirectory() as tmp, patch("risk_manager.get_kst_now", return_value=cutoff):
            risk = DailyRiskManager(data_dir=tmp, exchange="upbit")
            risk.add_realized_trade(-10.0, False, event_key="어제", event_ts=cutoff.timestamp() - 1)
            restarted = DailyRiskManager(data_dir=tmp, exchange="upbit")
            restarted.add_realized_trade(-10.0, False, event_key="어제", event_ts=cutoff.timestamp() - 1)
            self.assertEqual(restarted.realized_pnl_krw, 0.0)
            self.assertEqual(restarted.consecutive_losses, 0)
            self.assertEqual(restarted.daily_history, [
                {"date": "2026-12-14", "total_trades": 1, "win_trades": 0, "realized_pnl_krw": -10.0},
            ])

    def test_cooldown_failed_write_rolls_back_count_and_replays_once(self):
        """실패 시 적용 지문과 손절 횟수가 함께 복원되고 재시작 후에도 중복되지 않는다."""
        import time

        from order_safety.cooldown import CooldownManager

        with tempfile.TemporaryDirectory() as tmp:
            cooldown = CooldownManager(data_dir=tmp)
            args = {"event_key": "모의 지문", "event_ts": time.time(), "exit_price": 90}
            with patch("order_safety.cooldown.write_json_atomically", side_effect=OSError("모의 오류")):
                with self.assertRaises(OSError):
                    cooldown.record_exit("KRW-BTC", "STOP_LOSS", **args)
            self.assertEqual(cooldown._daily_loss_counts, {})
            cooldown.record_exit("KRW-BTC", "STOP_LOSS", **args)
            restarted = CooldownManager(data_dir=tmp)
            restarted.record_exit("KRW-BTC", "STOP_LOSS", **args)
            self.assertEqual(restarted._daily_loss_counts, {"KRW-BTC": 1})

    def test_unlinked_rest_sell_blocks_accounting_and_new_buys(self):
        """보유가를 제공받아도 구형 보유분의 소유 및 취득 원가를 추정하지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(data_dir=tmp, exchange_scope="upbit")
            sell = journal.record_intent("KRW-BTC", "ask", 1, 100, "limit", exit_reason="STOP_LOSS")
            risk = MagicMock()
            processor = OrderFillProcessor(journal, risk_manager=risk)
            result = processor.process_order_fill(sell, OrderStatus.FILLED, 1, avg_price=100, fee=1,
                                                  avg_buy_price=80, rest_confirmed=True)
            self.assertTrue(result["processed"])
            risk.add_realized_trade.assert_not_called()
            self.assertTrue(journal.get_order_by_client_id(sell)["accounting_blocked"])
            self.assertTrue(journal._has_entry_blocking_orders())

    def test_risk_replay_after_journal_failure_and_restart(self):
        """통계 저장 뒤 저널 장애가 나도 재시작 후 같은 손익이 두 번 반영되지 않는다."""
        from risk_manager import DailyRiskManager
        journal = _InMemoryJournal()
        with tempfile.TemporaryDirectory() as tmp:
            risk = DailyRiskManager(data_dir=tmp, exchange="upbit")
            processor = OrderFillProcessor(journal, risk_manager=risk)
            original_mark = journal.mark
            journal.mark = MagicMock(side_effect=OSError("모의 저널 오류"))
            with self.assertRaises(OSError):
                processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=90, fee=0.1)
            self.assertAlmostEqual(risk.realized_pnl_krw, -10.1)
            self.assertEqual(journal.orders[0]["processed_executed_volume"], 0)
            # 별도 인스턴스가 파일에서 지문과 손익을 함께 복구한다.
            restored = DailyRiskManager(data_dir=tmp, exchange="upbit")
            journal.mark = original_mark
            OrderFillProcessor(journal, risk_manager=restored).process_order_fill(
                "sell-1", OrderStatus.FILLED, 1.0, avg_price=90, fee=0.1)
            self.assertAlmostEqual(restored.realized_pnl_krw, -10.1)
            self.assertEqual(restored.total_trades_today, 1)

    def test_risk_persistence_failure_rolls_back(self):
        """손익 파일 저장 실패는 메모리의 손익과 지문도 되돌린다."""
        from risk_manager import DailyRiskManager
        with tempfile.TemporaryDirectory() as tmp:
            risk = DailyRiskManager(data_dir=tmp, exchange="upbit")
            with patch("risk_manager.write_json_atomically", side_effect=OSError("모의 오류")):
                with self.assertRaises(OSError):
                    risk.add_realized_trade(-10, is_win=False, event_key="모의")
            self.assertEqual(risk.realized_pnl_krw, 0)
            self.assertEqual(risk.total_trades_today, 0)
            self.assertEqual(risk._realized_fill_events, {})

    def test_database_manager_is_cached_per_normalized_path(self):
        """빗썸/업비트 DB 요청은 서로 다른 인스턴스이며 같은 경로만 재사용한다."""
        created_paths = []
        self.addCleanup(db_manager._DB_MANAGER_BY_PATH.clear)

        class FakeDatabaseManager:
            def __init__(self, path):
                created_paths.append(path)
                self.db_path = path

        with patch.object(db_manager, "DatabaseManager", FakeDatabaseManager):
            db_manager._DB_MANAGER_BY_PATH.clear()
            bithumb_path = os.path.join("C:\\bot", "data", "trading.db")
            upbit_path = os.path.join("C:\\bot", "data", "upbit", "trading.db")
            first = db_manager.get_db_manager(bithumb_path)
            same = db_manager.get_db_manager(os.path.join("C:\\bot", "data", ".", "trading.db"))
            other = db_manager.get_db_manager(upbit_path)

        self.assertIs(first, same)
        self.assertIsNot(first, other)
        self.assertEqual(len(created_paths), 2)

    def test_exit_cooldown_is_recorded_only_after_confirmed_fill_delta(self):
        """ACK가 아닌 REST 확정 매도 체결 증가분만 쿨다운과 실현손익을 갱신한다."""
        journal = _InMemoryJournal()
        journal.orders[0]["avg_buy_price"] = 100.0
        journal.orders[0]["expected_price"] = 90.0
        cooldown = MagicMock()
        risk = MagicMock()
        processor = OrderFillProcessor(journal, risk_manager=risk, cooldown_manager=cooldown)

        # 체결량이 0이면 어떤 청산 부수상태도 갱신하지 않는다.
        processor.process_order_fill("sell-1", OrderStatus.ACKNOWLEDGED, 0.0, avg_price=90.0)
        cooldown.record_exit.assert_not_called()
        risk.add_realized_trade.assert_not_called()

        # REST 대사가 확인한 체결 증가분에서만 상태를 갱신한다 (손실 체결).
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=90.0, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "STOP_LOSS", exit_price=90.0)
        risk.add_realized_trade.assert_called_once()

    def test_stop_loss_exit_reason_refined_on_profit_and_loss(self):
        """STOP_LOSS 사유가 손익률 양수 시 '본전 보장 익절'로 분리되고 쿨다운 왜곡을 방지한다."""
        journal = _InMemoryJournal()
        journal.orders[0]["exit_reason"] = "STOP_LOSS"
        journal.orders[0]["avg_buy_price"] = 100.0
        cooldown = MagicMock()
        risk = MagicMock()
        trade_mem = MagicMock()
        processor = OrderFillProcessor(journal, risk_manager=risk, cooldown_manager=cooldown, trade_memory=trade_mem)

        # 1. 손실 상태 손절 (90원에 체결, -10%)
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=90.0, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "STOP_LOSS", exit_price=90.0)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "손절 방어")

        # 2. 본전 부근 미세 손실 (99.8원에 체결, -0.2%)
        cooldown.reset_mock()
        trade_mem.reset_mock()
        journal.orders[0]["processed_executed_volume"] = 0.0
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=99.8, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "STOP_LOSS", exit_price=99.8)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "본전 방어")

        # 3. 이익 상태 본전보장스탑 (105원에 체결, +5%)
        cooldown.reset_mock()
        trade_mem.reset_mock()
        journal.orders[0]["processed_executed_volume"] = 0.0
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=105.0, remaining_volume=0.0)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "본전 보장 익절")

    def test_time_stop_exit_reason_refined_to_breakeven_and_profit(self):
        """TIME_STOP 사유가 +0.2%~+1.5%는 '타임스탑 본전익절', +1.5% 이상은 '타임스탑 고수익익절'로 분리된다."""
        journal = _InMemoryJournal()
        journal.orders[0]["exit_reason"] = "TIME_STOP"
        journal.orders[0]["avg_buy_price"] = 100.0
        cooldown = MagicMock()
        risk = MagicMock()
        trade_mem = MagicMock()
        processor = OrderFillProcessor(journal, risk_manager=risk, cooldown_manager=cooldown, trade_memory=trade_mem)

        # 1. 고수익 타임스탑 (+4.0% 익절, 104원에 체결)
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=104.0, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "PROFIT_TIMESTOP", exit_price=104.0)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "타임스탑 고수익익절 (PROFIT_TIMESTOP)")

        # 2. 본전 타임스탑 (+0.5% 본전익절, 100.5원에 체결)
        cooldown.reset_mock()
        trade_mem.reset_mock()
        journal.orders[0]["processed_executed_volume"] = 0.0
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=100.5, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "BREAKEVEN_TIMESTOP", exit_price=100.5)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "타임스탑 본전익절 (BREAKEVEN_TIMESTOP)")

        # 3. 횡보 타임스탑 (-0.1% 미세손실, 99.9원에 체결)
        cooldown.reset_mock()
        trade_mem.reset_mock()
        journal.orders[0]["processed_executed_volume"] = 0.0
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=99.9, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "TIME_STOP", exit_price=99.9)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "타임스탑 횡보청산")

        # 4. 추세이탈 타임스탑 (-1.0% 손실, 99.0원에 체결)
        cooldown.reset_mock()
        trade_mem.reset_mock()
        journal.orders[0]["processed_executed_volume"] = 0.0
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=99.0, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "TIME_STOP", exit_price=99.0)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "타임스탑 추세이탈청산")

    def test_ai_emergency_exit_reason_refined_to_korean(self):
        """AI_EMERGENCY_EXIT 사유가 확정 체결 시 쿨다운에는 원본 코드로, 거래 메모리에는 한글 레이블로 반영된다."""
        journal = _InMemoryJournal()
        journal.orders[0]["exit_reason"] = "AI_EMERGENCY_EXIT"
        journal.orders[0]["avg_buy_price"] = 100.0
        cooldown = MagicMock()
        risk = MagicMock()
        trade_mem = MagicMock()
        processor = OrderFillProcessor(journal, risk_manager=risk, cooldown_manager=cooldown, trade_memory=trade_mem)

        # 손실 상태의 AI 비상탈출 (90원에 체결)
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=90.0, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "AI_EMERGENCY_EXIT", exit_price=90.0)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "AI 긴급 비상탈출")

        # 이익 상태의 AI 비상탈출 (110원에 체결)
        cooldown.reset_mock()
        trade_mem.reset_mock()
        journal.orders[0]["processed_executed_volume"] = 0.0
        processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=110.0, remaining_volume=0.0)
        cooldown.record_exit.assert_called_once_with("KRW-BTC", "AI_EMERGENCY_EXIT", exit_price=110.0)
        self.assertEqual(trade_mem.record_completed_trade.call_args.kwargs["reason"], "AI 긴급 익절탈출")

    def test_reconcile_idempotent_filled_order_does_not_warn(self):
        """이미 FILLED 상태인 주문의 후속 대사는 경고 없이 FILLED를 유지하고, 미체결 FILLED는 거부한다."""
        journal = _InMemoryJournal()
        processor = OrderFillProcessor(journal)

        # 1. 0체결 상태에서 FILLED 요구 -> 거부 및 RECONCILIATION_PENDING
        with self.assertLogs("order_safety.fill_processor", level="WARNING") as cm:
            res = processor.process_order_fill("sell-1", OrderStatus.FILLED, 0.0, avg_price=110.0)
            self.assertIn("체결 증가분 없이 FILLED 상태를 거부했습니다", cm.output[0])
            self.assertEqual(res["status"], OrderStatus.RECONCILIATION_PENDING)

        # 2. 정상 전량 체결로 FILLED 승격
        res_fill = processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=110.0, remaining_volume=0.0)
        self.assertEqual(res_fill["status"], OrderStatus.FILLED)
        self.assertEqual(res_fill["fill_delta"], 1.0)

        # 3. 이미 FILLED된 주문에 대해 후속 REST 대사가 다시 동일 수량으로 들어올 때: WARNING 없이 통과
        with self.assertLogs("order_safety.fill_processor", level="DEBUG") as cm_debug:
            res_dup = processor.process_order_fill("sell-1", OrderStatus.FILLED, 1.0, avg_price=110.0, remaining_volume=0.0)
            self.assertEqual(res_dup["status"], OrderStatus.FILLED)
            self.assertEqual(res_dup["fill_delta"], 0.0)
            self.assertTrue(any("이미 FILLED 완료된 주문" in o for o in cm_debug.output))


    def test_insert_trade_canonical_field_mapping(self):
        """insert_trade 호출 시 레거시 키(reason, btc_regime, bars_held)가 표준 컬럼으로 매핑된다."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            test_db = os.path.join(tmpdir, "test_trading.db")
            mgr = db_manager.get_db_manager(test_db)
            trade_sample = {
                "market": "KRW-ETH",
                "timestamp": "2026-09-06 12:00:00",
                "entry_price": 3000000.0,
                "exit_price": 3090000.0,
                "pnl_krw": 90000.0,
                "pnl_pct": 3.0,
                "side": "트레일링 익절",
                "reason": "1차 목표 도달 트레일링",
                "btc_regime": "BULL_TREND",
                "bars_held": 6,
            }
            row_id = mgr.insert_trade("upbit", trade_sample)
            self.assertGreater(row_id, 0)

            trades = mgr.get_trades("upbit", "KRW-ETH")
            self.assertEqual(len(trades), 1)
            row = trades[0]
            self.assertEqual(row["exchange"], "upbit")
            self.assertEqual(row["market"], "KRW-ETH")
            self.assertIn("트레일링", row["exit_reason"])
            self.assertEqual(row["market_regime"], "BULL_TREND")
            self.assertEqual(row["hold_duration_min"], 30)  # 6봉 * 5분 = 30분
            self.assertEqual(row["exit_time"], "2026-09-06 12:00:00")

    def test_archive_anomalous_trade_memory_isolates_legacy_pollution(self):
        """빈 exit_reason, UNKNOWN 레짐, 초대형 이상치만 trade_memory_archive로 분리하고 정상 거래는 보존한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = db_manager.DatabaseManager(db_path=os.path.join(tmpdir, "test.db"))
            mgr.insert_trade("bithumb", {
                "market": "KRW-BTC",
                "pnl_krw": 1200.0,
                "exit_reason": "1차 분할익절",
                "market_regime": "NORMAL",
            })
            mgr.insert_trade("bithumb", {
                "market": "KRW-BTC",
                "pnl_krw": -20000000.0,
                "exit_reason": "",
                "market_regime": "NORMAL",
            })
            mgr.insert_trade("bithumb", {
                "market": "KRW-ETH",
                "pnl_krw": 150000.0,
                "exit_reason": "TRAILING_STOP",
                "market_regime": "UNKNOWN",
            })
            moved = mgr.archive_anomalous_trade_memory("bithumb")
            self.assertEqual(moved, 2)
            remaining = mgr.get_trades("bithumb")
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["exit_reason"], "1차 분할익절")
            mgr.dispose()


if __name__ == "__main__":
    unittest.main()
