"""Tests for enhanced RISK_OFF entry gates: minimum alpha score 80 and positive MACD acceleration."""

import unittest
from unittest.mock import patch

from strategy_engine import (
    StrategyPolicy,
    entry_signal,
    get_alpha_buy_threshold,
)


class RiskOffEnhancedGatesTests(unittest.TestCase):
    """RISK_OFF 약세장 진입 허들 상향(알파 80점, MACD 가속도 양수) 검증."""

    def test_risk_off_alpha_threshold_is_balanced(self):
        """RISK_OFF 레짐의 알파 임계값이 주간 72점, 심야 75점으로 설정되었는지 검증."""
        self.assertEqual(StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF, 72)
        self.assertEqual(StrategyPolicy.ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF, 75)

        # 주간 72점, 심야 75점 반환
        self.assertEqual(get_alpha_buy_threshold("RISK_OFF", is_night=False), 72)
        self.assertEqual(get_alpha_buy_threshold("RISK_OFF", is_night=True), 75)

    def test_risk_off_blocks_entry_when_alpha_score_is_70(self):
        """RISK_OFF 약세장에서 알파 점수가 70점(72점 미만)인 종목은 진입이 차단된다."""
        candles = [
            {
                "trade_price": 100.0,
                "opening_price": 99.0,
                "high_price": 101.0,
                "low_price": 98.0,
                "candle_acc_trade_volume": 1000.0,
            }
            for _ in range(30)
        ]
        alpha_70 = {
            "total_score": 70,
            "allow_buy": False,
            "factor_breakdown": {
                "orderflow_score": 10,
                "macd_slope": 0.05,
                "macd_is_accelerating": True,
            },
        }

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=alpha_70), \
             patch("strategy_engine.calculate_bollinger_bands", return_value={"middle": 100.0, "upper": 110.0, "lower": 90.0, "width_pct": 0.2, "pct_b": 0.50}), \
             patch("strategy_engine.calculate_rsi", return_value=50.0):
            res = entry_signal(candles, btc_regime="RISK_OFF", is_night=False)

        self.assertFalse(res["allow_buy"])
        self.assertEqual(res["checklist_details"]["alpha_threshold"], 72)
        self.assertEqual(res["alpha_score"], 70)

    def test_risk_off_blocks_entry_when_macd_acceleration_is_neutral_or_negative(self):
        """RISK_OFF 약세장에서 소프트 패스 미만(75점)이면서 MACD 가속도가 0 이하이면 차단되고, 80점 이상(85점)은 비중 축소 소프트 패스로 허용된다."""
        candles = [
            {
                "trade_price": 100.0,
                "opening_price": 99.0,
                "high_price": 101.0,
                "low_price": 98.0,
                "candle_acc_trade_volume": 1000.0,
            }
            for _ in range(30)
        ]

        # 1. 알파 75점(< RISK_OFF_MACD_SOFT_PASS_ALPHA=80) & Slope <= 0 인 경우 차단
        alpha_negative_macd_75 = {
            "total_score": 75,
            "allow_buy": True,
            "factor_breakdown": {
                "orderflow_score": 10,
                "macd_slope": -0.02,
                "macd_is_accelerating": False,
                "macd_momentum_state": "DECELERATING_BULL",
            },
        }

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=alpha_negative_macd_75), \
             patch("strategy_engine.calculate_bollinger_bands", return_value={"middle": 100.0, "upper": 110.0, "lower": 90.0, "width_pct": 0.2, "pct_b": 0.50}), \
             patch("strategy_engine.calculate_rsi", return_value=50.0):
            res = entry_signal(candles, btc_regime="RISK_OFF", is_night=False)

        self.assertFalse(res["allow_buy"])
        self.assertIn("MACD가속도 비양수차단", res["reason"])
        self.assertFalse(res["strategy_snapshot"]["indicators"]["hard_gate_macd_risk_off"])

        # 2. 고알파 85점(>= RISK_OFF_MACD_SOFT_PASS_ALPHA=80) & 1H 지지 시 비중 축소 소프트 패스 허용
        alpha_negative_macd_85 = {
            "total_score": 85,
            "allow_buy": True,
            "factor_breakdown": {
                "orderflow_score": 10,
                "macd_slope": -0.02,
                "macd_is_accelerating": False,
                "macd_momentum_state": "DECELERATING_BULL",
            },
        }

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=alpha_negative_macd_85), \
             patch("strategy_engine.calculate_bollinger_bands", return_value={"middle": 100.0, "upper": 110.0, "lower": 90.0, "width_pct": 0.2, "pct_b": 0.50}), \
             patch("strategy_engine.calculate_rsi", return_value=50.0):
            res_soft = entry_signal(candles, btc_regime="RISK_OFF", is_night=False)

        self.assertTrue(res_soft["allow_buy"])
        self.assertTrue(res_soft["strategy_snapshot"]["indicators"]["hard_gate_macd_risk_off"])
        self.assertLessEqual(res_soft["alloc_multiplier"], StrategyPolicy.RISK_OFF_MACD_SOFT_PASS_ALLOC_RATIO)

    def test_risk_off_allows_entry_when_both_alpha_gte_80_and_macd_positive(self):
        """RISK_OFF 약세장에서 알파 점수 80점 이상 및 MACD 가속도 양수(slope > 0)를 모두 충족하면 하드게이트를 통과한다."""
        candles = [
            {
                "trade_price": 100.0,
                "opening_price": 99.0,
                "high_price": 101.0,
                "low_price": 98.0,
                "candle_acc_trade_volume": 1000.0,
            }
            for _ in range(30)
        ]

        alpha_valid = {
            "total_score": 82,
            "allow_buy": True,
            "factor_breakdown": {
                "orderflow_score": 10,
                "macd_slope": 0.03,
                "macd_is_accelerating": True,
                "macd_momentum_state": "ACCELERATING_BULL",
                "orderbook_smoothed_ratio": 1.2,
            },
        }

        with patch("strategy_engine.calculate_composite_alpha_score", return_value=alpha_valid), \
             patch("strategy_engine.calculate_bollinger_bands", return_value={"middle": 100.0, "upper": 110.0, "lower": 90.0, "width_pct": 0.2, "pct_b": 0.50}), \
             patch("strategy_engine.calculate_rsi", return_value=50.0):
            res = entry_signal(candles, btc_regime="RISK_OFF", is_night=False)

        self.assertTrue(res["allow_buy"])
        self.assertIn("MACD가속도 양수통과", res["reason"])
        self.assertTrue(res["strategy_snapshot"]["indicators"]["hard_gate_macd_risk_off"])


if __name__ == "__main__":
    unittest.main()
