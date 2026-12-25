import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from market_screener import MarketScreener
from strategy_engine import (
    StrategyPolicy,
    entry_signal,
    get_alpha_buy_threshold,
    get_momentum_breakout_alpha_threshold,
    get_time_stop_bars_5m,
)


class TestAltcoinIndependentBuying(unittest.TestCase):
    def test_alpha_buy_threshold_risk_off_equals_normal(self):
        """현행 NORMAL(70점)/RISK_OFF(72점) 알파 임계치와 비중 비율(1.0)을 검증한다."""
        self.assertEqual(get_alpha_buy_threshold("RISK_OFF", is_night=False), 72)
        self.assertEqual(get_alpha_buy_threshold("NORMAL", is_night=False), 70)
        self.assertEqual(StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF, 72)
        self.assertEqual(StrategyPolicy.RISK_OFF_ALLOC_RATIO, 1.0)

    def test_momentum_alpha_threshold_risk_off_equals_normal(self):
        """현행 평일 모멘텀 돌파 알파 임계치(RISK_OFF/NORMAL 주간 72점, 심야 78점) 일원화를 검증한다."""
        self.assertEqual(get_momentum_breakout_alpha_threshold("RISK_OFF", is_night=False, relative_strength=0.00, is_weekend=False), 72)
        self.assertEqual(get_momentum_breakout_alpha_threshold("NORMAL", is_night=False, relative_strength=0.00, is_weekend=False), 72)
        self.assertEqual(get_momentum_breakout_alpha_threshold("RISK_OFF", is_night=True, relative_strength=0.00, is_weekend=False), 78)

    def test_timestop_risk_off_equals_normal(self):
        """현행 RISK_OFF/NORMAL 타임스탑(14400초, 48봉) 일원화를 검증한다."""
        self.assertEqual(StrategyPolicy.TIME_STOP_SECONDS_RISK_OFF, 14400)
        self.assertEqual(StrategyPolicy.TIME_STOP_BARS_5M_RISK_OFF, 48)
        profit_bars, _ = get_time_stop_bars_5m("RISK_OFF", is_night=False)
        self.assertEqual(profit_bars, 48)

    @patch("strategy_engine.calculate_composite_alpha_score")
    def test_entry_signal_allows_buy_in_risk_off_without_rs_privilege(self, mock_alpha):
        """BTC 레짐이 RISK_OFF이더라도 일반 알트코인이 1H 지지·MACD 양수·알파 기준 충족 시 매수가 승인되어야 한다."""
        candles_5m = [
            {
                "trade_price": 100.0 + (0.04 * (29 - i)),
                "opening_price": 99.8 + (0.04 * (29 - i)),
                "high_price": 101.2 + (0.04 * (29 - i)),
                "low_price": 99.2 + (0.04 * (29 - i)),
                "candle_acc_trade_volume": 1000.0,
            }
            for i in range(30)
        ]
        # 최신 확정봉 양봉 반등 + 전고점 대비 눌림 마진 확보 + 윗꼬리 <= 35%
        candles_5m[0] = {
            "trade_price": 100.2,
            "opening_price": 99.7,
            "high_price": 100.3,
            "low_price": 99.5,
            "candle_acc_trade_volume": 1200.0,
        }
        candles_5m[1]["high_price"] = 101.2
        candles_5m[1]["trade_price"] = 100.0
        candles_1h = [{"trade_price": 100.0} for _ in range(25)]
        mock_alpha.return_value = {
            "total_score": 75,
            "rsi": 52.0,
            "bb": {"middle": 100.0, "pct_b": 0.50},
            "factor_breakdown": {"macd_slope": 0.05, "macd_is_accelerating": True},
        }
        res = entry_signal(
            candles_5m,
            candles_1h=candles_1h,
            btc_regime="RISK_OFF",
            orderbook={"orderbook_units": [{"ask_price": 100.1, "bid_price": 100.0, "bid_size": 1000}]},
            market="KRW-ALT",
            is_night=False,
            relative_strength=0.00,
        )
        self.assertTrue(res["allow_buy"], f"RISK_OFF 일반 알트코인 매수 허용 실패: {res.get('reason')}")

    def test_entry_signal_blocks_on_btc_crash(self):
        """BTC 레짐이 CRASH인 경우 알트코인 매수는 fail-closed로 전면 차단되어야 한다."""
        candles_5m = [
            {"trade_price": 100.0, "opening_price": 99.5, "high_price": 100.2, "low_price": 99.4, "candle_acc_trade_volume": 5000.0}
            for _ in range(30)
        ]
        candles_1h = [
            {"trade_price": 100.0, "opening_price": 99.0, "high_price": 101.0, "low_price": 98.0, "candle_acc_trade_volume": 50000.0}
            for _ in range(50)
        ]
        res = entry_signal(
            candles_5m,
            candles_1h=candles_1h,
            btc_regime="CRASH",
            orderbook={"orderbook_units": [{"ask_price": 100.1, "bid_price": 100.0, "bid_size": 1000}]},
            market="KRW-ALT",
            is_night=False,
        )
        self.assertFalse(res["allow_buy"])
        self.assertIn("CRASH", res["reason"])

    def test_market_screener_falls_back_even_in_risk_off(self):
        """스크리너는 RISK_OFF 상태에서도 알트코인 후보가 부족하면 fallback 종목을 발굴해야 한다."""
        class MockAPI:
            def get_all_markets(self, is_details=False):
                return [{"market": "KRW-BTC"}, {"market": "KRW-ALT1"}, {"market": "KRW-ALT2"}]

            def get_tickers(self, markets):
                return [
                    {"market": "KRW-BTC", "trade_price": 100000000, "signed_change_rate": -0.01, "acc_trade_price_24h": 500000000000},
                    {"market": "KRW-ALT1", "trade_price": 500, "signed_change_rate": -0.005, "acc_trade_price_24h": 5000000000},
                    {"market": "KRW-ALT2", "trade_price": 200, "signed_change_rate": -0.010, "acc_trade_price_24h": 3000000000},
                ]

            def get_orderbook(self, market):
                return {
                    "orderbook_units": [{"ask_price": 501.0, "bid_price": 500.0, "bid_size": 100000.0}]
                }

            def get_orderbooks(self, markets):
                return [
                    {"market": m, "orderbook_units": [{"ask_price": 501.0, "bid_price": 500.0, "bid_size": 100000.0}]}
                    for m in markets
                ]

        screener = MarketScreener(MockAPI(), min_trade_value_krw=100_000_000, min_change_rate=0.01)
        selected = screener.scan_markets(top_count=2, btc_regime="RISK_OFF")
        self.assertTrue(len(selected) >= 1, "RISK_OFF 상태에서도 fallback 알트코인 후보가 발굴되어야 함")


if __name__ == "__main__":
    unittest.main()
