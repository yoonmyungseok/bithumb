"""합성 시세로 백테스트의 UTC 누락과 BTC 레짐 경계를 검증한다."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from backtest import QuantBacktester, classify_btc_regime, synthesize_1h_candles

UTC_START = datetime(2026, 12, 1, 21, 50, tzinfo=timezone.utc)
KST = timezone(timedelta(hours=9))


def stamp(index):
    return UTC_START + timedelta(minutes=5 * index)


def bar(index, price=100):
    return {
        "candle_date_time_utc": stamp(index).isoformat(),
        "candle_date_time_kst": stamp(index).astimezone(KST).isoformat(),
        "opening_price": price, "high_price": price, "low_price": price,
        "trade_price": price, "candle_acc_trade_volume": 1,
    }


class GapFixture(unittest.TestCase):
    def setUp(self):
        self.make_fixture()
        self.backtester = QuantBacktester(api_client=object())

    def make_fixture(self):
        self.market = {i: bar(i) for i in range(105)}
        self.btc = {i: bar(i) for i in self.market}

    @staticmethod
    def newest_first(bars):
        return [bars[i] for i in sorted(bars, reverse=True)]

    @staticmethod
    def buy_at_25(*args, eval_dt, **kwargs):
        return {"allow_buy": eval_dt == stamp(25), "atr": 1, "alpha_score": 90}

    def portfolio(self, *, mode="SWING", signal=None, reserve_exit=False, omit_btc=False, walk=False, night=False):
        other_market = [bar(i) for i in sorted(self.market, reverse=True)]
        runner = self.backtester.run_portfolio_backtest
        wf_options = {}
        if walk:
            runner = self.backtester.run_portfolio_walk_forward_backtest
            wf_options = {"num_windows": 1, "warmup_bars": 25}
        with (
            patch("backtest.entry_signal", side_effect=self.buy_at_25 if signal is None else signal),
            patch("backtest.evaluate_swing_trend_entry", return_value=(True, "합성")),
            patch("backtest.evaluate_swing_trend_exit", side_effect=lambda _, price, **kw: (
                reserve_exit and price == 101, "합성",
            )),
            patch("strategy_engine.is_night_session", return_value=night),
        ):
            return runner(
                {"KRW-ETH": self.newest_first(self.market), "KRW-SOL": other_market},
                btc_candles=None if omit_btc else self.newest_first(self.btc),
                entry_type=mode, max_positions=1, **wf_options,
            )


class Regressions(GapFixture):
    """수정 후 통과해야 하는 기대 결과를 사용한다."""

    def assert_single_market_does_not_read_future_btc(self, *, walk):
        del self.btc[10]
        newest_btc = None
        observed = []

        def classify(candles, *args):
            nonlocal newest_btc
            newest_btc = datetime.fromisoformat(candles[0]["candle_date_time_utc"])
            return classify_btc_regime(candles, *args)

        def no_buy(*args, eval_dt, **kwargs):
            if newest_btc is not None:
                observed.append((eval_dt, newest_btc))
            return {"allow_buy": False}

        runner = self.backtester.run_walk_forward_backtest if walk else self.backtester.run_backtest
        with patch("backtest.classify_btc_regime", side_effect=classify), patch(
            "backtest.entry_signal", side_effect=no_buy
        ):
            runner(
                market="KRW-ETH", candles=self.newest_first(self.market),
                btc_candles=self.newest_first(self.btc),
                **({"num_windows": 1, "warmup_bars": 25} if walk else {}),
            )
        # 검증 구간까지 실제 신호 함수가 호출돼야 시각 비교가 의미 있다.
        if walk:
            observed = [(a, b) for a, b in observed if a >= stamp(73)]
        self.assertTrue(observed)
        future = next(((a.astimezone(timezone.utc).isoformat(), b.isoformat())
                       for a, b in observed if b > a), None)
        self.assertIsNone(future, "종목 UTC보다 늦은 BTC UTC를 사용했다")

    def test_single_market_uses_only_same_or_earlier_btc(self):
        self.assert_single_market_does_not_read_future_btc(walk=False)

    def test_single_market_walk_forward_uses_only_same_or_earlier_btc(self):
        self.assert_single_market_does_not_read_future_btc(walk=True)

    def test_single_market_buy_expires_when_next_bar_is_absent(self):
        del self.market[26]
        with patch("backtest.entry_signal", side_effect=self.buy_at_25):
            result = self.backtester.run_backtest(market="KRW-ETH", candles=self.newest_first(self.market))
        self.assertEqual(result["final_capital"], result["initial_capital"])

    def test_single_market_buy_uses_prior_regime_and_observed_open(self):
        self.btc[26].update(low_price=98, trade_price=98)
        with patch("backtest.entry_signal", side_effect=self.buy_at_25):
            result = self.backtester.run_backtest(
                market="KRW-ETH", candles=self.newest_first(self.market), btc_candles=self.newest_first(self.btc),
            )
            self.assertEqual(result["round_trip_count"], 1)
            del self.market[26]["opening_price"]
            missing_open = self.backtester.run_backtest(
                market="KRW-ETH", candles=self.newest_first(self.market), btc_candles=self.newest_first(self.btc),
            )
            self.assertEqual(missing_open["round_trip_count"], 0)

    def test_single_market_distinguishes_omitted_and_empty_btc(self):
        with patch("backtest.entry_signal", side_effect=self.buy_at_25) as signal:
            for candles, count in ((None, 1), ([], 0)):
                with self.subTest(btc=candles):
                    signal.reset_mock()
                    result = self.backtester.run_backtest(
                        market="KRW-ETH", candles=self.newest_first(self.market), btc_candles=candles,
                    )
                    self.assertEqual(result["round_trip_count"], count)
                    self.assertEqual(signal.called, bool(count))

    def test_alt_swing_reserved_exit_waits_for_observed_open(self):
        self.market[26].update(high_price=101, trade_price=101)
        self.market[28].update(opening_price=99, low_price=99)
        for price in ("missing", None, 0, float("nan")):
            with self.subTest(opening_price=price):
                if price == "missing":
                    del self.market[27]["opening_price"]
                else:
                    self.market[27]["opening_price"] = price
                trade, = self.portfolio(reserve_exit=True)["completed_trades"]
                self.assertEqual((trade["type"], trade["candle_idx"]), ("SWING_TREND_STOP", 28))
                self.assertAlmostEqual(trade["price"], 99 * (1 - self.backtester.slippage_rate))

    def test_alt_swing_protection_uses_observed_low_without_open(self):
        self.market[26].update(high_price=101, trade_price=101)
        del self.market[27]["opening_price"]
        self.market[27]["low_price"] = 90
        trade, = self.portfolio(reserve_exit=True)["completed_trades"]
        self.assertEqual((trade["type"], trade["candle_idx"]), ("STOP_LOSS", 27))
        self.assertAlmostEqual(trade["price"], 90 * (1 - self.backtester.slippage_rate))

    def test_stop_log_is_unknown_on_missing_or_invalid_btc(self):
        self.market[27]["low_price"] = 90
        for close in ("missing", float("nan")):
            with self.subTest(close=close):
                self.btc[27] = bar(27)
                if close == "missing":
                    del self.btc[27]
                else:
                    self.btc[27]["trade_price"] = close
                trade, = self.portfolio()["completed_trades"]
                self.assertEqual((trade["type"], trade["candle_idx"]), ("STOP_LOSS", 27))
                self.assertEqual(trade["btc_regime"], "UNKNOWN")

    def test_confirmed_signal_gets_only_valid_closed_hour_bars(self):
        self.market = {i: bar(i, price=100 + i) for i in self.market}
        del self.market[4]  # UTC 22:10 누락. 23:00~23:55만 완전한 최근 1시간이다.
        # 합성 단계에서는 불완전한 22시 구간을 버리고 완전한 1시간봉만 낸다.
        chronological = [self.market[i] for i in sorted(self.market)]
        full_1h = synthesize_1h_candles(chronological)
        pairs = [(c["opening_price"], c["trade_price"]) for c in full_1h]
        self.assertIn((114, 125), pairs)
        self.assertTrue(all(close >= 125 for _, close in pairs), pairs)
        # 신호 평가는 결측이 확정 윈도우 안에 있으므로 fail-closed로 건너뛰고, 윈도우가 지나가면 재개한다.
        observed_evals = []

        def no_buy(*args, eval_dt, market, candles_1h, **kwargs):
            if market == "KRW-ETH":
                observed_evals.append(eval_dt)
            return {"allow_buy": False}

        self.portfolio(mode="CONFIRMED", signal=no_buy)
        self.assertNotIn(stamp(29), observed_evals)
        self.assertIn(stamp(30), observed_evals)

    def test_utc_hour_uses_input_interval_and_rejects_a_hole(self):
        candles_15m = [bar(i, price=100 + i) for i in (2, 5, 8, 11)]
        full, = synthesize_1h_candles(candles_15m, unit=15)
        self.assertEqual(full["candle_date_time_utc"], "2026-12-01T22:00:00+00:00")
        self.assertEqual((full["opening_price"], full["trade_price"]), (102, 111))
        self.assertEqual(synthesize_1h_candles(candles_15m[:1] + candles_15m[2:], unit=15), [])
        self.assertEqual(synthesize_1h_candles(candles_15m, unit=7), [])

    def test_btc_recovery_discards_history_before_common_gap(self):
        del self.market[26]
        del self.btc[26]
        observed = {}

        def classify(candles, *args):
            values = [c["candle_date_time_utc"] for c in candles]
            observed[values[0]] = values
            return classify_btc_regime(candles, *args)

        with patch("backtest.classify_btc_regime", side_effect=classify):
            self.portfolio()
        self.assertNotIn(stamp(29).isoformat(), observed)
        first = observed[stamp(30).isoformat()]
        self.assertEqual((len(first), first[-1]), (4, stamp(27).isoformat()))


class PolicyCharacterization(GapFixture):
    """급락 보호 유예와 타임스탑 기준을 독립적으로 검증한다."""

    def test_stale_crash_changes_stop_after_common_gap(self):
        self.market[26].update(high_price=101, trade_price=101)
        del self.market[27]
        del self.btc[27]
        self.assertEqual(self.portfolio()["completed_trades"], [])
        self.btc[26].update(low_price=98, trade_price=98)
        trade, = self.portfolio()["completed_trades"]
        self.assertEqual((trade["type"], trade["candle_idx"]), ("TRAILING_STOP", 27))
        self.assertAlmostEqual(trade["price"], 99.9)

    def test_crash_defense_expires_after_ten_minutes_of_utc_time(self):
        for common_gap in (False, True):
            for touch_idx in (28, 29, 30):
                with self.subTest(common_gap=common_gap, elapsed_min=(touch_idx - 27) * 5):
                    self.make_fixture()
                    self.market[26].update(high_price=101, trade_price=101)
                    self.btc[26].update(low_price=98, trade_price=98)
                    for idx in range(27, touch_idx + 1):
                        del self.btc[idx]
                        self.market[idx] = bar(idx, 101)
                        if common_gap and idx < touch_idx:
                            del self.market[idx]
                    self.market[touch_idx] = bar(touch_idx)
                    result = self.portfolio()
                    self.assertEqual(result["round_trip_count"], 1)
                    trades = result["completed_trades"]
                    if touch_idx == 30:
                        self.assertEqual(trades, [])
                    else:
                        trade, = trades
                        self.assertEqual(trade["type"], "TRAILING_STOP")
                        self.assertEqual(trade["candle_idx"], 27 if common_gap else touch_idx)
                        self.assertEqual(trade["btc_regime"], "UNKNOWN")
                        self.assertAlmostEqual(trade["price"], 99.9)

    def test_recovered_normal_applies_after_its_close_even_within_crash_grace(self):
        for touch_idx in (27, 28):
            with self.subTest(touch_idx=touch_idx):
                self.make_fixture()
                self.market[26].update(high_price=101, trade_price=101)
                self.market[27] = bar(27, 101)
                self.btc[26].update(low_price=98, trade_price=98)
                self.market[touch_idx] = bar(touch_idx)
                result = self.portfolio()
                self.assertEqual(result["round_trip_count"], 1)
                trades = result["completed_trades"]
                if touch_idx == 27:
                    trade, = trades
                    self.assertEqual((trade["type"], trade["candle_idx"]), ("TRAILING_STOP", 27))
                else:
                    self.assertEqual(trades, [])

    def test_crash_after_btc_recovery_starts_a_new_grace_period(self):
        for recovered_crash, touch_idx in ((False, 37), (True, 37), (True, 38)):
            with self.subTest(recovered_crash=recovered_crash, touch_idx=touch_idx):
                self.make_fixture()
                self.market[26].update(high_price=101, trade_price=101)
                self.btc[26].update(low_price=98, trade_price=98)
                for idx in range(27, 39):
                    self.market[idx] = bar(idx, 101)
                    if idx not in range(31, 35):
                        del self.btc[idx]
                if recovered_crash:
                    self.btc[34].update(low_price=98, trade_price=98)
                self.market[touch_idx] = bar(touch_idx)
                result = self.portfolio()
                self.assertEqual(result["round_trip_count"], 1)
                trades = result["completed_trades"]
                if recovered_crash and touch_idx == 37:
                    trade, = trades
                    self.assertEqual((trade["type"], trade["candle_idx"]), ("TRAILING_STOP", 37))
                else:
                    self.assertEqual(trades, [])

    def test_btc_gap_changes_time_stop_with_last_known_bull(self):
        # 상승장 상태와 심야 여부만 고정하고 타임스탑 임계값은 실제 정책을 사용한다.
        with patch("backtest.classify_btc_regime", return_value={"regime": "BULL_TREND"}):
            self.assertEqual(self.portfolio(mode="CONFIRMED")["completed_trades"], [])
            del self.btc[97]
            trade, = self.portfolio(mode="CONFIRMED")["completed_trades"]
        self.assertEqual(
            (trade["type"], trade["candle_idx"], trade["bars_held"], trade["btc_regime"]),
            ("TIME_STOP", 97, 72, "UNKNOWN"),
        )

    def test_unknown_time_stop_keeps_standard_profit_threshold_in_each_session(self):
        # 진입 봉부터 세므로 48번째·18번째 보유 봉은 각각 73번·43번이다.
        for night, threshold_idx, held_bars in ((False, 73, 48), (True, 43, 18)):
            with self.subTest(night=night):
                self.make_fixture()
                del self.btc[threshold_idx]
                self.market[threshold_idx - 1] = bar(threshold_idx - 1, 101)
                self.market[threshold_idx] = bar(threshold_idx, 101)
                with patch("backtest.classify_btc_regime", return_value={"regime": "BULL_TREND"}):
                    trade, = self.portfolio(mode="CONFIRMED", night=night)["completed_trades"]
                self.assertEqual(
                    (trade["type"], trade["candle_idx"], trade["bars_held"], trade["btc_regime"]),
                    ("TIME_STOP", threshold_idx, held_bars, "UNKNOWN"),
                )


class ExistingBehavior(GapFixture):
    def test_multiple_walk_forward_windows_isolate_crash_grace(self):
        for touch_offset in (9, 10):
            with self.subTest(touch_offset=touch_offset):
                self.check_multiple_walk_forward_windows(touch_offset)

    def check_multiple_walk_forward_windows(self, touch_offset):
        market = {i: bar(i) for i in range(180)}
        btc = {i: bar(i) for i in market}
        signals = (30, 60, 90)
        for signal_idx in signals:
            market[signal_idx + 1].update(high_price=101, trade_price=101)
            btc[signal_idx + 1].update(low_price=98, trade_price=98)
            btc[signal_idx + 6].update(low_price=98, trade_price=98)
            for idx in (signal_idx + 2, signal_idx + 7, signal_idx + 8):
                del market[idx]
                del btc[idx]
            for idx in range(signal_idx + 3, signal_idx + 7):
                market[idx] = bar(idx, 101)
            if touch_offset == 10:
                market[signal_idx + 9] = bar(signal_idx + 9, 101)
        calls = []
        original = self.backtester._run_aligned_portfolio

        def run_and_compare(timeline, sorted_map, sorted_btc, **kwargs):
            actual = original(timeline, sorted_map, sorted_btc, **kwargs)
            # 각 구간을 새 엔진으로 다시 실행해 앞 구간 상태의 영향을 검사한다.
            fresh = QuantBacktester(api_client=object())._run_aligned_portfolio(
                timeline, sorted_map, sorted_btc, **kwargs,
            )
            self.assertEqual(actual, fresh)
            calls.append((list(timeline), kwargs["eval_start_idx"], actual))
            return actual

        def signal(*args, eval_dt, market, **kwargs):
            return {"allow_buy": market == "KRW-ETH" and eval_dt in {stamp(i) for i in signals},
                    "atr": 1, "alpha_score": 90}

        with (
            patch.object(self.backtester, "_run_aligned_portfolio", side_effect=run_and_compare),
            patch("backtest.entry_signal", side_effect=signal),
            patch("backtest.evaluate_swing_trend_entry", return_value=(True, "합성")),
            patch("backtest.evaluate_swing_trend_exit", return_value=(False, "합성")),
        ):
            result = self.backtester.run_portfolio_walk_forward_backtest(
                {"KRW-ETH": self.newest_first(market), "KRW-SOL": self.newest_first(market)},
                btc_candles=self.newest_first(btc), entry_type="SWING", num_windows=3,
                warmup_bars=25, max_positions=1,
            )
        self.assertEqual(result["num_windows"], 3)
        self.assertEqual(len(calls), 6)
        for signal_idx in signals:
            containing = [
                sample for timeline, eval_start, sample in calls if sample
                and timeline[eval_start] <= stamp(signal_idx)
                and timeline[-1] >= stamp(signal_idx + touch_offset)
            ]
            self.assertTrue(containing)
            self.assertTrue(any(sample["round_trip_count"] >= 1 for sample in containing))
            exits = [
                (timeline[trade["candle_idx"]], trade)
                for timeline, _, sample in calls if sample
                for trade in sample["completed_trades"]
                if timeline[trade["candle_idx"]] == stamp(signal_idx + touch_offset)
            ]
            if touch_offset == 10:
                self.assertEqual(exits, [])
                continue
            self.assertTrue(exits, f"{signal_idx} 구간의 재확정 후 청산이 없다")
            for _, trade in exits:
                self.assertEqual((trade["type"], trade["btc_regime"]), ("TRAILING_STOP", "UNKNOWN"))
                self.assertAlmostEqual(trade["price"], 99.9)

    def test_walk_forward_preserves_reserved_exit_regime_contract(self):
        def buy(*args, eval_dt, **kwargs):
            return {"allow_buy": eval_dt in (stamp(25), stamp(73)), "atr": 1, "alpha_score": 90}

        for gap, omit, expected in ((False, False, "NORMAL"), (True, False, "UNKNOWN"), (True, True, "NORMAL")):
            with self.subTest(gap=gap, omit_btc=omit):
                self.make_fixture()
                for idx in (26, 74):
                    self.market[idx].update(high_price=101, trade_price=101)
                if gap:
                    for idx in (27, 75):
                        del self.market[idx]
                        del self.btc[idx]
                result = self.portfolio(signal=buy, reserve_exit=True, omit_btc=omit, walk=True)
                fold, = result["windows"]
                for name in ("in_sample", "out_of_sample"):
                    trade, = fold[name]["completed_trades"]
                    self.assertEqual((trade["type"], trade["btc_regime"]), ("SWING_TREND_STOP", expected))


if __name__ == "__main__":
    with (
        patch("socket.socket.connect", side_effect=AssertionError("네트워크 연결 금지")),
        patch("socket.socket.connect_ex", side_effect=AssertionError("네트워크 연결 금지")),
    ):
        unittest.main(buffer=True)
