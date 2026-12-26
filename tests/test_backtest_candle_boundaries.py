"""백테스트 시간봉 경계와 누락 자료에 대한 보수적 처리를 검증한다."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from backtest import QuantBacktester, synthesize_4h_candles
from strategy_engine import select_completed_candles


def candle(when, price):
    # 시간대가 명확한 모의 5분봉을 생성한다.
    return {"candle_date_time_utc": when.isoformat(), "opening_price": price,
            "high_price": price, "low_price": price, "trade_price": price,
            "candle_acc_trade_volume": 1}


class CandleBoundaryTests(unittest.TestCase):
    def test_swing_portfolio_preserves_missing_market_bar(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        candles = [candle(start + timedelta(minutes=5*i), 100) for i in range(35)][::-1]
        other = list(candles)
        other.pop(3)
        result = QuantBacktester(api_client=object()).run_portfolio_backtest(
            {"KRW-AAA": candles, "KRW-BBB": other}, entry_type="SWING")
        self.assertEqual(result["candles_tested"], 10)
        self.assertEqual(result["markets"], ["KRW-AAA", "KRW-BBB"])

    def test_swing_portfolio_executes_mock_stop(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        candles = [candle(start + timedelta(minutes=5*i), 100) for i in range(40)]
        candles[28]["low_price"] = 90
        with patch("backtest.evaluate_swing_trend_entry", return_value=(True, "모의")), \
             patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")), \
             patch("backtest.entry_signal", return_value={"allow_buy": True, "atr": 1, "score": 90}) as signal:
            result = QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-AAA": candles[::-1]}, entry_type="SWING")
        self.assertGreaterEqual(result["total_trades"], 1)
        self.assertTrue(all(call.kwargs["entry_type"] == "SWING" for call in signal.call_args_list))

    def test_swing_portfolio_realizes_two_stages_and_net_cost(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        bars = [candle(start + timedelta(minutes=5*i), 100) for i in range(32)]
        # 첫 익절 다음 봉부터 새 보호선을 적용하고, 두 번째 목표는 별도 봉에서 도달한다.
        bars[27].update(high_price=110, trade_price=110)
        bars[28].update(opening_price=110, low_price=109, high_price=117, trade_price=117)
        bars[29].update(opening_price=116, low_price=110, high_price=116, trade_price=110)
        with patch("backtest.evaluate_swing_trend_entry", return_value=(True, "모의")), \
             patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")), \
             patch("backtest.entry_signal", return_value={"allow_buy": True, "atr": 1, "score": 90}):
            result = QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-AAA": bars[::-1]}, entry_type="SWING")
        fills = result["completed_trades"]
        self.assertEqual([fill.get("stage") for fill in fills], [1, 2, None])
        self.assertEqual(fills[-1]["type"], "TRAILING_STOP")
        self.assertAlmostEqual(sum(fill["profit_krw"] for fill in fills),
                               result["final_capital"] - result["initial_capital"])

    def test_swing_candidates_share_position_and_exposure_limits(self):
        """같은 시각의 여러 종목은 하나의 현금과 레짐 노출 한도를 공유한다."""
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        candles = [candle(start + timedelta(minutes=5*i), 100) for i in range(35)][::-1]
        with patch("backtest.evaluate_swing_trend_entry", return_value=(True, "모의")), \
             patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")), \
             patch("backtest.StrategyPolicy.get_regime_max_exposure", return_value=0.30), \
             patch("backtest.calculate_risk_position_size", return_value=300_000), \
             patch("backtest.entry_signal", return_value={"allow_buy": True, "atr": 1, "score": 90}):
            result = QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-BBB": candles, "KRW-AAA": candles}, max_positions=2, entry_type="SWING")
        self.assertEqual(result["max_concurrent_positions"], 1)
        # 점수가 같으면 시장 코드로 순서를 고정해 입력 순서에 따른 결과 차이를 방지한다.
        self.assertEqual(result["market_breakdown"]["KRW-AAA"]["round_trip_count"], 1)
        self.assertEqual(result["market_breakdown"]["KRW-BBB"]["round_trip_count"], 0)

    def test_utc_boundary_and_partial_latest(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        candles = [candle(start + timedelta(minutes=5*i), i+1) for i in range(48*2+12)]
        result = synthesize_4h_candles(candles)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0]["trade_price"], 108)
        self.assertEqual(result[1]["trade_price"], 96)
        self.assertEqual(select_completed_candles(result, 2)[0]["trade_price"], 96)

    def test_missing_and_duplicate_bars_fail_closed(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        candles = [candle(start + timedelta(minutes=5*i), i+1) for i in range(108)]
        # 최신 구간 이전의 누락은 4시간 추세 자료를 더 오래된 봉으로 대체하지 않는다.
        self.assertEqual(len(synthesize_4h_candles(candles[:60] + candles[61:])), 1)
        self.assertEqual(synthesize_4h_candles(candles + [candles[-1]]), [])
        self.assertEqual(synthesize_4h_candles([{"trade_price": 1}]), [])


if __name__ == "__main__":
    unittest.main()
