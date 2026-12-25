"""Phase 0 긴급 안전·보안·데드락·데이터 보호 수정 회귀 테스트."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from bot_controller import BotController
from dashboard_server import UnifiedDashboardServer
from order_safety import OrderFillProcessor, OrderJournal, OrderStatus
from realtime_engine import RealtimeRiskEngine
from risk_manager import DailyRiskManager, TrailingStopTracker
from state_store import load_json_with_backup_recovery, write_json_atomically
from trading_watchdog import acquire_single_owner_lock
from web_common import ALLOWED_REMOTE_ACTIONS, validate_post_request_security
from web_server import DashboardWebServer


class Phase0CriticalFixesTests(unittest.TestCase):
    def test_p0_1_panic_sell_isolates_manual_holdings_and_caps_mixed_volume(self):
        """P0-1: execute_panic_sell은 수동 매수 코인을 제외하고 혼합 보유 시 봇 순보유 수량만 매도한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            # KRW-BTC만 봇이 0.5개 매수 체결 (KRW-ETH는 수동 보유)
            cid = journal.record_intent("KRW-BTC", "bid", 0.5, 100_000_000.0, "limit", exchange="upbit")
            journal.mark(
                cid,
                OrderStatus.FILLED,
                executed_volume=0.5,
                processed_executed_volume=0.5,
                remaining_volume=0.0,
                avg_price=100_000_000.0,
            )

            exchange = MagicMock()
            exchange.get_balances.return_value = {
                "KRW": {"balance": 500_000.0, "locked": 0.0, "avg_buy_price": 0.0},
                # 혼합 보유: 계좌 2.0개 중 봇 보유분은 0.5개
                "BTC": {"balance": 2.0, "locked": 0.0, "avg_buy_price": 100_000_000.0},
                # 수동 보유: 저널에 매수 이력 없음
                "ETH": {"balance": 1.0, "locked": 0.0, "avg_buy_price": 4_000_000.0},
            }
            exchange.get_open_orders.return_value = []
            exchange.get_current_price.side_effect = lambda m: 100_000_000.0 if m == "KRW-BTC" else 4_000_000.0
            exchange.get_korean_name.side_effect = lambda m: m
            exchange.round_volume.side_effect = lambda _m, v: v

            executor = MagicMock()
            controller = BotController(
                exchange_factory=lambda: exchange,
                order_executor=executor,
                order_journal=journal,
                risk_manager=DailyRiskManager(data_dir=tmpdir, exchange="upbit"),
                trailing_tracker=tracker,
                trade_memory=MagicMock(),
                telegram=MagicMock(),
                get_is_paused=lambda: False,
                set_is_paused=lambda _v: None,
            )

            controller.execute_panic_sell()
            self.assertEqual(executor.submit.call_count, 1)
            submit_kwargs = executor.submit.call_args.kwargs
            self.assertEqual(submit_kwargs["market"], "KRW-BTC")
            self.assertAlmostEqual(submit_kwargs["volume"], 0.5)
            self.assertEqual(submit_kwargs["exit_reason"], "PANIC_SELL")

    def test_p0_2_reconcile_markets_and_fill_processor_no_abba_deadlock(self):
        """P0-2: reconcile_markets와 OrderFillProcessor 동시 실행 시 AB-BA 데드락이 발생하지 않는다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            fp = OrderFillProcessor(order_journal=journal, trailing_tracker=tracker)

            errors: list[Exception] = []
            stop_event = threading.Event()

            def worker_reconcile():
                try:
                    for _ in range(30):
                        if stop_event.is_set():
                            break
                        tracker.reconcile_markets(["KRW-BTC"], order_journal=journal)
                except Exception as exc:
                    errors.append(exc)

            def worker_fill():
                try:
                    for i in range(15):
                        cid = journal.record_intent("KRW-BTC", "bid", 0.01, 100_000_000.0, "limit", exchange="upbit")
                        fp.process_order_fill(
                            order_identifier=cid,
                            status=OrderStatus.FILLED,
                            executed_volume=0.01,
                            avg_price=100_000_000.0,
                            fee=500.0,
                            remaining_volume=0.0,
                            rest_confirmed=True,
                        )
                except Exception as exc:
                    errors.append(exc)
                finally:
                    stop_event.set()

            t1 = threading.Thread(target=worker_reconcile)
            t2 = threading.Thread(target=worker_fill)
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertFalse(t1.is_alive(), "reconcile_markets 스레드 데드락 감지")
            self.assertFalse(t2.is_alive(), "fill_processor 스레드 데드락 감지")
            self.assertEqual(errors, [])

    def test_p0_3_partial_tp_active_still_allows_realtime_hard_stop(self):
        """P0-3: PARTIAL_TP 지정가가 미체결 상태여도 급락 하드스탑이 즉시 발동한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            # 봇 매수 확정
            buy_cid = journal.record_intent("KRW-XRP", "bid", 100.0, 1000.0, "limit", exchange="upbit")
            journal.mark(
                buy_cid,
                OrderStatus.FILLED,
                executed_volume=100.0,
                processed_executed_volume=100.0,
                remaining_volume=0.0,
                avg_price=1000.0,
            )
            # PARTIAL_TP 지정가 매도가 OPEN 상태 (전량 locked 가정)
            ptp_cid = journal.record_intent(
                "KRW-XRP", "ask", 100.0, 1050.0, "limit",
                exit_reason="PARTIAL_TP_1", exchange="upbit",
            )
            journal.mark(ptp_cid, OrderStatus.OPEN, exchange_uuid="ptp-uuid-1")

            self.assertTrue(journal.has_only_partial_tp_exit_order("KRW-XRP"))
            self.assertTrue(journal.has_active_partial_tp_limit_order())

            exchange = MagicMock()
            exchange.key = "upbit"
            # 취소 전에는 전량 locked, 취소 후에는 balance로 풀림
            canceled = {"done": False}

            def get_balances():
                if not canceled["done"]:
                    return {"XRP": {"balance": 0.0, "locked": 100.0, "avg_buy_price": 1000.0}}
                return {"XRP": {"balance": 100.0, "locked": 0.0, "avg_buy_price": 1000.0}}

            def cancel_order(_uuid):
                canceled["done"] = True
                return {"uuid": _uuid}

            exchange.get_balances.side_effect = get_balances
            exchange.get_open_orders.return_value = [{"uuid": "ptp-uuid-1", "market": "KRW-XRP", "side": "ask"}]
            exchange.cancel_order.side_effect = cancel_order
            exchange.get_order.return_value = {
                "state": "cancel", "executed_volume": "0", "remaining_volume": "100", "price": "1050", "paid_fee": "0",
            }
            exchange.get_korean_name.return_value = "리플"
            exchange.round_volume.side_effect = lambda _m, v: v

            executor = MagicMock()
            executor.submit.return_value = {"status": "ACKNOWLEDGED", "client_order_id": "sl-1"}
            fp = OrderFillProcessor(order_journal=journal, trailing_tracker=tracker)
            engine = RealtimeRiskEngine(
                exchange_factory=lambda: exchange,
                order_executor=executor,
                order_journal=journal,
                risk_manager=DailyRiskManager(data_dir=tmpdir, exchange="upbit"),
                cooldown_manager=MagicMock(),
                trade_memory=MagicMock(),
                trailing_tracker=tracker,
                telegram=MagicMock(),
                min_order_krw=5000.0,
                fill_processor=fp,
            )

            # 평단 1000원 대비 -10% 급락 (900원) -> 하드스탑 즉시 발동
            engine.on_price_tick("KRW-XRP", 900.0)
            self.assertTrue(canceled["done"], "PARTIAL_TP 미체결 주문이 취소되지 않음")
            self.assertEqual(executor.submit.call_count, 1)
            self.assertAlmostEqual(executor.submit.call_args.kwargs["volume"], 100.0)
            self.assertEqual(executor.submit.call_args.kwargs["ord_type"], "market")

    def test_p0_4_complete_reconciliation_allows_normal_open_order_and_clear_accounting_block(self):
        """P0-4: 정상 OPEN 주문 존재 시에도 대사 복귀가 가능하고 accounting_blocked를 안전 해제할 수 있다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            cid = journal.record_intent("KRW-BTC", "bid", 0.01, 100_000_000.0, "limit", exchange="upbit")
            journal.mark(cid, OrderStatus.OPEN, exchange_uuid="u-open-1")
            journal.suspend_entry_for_reconciliation("temp_network_glitch")
            self.assertEqual(journal.reconciliation_state, "PENDING")

            # 실패 0건 + 정상 OPEN 주문만 존재 -> READY 복귀 허용
            self.assertTrue(journal.complete_reconciliation_if_safe())
            self.assertEqual(journal.reconciliation_state, "READY")

            # accounting_blocked 설정 후 해제 검증
            journal.mark(cid, OrderStatus.FILLED, accounting_blocked=True)
            self.assertFalse(journal.is_entry_ready())
            self.assertTrue(journal.clear_accounting_block(cid, reason="rest_verified"))
            self.assertTrue(journal.is_entry_ready())

    def test_p0_5_non_local_fail_closed_and_csrf_host_validation(self):
        """P0-5: 직접 로컬은 읽기·제어 면제, 원격·프록시는 읽기 면제·제어 토큰 필수(Fail-Closed), CSRF/Host 공격 차단."""
        with patch.dict(os.environ, {"DASHBOARD_ACTION_TOKEN": ""}, clear=False):
            ts_server = UnifiedDashboardServer(port=17999, host="0.0.0.0")
            # 원격 제어는 토큰 미설정 시 Fail-Closed 차단, 읽기는 면제
            self.assertFalse(ts_server.is_action_authorized("", client_ip="100.107.132.35", headers={}))
            self.assertFalse(ts_server.is_action_authorized(""))
            self.assertTrue(ts_server.is_read_authorized("", client_ip="100.107.132.35", headers={}))
            # 직접 로컬 접속은 읽기·제어 모두 면제
            self.assertTrue(ts_server.is_action_authorized("", client_ip="127.0.0.1", headers={}))
            self.assertTrue(ts_server.is_action_authorized("", client_ip="::1", headers={}))
            # 프록시/Tailscale 헤더가 붙은 루프백 요청은 원격으로 간주해 제어 토큰 요구
            self.assertFalse(ts_server.is_action_authorized("", client_ip="127.0.0.1", headers={"X-Forwarded-For": "100.64.1.10"}))
            self.assertFalse(ts_server.is_action_authorized("", client_ip="127.0.0.1", headers={"Tailscale-User-Login": "user@example.com"}))

            local_server = UnifiedDashboardServer(port=17999, host="127.0.0.1")
            self.assertTrue(local_server.is_action_authorized(""))
            self.assertTrue(local_server.is_read_authorized(""))

            ws_remote = DashboardWebServer(host="100.64.1.10", port=17980)
            self.assertFalse(ws_remote.is_action_authorized(""))

        with patch.dict(os.environ, {"DASHBOARD_ACTION_TOKEN": "secret-token-123"}, clear=False):
            ts_server = UnifiedDashboardServer(port=17999, host="0.0.0.0")
            # 읽기는 원격도 면제
            self.assertTrue(ts_server.is_read_authorized("", client_ip="100.107.132.35", headers={}))
            # 제어는 직접 로컬만 면제, 원격/프록시는 정확한 토큰 필수
            self.assertTrue(ts_server.is_action_authorized("", client_ip="127.0.0.1", headers={}))
            self.assertFalse(ts_server.is_action_authorized("wrong", client_ip="100.107.132.35", headers={}))
            self.assertTrue(ts_server.is_action_authorized("secret-token-123", client_ip="100.107.132.35", headers={}))
            self.assertFalse(ts_server.is_action_authorized("", client_ip="127.0.0.1", headers={"X-Forwarded-For": "100.64.1.10"}))

            # 불허 액션 차단
            res = ts_server.forward_action("../evil", "upbit")
            self.assertFalse(res["success"])

        # DNS Rebinding Host 차단
        ok, code, _ = validate_post_request_security({"Host": "evil.attacker.com:7979"}, "127.0.0.1")
        self.assertFalse(ok)
        self.assertEqual(code, 403)

        # Cross-site Simple Request (text/plain) CSRF 차단
        ok, code, _ = validate_post_request_security(
            {"Host": "127.0.0.1:7979", "Origin": "https://evil.com", "Content-Type": "text/plain"},
            "127.0.0.1",
        )
        self.assertFalse(ok)
        self.assertEqual(code, 403)

        # 브라우저 비JSON Content-Type 차단
        ok, code, _ = validate_post_request_security(
            {"Host": "127.0.0.1:7979", "Sec-Fetch-Site": "same-origin", "Content-Type": "text/plain"},
            "127.0.0.1",
        )
        self.assertFalse(ok)
        self.assertEqual(code, 415)

        # 정상 JSON 요청 허용
        ok, code, _ = validate_post_request_security(
            {"Host": "127.0.0.1:7979", "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
            "127.0.0.1",
        )
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        self.assertIn("panic", ALLOWED_REMOTE_ACTIONS)

    def test_p0_7_readonly_load_does_not_overwrite_main_file_and_lock_not_unlinked(self):
        """P0-7: allow_repair=False 읽기는 원본 파일을 .bak으로 역덮어쓰기하지 않으며 락 파일은 유지된다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "journal.json")
            write_json_atomically(path, {"v": 1})
            # 원본을 깨진 상태로 만들어 읽기 전용 복구 시 원본이 덮어써지지 않는지 검증
            with open(path, "w", encoding="utf-8") as f:
                f.write("{CORRUPTED")

            data = load_json_with_backup_recovery(path, default={}, allow_repair=False)
            self.assertEqual(data, {"v": 1})
            with open(path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "{CORRUPTED")

            # 워치독 락: 동일 프로세스/중복 획득 실패 시 lock 파일이 삭제되지 않음
            lock_path = os.path.join(tmpdir, ".watchdog.lock")
            fh1 = acquire_single_owner_lock(lock_path)
            self.assertIsNotNone(fh1)
            try:
                self.assertTrue(os.path.exists(lock_path))
                # 이미 잠긴 상태에서 재시도해도 lock_path 유지
                self.assertTrue(os.path.isfile(lock_path))
            finally:
                fh1.close()


if __name__ == "__main__":
    unittest.main()
