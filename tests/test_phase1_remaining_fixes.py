"""Phase 1 잔여 4건 회귀 및 단위 테스트.

검증 범위:
1. 실시간 엔진 일반/스윙 포지션의 AI TIGHTEN_STOP 동적 손절선 즉시 반영
2. 메인 calculate_rsi / calculate_atr Wilder RMA 표준화 및 calculate_rsi_wilder 일관성
3. 스마트오더 planned_entry_price_cap 최소 틱 버퍼 및 최초 제출·최종 가드 연동
4. 수익권 1차/2차 분할익절 Ask1 지정가 제출(호가 미확보 시장가 폴백) 및 TTL 만료 후 잔여분 시장가 폴백
5. 스윙 Walk-Forward(단일·포트폴리오) 백테스트 지원 및 워밍업 처리
"""

from __future__ import annotations

import datetime
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from backtest import QuantBacktester
from order_safety import CooldownManager, OrderJournal, OrderStatus, SafeOrderExecutor
from realtime_engine import RealtimeRiskEngine
from risk_manager import DailyRiskManager, TrailingStopTracker
from strategy_engine import (
    StrategyPolicy,
    calculate_atr,
    calculate_partial_tp_limit_price,
    calculate_planned_entry_price_cap,
    calculate_rsi,
    calculate_rsi_wilder,
)
from trade_memory import TradeMemoryManager
from trading_runtime import MarketBuyInputs, TradingCycleEngine


def _make_utc_5m_candles(count: int, start_price: float = 1000.0) -> list[dict]:
    """스윙 백테스트 검증용 연속 UTC 5분봉(최신순) 생성."""
    base = datetime.datetime(2026, 10, 1, 0, 0, tzinfo=datetime.timezone.utc)
    chrono = []
    for i in range(count):
        ts = base + datetime.timedelta(minutes=5 * i)
        p = start_price + (i * 0.5) + (2.0 if i % 4 == 0 else -1.0)
        chrono.append({
            "candle_date_time_utc": ts.isoformat(),
            "opening_price": p - 0.5,
            "high_price": p + 2.5,
            "low_price": p - 2.0,
            "trade_price": p,
            "candle_acc_trade_volume": 120.0,
        })
    return chrono[::-1]


class Phase1RemainingFixesTests(unittest.TestCase):
    def test_wilder_rsi_and_atr_standardization(self):
        # RSI: 20개 이상의 급등·반락 혼합 시계열에서 calculate_rsi == calculate_rsi_wilder 일치
        chrono_prices = [100.0]
        for i in range(1, 35):
            delta = 2.0 if i % 3 != 0 else -1.5
            chrono_prices.append(chrono_prices[-1] + delta)
        newest_first = list(reversed(chrono_prices))
        self.assertEqual(calculate_rsi(newest_first, 14), calculate_rsi_wilder(newest_first, 14))

        # Wilder RMA는 단순 최근 14개 평균과 달라야 함 (초기 변동성 관성 반영)
        chrono_candles = []
        for i in range(30):
            # 초반 15봉은 큰 변동폭(10), 이후 15봉은 작은 변동폭(2)
            spread = 10.0 if i < 15 else 2.0
            mid = 100.0
            chrono_candles.append({
                "opening_price": mid,
                "high_price": mid + spread / 2.0,
                "low_price": mid - spread / 2.0,
                "trade_price": mid,
            })
        atr_res = calculate_atr(list(reversed(chrono_candles)), period=14)
        self.assertGreater(atr_res["atr"], 2.0)
        self.assertLess(atr_res["atr"], 10.0)
        # atr은 reference_price=100 기준 소수 2자리(4.63), atr_pct는 소수 4자리(4.6322) 반올림
        self.assertAlmostEqual(atr_res["atr_pct"], atr_res["atr"], places=2)

    def test_planned_entry_price_cap_supports_min_tick_within_max_cap(self):
        # 1호가(1원) 비율이 약 0.25%인 400원 종목: +0.15%는 400.6원(1틱 미만)이나
        # min_ticks=1 적용 시 401.0원(+0.25% <= +0.35% 상한)까지 허용
        tight_ob = {"orderbook_units": [{"ask_price": 401.0, "bid_price": 400.0}]}
        cap = calculate_planned_entry_price_cap(
            400.0, 400.0, tight_ob, is_swing=True, tick_size=1.0, min_ticks=1
        )
        self.assertAlmostEqual(cap, 401.0, places=6)

        # 1호가 비율이 과도하게 큰 경우(+1.0%)에도 max_buffer_pct(+0.35%) 상한으로 클램핑
        big_tick_ob = {"orderbook_units": [{"ask_price": 100.5, "bid_price": 100.0}]}
        clamped = calculate_planned_entry_price_cap(
            100.0, 100.0, big_tick_ob, is_swing=True, tick_size=1.0, min_ticks=1
        )
        self.assertAlmostEqual(clamped, 100.35, places=6)

        # 스프레드 0.50% 초과 시 추격 버퍼 비활성
        wide_ob = {"orderbook_units": [{"ask_price": 403.0, "bid_price": 400.0}]}
        self.assertEqual(
            calculate_planned_entry_price_cap(400.0, 400.0, wide_ob, is_swing=True, tick_size=1.0),
            400.0,
        )

    def test_partial_tp_limit_price_helper(self):
        def adj(price: float, side: str = "ask") -> float:
            return float(int(round(price)))

        ob = {"orderbook_units": [{"ask_price": 1085.0, "bid_price": 1080.0}]}
        self.assertEqual(calculate_partial_tp_limit_price(ob, avg_buy_price=1000.0, adjust_price_fn=adj), 1085.0)
        # 평단가 미만이면 시장가 폴백 유도(None)
        self.assertIsNone(calculate_partial_tp_limit_price(ob, avg_buy_price=1100.0, adjust_price_fn=adj))
        # 호가 누락 시 None
        self.assertIsNone(calculate_partial_tp_limit_price({}, avg_buy_price=1000.0, adjust_price_fn=adj))

    def test_realtime_engine_applies_ai_tightened_stop_for_swing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            buy_cid = journal.record_intent(
                "KRW-ETH", "bid", 10.0, 1000.0, "limit", position_id="KRW-ETH", exchange="upbit",
            )
            journal.mark(buy_cid, OrderStatus.FILLED, executed_volume=10.0, processed_executed_volume=10.0)
            tracker = TrailingStopTracker(data_dir=tmpdir)
            tracker.set_strategy_mode("KRW-ETH", "SWING")
            tracker.update_dynamic_exit("KRW-ETH", stop_loss=1030.0)
            executor = MagicMock(spec=SafeOrderExecutor)
            executor.submit.return_value = {"uuid": "ord-sl-1"}
            engine = RealtimeRiskEngine(
                exchange_factory=lambda: MagicMock(),
                order_executor=executor,
                order_journal=journal,
                risk_manager=DailyRiskManager(data_dir=tmpdir),
                cooldown_manager=CooldownManager(data_dir=tmpdir),
                trade_memory=TradeMemoryManager(data_dir=tmpdir),
                trailing_tracker=tracker,
                telegram=MagicMock(),
                min_order_krw=500.0,
            )
            exchange = MagicMock()
            exchange.get_all_balances.return_value = {"ETH": {"balance": 10.0, "avg_buy_price": 1000.0}}
            exchange.get_balances.return_value = {"ETH": {"balance": 10.0, "avg_buy_price": 1000.0}}
            exchange.get_korean_name.return_value = "이더리움"
            exchange.get_open_orders.return_value = []
            exchange.get_order.return_value = None
            engine.get_exchange = lambda: exchange

            # 기본 스윙 손절(945원)보다 훨씬 높은 AI 상향 손절선(1030원) 아래 5틱 도달 시 즉시 청산
            for _ in range(5):
                engine.on_price_tick("KRW-ETH", 1025.0)

            self.assertTrue(executor.submit.called)
            kwargs = executor.submit.call_args.kwargs
            self.assertEqual(kwargs["ord_type"], "market")
            self.assertIn("AI_TIGHTENED_STOP", kwargs["exit_reason"])

    def test_clean_stale_orders_partial_tp_limit_ttl_fallback_to_market(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            cid = journal.record_intent(
                "KRW-SOL", "ask", 1.0, 200_000.0, "limit",
                position_id="KRW-SOL", exit_reason="PARTIAL_TP_1: 1차 익절", avg_buy_price=180_000.0, exchange="upbit",
            )
            journal.mark(cid, OrderStatus.OPEN, exchange_uuid="tp-uuid-1")

            tracker = TrailingStopTracker(data_dir=tmpdir)
            executor = MagicMock(spec=SafeOrderExecutor)
            exchange = MagicMock()
            old_created = (
                datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(seconds=StrategyPolicy.PARTIAL_TP_LIMIT_TTL_SEC + 10)
            ).isoformat()
            exchange.get_open_orders.return_value = [{
                "uuid": "tp-uuid-1",
                "market": "KRW-SOL",
                "side": "ask",
                "ord_type": "limit",
                "price": "200000",
                "volume": "1.0",
                "created_at": old_created,
            }]
            exchange.get_order.return_value = {
                "uuid": "tp-uuid-1",
                "market": "KRW-SOL",
                "side": "ask",
                "state": "cancel",
                "volume": "1.0",
                "remaining_volume": "0.6",
                "executed_volume": "0.4",
                "avg_price": "200000",
                "paid_fee": "40",
            }
            exchange.get_current_price.return_value = 199_000.0
            exchange.round_volume.side_effect = lambda m, v: round(v, 8)
            exchange.name = "upbit"

            engine = RealtimeRiskEngine(
                exchange_factory=lambda: exchange,
                order_executor=executor,
                order_journal=journal,
                risk_manager=DailyRiskManager(data_dir=tmpdir),
                cooldown_manager=CooldownManager(data_dir=tmpdir),
                trade_memory=TradeMemoryManager(data_dir=tmpdir),
                trailing_tracker=tracker,
                telegram=MagicMock(),
                min_order_krw=5000.0,
            )

            canceled = engine.clean_stale_orders(max_age_seconds=180)
            self.assertEqual(canceled, 1)
            exchange.cancel_order.assert_called_once_with("tp-uuid-1")
            executor.submit.assert_called_once()
            kwargs = executor.submit.call_args.kwargs
            self.assertEqual(kwargs["ord_type"], "market")
            self.assertAlmostEqual(kwargs["volume"], 0.6, places=6)
            self.assertIn("PARTIAL_TP_1", kwargs["exit_reason"])
            self.assertIn("시장가 폴백", kwargs["exit_reason"])

    def test_realtime_partial_tp_submits_ask1_limit_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            buy_cid = journal.record_intent(
                "KRW-XRP", "bid", 100.0, 1000.0, "limit", position_id="KRW-XRP", exchange="upbit",
            )
            journal.mark(buy_cid, OrderStatus.FILLED, executed_volume=100.0, processed_executed_volume=100.0)
            tracker = TrailingStopTracker(data_dir=tmpdir)
            tracker.set_strategy_mode("KRW-XRP", "SCALP")
            executor = MagicMock(spec=SafeOrderExecutor)
            executor.submit.return_value = {"uuid": "tp-limit-1"}

            exchange = MagicMock()
            exchange.get_all_balances.return_value = {"XRP": {"balance": 100.0, "avg_buy_price": 1000.0}}
            exchange.get_balances.return_value = {"XRP": {"balance": 100.0, "avg_buy_price": 1000.0}}
            exchange.get_korean_name.return_value = "리플"
            exchange.get_open_orders.return_value = []
            exchange.get_orderbook.return_value = {
                "orderbook_units": [{"ask_price": 1065.0, "bid_price": 1064.0}]
            }
            exchange.adjust_price_to_tick.side_effect = lambda p, side="ask", mode=None: float(p)
            exchange.get_order.return_value = None

            engine = RealtimeRiskEngine(
                exchange_factory=lambda: exchange,
                order_executor=executor,
                order_journal=journal,
                risk_manager=DailyRiskManager(data_dir=tmpdir),
                cooldown_manager=CooldownManager(data_dir=tmpdir),
                trade_memory=TradeMemoryManager(data_dir=tmpdir),
                trailing_tracker=tracker,
                telegram=MagicMock(),
                min_order_krw=5000.0,
            )
            # 단타 1차 익절(+6.0%) 초과 도달
            engine.on_price_tick("KRW-XRP", 1065.0)
            self.assertTrue(executor.submit.called)
            kwargs = executor.submit.call_args.kwargs
            self.assertEqual(kwargs["ord_type"], "limit")
            self.assertEqual(kwargs["price"], 1065.0)
            self.assertIn("PARTIAL_TP_1", kwargs["exit_reason"])

    def test_swing_walk_forward_backtest_single_and_portfolio(self):
        candles = _make_utc_5m_candles(140)
        bt = QuantBacktester(initial_capital=1_000_000.0)

        single_wf = bt.run_walk_forward_backtest(
            market="KRW-BTC",
            candles=candles,
            btc_candles=candles,
            num_windows=2,
            train_ratio=0.7,
            entry_type="SWING",
            warmup_bars=48,
        )
        self.assertEqual(single_wf["entry_type"], "SWING")
        self.assertEqual(single_wf["warmup_bars"], 48)
        self.assertGreaterEqual(single_wf["num_windows"], 1)

        port_wf = bt.run_portfolio_walk_forward_backtest(
            market_candles={"KRW-BTC": candles, "KRW-ETH": candles},
            btc_candles=candles,
            num_windows=2,
            train_ratio=0.7,
            max_positions=2,
            entry_type="SWING",
            warmup_bars=48,
        )
        self.assertEqual(port_wf["entry_type"], "SWING")
        self.assertEqual(port_wf["warmup_bars"], 48)
        self.assertGreaterEqual(port_wf["num_windows"], 1)
        self.assertIn("mean_out_of_sample_return_pct", port_wf)

    def test_smart_order_uses_planned_entry_cap_tick_buffer(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            journal.reconciliation_state = "READY"
            journal.reconciliation_metrics["last_completed_at"] = 9_999_999_999.0
            exchange = MagicMock()
            exchange.name = "upbit"
            exchange.get_tick_size.return_value = 1.0
            exchange.adjust_price_to_tick.side_effect = lambda p, side="bid", mode=None: float(p)
            exchange.round_volume.side_effect = lambda m, v: round(v, 8)
            exchange.get_current_price.return_value = 400.0
            exchange.get_orderbook.return_value = {
                "orderbook_units": [{"ask_price": 401.0, "bid_price": 400.0}]
            }

            ctx = MagicMock()
            ctx.logger = MagicMock()
            ctx.order_journal = journal
            ctx.risk_manager = DailyRiskManager(data_dir=tmpdir)
            ctx.risk_manager.get_risk_scale_factor = lambda: 1.0
            ctx.risk_manager.realized_pnl_krw = 0.0
            ctx.order_executor = MagicMock()
            ctx.order_executor.submit.return_value = {"uuid": "buy-smart-1"}
            ctx.risk_off_loss_reentry_guard = None
            ctx.ws_client = None
            ctx.cooldown_manager = CooldownManager(data_dir=tmpdir)
            ctx.risk_guard = MagicMock()
            ctx.risk_guard.dynamic_slots_enabled = False
            ctx.risk_guard.validate_buy.return_value = (True, "")

            buy_profile = MagicMock()
            buy_profile.exchange_name = "upbit"
            buy_profile.block_unresolved_market = False
            buy_profile.enforce_pre_buy_safety_gates = False
            buy_profile.block_duplicate_position = False
            buy_profile.block_alt_on_btc_crash = False
            buy_profile.use_slot_based_budget = False
            buy_profile.use_entry_price_guard = True
            buy_profile.max_total_exposure_pct = 0.8
            buy_profile.enforce_night_cap = False
            buy_profile.check_risk_guard = False
            buy_profile.render_buy_chart = False
            buy_profile.send_buy_alert = None

            cfg = MagicMock()
            cfg.min_order_krw = 5000.0
            cfg.profile = MagicMock()
            cfg.profile.exchange_key = "upbit"
            cfg.exit_profile = MagicMock()
            cfg.entry_profile = MagicMock()
            cfg.buy_profile = buy_profile
            cfg.analyzer_factory = lambda: MagicMock()

            engine = TradingCycleEngine(config=cfg, context=ctx)
            ob = {"orderbook_units": [{"ask_price": 401.0, "bid_price": 400.0}]}
            market_inputs = MarketBuyInputs(
                exchange=exchange,
                market="KRW-TEST",
                korean_name="테스트",
                candidate_type="SWING",
                momentum_phase="EARLY",
                entry_price=400.0,
                target_price=460.0,
                stop_loss=378.0,
                alloc_pct=0.2,
                reason="스윙 진입",
                use_recovery_rebound=False,
                selected_entry={"alpha_score": 68, "strategy_snapshot": {}},
                coin_available=0.0,
                coin_value=0.0,
                krw_available=500_000.0,
                current_price=400.0,
                orderbook=ob,
                candles_5m=[],
                is_bot_paused=False,
                is_kill_switch=False,
                is_entry_ready=True,
                is_btc_crashing=False,
                btc_status_msg="",
                current_total_equity=1_000_000.0,
                held_markets=[],
                dyn_max_positions=4,
                dyn_max_pos_pct=0.25,
                now_str="2026-12-22 12:00:00",
                audit_decision=MagicMock(),
                strategy_mode="SWING",
                btc_regime="NORMAL",
            )
            # 사전 주문 제출 게이트를 모킹해 스마트오더 가격·상한 로직만 순수 검증
            from unittest.mock import patch
            with patch("order_safety.pre_buy_gate.evaluate_pre_buy_submit_gate", return_value=(True, "", "", {})), \
                 patch("trading_runtime.evaluate_buy_orderbook_impact", return_value=(True, "", {})), \
                 patch("trading_runtime.is_night_session", return_value=False):
                # 1틱 높은 Ask 1(401원)이 planned_entry_cap(401원) 이내이므로 스마트오더 제출 성공
                engine.process_buy_execution(market_inputs)

            self.assertTrue(ctx.order_executor.submit.called)
            submit_kwargs = ctx.order_executor.submit.call_args.kwargs
            self.assertEqual(submit_kwargs["price"], 401.0)
            self.assertEqual(submit_kwargs["entry_strategy_snapshot"]["planned_entry_price"], 401.0)
            self.assertEqual(submit_kwargs["entry_strategy_snapshot"]["base_entry_price"], 400.0)


if __name__ == "__main__":
    unittest.main()
