import os
import sys
import tempfile
import time
import types
import unittest

try:
    import requests
except ModuleNotFoundError:  # Keep unit tests runnable before optional runtime deps are installed.
    class RequestException(Exception):
        pass

    class Timeout(RequestException):
        pass

    class ConnectionError(RequestException):
        pass

    requests = types.SimpleNamespace(
        exceptions=types.SimpleNamespace(
            RequestException=RequestException,
            Timeout=Timeout,
            ConnectionError=ConnectionError,
        )
    )
    sys.modules["requests"] = requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from order_safety import (
    AmbiguousOrderError,
    CooldownManager,
    OrderJournal,
    OrderStatus,
    RiskGuard,
    SafeOrderExecutor,
    calculate_risk_position_size,
    evaluate_buy_orderbook_impact,
    evaluate_pre_buy_submit_gate,
    get_dynamic_portfolio_tiers,
)


class TimeoutBithumb:
    def create_order(self, *args, **kwargs):
        raise requests.exceptions.Timeout("response lost")


class SuccessBithumb:
    def create_order(self, *args, **kwargs):
        return {"uuid": "exchange-1"}

    def get_order(self, uuid):
        return {"uuid": uuid, "state": "done"}


class OrderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.temp_dir.name, "orders.json"))
        # 실거래는 REST 대사 완료 후에만 BUY를 제출하므로 테스트 저널도 READY로 맞춘다.
        # 정상 평가를 전제로 주문 수명주기를 검증한다.
        self.journal.set_valuation_ready(True)
        self.journal.reconciliation_state = "READY"
        self.journal.reconciliation_metrics["last_completed_at"] = time.time()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_timeout_is_recorded_and_blocks_a_duplicate_buy(self):
        executor = SafeOrderExecutor(self.journal)
        with self.assertRaises(AmbiguousOrderError):
            executor.submit(TimeoutBithumb(), "KRW-BTC", "bid", volume=1, price=10000)
        self.assertEqual(self.journal.orders[-1]["status"], "UNKNOWN")
        self.assertTrue(self.journal.has_unresolved_market("KRW-BTC"))

    def test_exchange_completion_unblocks_the_market(self):
        executor = SafeOrderExecutor(self.journal)
        executor.submit(SuccessBithumb(), "KRW-BTC", "bid", volume=1, price=10000)
        self.assertTrue(self.journal.has_unresolved_market("KRW-BTC"))
        self.assertEqual(self.journal.reconcile_exchange_statuses(SuccessBithumb().get_order), 1)
        self.assertEqual(self.journal.orders[-1]["status"], "FILLED")
        self.assertFalse(self.journal.has_unresolved_market("KRW-BTC"))

    def test_exchange_partial_fill_updates_status_to_partially_filled(self):
        executor = SafeOrderExecutor(self.journal)
        executor.submit(SuccessBithumb(), "KRW-BTC", "bid", volume=1, price=10000)
        
        def mock_get_order(_uuid):
            return {"uuid": _uuid, "status": "trade", "executed_volume": "0.5", "remaining_volume": "0.5"}
        
        self.assertEqual(self.journal.reconcile_exchange_statuses(mock_get_order), 1)
        self.assertEqual(self.journal.orders[-1]["status"], "PARTIALLY_FILLED")
        self.assertTrue(self.journal.has_unresolved_market("KRW-BTC"))

    def test_private_fill_event_updates_journal_by_client_order_id(self):
        client_id = self.journal.record_intent("KRW-BTC", "bid", 1, 10000, "limit")
        self.assertTrue(self.journal.apply_private_order_event({
            "client_order_id": client_id,
            "state": "trade",
            "order_id": "order-1",
            "executed_volume": "0.4",
            "remaining_volume": "0.6",
        }))
        order = self.journal.orders[-1]
        self.assertEqual(order["status"], "PARTIALLY_FILLED")
        self.assertEqual(order["exchange_order_id"], "order-1")

    def test_risk_guard_enforces_position_and_exposure_limits(self):
        guard = RiskGuard(5000, max_open_positions=2, max_position_pct=0.35, max_total_exposure_pct=0.85, max_order_krw=0)
        self.assertEqual(guard.validate_buy("KRW-BTC", 400_000, 900_000, 1_000_000, []), (False, "종목당 비중 한도 초과"))
        self.assertEqual(guard.validate_buy("KRW-BTC", 100_000, 900_000, 1_000_000, ["KRW-ETH", "KRW-XRP"]), (False, "동시 보유 종목 수 한도 초과"))
        self.assertEqual(guard.validate_buy("KRW-BTC", 100_000, 900_000, 1_000_000, []), (True, "OK"))

    def test_cooldown_manager(self):
        cd = CooldownManager(
            default_sl_cooldown=0.0,
            default_tp_cooldown=50.0,
            default_time_stop_cooldown=100.0,
            data_dir=self.temp_dir.name,
        )
        # 타임스탑 발생 시 쿨다운 정상 적용
        cd.record_exit("KRW-BTC", "TIME_STOP", exit_price=100.0)
        is_cd, rem = cd.is_in_cooldown("KRW-BTC")
        self.assertTrue(is_cd)
        self.assertGreater(rem, 0.0)

        # 쿨다운 중에는 check_reentry_allowed가 False
        allowed, reason = cd.check_reentry_allowed("KRW-BTC", 100.5)
        self.assertFalse(allowed)
        self.assertIn("쿨다운 대기 중", reason)

        is_cd_eth, _ = cd.is_in_cooldown("KRW-ETH")
        self.assertFalse(is_cd_eth)

    def test_stop_loss_enforces_cooldown_and_daily_limit(self):
        """손절 발생 시 30분 쿨다운 적용 및 동일 종목 2회 손절 시 당일 완전 차단 검증"""
        cd = CooldownManager(
            default_sl_cooldown=1800.0,
            default_tp_cooldown=1800.0,
            default_time_stop_cooldown=2700.0,
            max_daily_losses_per_market=2,
            data_dir=self.temp_dir.name,
        )
        # 100원에 1차 손절 청산 발생
        cd.record_exit("KRW-SOL", "STOP_LOSS", exit_price=100.0)

        # 1. 30분(1800초) 쿨다운이 정상 적용되어야 함
        is_cd, rem = cd.is_in_cooldown("KRW-SOL")
        self.assertTrue(is_cd)
        self.assertGreater(rem, 1700.0)

        # 2. 쿨다운 중에는 재진입이 차단되어야 함
        allowed, reason = cd.check_reentry_allowed("KRW-SOL", 95.0)
        self.assertFalse(allowed)
        self.assertIn("쿨다운 대기 중", reason)

        # 3. 당일 손절 카운트 1회 확인
        self.assertEqual(cd.get_daily_loss_count("KRW-SOL"), 1)

        # 4. 동일 종목 2차 손절 청산 발생 (100원에 재진입 후 95원에 손절)
        cd.record_exit("KRW-SOL", "손절 방어", exit_price=95.0)
        self.assertEqual(cd.get_daily_loss_count("KRW-SOL"), 2)

        # 5. 당일 2회 손절 누적으로 재진입 쿨다운 적용 확인
        allowed_blocked, reason_blocked = cd.check_reentry_allowed("KRW-SOL", 98.0)
        self.assertFalse(allowed_blocked)
        self.assertIn("당일 손절 2회 누적", reason_blocked)
        self.assertIn("재진입 쿨다운 대기 중", reason_blocked)

        # 6. 3시간 쿨다운 만료 후 반등 회복 시 재진입 허용 검증
        with cd._lock:
            cd._records["KRW-SOL"]["expire_at"] = time.time() - 1.0
        allowed_after_cd, _ = cd.check_reentry_allowed("KRW-SOL", 96.0)
        self.assertTrue(allowed_after_cd)

    def test_whipsaw_reentry_prevention_scenario(self):
        """316원 타임스탑 매도 후 317원 재매수 시도와 같은 휩쏘 횡보 재진입 차단 검증 (타임스탑 유지)"""
        cd = CooldownManager(
            default_sl_cooldown=0.0,
            default_tp_cooldown=0.0,
            default_time_stop_cooldown=0.0,
            data_dir=self.temp_dir.name,
        )

        # 1. 타임스탑 316원 청산 기록
        cd.record_exit("KRW-CSIX", "TIME_STOP", exit_price=316.0)

        # 317원 (+0.32% 박스권 횡보) 시도 -> 차단되어야 함
        allowed, reason = cd.check_reentry_allowed("KRW-CSIX", 317.0, min_gap_pct=0.015)
        self.assertFalse(allowed)
        self.assertIn("박스권 횡보 구간", reason)
        self.assertIn("휩쏘 재진입 방지", reason)

        # 315원 (-0.32% 박스권 횡보) 시도 -> 차단되어야 함
        allowed_down, reason_down = cd.check_reentry_allowed("KRW-CSIX", 315.0, min_gap_pct=0.015)
        self.assertFalse(allowed_down)
        self.assertIn("박스권 횡보 구간", reason_down)

        # 322원 (+1.9% 상방 돌파) 시도 -> 승인되어야 함
        allowed_up, reason_up = cd.check_reentry_allowed("KRW-CSIX", 322.0, min_gap_pct=0.015)
        self.assertTrue(allowed_up)
        self.assertEqual(reason_up, "OK")

    def test_trailing_exit_requires_price_recovery_before_reentry(self):
        """트레일링 청산 뒤 하락한 가격에서의 재진입은 추가 하락 추격을 막아야 한다."""
        cd = CooldownManager(
            default_sl_cooldown=0.0,
            default_tp_cooldown=0.0,
            default_time_stop_cooldown=0.0,
            data_dir=self.temp_dir.name,
        )
        cd.record_exit("KRW-0G", "TRAILING_STOP", exit_price=341.0)

        blocked, reason = cd.check_reentry_allowed("KRW-0G", 335.0, min_gap_pct=0.015)
        self.assertFalse(blocked)
        self.assertIn("유의미한 회복", reason)

        allowed, _ = cd.check_reentry_allowed("KRW-0G", 347.0, min_gap_pct=0.015)
        self.assertTrue(allowed)

    def test_buy_orderbook_impact_blocks_insufficient_depth_and_high_slippage(self):
        """사전 호가 검증은 잔량 부족과 임계치 초과 가격 충격을 모두 차단해야 한다."""
        insufficient, _, insufficient_details = evaluate_buy_orderbook_impact(
            {"orderbook_units": [{"ask_price": 100.0, "ask_size": 10.0}]},
            order_krw=2_000.0,
            reference_price=100.0,
        )
        self.assertFalse(insufficient)
        self.assertEqual(insufficient_details["available_ask_krw"], 1_000.0)

        high_slippage, _, high_details = evaluate_buy_orderbook_impact(
            {"orderbook_units": [{"ask_price": 102.0, "ask_size": 100.0}]},
            order_krw=5_000.0,
            reference_price=100.0,
            max_slippage_bps=100.0,
        )
        self.assertFalse(high_slippage)
        self.assertGreater(high_details["estimated_slippage_bps"], 100.0)

        allowed, reason, details = evaluate_buy_orderbook_impact(
            {"orderbook_units": [{"ask_price": 100.5, "ask_size": 100.0}]},
            order_krw=5_000.0,
            reference_price=100.0,
            max_slippage_bps=100.0,
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "OK")
        self.assertEqual(details["estimated_slippage_bps"], 50.0)

    def test_calculate_risk_position_size(self):
        # 1,000,000 total equity, entry=100,000, SL=98,000 (2% stop), risk 1% = 10,000 max loss
        # Expected position = 10,000 / (~0.0218) ~= 450,000 -> capped at 35% (350,000)
        size = calculate_risk_position_size(
            total_equity=1_000_000.0,
            entry_price=100_000.0,
            stop_loss=98_000.0,
            risk_fraction=0.01,
            max_position_pct=0.35,
        )
    def test_is_managed_order_filters_external_orders(self):
        client_id = self.journal.record_intent("KRW-BTC", "bid", 1, 10000, "limit")
        self.journal.mark(client_id, "OPEN", exchange_uuid="uuid-bot-1")

        # 봇이 생성한 주문 ID / UUID는 True
        self.assertTrue(self.journal.is_managed_order(client_id))
        self.assertTrue(self.journal.is_managed_order("uuid-bot-1"))

        # 수동으로 생성된 외부 주문은 False
        self.assertFalse(self.journal.is_managed_order("uuid-manual-external-999"))
        self.assertFalse(self.journal.is_managed_order(""))

    def test_dynamic_portfolio_tiers(self):
        # 1. 소액 (< 30만 원) -> 3종목, 38%, 10개 스크리닝
        slots, pos_pct, top_n = get_dynamic_portfolio_tiers(27_680.0)
        self.assertEqual(slots, 3)
        self.assertEqual(pos_pct, 0.38)
        self.assertEqual(top_n, 10)

        # 2. 중소액 (30만 ~ 100만 원) -> 5종목, 25%, 12개 스크리닝
        slots, pos_pct, top_n = get_dynamic_portfolio_tiers(500_000.0)
        self.assertEqual(slots, 5)
        self.assertEqual(pos_pct, 0.25)
        self.assertEqual(top_n, 12)

        # 3. 100만 원 이상 -> 6종목, 20%, 15개 스크리닝
        slots, pos_pct, top_n = get_dynamic_portfolio_tiers(1_500_000.0)
        self.assertEqual(slots, 6)
        self.assertEqual(pos_pct, 0.20)
        self.assertEqual(top_n, 15)

        # 4. 사용자 커스텀 슬롯 지정 (예: 4종목)
        c_slots, c_pct, c_top = get_dynamic_portfolio_tiers(500_000.0, custom_max_positions=4)
        self.assertEqual(c_slots, 4)
        self.assertEqual(c_pct, 0.30)
        self.assertEqual(c_top, 12)

    def test_private_ws_wait_marks_open_without_global_suspend(self):
        """wait 이벤트는 체결이 아니므로 RECONCILIATION_PENDING이나 전역 suspend 없이 정상 OPEN으로 마킹된다."""
        self.journal.reconciliation_state = "READY"
        client_id = self.journal.record_intent("KRW-TRX", "bid", 100.0, 455.0, "limit")
        applied = self.journal.apply_private_order_event(
            {
                "client_order_id": client_id,
                "state": "wait",
                "order_id": "trx-order-1",
                "executed_volume": 0.0,
                "remaining_volume": 100.0,
            },
            require_rest_confirmation=True,
        )
        self.assertTrue(applied)
        order = self.journal.get_order_by_client_id(client_id)
        self.assertEqual(order["status"], OrderStatus.OPEN)
        self.assertEqual(self.journal.reconciliation_state, "READY")
        # 다른 무관한 종목은 정상 진입 가능
        self.assertTrue(self.journal.is_entry_ready("KRW-SUI"))

    def test_pending_order_blocks_unrelated_symbols(self):
        """한 종목의 미확정 체결은 다른 종목의 신규 매수도 차단한다."""
        self.journal.reconciliation_state = "READY"
        client_id = self.journal.record_intent("KRW-TRX", "bid", 100.0, 455.0, "limit")
        self.journal.mark(client_id, OrderStatus.RECONCILIATION_PENDING, exchange_uuid="trx-pending-1")

        # TRX는 차단
        self.assertFalse(self.journal.is_entry_ready("KRW-TRX"))
        allowed_trx, code_trx, _, _ = evaluate_pre_buy_submit_gate(
            exchange_name="bithumb",
            market="KRW-TRX",
            current_price=455.0,
            order_journal=self.journal,
            ws_client=None,
            cooldown_manager=None,
        )
        self.assertFalse(allowed_trx)
        self.assertEqual(code_trx, "PRE_BUY_RECONCILIATION_PENDING")

        # 미확정 잔고의 영향을 받는 다른 종목도 차단한다.
        self.assertFalse(self.journal.is_entry_ready("KRW-SUI"))
        allowed_sui, code_sui, _, _ = evaluate_pre_buy_submit_gate(
            exchange_name="bithumb",
            market="KRW-SUI",
            current_price=950.0,
            order_journal=self.journal,
            ws_client=None,
            cooldown_manager=None,
        )
        self.assertFalse(allowed_sui)
        self.assertEqual(code_sui, "PRE_BUY_GLOBAL_RECONCILIATION")

    def test_open_order_allows_unrelated_symbols_when_ready(self):
        """특정 종목에 OPEN 주문이 있어도 저널이 READY이면 무관한 다른 종목의 진입은 정상 허용된다."""
        self.journal.reconciliation_state = "READY"
        client_id = self.journal.record_intent("KRW-TRX", "bid", 100.0, 455.0, "limit")
        self.journal.mark(client_id, OrderStatus.OPEN, exchange_uuid="trx-open-1")

        # 무관한 SUI 진입 허용 검증
        self.assertTrue(self.journal.is_entry_ready("KRW-SUI"))

    def test_buy_orderbook_impact_checks_spread_and_tick_ratio(self):
        """호가 스프레드 상한 초과 시 차단하고 인접 호가 기반 tick_ratio를 정확히 계산한다."""
        from order_safety.orderbook import calculate_tick_ratio, evaluate_buy_orderbook_impact

        ob = {
            "orderbook_units": [
                {"ask_price": 85.4, "ask_size": 5000.0, "bid_price": 85.0, "bid_size": 5000.0},
                {"ask_price": 85.5, "ask_size": 5000.0, "bid_price": 84.9, "bid_size": 5000.0},
            ]
        }
        tick_ratio = calculate_tick_ratio(85.0, ob)
        self.assertAlmostEqual(tick_ratio, 0.1 / 85.0, places=6)

        # 스프레드 = (85.4 - 85.0) / 85.0 ≈ 0.47% > 0.25%
        allowed, reason, details = evaluate_buy_orderbook_impact(
            ob, order_krw=100_000.0, reference_price=85.0, max_slippage_bps=100.0, max_spread_pct=0.0025
        )
        self.assertFalse(allowed)
        self.assertIn("스프레드", reason)
        self.assertGreater(details["spread_pct"], 0.004)


if __name__ == "__main__":
    unittest.main()
