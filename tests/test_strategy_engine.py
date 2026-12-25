import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from strategy_engine import calculate_chandelier_exit, calculate_macd, entry_signal


class StrategyEngineTests(unittest.TestCase):
    def test_rejects_insufficient_history(self):
        self.assertFalse(entry_signal([])["allow_buy"])

    def test_returns_risk_levels_for_complete_history(self):
        candles = []
        for index in range(30):
            price = 100 + ((index % 4) - 1) * 0.5
            candles.append({"trade_price": price, "high_price": price + 1, "low_price": price - 1})
        signal = entry_signal(candles)
        self.assertGreater(signal["target_price"], signal["entry_price"])
        self.assertLess(signal["stop_loss"], signal["entry_price"])
        self.assertIn("RSI", signal["reason"])
        self.assertIn("risk_reward_ratio", signal)
        self.assertGreaterEqual(signal["risk_reward_ratio"], 1.0)

    def test_calculate_macd_standard(self):
        # 50 prices in steady uptrend
        prices = [100.0 + i for i in range(50)]
        # prices are newest-first
        prices_newest_first = prices[::-1]
        macd = calculate_macd(prices_newest_first, 12, 26, 9)
        self.assertIn("macd", macd)
        self.assertIn("signal", macd)
        self.assertIn("hist", macd)
        self.assertEqual(macd["trend"], "BULLISH")

    def test_chandelier_exit(self):
        candles = [{"high_price": 105.0, "low_price": 95.0, "trade_price": 100.0} for _ in range(20)]
        ch_stop = calculate_chandelier_exit(candles, period=14, multiplier=1.5)
        self.assertLess(ch_stop, 105.0)

    def test_btc_regime_rejection(self):
        candles = [{"trade_price": 100.0, "high_price": 101.0, "low_price": 99.0} for _ in range(30)]
        signal = entry_signal(candles, btc_regime="CRASH")
        self.assertFalse(signal["allow_buy"])
        self.assertIn("레짐 경보", signal["reason"])

    def test_ma20_disparity_hard_gate(self):
        """MA20 대비 현행 상한(MAX_MA20_DISPARITY=+5.0%) 초과 이격 시 하드게이트 차단 검증"""
        # 29개 과거 캔들(100원 부근) + 최신 캔들(106원: MA20 대비 +5.0% 초과 급등)
        candles = [{"trade_price": 100.0, "high_price": 100.5, "low_price": 99.5, "opening_price": 100.0} for _ in range(30)]
        candles[0] = {"trade_price": 106.0, "high_price": 106.2, "low_price": 105.5, "opening_price": 105.6}
        signal = entry_signal(candles, btc_regime="NORMAL")
        self.assertFalse(signal["allow_buy"])
        hard_gates = signal["checklist_details"]["hard_gates"]
        self.assertFalse(hard_gates["disparity_guard"]["pass"])

    def test_upper_shadow_hard_gate(self):
        """캔들 윗꼬리 비율 50% 초과 시 피뢰침 차단 검증"""
        candles = [{"trade_price": 100.0, "high_price": 100.5, "low_price": 99.5, "opening_price": 100.0} for _ in range(30)]
        # 최신 캔들: 저가 100, 시가 100.5, 종가 101, 고가 103 -> 전체 범위 3.0, 윗꼬리 (103 - 101) = 2.0 (66.7% > 40%)
        candles[0] = {"trade_price": 101.0, "high_price": 103.0, "low_price": 100.0, "opening_price": 100.5}
        signal = entry_signal(candles, btc_regime="NORMAL")
        self.assertFalse(signal["allow_buy"])
        hard_gates = signal["checklist_details"]["hard_gates"]
        self.assertFalse(hard_gates["shadow_guard"]["pass"])

    def test_risk_off_high_alpha_soft_passes_macd_with_reduced_alloc(self):
        """RISK_OFF에서 알파 80점+ & 1H 지지 & 반등확인 통과 시 MACD 비양수는 비중 축소(0.70)로 허용한다."""
        from strategy_engine import StrategyPolicy

        candles = [
            {
                "trade_price": 100.0 + (0.04 * (29 - i)),
                "high_price": 101.2 + (0.04 * (29 - i)),
                "low_price": 99.2 + (0.04 * (29 - i)),
                "opening_price": 99.8 + (0.04 * (29 - i)),
                "candle_acc_trade_volume": 1000.0,
            }
            for i in range(30)
        ]
        # 최신 확정봉(candles[0]): 양봉 반등, 전고점 대비 0.8% 이상 눌림 마진 확보
        candles[0] = {
            "trade_price": 100.2,
            "high_price": 100.3,
            "low_price": 99.5,
            "opening_price": 99.7,
            "candle_acc_trade_volume": 1200.0,
        }
        candles[1]["high_price"] = 101.2
        candles[1]["trade_price"] = 100.0
        candles_1h = [{"trade_price": 100.0} for _ in range(25)]

        mock_alpha_82 = {
            "total_score": 82,
            "rsi": 52.0,
            "bb": {"middle": 100.0, "pct_b": 0.50},
            "factor_breakdown": {"macd_slope": -0.05, "macd_is_accelerating": False},
        }
        with patch("strategy_engine.calculate_composite_alpha_score", return_value=mock_alpha_82):
            sig_high = entry_signal(candles, candles_1h=candles_1h, btc_regime="RISK_OFF", market="KRW-TEST")
        self.assertTrue(sig_high["allow_buy"])
        self.assertAlmostEqual(sig_high["alloc_multiplier"], StrategyPolicy.RISK_OFF_MACD_SOFT_PASS_ALLOC_RATIO)
        self.assertIn("고알파완화", sig_high["reason"])

        mock_alpha_75 = {**mock_alpha_82, "total_score": 75}
        with patch("strategy_engine.calculate_composite_alpha_score", return_value=mock_alpha_75):
            sig_low = entry_signal(candles, candles_1h=candles_1h, btc_regime="RISK_OFF", market="KRW-TEST")
        self.assertFalse(sig_low["allow_buy"])
        self.assertIn("비양수차단", sig_low["reason"])

    def test_pullback_soft_pass_allows_tight_distance_below_high_for_high_alpha(self):
        """고알파(78+)·비과열(%B<=0.70)·반등확인 시 기본 눌림 마진의 50%~100%(현행 0.15%~0.3%) 구간을 비중 축소(0.75)로 허용한다."""
        from strategy_engine import StrategyPolicy

        candles = [
            {
                "trade_price": 100.0,
                "high_price": 100.1,
                "low_price": 99.3,
                "opening_price": 99.8,
                "candle_acc_trade_volume": 1000.0,
            }
            for _ in range(30)
        ]
        # recent_high=100.2, current=100.0 -> distance_below_recent_high = 0.2% (0.15% 이상 ~ 0.30% 미만)
        candles[1]["high_price"] = 100.2
        candles[0] = {
            "trade_price": 100.0,
            "high_price": 100.05,
            "low_price": 99.6,
            "opening_price": 99.7,
            "candle_acc_trade_volume": 1200.0,
        }
        candles_1h = [{"trade_price": 100.0} for _ in range(25)]
        mock_alpha_79 = {
            "total_score": 79,
            "rsi": 55.0,
            "bb": {"middle": 99.8, "pct_b": 0.58},
            "factor_breakdown": {"macd_slope": 0.05, "macd_is_accelerating": True},
        }
        with patch.object(StrategyPolicy, "PULLBACK_SOFT_PASS_MIN_ALPHA", 78), patch(
            "strategy_engine.calculate_composite_alpha_score", return_value=mock_alpha_79
        ):
            signal = entry_signal(candles, candles_1h=candles_1h, btc_regime="NORMAL", market="KRW-TEST")
        self.assertTrue(signal["allow_buy"])
        self.assertAlmostEqual(signal["alloc_multiplier"], StrategyPolicy.PULLBACK_SOFT_PASS_ALLOC_RATIO)

    def test_effective_breakeven_min_pct_scales_with_tick_ratio(self):
        """1호가 비율(tick_ratio)이 큰 저가 코인은 본전 최소 수익률 마진이 상향되어야 한다."""
        from strategy_engine import StrategyPolicy

        normal_bep = StrategyPolicy.get_effective_breakeven_min_pct(10000.0, fee_rate=0.0005, tick_ratio=0.0001)
        low_price_bep = StrategyPolicy.get_effective_breakeven_min_pct(85.0, fee_rate=0.0005, tick_ratio=0.0012)
        self.assertAlmostEqual(normal_bep, 0.0035, places=4)
        self.assertAlmostEqual(low_price_bep, 0.0044, places=4)


if __name__ == "__main__":
    unittest.main()
