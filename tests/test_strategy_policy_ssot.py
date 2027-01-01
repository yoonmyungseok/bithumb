"""
StrategyPolicy SSOT, Hard Safety Gates vs Soft Alpha Score, and Regime Analytics Tests
"""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from backtest import QuantBacktester
from order_safety import CooldownManager
from strategy_engine import (
    OrderbookFlowTracker,
    StrategyPolicy,
    entry_signal,
    get_momentum_extended_alpha_threshold,
    get_time_stop_bars_5m,
    recovery_rebound_signal,
    select_completed_candles,
)
from trade_memory import TradeMemoryManager


class StrategyPolicySSOTTests(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="test_ssot_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _generate_mock_candles(self, count: int = 30, base_price: float = 1000.0, trend: float = 1.0) -> list[dict]:
        candles = []
        for i in range(count):
            p = base_price + (count - 1 - i) * trend * 2.0
            candles.append({
                "trade_price": p,
                "opening_price": p - 1.0,
                "high_price": p + 2.0,
                "low_price": p - 2.0,
                "candle_acc_trade_volume": 1000.0 + (i * 10.0),
            })
        return candles

    def test_strategy_policy_ssot_sync(self):
        """StrategyPolicy 상수가 entry_signal의 목표가/손절가 오프셋과 정확히 일치하는지 검증"""
        candles = self._generate_mock_candles(count=30, base_price=1000.0, trend=1.0)
        signal = entry_signal(candles, btc_regime="NORMAL")

        current = signal["entry_price"]
        volatility = signal["atr"]

        expected_target_offset = max(current * StrategyPolicy.MIN_TARGET_PCT, volatility * StrategyPolicy.ATR_TARGET_MULTIPLIER)
        expected_stop_offset = max(current * StrategyPolicy.MIN_STOP_PCT, volatility * StrategyPolicy.ATR_STOP_MULTIPLIER)

        self.assertAlmostEqual(signal["target_price"], round(current + expected_target_offset, 2))
        self.assertAlmostEqual(signal["stop_loss"], round(current - expected_stop_offset, 2))

    def test_hard_gates_block_extreme_rsi_even_with_high_alpha(self):
        """알파 점수가 65점 이상이어도 RSI 극초과열(>75) 시 하드 안전 게이트에 의해 차단되는지 검증 (과제 B)"""
        # 초급등 캔들 (RSI > 80 유도)
        candles = []
        p = 2000.0
        for i in range(30):
            candles.append({
                "trade_price": p,
                "opening_price": p - 30.0,
                "high_price": p + 10.0,
                "low_price": p - 35.0,
                "candle_acc_trade_volume": 5000.0,
            })
            p -= 40.0  # 과거로 갈수록 급격히 낮음

        signal = entry_signal(candles, btc_regime="NORMAL")
        # RSI가 75를 초과하면 하드 게이트 차단
        if signal["rsi"] > StrategyPolicy.RSI_MAX_NORMAL:
            self.assertFalse(signal["allow_buy"])
            self.assertFalse(signal["checklist_details"]["hard_gates"]["rsi_guard"]["pass"])

    def test_hard_gates_block_bb_outlier(self):
        """알파 점수 승인이어도 볼린저 밴드 상단 극단 이탈(%B > 0.95) 시 진입 차단 검증 (과제 B)"""
        candles = self._generate_mock_candles(count=30, base_price=1000.0, trend=1.0)
        # 최신 봉 가격을 상단 밴드 밖으로 인위적 조작
        candles[0]["trade_price"] = 1500.0
        candles[0]["high_price"] = 1550.0

        signal = entry_signal(candles, btc_regime="NORMAL")
        if signal["pct_b"] > StrategyPolicy.PCT_B_MAX:
            self.assertFalse(signal["allow_buy"])
            self.assertFalse(signal["checklist_details"]["hard_gates"]["bb_guard"]["pass"])

    def test_momentum_breakout_requires_a_confirmed_breakout_condition(self):
        """모멘텀 돌파도 고점·거래량·양봉·RSI 중 하나라도 빠지면 매수하지 않는다."""
        candles = self._generate_mock_candles(count=30, base_price=1000.0, trend=1.0)
        signal = entry_signal(candles, btc_regime="NORMAL", entry_type="MOMENTUM_BREAKOUT")

        self.assertEqual(signal["entry_type"], "MOMENTUM_BREAKOUT")
        self.assertIn("momentum_breakout", signal["strategy_snapshot"])
        self.assertFalse(signal["momentum_breakout_passed"])
        self.assertFalse(signal["allow_buy"])

    def test_high_alpha_cannot_bypass_upper_zone_chase_block(self):
        """높은 알파 점수도 볼린저 상단권 추격 매수를 우회하지 못해야 한다."""
        candles = self._generate_mock_candles(count=30, base_price=1000.0, trend=1.0)
        # 최신가를 밴드 상단권으로 올려 고점 추격 상황을 만든다.
        candles[0].update({"trade_price": 1200.0, "opening_price": 1180.0, "high_price": 1205.0, "low_price": 1175.0})
        high_alpha = {"total_score": 95, "allow_buy": True, "factor_breakdown": {"orderflow_score": 10}}

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=high_alpha):
            signal = entry_signal(candles, btc_regime="NORMAL")

        self.assertGreater(signal["pct_b"], StrategyPolicy.PCT_B_MAX)
        self.assertFalse(signal["allow_buy"])
        self.assertFalse(signal["checklist_details"]["hard_gates"]["bb_guard"]["pass"])

    def test_risk_off_accepts_only_the_new_narrow_upper_band_range(self):
        """현행 정책(PCT_B_MAX=0.70, PCT_B_MAX_RISK_OFF=0.72) 상한이 레짐별로 정확히 적용되는지 검증한다."""
        candles = [
            {"trade_price": 100.0, "opening_price": 99.0, "high_price": 100.5,
             "low_price": 98.0, "candle_acc_trade_volume": 1000.0}
            for _ in range(30)
        ]
        approved_alpha = {"total_score": 70, "allow_buy": True, "factor_breakdown": {"orderflow_score": 10}}

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=approved_alpha), \
             patch("strategy_engine.calculate_bollinger_bands", return_value={"middle": 100.0, "upper": 110.0, "lower": 90.0, "width_pct": 0.2, "pct_b": 0.68}), \
             patch("strategy_engine.calculate_rsi", return_value=55.0):
            risk_off = entry_signal(candles, btc_regime="RISK_OFF", is_night=False)
            normal = entry_signal(candles, btc_regime="NORMAL", is_night=False)

        self.assertFalse(risk_off["allow_buy"])
        self.assertEqual(risk_off["checklist_details"]["hard_gates"]["bb_guard"]["max"], StrategyPolicy.PCT_B_MAX_RISK_OFF)
        self.assertTrue(normal["allow_buy"])
        self.assertTrue(normal["checklist_details"]["hard_gates"]["bb_guard"]["pass"])

    def test_risk_off_still_blocks_upper_band_chase_above_080(self):
        """약세장에서도 %B 0.86 이상은 상투 추격으로 차단한다."""
        candles = [
            {"trade_price": 100.0, "opening_price": 99.0, "high_price": 101.0,
             "low_price": 98.0, "candle_acc_trade_volume": 1000.0}
            for _ in range(30)
        ]
        approved_alpha = {"total_score": 90, "allow_buy": True, "factor_breakdown": {"orderflow_score": 10}}

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=approved_alpha), \
             patch("strategy_engine.calculate_bollinger_bands", return_value={"middle": 100.0, "upper": 110.0, "lower": 90.0, "width_pct": 0.2, "pct_b": 0.88}), \
             patch("strategy_engine.calculate_rsi", return_value=55.0):
            signal = entry_signal(candles, btc_regime="RISK_OFF", is_night=False)

        self.assertFalse(signal["allow_buy"])
        self.assertFalse(signal["checklist_details"]["hard_gates"]["bb_guard"]["pass"])

    def test_pullback_bounce_is_approved_only_after_recovery_confirmation(self):
        """최근 저점 인근의 확정 양봉 반등만 신규 매수 후보가 될 수 있어야 한다."""
        chronological_prices = [97.0, 98.0, 97.0, 96.0, 97.0] * 5 + [95.0, 96.0, 97.0]
        candles = []
        for price in reversed(chronological_prices):
            candles.append({
                "trade_price": price,
                "opening_price": price - 0.5,
                "high_price": price + 0.3,
                "low_price": price - 1.0,
                "candle_acc_trade_volume": 100.0,
            })
        high_alpha = {"total_score": 80, "allow_buy": True, "factor_breakdown": {"orderflow_score": 10}}

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=high_alpha):
            signal = entry_signal(candles, btc_regime="NORMAL")

        self.assertTrue(signal["checklist_details"]["hard_gates"]["pullback_zone"]["pass"])
        self.assertTrue(signal["checklist_details"]["hard_gates"]["near_recent_low"]["pass"])
        self.assertTrue(signal["checklist_details"]["hard_gates"]["rebound_confirmation"]["pass"])
        self.assertTrue(signal["allow_buy"])

    def test_momentum_breakout_approves_confirmed_breakout_with_safety_gates(self):
        """확정봉 모멘텀 돌파는 별도 안전 게이트와 알파 기준을 만족할 때만 승인한다."""
        candles = self._generate_mock_candles(count=30, base_price=1000.0, trend=1.0)
        candles[0].update({"trade_price": 1060.0, "opening_price": 1050.0, "high_price": 1062.0, "low_price": 1048.0, "candle_acc_trade_volume": 5000.0})
        high_alpha = {"total_score": 95, "allow_buy": True, "factor_breakdown": {"orderflow_score": 10}}

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=high_alpha), patch("strategy_engine.calculate_rsi", return_value=60.0):
            signal = entry_signal(candles, btc_regime="NORMAL", entry_type="MOMENTUM_BREAKOUT")

        self.assertTrue(signal["allow_buy"])
        self.assertTrue(signal["momentum_breakout_passed"])

    def test_extended_momentum_risk_off_thresholds_are_session_specific(self):
        """확장 후반 제한 추격은 RISK_OFF에서만 주간 70점·심야 75점 기준을 사용한다."""
        self.assertEqual(
            get_momentum_extended_alpha_threshold("RISK_OFF", is_night=False),
            StrategyPolicy.MOMENTUM_EXTENDED_ALPHA_THRESHOLD_RISK_OFF,
        )
        self.assertEqual(
            get_momentum_extended_alpha_threshold("RISK_OFF", is_night=True),
            StrategyPolicy.MOMENTUM_EXTENDED_ALPHA_THRESHOLD_NIGHT_RISK_OFF,
        )
        # 정상장 확장 구간은 이번 RISK_OFF 완화 범위에 포함하지 않는다.
        self.assertEqual(get_momentum_extended_alpha_threshold("NORMAL", is_night=False), 80)

    def test_momentum_breakout_alloc_ratio_and_env_override(self):
        """모멘텀 돌파 기본 비중이 1.00(100%)이며 환경 변수 오버라이드가 정상 작동하는지 검증."""
        self.assertEqual(StrategyPolicy.MOMENTUM_BREAKOUT_ALLOC_RATIO, 1.00)
        self.assertEqual(StrategyPolicy.MOMENTUM_EXTENDED_ALLOC_RATIO, 0.60)
        self.assertEqual(StrategyPolicy.get_momentum_breakout_alloc_ratio(), 1.00)
        self.assertEqual(StrategyPolicy.get_momentum_extended_alloc_ratio(), 0.60)

        with patch.dict(os.environ, {"MOMENTUM_BREAKOUT_ALLOC_RATIO": "0.75", "MOMENTUM_EXTENDED_ALLOC_RATIO": "0.40"}):
            self.assertEqual(StrategyPolicy.get_momentum_breakout_alloc_ratio(), 0.75)
            self.assertEqual(StrategyPolicy.get_momentum_extended_alloc_ratio(), 0.40)

    def test_orderbook_flow_tracker_rolling_smoothing(self):
        """OrderbookFlowTracker가 단일 스냅샷 왜곡을 완충하고 롤링 평균을 정상 계산하는지 검증 (과제 E)"""
        tracker = OrderbookFlowTracker(max_history=3)
        # 1회차: 정상 1.0
        r1 = tracker.record_snapshot("KRW-BTC", total_bid=100.0, total_ask=100.0)
        self.assertEqual(r1, 1.0)

        # 2회차: 일시적 허매수 5.0 (스푸핑)
        r2 = tracker.record_snapshot("KRW-BTC", total_bid=500.0, total_ask=100.0)
        self.assertAlmostEqual(r2, 3.0)  # (1.0 + 5.0) / 2

        # 3회차: 정상 복귀 1.0
        r3 = tracker.record_snapshot("KRW-BTC", total_bid=100.0, total_ask=100.0)
        self.assertAlmostEqual(r3, 2.3333333333333335)  # (1.0 + 5.0 + 1.0) / 3

    def test_backtest_regime_breakdown_reporting(self):
        """QuantBacktester 시뮬레이션 결과에 regime_breakdown이 포함되고 통계가 산출되는지 검증 (과제 D)"""
        backtester = QuantBacktester(initial_capital=1_000_000.0)
        candles = self._generate_mock_candles(count=100, base_price=1000.0, trend=1.0)
        btc_candles = self._generate_mock_candles(count=100, base_price=100000000.0, trend=1.0)
        latest = datetime(2026, 12, 1, tzinfo=timezone.utc)
        for i, (market_bar, btc_bar) in enumerate(zip(candles, btc_candles)):
            stamp = (latest - timedelta(minutes=5 * i)).isoformat()
            market_bar["candle_date_time_utc"] = btc_bar["candle_date_time_utc"] = stamp

        res = backtester.run_backtest(
            market="KRW-TEST",
            unit=5,
            candles=candles,
            btc_candles=btc_candles,
        )
        self.assertIn("regime_breakdown", res)
        self.assertIsInstance(res["regime_breakdown"], dict)

    def test_trade_memory_regime_and_alpha_tier_stats(self):
        """TradeMemoryManager가 완료 거래의 레짐 및 알파 점수 구간별 통계를 정상 집계하는지 검증 (과제 F)"""
        memory = TradeMemoryManager(data_dir=self.test_dir)

        # 1. NORMAL 레짐 거래 2건 기록 (1승 1패)
        memory.record_completed_trade(
            market="KRW-BTC",
            side="ask",
            entry_price=100.0,
            exit_price=105.0,
            pnl_pct=5.0,
            pnl_krw=5000.0,
            reason="트레일링 익절",
            timestamp="2026-08-25 12:00:00",
            btc_regime="NORMAL",
            alpha_score=82,
        )
        memory.record_completed_trade(
            market="KRW-ETH",
            side="ask",
            entry_price=100.0,
            exit_price=98.0,
            pnl_pct=-2.0,
            pnl_krw=-2000.0,
            reason="스탑로스",
            timestamp="2026-08-25 13:00:00",
            btc_regime="NORMAL",
            alpha_score=72,
        )

        # 2. RISK_OFF 레짐 거래 1건 기록 (1승)
        memory.record_completed_trade(
            market="KRW-SOL",
            side="ask",
            entry_price=100.0,
            exit_price=103.0,
            pnl_pct=3.0,
            pnl_krw=3000.0,
            reason="트레일링 익절",
            timestamp="2026-08-25 14:00:00",
            btc_regime="RISK_OFF",
            alpha_score=68,
        )

        regime_stats = memory.get_regime_performance_stats(min_sample_size=2)
        self.assertIn("NORMAL", regime_stats)
        self.assertEqual(regime_stats["NORMAL"]["sample_count"], 2)
        self.assertEqual(regime_stats["NORMAL"]["win_rate_pct"], 50.0)
        self.assertTrue(regime_stats["NORMAL"]["is_statistically_reliable"])

        self.assertIn("RISK_OFF", regime_stats)
        self.assertEqual(regime_stats["RISK_OFF"]["sample_count"], 1)
        self.assertFalse(regime_stats["RISK_OFF"]["is_statistically_reliable"])  # N=1 < 2

        alpha_stats = memory.get_alpha_tier_stats(min_sample_size=1)
        self.assertIn("80+", alpha_stats)
        self.assertEqual(alpha_stats["80+"]["sample_count"], 1)
        self.assertEqual(alpha_stats["80+"]["win_rate_pct"], 100.0)

    def test_min_trade_value_risk_off_lowered_to_1b(self):
        """약세장 최소 24시간 거래대금 기준이 10억 원으로 하향되었는지 검증"""
        self.assertEqual(StrategyPolicy.MIN_TRADE_VALUE_RISK_OFF, 1_000_000_000.0)

        candles = self._generate_mock_candles(count=30, base_price=1000.0, trend=1.0)
        candles_1h = self._generate_mock_candles(count=25, base_price=1000.0, trend=1.0)

        # 8억 원: 10억 원 미만이므로 recovery_rebound_signal에서 차단
        sig_800m = recovery_rebound_signal(
            candles=candles,
            candles_1h=candles_1h,
            btc_regime="RISK_OFF",
            orderbook=None,
            market="KRW-TEST",
            exchange="bithumb",
            relative_strength=0.02,
            candidate_trade_value=800_000_000.0,
        )
        self.assertFalse(sig_800m["allow_buy"])

    def test_cooldown_manager_defaults_match_strategy_policy(self):
        """CooldownManager 기본 쿨다운이 StrategyPolicy SSOT와 일치해야 한다."""
        cd = CooldownManager()
        self.assertEqual(cd.default_sl_cooldown, StrategyPolicy.COOLDOWN_STOP_LOSS_SEC)
        self.assertEqual(cd.default_tp_cooldown, StrategyPolicy.COOLDOWN_TP_SEC)
        self.assertEqual(cd.default_time_stop_cooldown, StrategyPolicy.COOLDOWN_TIME_STOP_SEC)
        self.assertEqual(cd.daily_loss_cooldown, StrategyPolicy.COOLDOWN_DAILY_LOSS_LIMIT_SEC)
        self.assertEqual(cd.max_daily_losses_per_market, StrategyPolicy.MAX_DAILY_LOSSES_PER_MARKET)

    def test_get_time_stop_bars_5m_regime_split(self):
        """백테스트 타임스탑 봉 수가 레짐별로 분기되어야 한다."""
        normal_profit, normal_max = get_time_stop_bars_5m("NORMAL")
        risk_off_profit, _ = get_time_stop_bars_5m("RISK_OFF")
        self.assertEqual(normal_profit, StrategyPolicy.TIME_STOP_BARS_5M)
        self.assertEqual(risk_off_profit, StrategyPolicy.TIME_STOP_BARS_5M_RISK_OFF)
        self.assertEqual(normal_max, StrategyPolicy.TIME_STOP_MAX_HOLD_BARS_5M)

    def test_backtest_entry_uses_completed_candles_only(self):
        """백테스트 진입 신호는 진행 중 봉을 제외한 확정봉만 사용해야 한다."""
        chronological = []
        for i in range(30):
            p = 1000.0 + i
            chronological.append({
                "trade_price": p,
                "opening_price": p - 1.0,
                "high_price": p + 2.0,
                "low_price": p - 2.0,
                "candle_acc_trade_volume": 1000.0,
            })
        window_desc = list(reversed(chronological))
        completed = select_completed_candles(window_desc, minimum_count=25)
        self.assertEqual(len(completed), len(window_desc) - 1)
        self.assertNotEqual(completed[0]["trade_price"], window_desc[0]["trade_price"])

    def test_bull_trend_policy_risk_reward_parameters(self):
        """BULL_TREND 레짐에서 러너 추세추종 손익비(Risk/Reward)와 휩소 방어 손절선이 유지되는지 검증"""
        self.assertEqual(StrategyPolicy.BULL_STOP_LOSS_PCT, 0.035)
        self.assertEqual(StrategyPolicy.BULL_PARTIAL_TP_1_PCT, 0.080)
        self.assertEqual(StrategyPolicy.BULL_PARTIAL_TP_2_PCT, 0.200)
        self.assertEqual(StrategyPolicy.BULL_TRAILING_START_PCT, 0.070)
        self.assertEqual(StrategyPolicy.BULL_TRAILING_DROP_PCT, 0.050)
        self.assertEqual(StrategyPolicy.BULL_TIME_STOP_SECONDS, 21600)
        self.assertEqual(StrategyPolicy.BULL_TIME_STOP_MAX_HOLD_SECONDS, 28800)
        self.assertEqual(StrategyPolicy.AUTO_BREAKEVEN_TRIGGER_PCT, 0.030)

        # 손익비(Risk/Reward) 검증: 1차 분할익절 기준 2.28 이상, 2차 분할익절 기준 5.71 이상
        rr_stage1 = StrategyPolicy.BULL_PARTIAL_TP_1_PCT / StrategyPolicy.BULL_STOP_LOSS_PCT
        rr_stage2 = StrategyPolicy.BULL_PARTIAL_TP_2_PCT / StrategyPolicy.BULL_STOP_LOSS_PCT
        self.assertGreater(rr_stage1, 2.20)
        self.assertGreater(rr_stage2, 5.50)

        # 백테스트 타임스탑 봉 수 연동 검증
        bull_profit_bars, bull_max_bars = get_time_stop_bars_5m("BULL_TREND")
        self.assertEqual(bull_profit_bars, 72)  # 21600 // 300 = 72봉 (6시간)
        self.assertEqual(bull_max_bars, 96)     # 28800 // 300 = 96봉 (8시간)


if __name__ == "__main__":
    unittest.main()
