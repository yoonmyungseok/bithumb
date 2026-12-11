"""급등 추세추종 + 러너 전략 및 25~30% 집중 사이징 회귀 테스트."""

import tempfile
import unittest

from risk_manager import TrailingStopTracker
from strategy_engine import StrategyPolicy


class TestRunnerTrendStrategy(unittest.TestCase):
    """급등 추세추종 러너 전략 핵심 정책과 트레일링 동작을 검증한다."""

    def test_runner_sizing_and_exposure_policy(self):
        """종목당 20~30% 집중 비중과 레짐별 총 노출 상한 확대를 검증한다."""
        self.assertEqual(StrategyPolicy.MIN_ALT_ALLOC_PCT, 0.20)
        self.assertEqual(StrategyPolicy.MAX_ALT_ALLOC_PCT, 0.30)
        self.assertEqual(StrategyPolicy.NIGHT_SESSION_MAX_ALLOC_PCT, 0.20)
        self.assertEqual(StrategyPolicy.RISK_OFF_MAX_ALT_ALLOC_PCT, 0.25)
        self.assertEqual(StrategyPolicy.RISK_OFF_MAX_ALT_BUDGET_KRW, 400000.0)
        self.assertEqual(StrategyPolicy.REGIME_MAX_EXPOSURE["RISK_OFF"], 0.70)
        self.assertEqual(StrategyPolicy.REGIME_MAX_EXPOSURE["NORMAL"], 0.80)
        self.assertEqual(StrategyPolicy.REGIME_MAX_EXPOSURE["BULL_TREND"], 0.90)

    def test_runner_entry_filter_relaxation(self):
        """급등 초입·RS 주도주·모멘텀 돌파 필터 완화를 검증한다."""
        self.assertEqual(StrategyPolicy.MOMENTUM_EARLY_MAX_CHANGE_RATE, 0.080)
        self.assertEqual(StrategyPolicy.RS_LEADER_EARLY_MAX_CHANGE_RATE, 0.150)
        self.assertEqual(StrategyPolicy.MAX_MA20_DISPARITY, 1.050)
        self.assertEqual(StrategyPolicy.MAX_MA20_DISPARITY_MOMENTUM, 1.080)
        self.assertEqual(StrategyPolicy.RSI_MAX_NORMAL, 75.0)
        self.assertEqual(StrategyPolicy.RSI_MAX_RISK_OFF, 70.0)
        self.assertEqual(StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MAX, 82.0)
        self.assertEqual(StrategyPolicy.MOMENTUM_BREAKOUT_ALLOC_RATIO, 1.00)

    def test_runner_partial_tp_and_wide_trailing_buffer(self):
        """1차 30% 익절(+6%)·2차 30% 익절(+15%) 이후 +25% 고점에서 -4% 눌림을 버티는지 검증한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = TrailingStopTracker(
                start_profit_pct=StrategyPolicy.TRAILING_START_PCT,
                trailing_drop_pct=StrategyPolicy.TRAILING_DROP_PCT,
                data_dir=tmpdir,
                exchange="upbit",
            )
            market = "KRW-RUNNER"
            buy_price = 1000.0

            # +6.2% 도달 시 1차 분할익절(30%)
            act1, _, _, _, _ = tracker.check_position(market, 1062.0, buy_price, btc_regime="NORMAL")
            self.assertEqual(act1, "PARTIAL_TP_1")
            self.assertTrue(tracker.mark_partial_take_profit_filled(market, 1, 0.30))

            # +15.5% 도달 시 2차 분할익절(30%)
            act2, _, _, _, _ = tracker.check_position(market, 1155.0, buy_price, btc_regime="NORMAL")
            self.assertEqual(act2, "PARTIAL_TP_2")
            self.assertTrue(tracker.mark_partial_take_profit_filled(market, 2, 0.30))

            # +25.0% 고점(1,250원) 찍고 -4.0% 눌림(1,200원) 시 5.5% 버퍼 내이므로 홀딩
            tracker.check_position(market, 1250.0, buy_price, btc_regime="NORMAL")
            act_hold, _, _, _, _ = tracker.check_position(market, 1200.0, buy_price, btc_regime="NORMAL")
            self.assertEqual(act_hold, "NONE")

            # 고점 1,250원 대비 -5.6% 하락(1,180원) 시 트레일링 스탑 청산
            act_exit, _, _, _, _ = tracker.check_position(market, 1180.0, buy_price, btc_regime="NORMAL")
            self.assertEqual(act_exit, "TRAILING_STOP")
            tracker.clear(market)


if __name__ == "__main__":
    unittest.main()
