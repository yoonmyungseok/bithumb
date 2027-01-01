"""백테스트 시간봉 경계와 누락 자료에 대한 보수적 처리를 검증한다."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from backtest import QuantBacktester, calculate_chandelier_exit, synthesize_4h_candles
from strategy_engine import classify_btc_regime, select_completed_candles


def candle(when, price):
    # 시간대가 명확한 모의 5분봉을 생성한다.
    return {"candle_date_time_utc": when.isoformat(), "opening_price": price,
            "high_price": price, "low_price": price, "trade_price": price,
            "candle_acc_trade_volume": 1}


class PendingEntryBtcBoundaryTests(unittest.TestCase):
    # 25번 봉에서 신호를 내면 다음 시가는 UTC 자정(09:00 KST)이다.
    start = datetime(2026, 12, 1, 21, 50, tzinfo=timezone.utc)

    def setUp(self):
        self.make_bars(34)

    def make_bars(self, count):
        self.market_bars = [candle(self.start + timedelta(minutes=5 * i), 100) for i in range(count)]
        self.btc_bars = [dict(bar) for bar in self.market_bars]
        for bars in (self.market_bars, self.btc_bars):
            for bar in bars:
                stamp = datetime.fromisoformat(bar["candle_date_time_utc"])
                bar["candle_date_time_kst"] = stamp.astimezone(timezone(timedelta(hours=9))).isoformat()

    def run_portfolio(self, mode="SWING", signal_indices=(25,), walk_forward=False,
                      market="KRW-ETH", trend_exit_at=None, signal_atr=1, omit_btc=False):
        signal_times = {self.start + timedelta(minutes=5 * i) for i in signal_indices}

        def entry_signal(*args, eval_dt, **kwargs):
            return {"allow_buy": eval_dt in signal_times, "atr": signal_atr, "alpha_score": 90}

        def evaluate_exit(candles, mark, **kwargs):
            return mark == trend_exit_at, "모의"

        with (
            patch("backtest.entry_signal", side_effect=entry_signal) as signal,
            patch("backtest.evaluate_swing_trend_entry", return_value=(True, "모의")),
            patch("backtest.evaluate_swing_trend_exit", side_effect=evaluate_exit),
        ):
            tester = QuantBacktester(api_client=object())
            kwargs = {
                "market_candles": {market: (self.btc_bars if market == "KRW-BTC" else self.market_bars)[::-1]},
                "btc_candles": None if omit_btc else self.btc_bars[::-1],
                "entry_type": mode,
            }
            if walk_forward:
                result = tester.run_portfolio_walk_forward_backtest(num_windows=1, warmup_bars=25, **kwargs)
            else:
                result = tester.run_portfolio_backtest(**kwargs)
        return result, [call.kwargs["eval_dt"] for call in signal.call_args_list]

    def test_open_fill_is_independent_of_same_bar_btc_close_at_midnight(self):
        for mode in ("SWING", "CONFIRMED"):
            with self.subTest(mode=mode):
                normal, _ = self.run_portfolio(mode)
                # 시가는 같고, 시가 매수 이후 확정되는 BTC 종가만 급락한다.
                with patch.dict(self.btc_bars[26], trade_price=98, low_price=98):
                    crash, _ = self.run_portfolio(mode)
                self.assertEqual(normal["round_trip_count"], 1)
                self.assertEqual(crash["round_trip_count"], 1)
                self.assertLess(crash["equity_curve"][2], crash["equity_curve"][1])
                self.assertEqual(normal["equity_curve"][2], crash["equity_curve"][2])

    def test_previous_crash_blocks_reserved_buy_even_if_fill_bar_recovers(self):
        self.btc_bars[25].update(trade_price=98, low_price=98)
        # CONFIRMED의 모의 신호를 통과시켜 체결 단계의 독립적인 급락 가드를 확인한다.
        result, _ = self.run_portfolio("CONFIRMED")
        self.assertEqual(result["round_trip_count"], 0)

    def test_missing_current_btc_bar_does_not_cancel_open_fill(self):
        del self.btc_bars[26]
        result, signal_times = self.run_portfolio()
        self.assertEqual(result["round_trip_count"], 1)
        self.assertLess(result["equity_curve"][2], result["equity_curve"][1])
        self.assertNotIn(self.start + timedelta(minutes=5 * 26), signal_times)

    def test_btc_gap_requires_four_new_contiguous_bars_for_signal(self):
        del self.btc_bars[24]
        result, signal_times = self.run_portfolio(signal_indices=(25, 28))
        self.assertEqual(signal_times[0], self.start + timedelta(minutes=5 * 28))
        self.assertEqual(result["round_trip_count"], 1)
        self.assertEqual(result["equity_curve"][4], result["initial_capital"])
        self.assertLess(result["equity_curve"][5], result["initial_capital"])

    def test_missing_bar_on_all_markets_does_not_roll_reservation_forward(self):
        del self.btc_bars[26]
        del self.market_bars[26]
        result, signal_times = self.run_portfolio(signal_indices=(25, 27))
        self.assertEqual(result["round_trip_count"], 0)
        self.assertIn(self.start + timedelta(minutes=5 * 25), signal_times)
        self.assertNotIn(self.start + timedelta(minutes=5 * 27), signal_times)
        self.assertIn(self.start + timedelta(minutes=5 * 30), signal_times)

    def test_missing_market_open_does_not_use_its_close_for_fill(self):
        del self.market_bars[26]["opening_price"]
        result, _ = self.run_portfolio()
        self.assertEqual(result["round_trip_count"], 0)

    def test_confirmed_later_market_gap_does_not_shift_btc_crash_earlier(self):
        self.btc_bars[26].update(trade_price=98, low_price=98)
        # 동일 UTC 시각을 오프셋이 붙은 다른 표기로도 전달한다.
        kst = timezone(timedelta(hours=9))
        for bar in self.btc_bars:
            bar["candle_date_time_utc"] = datetime.fromisoformat(bar["candle_date_time_utc"]).astimezone(kst).isoformat()
        baseline, _ = self.run_portfolio("CONFIRMED")
        del self.market_bars[30]
        missing, _ = self.run_portfolio("CONFIRMED")
        self.assertEqual(baseline["round_trip_count"], 1)
        self.assertEqual(missing["round_trip_count"], 1)
        self.assertEqual(missing["equity_curve"][:3], baseline["equity_curve"][:3])

    def test_confirmed_missing_btc_bar_does_not_disable_crash_guard(self):
        self.btc_bars[25].update(trade_price=98, low_price=98)
        del self.btc_bars[30]
        result, _ = self.run_portfolio("CONFIRMED")
        self.assertEqual(result["round_trip_count"], 0)

    def test_confirmed_resumes_only_after_four_contiguous_btc_bars(self):
        del self.btc_bars[25]
        result, signal_times = self.run_portfolio("CONFIRMED", signal_indices=(25, 28, 29))
        self.assertEqual(signal_times[0], self.start + timedelta(minutes=5 * 29))
        self.assertEqual(result["round_trip_count"], 1)
        self.assertEqual(result["equity_curve"][5], result["initial_capital"])
        self.assertLess(result["equity_curve"][6], result["initial_capital"])

    def test_walk_forward_preserves_btc_crash_and_split_after_later_gaps(self):
        self.make_bars(80)
        self.btc_bars[25].update(trade_price=98, low_price=98)
        self.btc_bars[56].update(trade_price=98, low_price=98)
        del self.market_bars[68]
        del self.btc_bars[65]
        result, _ = self.run_portfolio(walk_forward=True, signal_indices=(25, 56))
        fold = result["windows"][0]
        self.assertEqual(fold["in_sample"]["period_end"], (self.start + timedelta(minutes=5 * 55)).isoformat())
        self.assertEqual(fold["out_of_sample"]["period_start"], (self.start + timedelta(minutes=5 * 56)).isoformat())
        self.assertEqual(fold["in_sample"]["round_trip_count"], 0)
        self.assertEqual(fold["out_of_sample"]["round_trip_count"], 0)

    def test_walk_forward_reserved_exit_regime_across_common_gaps(self):
        for gap, omit_btc, expected_regime in (
            (False, False, "NORMAL"),
            (True, False, "UNKNOWN"),
            (True, True, "NORMAL"),
        ):
            with self.subTest(gap=gap, omit_btc=omit_btc):
                self.make_bars(80)
                for idx in (26, 57):
                    self.market_bars[idx].update(high_price=101, trade_price=101)
                if gap:
                    for idx in (58, 27):
                        del self.market_bars[idx]
                        del self.btc_bars[idx]
                result, _ = self.run_portfolio(
                    walk_forward=True, signal_indices=(25, 56),
                    trend_exit_at=101, omit_btc=omit_btc,
                )
                self.assertEqual(result["num_windows"], 1)
                fold, = result["windows"]
                self.assertEqual(
                    fold["out_of_sample"]["period_start"],
                    (self.start + timedelta(minutes=5 * (55 if gap else 56))).isoformat(),
                )
                for name, expected_idx in (("in_sample", 27), ("out_of_sample", 28 if gap else 27)):
                    trade, = fold[name]["completed_trades"]
                    self.assertEqual((trade["type"], trade["candle_idx"]), ("SWING_TREND_STOP", expected_idx))
                    self.assertAlmostEqual(trade["price"], 100 * 0.999)
                    self.assertEqual(trade["btc_regime"], expected_regime)

    def test_confirmed_rejects_missing_utc_stamp_instead_of_using_list_position(self):
        del self.btc_bars[25]["candle_date_time_utc"]
        with self.assertRaisesRegex(ValueError, "UTC"):
            self.run_portfolio("CONFIRMED")

    def test_empty_btc_response_blocks_signals(self):
        self.btc_bars.clear()
        for mode in ("SWING", "CONFIRMED"):
            with self.subTest(mode=mode):
                result, signal_times = self.run_portfolio(mode)
                self.assertEqual(signal_times, [])
                self.assertEqual(result["round_trip_count"], 0)

    def test_invalid_btc_close_blocks_then_recovers_after_four_valid_bars(self):
        for mode in ("SWING", "CONFIRMED"):
            for invalid in (None, 0, float("nan"), float("inf"), float("-inf"), "invalid"):
                with self.subTest(mode=mode, invalid=invalid):
                    self.make_bars(34)
                    if invalid is None:
                        del self.btc_bars[25]["trade_price"]
                    else:
                        self.btc_bars[25]["trade_price"] = invalid
                    result, signal_times = self.run_portfolio(mode, signal_indices=(25, 26, 27, 28, 29))
                    self.assertEqual(signal_times[0], self.start + timedelta(minutes=5 * 29))
                    self.assertEqual(result["round_trip_count"], 1)
                    self.assertEqual(result["equity_curve"][5], result["initial_capital"])
                    self.assertLess(result["equity_curve"][6], result["initial_capital"])

    def test_invalid_btc_close_as_traded_market_does_not_abort_other_market(self):
        for invalid in (None, 0, float("nan"), float("inf")):
            with self.subTest(invalid=invalid):
                self.make_bars(34)
                if invalid is None:
                    del self.btc_bars[25]["trade_price"]
                else:
                    self.btc_bars[25]["trade_price"] = invalid
                signal_times = []

                def signal(*args, market, eval_dt, **kwargs):
                    signal_times.append((market, eval_dt))
                    return {"allow_buy": market == "KRW-ETH" and eval_dt == self.start + timedelta(minutes=145),
                            "atr": 1, "alpha_score": 90}

                with (
                    patch("backtest.entry_signal", side_effect=signal),
                    patch("backtest.evaluate_swing_trend_entry", return_value=(True, "모의")),
                    patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")),
                ):
                    result = QuantBacktester(api_client=object()).run_portfolio_backtest(
                        {"KRW-BTC": self.btc_bars[::-1], "KRW-ETH": self.market_bars[::-1]},
                        btc_candles=self.btc_bars[::-1], entry_type="SWING",
                    )
                self.assertEqual(result["round_trip_count"], 1)
                self.assertTrue(all(ts >= self.start + timedelta(minutes=145) for _, ts in signal_times))

    def test_invalid_fill_bar_btc_close_does_not_cancel_prior_reservation(self):
        self.btc_bars[26]["trade_price"] = float("nan")
        result, signal_times = self.run_portfolio("SWING")
        self.assertEqual(result["round_trip_count"], 1)
        self.assertLess(result["equity_curve"][2], result["equity_curve"][1])
        self.assertNotIn(self.start + timedelta(minutes=130), signal_times)

    def test_btc_reserved_exit_uses_open_even_with_invalid_close(self):
        self.btc_bars[26].update(high_price=101, trade_price=101)
        self.btc_bars[27].update(opening_price=99, low_price=90)
        self.btc_bars[28].update(opening_price=97, low_price=97)
        baseline, _ = self.run_portfolio(market="KRW-BTC", trend_exit_at=101)
        self.btc_bars[27]["trade_price"] = float("nan")
        result, _ = self.run_portfolio(market="KRW-BTC", trend_exit_at=101)
        exit_trade, = result["completed_trades"]
        self.assertEqual((exit_trade["type"], exit_trade["candle_idx"]), ("SWING_TREND_STOP", 27))
        self.assertAlmostEqual(exit_trade["price"], 99 * 0.999)
        self.assertEqual(result["equity_curve"], baseline["equity_curve"])
        self.assertEqual(result["max_drawdown_pct"], baseline["max_drawdown_pct"])

    def test_reserved_open_exit_regime_ignores_later_btc_crash(self):
        self.market_bars[26].update(high_price=101, trade_price=101)
        baseline, _ = self.run_portfolio(trend_exit_at=101)
        self.btc_bars[27].update(low_price=98, trade_price=98)
        changed, _ = self.run_portfolio(trend_exit_at=101)
        before, = baseline["completed_trades"]
        after, = changed["completed_trades"]
        self.assertEqual((after["type"], after["candle_idx"]), ("SWING_TREND_STOP", 27))
        self.assertEqual(before, after)
        self.assertEqual(after["btc_regime"], "NORMAL")

    def test_reserved_open_exit_regime_unknown_when_previous_btc_missing(self):
        self.market_bars[26].update(high_price=101, trade_price=101)
        self.btc_bars[26]["trade_price"] = float("nan")
        result, _ = self.run_portfolio(trend_exit_at=101)
        trade, = result["completed_trades"]
        self.assertEqual((trade["type"], trade["candle_idx"]), ("SWING_TREND_STOP", 27))
        self.assertEqual(trade["btc_regime"], "UNKNOWN")

    def test_reserved_exit_regime_with_common_timeline_gap(self):
        self.market_bars[26].update(high_price=101, trade_price=101)
        del self.market_bars[27]
        del self.btc_bars[27]
        result, _ = self.run_portfolio(trend_exit_at=101)
        trade, = result["completed_trades"]
        self.assertEqual((trade["type"], trade["candle_idx"]), ("SWING_TREND_STOP", 27))
        self.assertAlmostEqual(trade["price"], 100 * 0.999)
        self.assertEqual(trade["btc_regime"], "UNKNOWN")

    def test_reserved_exit_regime_defaults_to_normal_when_btc_omitted(self):
        for gap in (False, True):
            with self.subTest(gap=gap):
                self.make_bars(34)
                self.market_bars[26].update(high_price=101, trade_price=101)
                if gap:
                    del self.market_bars[27]
                result, _ = self.run_portfolio(trend_exit_at=101, omit_btc=True)
                trade, = result["completed_trades"]
                self.assertEqual((trade["type"], trade["candle_idx"]), ("SWING_TREND_STOP", 27))
                self.assertAlmostEqual(trade["price"], 100 * 0.999)
                self.assertEqual(trade["btc_regime"], "NORMAL")

    def test_btc_stop_uses_valid_low_even_with_invalid_close(self):
        self.btc_bars[27]["low_price"] = 90
        baseline, _ = self.run_portfolio(market="KRW-BTC")
        for close in (None, 0, float("nan"), float("inf")):
            with self.subTest(close=close):
                with patch.dict(self.btc_bars[27], trade_price=close):
                    result, _ = self.run_portfolio(market="KRW-BTC")
                exit_trade, = result["completed_trades"]
                self.assertEqual((exit_trade["type"], exit_trade["candle_idx"]), ("STOP_LOSS", 27))
                self.assertEqual(result["equity_curve"], baseline["equity_curve"])
                self.assertEqual(result["max_drawdown_pct"], baseline["max_drawdown_pct"])
                self.assertGreater(result["max_drawdown_pct"], 0)

    def test_btc_stop_uses_observed_low_if_open_is_invalid(self):
        self.btc_bars[27].update(opening_price=0, low_price=90, trade_price=float("nan"))
        result, _ = self.run_portfolio(market="KRW-BTC")
        exit_trade, = result["completed_trades"]
        self.assertEqual((exit_trade["type"], exit_trade["candle_idx"]), ("STOP_LOSS", 27))
        self.assertAlmostEqual(exit_trade["price"], 90 * 0.999)

    def test_btc_reserved_exit_waits_for_valid_open_without_stop_trigger(self):
        self.btc_bars[26].update(high_price=101, trade_price=101)
        self.btc_bars[27].update(opening_price=0, trade_price=100)
        self.btc_bars[28].update(opening_price=99, low_price=99)
        result, _ = self.run_portfolio(market="KRW-BTC", trend_exit_at=101)
        exit_trade, = result["completed_trades"]
        self.assertEqual((exit_trade["type"], exit_trade["candle_idx"]), ("SWING_TREND_STOP", 28))
        self.assertAlmostEqual(exit_trade["price"], 99 * 0.999)

    def test_confirmed_btc_atr_excludes_invalid_historical_close(self):
        self.btc_bars[27]["trade_price"] = "invalid"
        self.btc_bars[28].update(high_price=110, trade_price=110)
        with patch("backtest.calculate_chandelier_exit", wraps=calculate_chandelier_exit) as chandelier:
            result, _ = self.run_portfolio("CONFIRMED", market="KRW-BTC")
        chandelier.assert_called()
        invalid_time = self.btc_bars[27]["candle_date_time_utc"]
        for call in chandelier.call_args_list:
            self.assertNotIn(invalid_time, {bar["candle_date_time_utc"] for bar in call.args[0]})
        self.assertEqual(result["completed_trades"][0]["candle_idx"], 28)

    def test_confirmed_trailing_activation_at_close_cannot_sell_at_same_open(self):
        # 목표가보다 낮은 종가로 활성화하며, 다음 봉의 종가가 발동 기준 아래여도 활성 상태를 유지한다.
        self.btc_bars[27].update(high_price=106, low_price=94, trade_price=106)
        self.btc_bars[28].update(opening_price=105.1, high_price=105.1, low_price=105.1, trade_price=105.1)
        self.btc_bars[29].update(opening_price=103, high_price=105, low_price=103, trade_price=105)
        result, _ = self.run_portfolio("CONFIRMED", market="KRW-BTC", signal_atr=5)
        trade, = result["completed_trades"]
        self.assertEqual((trade["type"], trade["candle_idx"]), ("TRAILING_STOP", 29))
        self.assertAlmostEqual(trade["price"], 103 * 0.999)

    def test_confirmed_partial_profit_cannot_activate_trailing_for_same_bar(self):
        self.btc_bars[27].update(high_price=108, low_price=99.5, trade_price=107)
        self.btc_bars[28].update(opening_price=103, high_price=103, low_price=103, trade_price=103)
        result, _ = self.run_portfolio("CONFIRMED", market="KRW-BTC")
        self.assertEqual([(t["type"], t["candle_idx"]) for t in result["completed_trades"]],
                         [("PARTIAL_TP", 27), ("TRAILING_STOP", 28)])

    def test_confirmed_active_trailing_fills_at_valid_open_even_if_low_is_invalid(self):
        self.btc_bars[27].update(opening_price=107, high_price=110, low_price=107, trade_price=109)
        self.btc_bars[28].update(opening_price=105, high_price=105, low_price=105, trade_price=float("nan"))
        baseline, _ = self.run_portfolio("CONFIRMED", market="KRW-BTC")
        for invalid_low in (None, 0, float("nan")):
            with self.subTest(invalid_low=invalid_low), patch.dict(self.btc_bars[28], low_price=invalid_low):
                result, _ = self.run_portfolio("CONFIRMED", market="KRW-BTC")
                self.assertEqual(result["completed_trades"], baseline["completed_trades"])
                trade = result["completed_trades"][-1]
                self.assertEqual((trade["type"], trade["candle_idx"]), ("TRAILING_STOP", 28))
                self.assertAlmostEqual(trade["price"], 105 * 0.999)
                self.assertEqual(result["max_drawdown_pct"], baseline["max_drawdown_pct"])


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


class TimeBoundaryRegressions(unittest.TestCase):
    """UTC 시각 기준 판정과 봉 내부 순서·연속성·확정봉 계약을 고정한다."""

    start = datetime(2026, 12, 1, 21, 50, tzinfo=timezone.utc)
    kst = timezone(timedelta(hours=9))

    def flat_bars(self, count, price=100):
        # UTC 시각을 기준으로 삼고 KST 표기는 파생 값으로만 둔다.
        bars = []
        for i in range(count):
            when = self.start + timedelta(minutes=5 * i)
            bar = candle(when, price)
            bar["candle_date_time_kst"] = when.astimezone(self.kst).isoformat()
            bars.append(bar)
        return bars

    def test_single_timestop_uses_utc_despite_kst_conflict_or_absence(self):
        # UTC 18:00대는 KST 03:00대(심야)라 심야 임계값 18봉을 써야 한다.
        base = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
        bars = [candle(base + timedelta(minutes=5 * i), 100) for i in range(80)]
        for bar in bars:
            when = datetime.fromisoformat(bar["candle_date_time_utc"])
            bar["candle_date_time_kst"] = when.astimezone(self.kst).isoformat()
        # 진입 봉(26번)은 100원대로 체결하고 이후 1%대 이익을 유지해 타임스탑이 발동하도록 한다.
        for bar in bars[27:]:
            bar.update(opening_price=101, high_price=101, low_price=101, trade_price=101)
        variants = []
        conflicting = [dict(bar) for bar in bars]
        for bar in conflicting:
            # 같은 UTC에 주간 KST를 덧씌운 충돌 입력이다.
            bar["candle_date_time_kst"] = "2026-12-01T12:00:00+09:00"
        variants.append(conflicting)
        missing = [dict(bar) for bar in bars]
        for bar in missing:
            del bar["candle_date_time_kst"]
        variants.append(missing)
        naive = [dict(bar) for bar in bars]
        for bar in naive:
            # 시간대 없는 표기를 UTC로 오해하면 주간으로 뒤집히는 입력이다.
            bar["candle_date_time_kst"] = "2026-12-01T03:00:00"
        variants.append(naive)

        captured = []

        def fake_stop(regime, eval_dt=None):
            captured.append(eval_dt)
            self.assertIsNotNone(eval_dt)
            self.assertTrue(eval_dt.tzinfo is not None)
            return (18, 72) if eval_dt.astimezone(self.kst).hour < 7 else (48, 72)

        def buy_once(*args, eval_dt, **kwargs):
            return {"allow_buy": eval_dt == base + timedelta(minutes=5 * 25), "atr": 1, "alpha_score": 90}

        results = []
        for variant in variants:
            captured.clear()
            with patch("backtest.get_time_stop_bars_5m", side_effect=fake_stop), patch(
                "backtest.entry_signal", side_effect=buy_once
            ):
                results.append(
                    QuantBacktester(api_client=object()).run_backtest(
                        market="KRW-ETH", candles=variant[::-1]
                    )["completed_trades"]
                )
            # 모든 평가는 시간대 있는 UTC 봉 시각을 전달받는다.
            self.assertTrue(captured)
            for stamp in captured:
                self.assertEqual(stamp.minute % 5, 0)
                self.assertTrue(stamp.tzinfo is not None)
            # 평기구간 앞부분은 KST 심야이므로 심야 임계값으로 평가한다.
            self.assertTrue(captured[0].astimezone(self.kst).hour < 7)
        # KST 충돌·누락·나이브 표기에도 결과는 동일하다.
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])
        self.assertEqual(results[0][0]["type"], "TIME_STOP")

    def test_portfolio_timestop_ignores_wall_clock(self):
        # UTC 03:00대는 KST 12:00대(주간)라 주간 임계값 48봉을 써야 한다.
        from strategy_engine import get_time_stop_bars_5m as real_stop

        base = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)
        markets = {}
        for name in ("KRW-AAA", "KRW-BBB"):
            bars = [candle(base + timedelta(minutes=5 * i), 100) for i in range(60)]
            markets[name] = bars[::-1]
        seen = []
        first_eval = base + timedelta(minutes=5 * 25)

        def spy_stop(regime, eval_dt=None):
            seen.append((regime, eval_dt))
            return real_stop(regime, eval_dt=eval_dt)

        def buy_once(*args, eval_dt, **kwargs):
            return {"allow_buy": eval_dt == first_eval, "atr": 1, "alpha_score": 90}

        with patch("backtest.get_time_stop_bars_5m", side_effect=spy_stop), patch(
            "strategy_engine.get_kst_now",
            return_value=datetime(2026, 12, 1, 0, 0, tzinfo=self.kst),
        ), patch("backtest.entry_signal", side_effect=buy_once):
            QuantBacktester(api_client=object()).run_portfolio_backtest(markets, entry_type="CONFIRMED")
        # 실행 시각이 심야여도 UTC 봉 시각(주간) 기준으로 평가한다.
        self.assertTrue(seen)
        for _regime, stamp in seen:
            self.assertIsNotNone(stamp)
            self.assertTrue(stamp.tzinfo is not None)
            self.assertFalse(0 <= stamp.astimezone(self.kst).hour < 7)

    def test_single_partial_tp_does_not_arm_trailing_for_same_bar(self):
        # 25번 신호로 26번 시가에 매수하고 27번 봉 고가로 익절한다. 같은 봉 저가로 청산하면 안 된다.
        bars = self.flat_bars(34)
        bars[27].update(high_price=110, trade_price=110, low_price=99)
        bars[28].update(opening_price=105, high_price=105, low_price=103, trade_price=105)

        def buy25(*args, eval_dt, **kwargs):
            return {"allow_buy": eval_dt == self.start + timedelta(minutes=5 * 25), "atr": 1, "alpha_score": 90}

        with patch("backtest.entry_signal", side_effect=buy25):
            result = QuantBacktester(api_client=object()).run_backtest(
                market="KRW-ETH", candles=bars[::-1]
            )
        self.assertEqual(
            [(trade["type"], trade["candle_idx"]) for trade in result["completed_trades"]],
            [("PARTIAL_TP", 27), ("TRAILING_STOP", 28)],
        )

    def test_single_close_activation_does_not_sell_at_same_bar_low(self):
        # ATR 목표가가 멀어 분할 익절 없이 종가(+5% 기준)로만 발동해도 같은 봉 저가로 팔지 않는다.
        bars = self.flat_bars(34)
        bars[27].update(high_price=106, trade_price=106, low_price=99)
        bars[28].update(opening_price=105, high_price=105, low_price=102, trade_price=105)

        def buy25(*args, eval_dt, **kwargs):
            return {"allow_buy": eval_dt == self.start + timedelta(minutes=5 * 25), "atr": 5, "alpha_score": 90}

        with patch("backtest.entry_signal", side_effect=buy25):
            result = QuantBacktester(api_client=object()).run_backtest(
                market="KRW-ETH", candles=bars[::-1]
            )
        exits = [(trade["type"], trade["candle_idx"]) for trade in result["completed_trades"]]
        self.assertNotIn(("TRAILING_STOP", 27), exits)
        self.assertIn(("TRAILING_STOP", 28), exits)

    def test_common_gap_skips_new_signals(self):
        # 정렬된 시간축에 같은 봉이 없으면(BTC 미사용) 그 다음 봉에서 신규 신호를 평가하지 않는다.
        bars = self.flat_bars(34)
        target = self.start + timedelta(minutes=5 * 26)
        market_newest = [bar for bar in bars[::-1] if bar["candle_date_time_utc"] != target.isoformat()]
        seen = []

        def signal(*args, eval_dt, market, **kwargs):
            seen.append(eval_dt)
            return {"allow_buy": False, "atr": 1, "alpha_score": 90}

        with patch("backtest.entry_signal", side_effect=signal), patch(
            "backtest.evaluate_swing_trend_entry", return_value=(True, "모의")
        ), patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")):
            QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-ETH": market_newest}, btc_candles=None, entry_type="CONFIRMED"
            )
        self.assertNotIn(target + timedelta(minutes=5), seen)

    def test_single_market_gap_skips_only_that_market(self):
        # 종목 하나만 29번 봉이 없어도 그 종목의 30번 평가는 건너뛰고 다른 종목은 평가한다.
        bars = self.flat_bars(45)
        btc = [dict(bar) for bar in bars]
        target = self.start + timedelta(minutes=5 * 29)
        eth_newest = [bar for bar in bars[::-1] if bar["candle_date_time_utc"] != target.isoformat()]
        sol_newest = list(bars[::-1])
        seen = []

        def signal(*args, eval_dt, market, **kwargs):
            if eval_dt == self.start + timedelta(minutes=5 * 30):
                seen.append(market)
            return {"allow_buy": False, "atr": 1, "alpha_score": 90}

        with patch("backtest.entry_signal", side_effect=signal), patch(
            "backtest.evaluate_swing_trend_entry", return_value=(True, "모의")
        ), patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")):
            QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-ETH": eth_newest, "KRW-SOL": sol_newest},
                btc_candles=[dict(bar) for bar in btc[::-1]],
                entry_type="CONFIRMED",
            )
        self.assertIn("KRW-SOL", seen)
        self.assertNotIn("KRW-ETH", seen)

    def test_window_gap_blocks_signal_despite_contiguous_tail(self):
        # 27번 봉만 빠져도 30번 평가의 확정 윈도우(29·28·26…)가 시간축(29·28·27…)과 어긋난다.
        # 직전 봉(29번)은 멀쩡하므로 직전 봉 검사만으로는 걸러지지 않는다.
        bars = self.flat_bars(45)
        btc = [dict(bar) for bar in bars]
        target = self.start + timedelta(minutes=5 * 27)
        eth_newest = [bar for bar in bars[::-1] if bar["candle_date_time_utc"] != target.isoformat()]
        sol_newest = list(bars[::-1])
        seen = []

        def signal(*args, eval_dt, market, **kwargs):
            if eval_dt == self.start + timedelta(minutes=5 * 30):
                seen.append(market)
            return {"allow_buy": False, "atr": 1, "alpha_score": 90}

        with patch("backtest.entry_signal", side_effect=signal), patch(
            "backtest.evaluate_swing_trend_entry", return_value=(True, "모의")
        ), patch("backtest.evaluate_swing_trend_exit", return_value=(False, "모의")):
            QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-ETH": eth_newest, "KRW-SOL": sol_newest},
                btc_candles=[dict(bar) for bar in btc[::-1]],
                entry_type="CONFIRMED",
            )
        self.assertIn("KRW-SOL", seen)
        self.assertNotIn("KRW-ETH", seen)

    def test_swing_btc_uses_latest_confirmed_hour(self):
        # 최신 확정 1시간봉이 있어야 BULL이 되는 합성 경로에서 한 봉 더 제외하면 NORMAL이 된다.
        base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        closes = [100] * 20 + [108]
        five = []
        for hour, close in enumerate(closes):
            for step in range(12):
                when = base + timedelta(hours=hour, minutes=5 * step)
                five.append(candle(when, close))
        # 평가 시점에 진행 중인 다음 시간봉을 1개 둔다.
        five.append(candle(base + timedelta(hours=len(closes)), 108))
        full_1h = synthesize_4h_candles(five, hours=1)
        probe_5m = [candle(base + timedelta(minutes=5 * i), 100) for i in range(30)]
        self.assertEqual(classify_btc_regime(probe_5m[::-1][:4], full_1h)["regime"], "BULL_TREND")
        self.assertEqual(classify_btc_regime(probe_5m[::-1][:4], full_1h[1:])["regime"], "NORMAL")

        captured = []
        real_classify = classify_btc_regime

        def spy(candles_5m, candles_1h=None, *args, **kwargs):
            if candles_1h and len(candles_1h) >= 20:
                # 진행 중 시간봉을 포함한 전체 합성이면 선두는 평가 봉이 속한 시간 구간이다.
                current_utc = datetime.fromisoformat(candles_5m[0]["candle_date_time_utc"])
                head_utc = datetime.fromisoformat(candles_1h[0]["candle_date_time_utc"])
                captured.append((current_utc, head_utc))
            return real_classify(candles_5m, candles_1h, *args, **kwargs)

        market_start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        market_bars = [candle(market_start + timedelta(minutes=5 * i), 100) for i in range(270)]
        btc_start = market_start
        btc_bars = []
        for i in range(270):
            when = btc_start + timedelta(minutes=5 * i)
            hour_index = int((when - base).total_seconds() // 3600)
            close = closes[hour_index] if 0 <= hour_index < len(closes) else 108
            btc_bars.append(candle(when, close))
        with patch("backtest.classify_btc_regime", side_effect=spy), patch(
            "backtest.entry_signal", return_value={"allow_buy": False, "atr": 1, "alpha_score": 90}
        ), patch("backtest.evaluate_swing_trend_entry", return_value=(False, "모의")):
            QuantBacktester(api_client=object()).run_portfolio_backtest(
                {"KRW-ETH": market_bars[::-1]},
                btc_candles=btc_bars[::-1],
                entry_type="SWING",
            )
        self.assertTrue(captured)
        for current_utc, head_utc in captured:
            # 한 봉을 미리 제외하면 선두가 한 시간 밀리므로 평가 봉의 시간 구간과 일치해야 한다.
            self.assertEqual(head_utc, current_utc.replace(minute=0, second=0, microsecond=0))


if __name__ == "__main__":
    unittest.main()
