"""Phase 2 스윙 전용 MTF 알파 스코어, 4H ATR 동적 손절·R-배수 익절·리스크 패리티 단위/통합 테스트."""

from __future__ import annotations

import datetime
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from backtest import QuantBacktester
from order_safety import CooldownManager, OrderFillProcessor, OrderJournal, OrderStatus, SafeOrderExecutor
from realtime_engine import RealtimeRiskEngine
from risk_controls import calculate_risk_position_size, get_dynamic_portfolio_tiers
from risk_manager import DailyRiskManager, TrailingStopTracker
from strategy_engine import (
    StrategyPolicy,
    calculate_adx,
    calculate_rolling_relative_strength,
    calculate_swing_alpha_score,
    calculate_swing_dynamic_exit_plan,
    calculate_volume_zscore,
    entry_signal,
)
from trade_memory import TradeMemoryManager
from trading_runtime import MarketBuyInputs, TradingCycleEngine


def _make_trend_candles(
    count: int,
    *,
    start_price: float = 100.0,
    step: float = 1.0,
    spread_pct: float = 0.015,
    volume: float = 100.0,
    last_volume_mult: float = 1.0,
    interval_minutes: int = 240,
) -> list[dict]:
    """최신순(index 0 = 최신) 상승 추세 캔들 시퀀스 생성."""
    base = datetime.datetime(2026, 10, 1, 0, 0, tzinfo=datetime.timezone.utc)
    chrono = []
    for i in range(count):
        ts = base + datetime.timedelta(minutes=interval_minutes * i)
        close_p = start_price + (i * step)
        open_p = close_p - (step * 0.4)
        half_rng = close_p * spread_pct * 0.5
        vol = volume * (last_volume_mult if i == count - 1 else 1.0)
        chrono.append({
            "candle_date_time_utc": ts.isoformat(),
            "opening_price": open_p,
            "high_price": close_p + half_rng,
            "low_price": min(open_p, close_p) - half_rng,
            "trade_price": close_p,
            "candle_acc_trade_volume": vol,
        })
    return chrono[::-1]


class Phase2SwingAlphaAndRiskTests(unittest.TestCase):
    def test_adx_rolling_rs_and_volume_zscore(self):
        # 강한 상승 추세 4H 캔들(40봉) -> ADX 유효, +DI > -DI
        c4h_coin = _make_trend_candles(40, start_price=100.0, step=2.5, spread_pct=0.02, volume=200.0, last_volume_mult=2.0)
        adx_res = calculate_adx(c4h_coin, period=14)
        self.assertTrue(adx_res["valid"])
        self.assertGreater(adx_res["adx"], 20.0)
        self.assertGreater(adx_res["plus_di"], adx_res["minus_di"])

        # 표본 부족 시 valid=False 폴백
        self.assertFalse(calculate_adx(c4h_coin[:10], period=14)["valid"])

        # BTC보다 강한 코인의 롤링 24H/72H RS는 양수
        c4h_btc = _make_trend_candles(40, start_price=100.0, step=0.5, spread_pct=0.01)
        rs_res = calculate_rolling_relative_strength(c4h_coin, c4h_btc)
        self.assertEqual(rs_res["source"], "ROLLING_24H_72H")
        self.assertGreater(rs_res["rs_24h"], 0.0)
        self.assertGreater(rs_res["rs_72h"], 0.0)
        self.assertGreater(rs_res["composite_rs"], 0.0)

        # BTC 4H 누락 시 fallback_rs 반환
        rs_fb = calculate_rolling_relative_strength(c4h_coin, None, fallback_rs=0.025)
        self.assertEqual(rs_fb["source"], "FALLBACK")
        self.assertAlmostEqual(rs_fb["composite_rs"], 0.025, places=6)

        # 마지막 봉 거래대금 2배 -> 양수 Z-score
        z = calculate_volume_zscore(c4h_coin, lookback=20)
        self.assertGreater(z, 1.0)

    def test_swing_alpha_prefers_healthy_1h_pullback_over_overheated_spike(self):
        # 공통 4H 강세 구조 + BTC 대비 우위
        c4h_coin = _make_trend_candles(40, start_price=100.0, step=1.8, spread_pct=0.02, interval_minutes=240)
        c4h_btc = _make_trend_candles(40, start_price=100.0, step=0.4, spread_pct=0.01, interval_minutes=240)
        c1h_base = _make_trend_candles(30, start_price=150.0, step=0.5, spread_pct=0.015, volume=150.0, interval_minutes=60)
        latest_1h_price = c1h_base[0]["trade_price"]  # 약 164.5

        # (A) 건강한 1H 눌림(EMA20 대비 +0.5 ATR 이내) + 안정적 5m
        c5m_pullback = _make_trend_candles(30, start_price=latest_1h_price - 1.5, step=0.05, spread_pct=0.004, interval_minutes=5)
        # (B) 과열 급등(1H EMA20 대비 +5 ATR 이상 급등)
        c5m_overheated = _make_trend_candles(30, start_price=latest_1h_price + 12.0, step=0.4, spread_pct=0.004, interval_minutes=5)

        ob = {"total_bid_size": 150.0, "total_ask_size": 100.0}
        res_pullback = calculate_swing_alpha_score(
            candles=c5m_pullback, candles_1h=c1h_base, candles_4h=c4h_coin,
            btc_candles_4h=c4h_btc, orderbook=ob, market="KRW-TESTA", exchange="test",
        )
        res_overheat = calculate_swing_alpha_score(
            candles=c5m_overheated, candles_1h=c1h_base, candles_4h=c4h_coin,
            btc_candles_4h=c4h_btc, orderbook=ob, market="KRW-TESTB", exchange="test",
        )

        self.assertEqual(res_pullback["factor_breakdown"]["score_model"], "SWING_MTF")
        self.assertGreater(
            res_pullback["factor_breakdown"]["swing_1h_pullback_score"],
            res_overheat["factor_breakdown"]["swing_1h_pullback_score"],
        )
        self.assertGreater(res_pullback["total_score"], res_overheat["total_score"])

    def test_swing_dynamic_exit_plan_major_alt_clamping_and_r_multiples(self):
        # 저변동성 메이저 (4H ATR ~0.6%) -> min_sl 2.0% 클램프, TP1=+4.0%(2R), TP2=+7.0%(3.5R), BE=+3.0%(1.5R)
        c4h_low_vol = _make_trend_candles(30, start_price=100_000.0, step=100.0, spread_pct=0.006)
        major_plan = calculate_swing_dynamic_exit_plan(100_000.0, c4h_low_vol, market="KRW-BTC", enabled=True)
        self.assertTrue(major_plan["is_dynamic"])
        self.assertAlmostEqual(major_plan["stop_dist_pct"], StrategyPolicy.SWING_MAJOR_MIN_SL_PCT, places=6)
        self.assertAlmostEqual(major_plan["breakeven_trigger_pct"], major_plan["stop_dist_pct"] * 1.5, places=6)
        self.assertAlmostEqual(major_plan["tp1_pct"], major_plan["stop_dist_pct"] * 2.0, places=6)
        self.assertAlmostEqual(major_plan["tp2_pct"], major_plan["stop_dist_pct"] * 3.5, places=6)

        # 고변동성 알트 (4H ATR ~5.0%) -> max_sl 6.5% 클램프, TP1=+13.0%(2R), TP2=+22.75%(3.5R)
        c4h_high_vol = _make_trend_candles(30, start_price=1000.0, step=5.0, spread_pct=0.05)
        alt_plan = calculate_swing_dynamic_exit_plan(1000.0, c4h_high_vol, market="KRW-ALT", enabled=True)
        self.assertTrue(alt_plan["is_dynamic"])
        self.assertAlmostEqual(alt_plan["stop_dist_pct"], StrategyPolicy.SWING_ALT_MAX_SL_PCT, places=6)
        self.assertAlmostEqual(alt_plan["tp1_pct"], StrategyPolicy.SWING_ALT_MAX_SL_PCT * 2.0, places=6)
        self.assertLess(alt_plan["stop_dist_pct"], alt_plan["severe_drop_pct"])
        self.assertLess(alt_plan["severe_drop_pct"], alt_plan["hard_stop_pct"])

        # enabled=False -> 레거시 고정 스윙(-5.5%) 폴백
        legacy_plan = calculate_swing_dynamic_exit_plan(1000.0, c4h_high_vol, market="KRW-ALT", enabled=False)
        self.assertFalse(legacy_plan["is_dynamic"])
        self.assertAlmostEqual(legacy_plan["stop_dist_pct"], StrategyPolicy.SWING_STOP_LOSS_PCT, places=6)

    def test_trailing_tracker_persists_risk_profile_and_applies_r_multiples(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            tracker.set_strategy_mode("KRW-BTC", "SWING")
            plan = {
                "stop_dist_pct": 0.025,
                "atr_4h_pct": 1.25,
                "tp1_pct": 0.050,
                "tp2_pct": 0.0875,
                "breakeven_trigger_pct": 0.0375,
                "breakeven_stop_pre_tp1_pct": 0.005,
                "breakeven_stop_post_tp1_pct": 0.0125,
                "trailing_start_pct": 0.050,
                "trailing_drop_pct": 0.025,
                "hard_stop_pct": 0.045,
                "severe_drop_pct": 0.03125,
            }
            tracker.set_position_risk_profile("KRW-BTC", plan)

            # 재시작 복원 검증
            restored = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            restored_prof = restored.get_position_risk_profile("KRW-BTC")
            self.assertIsNotNone(restored_prof)
            self.assertAlmostEqual(restored_prof["stop_dist_pct"], 0.025, places=6)

            # +3.0% (< +1.5R=+3.75%)에서는 자동 본전 미발동 (레거시 메이저 +1.8%와 차별화)
            act0, *_ = restored.check_position("KRW-BTC", 1030.0, 1000.0)
            self.assertEqual(act0, "NONE")
            self.assertFalse(restored.is_breakeven_active("KRW-BTC", avg_buy_price=1000.0))

            # +3.8% (>= +1.5R) 도달 시 본전 활성화, 아직 +2.0R(+5.0%) 미만이므로 TP1 미발동
            act1, *_ = restored.check_position("KRW-BTC", 1038.0, 1000.0)
            self.assertEqual(act1, "NONE")
            self.assertTrue(restored.is_breakeven_active("KRW-BTC", avg_buy_price=1000.0))

            # +5.1% (>= +2.0R) 도달 시 1차 분할익절 발동
            act2, *_ = restored.check_position("KRW-BTC", 1051.0, 1000.0)
            self.assertEqual(act2, "PARTIAL_TP_1")

            # 프로필 없는 레거시 스윙 포지션은 기존 메이저 고정값(+2.5% TP1)으로 무중단 폴백
            restored.set_strategy_mode("KRW-ETH", "SWING")
            act_legacy, *_ = restored.check_position("KRW-ETH", 1026.0, 1000.0)
            self.assertEqual(act_legacy, "PARTIAL_TP_1")

    def test_fill_processor_registers_swing_profile_and_realtime_enforces_dynamic_stop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            risk_mgr = DailyRiskManager(data_dir=tmpdir)
            cd_mgr = CooldownManager(data_dir=tmpdir)
            mem = TradeMemoryManager(data_dir=tmpdir)
            fp = OrderFillProcessor(
                order_journal=journal,
                risk_manager=risk_mgr,
                trade_memory=mem,
                trailing_tracker=tracker,
                cooldown_manager=cd_mgr,
                telegram=MagicMock(),
            )
            profile = {
                "stop_dist_pct": 0.025,
                "atr_4h_pct": 1.25,
                "tp1_pct": 0.050,
                "tp2_pct": 0.0875,
                "breakeven_trigger_pct": 0.0375,
                "breakeven_stop_pre_tp1_pct": 0.005,
                "breakeven_stop_post_tp1_pct": 0.0125,
                "trailing_start_pct": 0.050,
                "trailing_drop_pct": 0.025,
                "hard_stop_pct": 0.045,
                "severe_drop_pct": 0.03125,
            }
            cid = journal.record_intent(
                "KRW-BTC", "bid", 1.0, 100_000.0, "limit",
                position_id="KRW-BTC",
                entry_strategy_snapshot={
                    "strategy_mode": "SWING",
                    "swing_risk_profile": profile,
                },
                exchange="upbit",
            )
            # ACK 시점에는 프로필이 등록되지 않아야 함
            self.assertIsNone(tracker.get_position_risk_profile("KRW-BTC"))

            # REST 대사 확정 매수 체결 시점에만 프로필 등록
            fp.process_order_fill(
                order_identifier=cid,
                status=OrderStatus.FILLED,
                executed_volume=1.0,
                avg_price=100_000.0,
                fee=50.0,
                remaining_volume=0.0,
                rest_confirmed=True,
            )
            saved_prof = tracker.get_position_risk_profile("KRW-BTC")
            self.assertIsNotNone(saved_prof)
            self.assertAlmostEqual(saved_prof["stop_dist_pct"], 0.025, places=6)

            # 실시간 엔진: 레거시 -5.5%(94,500원)보다 높은 동적 -2.5%(97,500원) 이탈 시 5틱 확인 후 청산
            executor = MagicMock(spec=SafeOrderExecutor)
            executor.submit.return_value = {"uuid": "sl-dyn-1"}
            exchange = MagicMock()
            exchange.get_all_balances.return_value = {"BTC": {"balance": 1.0, "avg_buy_price": 100_000.0}}
            exchange.get_balances.return_value = {"BTC": {"balance": 1.0, "avg_buy_price": 100_000.0}}
            exchange.get_korean_name.return_value = "비트코인"
            exchange.get_open_orders.return_value = []
            exchange.get_order.return_value = None
            engine = RealtimeRiskEngine(
                exchange_factory=lambda: exchange,
                order_executor=executor,
                order_journal=journal,
                risk_manager=risk_mgr,
                cooldown_manager=cd_mgr,
                trade_memory=mem,
                trailing_tracker=tracker,
                telegram=MagicMock(),
                min_order_krw=5000.0,
            )
            for _ in range(5):
                engine.on_price_tick("KRW-BTC", 97_200.0)
            self.assertTrue(executor.submit.called)

    def test_risk_parity_and_1m_tier_conflict_resolution(self):
        # 1. get_dynamic_portfolio_tiers: 기본 하위 호환 유지 vs swing_only=True 집중 티어
        self.assertEqual(get_dynamic_portfolio_tiers(1_500_000.0), (6, 0.20, 15))
        self.assertEqual(get_dynamic_portfolio_tiers(1_500_000.0, swing_only=True), (4, 0.30, 15))

        # 2. 진정한 리스크 패리티: 안정적 메이저(-2.5%) > 고변동 알트(-6.5%)
        equity = 2_000_000.0
        major_size = calculate_risk_position_size(
            total_equity=equity, entry_price=100_000.0, stop_loss=97_500.0,
            strategy_mode="SWING", market="KRW-BTC",
        )
        alt_size = calculate_risk_position_size(
            total_equity=equity, entry_price=1000.0, stop_loss=935.0,
            strategy_mode="SWING", market="KRW-ALT",
        )
        self.assertAlmostEqual(major_size, equity * 0.35, places=0)  # 35% 상한
        self.assertLess(alt_size, major_size)
        self.assertLess(alt_size, equity * 0.25)  # ~22.4%로 자동 축소

        # 3. trading_runtime.py 100만 원↑ 동적 슬롯 스윙 경로에서 1/6(16.7%) 절삭이 해제되는지 검증
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            journal.reconciliation_state = "READY"
            journal.reconciliation_metrics["last_completed_at"] = 9_999_999_999.0
            exchange = MagicMock()
            exchange.name = "upbit"
            exchange.get_tick_size.return_value = 100.0
            exchange.adjust_price_to_tick.side_effect = lambda p, side="bid", mode=None: float(p)
            exchange.round_volume.side_effect = lambda m, v: round(v, 8)
            exchange.get_current_price.return_value = 100_000.0
            exchange.get_orderbook.return_value = {
                "orderbook_units": [{"ask_price": 100_000.0, "bid_price": 99_900.0}]
            }
            ctx = MagicMock()
            ctx.logger = MagicMock()
            ctx.order_journal = journal
            ctx.risk_manager = DailyRiskManager(data_dir=tmpdir)
            ctx.risk_manager.get_risk_scale_factor = lambda: 1.0
            ctx.risk_manager.realized_pnl_krw = 0.0
            ctx.order_executor = MagicMock()
            ctx.order_executor.submit.return_value = {"uuid": "buy-rp-1"}
            ctx.risk_off_loss_reentry_guard = None
            ctx.ws_client = None
            ctx.cooldown_manager = CooldownManager(data_dir=tmpdir)
            ctx.risk_guard = MagicMock()
            ctx.risk_guard.dynamic_slots_enabled = True
            ctx.risk_guard.max_total_exposure_pct = 0.85
            ctx.risk_guard.validate_buy.return_value = (True, "")

            buy_profile = MagicMock()
            buy_profile.exchange_name = "upbit"
            buy_profile.block_unresolved_market = False
            buy_profile.enforce_pre_buy_safety_gates = False
            buy_profile.block_duplicate_position = False
            buy_profile.block_alt_on_btc_crash = False
            buy_profile.use_slot_based_budget = True
            buy_profile.use_entry_price_guard = True
            buy_profile.max_total_exposure_pct = 0.85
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
            ob = {"orderbook_units": [{"ask_price": 100_000.0, "bid_price": 99_900.0}]}
            inputs = MarketBuyInputs(
                exchange=exchange,
                market="KRW-BTC",
                korean_name="비트코인",
                candidate_type="SWING",
                momentum_phase="EARLY",
                entry_price=100_000.0,
                target_price=108_750.0,
                stop_loss=97_500.0,
                alloc_pct=0.35,
                reason="스윙 리스크패리티",
                use_recovery_rebound=False,
                selected_entry={"alpha_score": 75, "strategy_snapshot": {}},
                coin_available=0.0,
                coin_value=0.0,
                krw_available=2_000_000.0,
                current_price=100_000.0,
                orderbook=ob,
                candles_5m=[],
                is_bot_paused=False,
                is_kill_switch=False,
                is_entry_ready=True,
                is_btc_crashing=False,
                btc_status_msg="",
                current_total_equity=2_000_000.0,
                held_markets=[],
                dyn_max_positions=6,  # 6슬롯이 들어와도 스윙 동적 슬롯에서는 16.7%(333k)로 절삭되지 않아야 함
                dyn_max_pos_pct=0.20,
                now_str="2026-12-22 12:00:00",
                audit_decision=MagicMock(),
                strategy_mode="SWING",
                btc_regime="NORMAL",
            )
            with patch("order_safety.pre_buy_gate.evaluate_pre_buy_submit_gate", return_value=(True, "", "", {})), \
                 patch("trading_runtime.evaluate_buy_orderbook_impact", return_value=(True, "", {})), \
                 patch("trading_runtime.is_night_session", return_value=False):
                engine.process_buy_execution(inputs)

            self.assertTrue(ctx.order_executor.submit.called)
            submitted_budget = ctx.order_executor.submit.call_args.kwargs["volume"] * 100_000.0
            # 기존 1/6 절삭(333,333원)을 넘어 메이저 리스크 패리티 상한(700,000원 = 35%)까지 정상 투입
            self.assertGreater(submitted_budget, 500_000.0)
            self.assertLessEqual(submitted_budget, 700_000.0 + 1.0)

    def test_walk_forward_swing_ab_compatibility(self):
        candles = _make_trend_candles(140, start_price=1000.0, step=1.2, spread_pct=0.008, interval_minutes=5)
        bt = QuantBacktester(initial_capital=1_000_000.0)
        res_p2 = bt.run_portfolio_walk_forward_backtest(
            market_candles={"KRW-BTC": candles, "KRW-ETH": candles},
            btc_candles=candles,
            num_windows=2,
            train_ratio=0.7,
            max_positions=2,
            entry_type="SWING",
            warmup_bars=48,
        )
        self.assertEqual(res_p2["entry_type"], "SWING")
        self.assertGreaterEqual(res_p2["num_windows"], 1)


if __name__ == "__main__":
    unittest.main()
