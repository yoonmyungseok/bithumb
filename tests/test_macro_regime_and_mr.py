"""BTC 1D EMA60 거시 레짐 스위치 및 1H 과매도 평균회귀(관찰/소액) 회귀 테스트."""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from exchange_adapter import ExchangeAdapter, ExchangeProfile
from market_screener import MarketScreener
from risk_manager import TrailingStopTracker
from strategy_engine import (
    StrategyPolicy,
    calculate_rsi_wilder,
    classify_btc_macro_regime,
    mean_reversion_signal_1h,
)
from trading_orchestrator import TradingOrchestrator
from trading_runtime import (
    CyclePrefixResult,
    EntryGatingResult,
    ExchangeBuyProfile,
    ExchangeEntryProfile,
    ExchangeExitProfile,
    MarketEntryInputs,
    MarketExitInputs,
    TradingCycleEngine,
)
from upbit_api import UpbitAPI


def _make_daily_candles(prices_desc: list[float]) -> list[dict]:
    base = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    n = len(prices_desc)
    return [
        {
            "candle_date_time_utc": (base - timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": p,
            "high_price": p * 1.01,
            "low_price": p * 0.99,
            "trade_price": p,
            "candle_acc_trade_volume": 100.0,
        }
        for i, p in enumerate(prices_desc)
    ]


def _make_oversold_1h_candles() -> list[dict]:
    """직전 확정봉(index 1)이 강한 과매도 + 양봉 반등 조건을 충족하는 최신순 1H 캔들 생성."""
    base = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    # 오름차순(과거 -> 최신 확정): 30봉 완만 하락 후 급락 + 마지막 확정 양봉 반등
    chrono = [100.0] * 10 + [100.0 - i * 1.2 for i in range(1, 18)] + [72.0]
    candles_desc = []
    # index 0 = 미완성 진행봉
    candles_desc.append({
        "candle_date_time_utc": (base + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
        "opening_price": 76.0,
        "high_price": 76.5,
        "low_price": 75.5,
        "trade_price": 76.2,
        "candle_acc_trade_volume": 100.0,
    })
    for idx, price in enumerate(reversed(chrono)):
        ts = base - timedelta(hours=idx)
        is_last_confirmed = (idx == 0)
        candles_desc.append({
            "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": price - 0.8 if is_last_confirmed else price + 0.5,
            "high_price": price + 0.9,
            "low_price": price - 1.0,
            "trade_price": price,
            "candle_acc_trade_volume": 100.0,
        })
    return candles_desc


def _build_engine(tracker: MagicMock | TrailingStopTracker) -> TradingCycleEngine:
    ctx = SimpleNamespace(
        logger=MagicMock(),
        orchestrator=MagicMock(),
        create_exchange_client=lambda: None,
        order_journal=MagicMock(),
        fill_processor=MagicMock(),
        trailing_tracker=tracker,
        realtime_engine=None,
        risk_manager=SimpleNamespace(cooldown_until_ts=0.0),
        risk_guard=MagicMock(),
        bot_controller=None,
        ws_client=MagicMock(get_health_status=lambda: {"is_healthy": True}),
        decision_db=MagicMock(),
        trade_memory=MagicMock(get_feedback_context=lambda **_: ""),
        latest_strategies={},
        calculate_total_equity=lambda *_: 1_200_000.0,
        get_held_markets=lambda *_: [],
        get_portfolio_tiers=lambda *_: (4, 0.25, 0),
        order_executor=MagicMock(),
        strategy_cache_manager=MagicMock(get_latest_strategy=lambda *_: None),
        cooldown_manager=MagicMock(
            check_reentry_allowed=lambda *_: (True, ""),
            is_in_cooldown=lambda *_: (False, 0.0),
        ),
        cancel_bot_open_orders=MagicMock(return_value=0),
    )
    config = SimpleNamespace(
        profile=SimpleNamespace(exchange_key="upbit", decision_exchange="upbit"),
        exit_profile=ExchangeExitProfile(),
        entry_profile=ExchangeEntryProfile(signal_exchange="upbit", recovery_db_exchange="upbit"),
        buy_profile=ExchangeBuyProfile(exchange_name="upbit"),
        analyzer_factory=None,
        gemini_api_key="dummy",
        min_order_krw=5000.0,
        interval_minutes=5,
    )
    return TradingCycleEngine(config, ctx)


class TestMacroRegimeAndMeanReversion(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_classify_btc_macro_regime_bull_bear_and_fail_closed(self):
        # 101개: index 0(미완성)은 극단값(1원)이어도 제외되어야 함!
        bull_days = _make_daily_candles([1.0, 120.0] + [100.0] * 105)
        res_bull = classify_btc_macro_regime(bull_days, period=100)
        self.assertEqual(res_bull["macro_regime"], "MACRO_BULL")
        self.assertTrue(res_bull["allow_trend_swing"])

        bear_days = _make_daily_candles([200.0, 80.0] + [100.0] * 105)
        res_bear = classify_btc_macro_regime(bear_days, period=100)
        self.assertEqual(res_bear["macro_regime"], "MACRO_BEAR")
        self.assertFalse(res_bear["allow_trend_swing"])

        bear_days[1].pop("candle_date_time_utc")
        bear_days[1]["candle_date_time_kst"] = "2026-12-21T09:00:00"
        self.assertEqual(classify_btc_macro_regime(bear_days, period=100), res_bear)
        bear_days[1]["candle_date_time_kst"] = "잘못된 시각"
        missing_time = classify_btc_macro_regime(bear_days, period=100)
        self.assertIsNone(missing_time["btc_1d_candle_start"])
        self.assertIsNone(missing_time["btc_1d_candle_end"])
        self.assertEqual(missing_time["btc_close"], res_bear["btc_close"])
        self.assertEqual(missing_time["allow_trend_swing"], res_bear["allow_trend_swing"])

        # 확정봉 100개 미만 -> Fail-Closed
        res_short = classify_btc_macro_regime(_make_daily_candles([100.0] * 50), period=100)
        self.assertEqual(res_short["macro_regime"], "MACRO_UNKNOWN")
        self.assertFalse(res_short["allow_trend_swing"])

    def test_mean_reversion_signal_1h_filters_and_rr(self):
        candles = _make_oversold_1h_candles()
        good_ob = {"total_bid_size": 120.0, "total_ask_size": 100.0}
        sig = mean_reversion_signal_1h(candles, orderbook=good_ob, market="KRW-ETH", current_price=76.0)
        self.assertTrue(sig["allow_buy"], sig["reason"])
        self.assertLessEqual(sig["rsi_wilder"], StrategyPolicy.MR_RSI_MAX)
        self.assertLessEqual(sig["bb_z"], StrategyPolicy.MR_BB_Z_MAX)
        self.assertGreaterEqual(sig["sl_pct"], StrategyPolicy.MR_MIN_SL_PCT)
        self.assertLessEqual(sig["sl_pct"], StrategyPolicy.MR_MAX_SL_PCT)
        # 1.5R 목표가 검증
        sl_dist = sig["entry_price"] - sig["stop_loss"]
        self.assertAlmostEqual(sig["target_price"] - sig["entry_price"], sl_dist * 1.5, delta=0.05)

        # BTC CRASH 차단 (관찰용 지표는 함께 산출되어야 함)
        blocked_crash = mean_reversion_signal_1h(candles, orderbook=good_ob, is_btc_crashing=True)
        self.assertFalse(blocked_crash["allow_buy"])
        self.assertLessEqual(blocked_crash["rsi_wilder"], StrategyPolicy.MR_RSI_MAX)
        self.assertLessEqual(blocked_crash["bb_z"], StrategyPolicy.MR_BB_Z_MAX)
        self.assertGreater(blocked_crash["atr_1h"], 0.0)

        # 매도벽 차단 (관찰용 지표는 함께 산출되어야 함)
        bad_ob = {"total_bid_size": 50.0, "total_ask_size": 100.0}
        blocked_ob = mean_reversion_signal_1h(candles, orderbook=bad_ob)
        self.assertFalse(blocked_ob["allow_buy"])
        self.assertLessEqual(blocked_ob["rsi_wilder"], StrategyPolicy.MR_RSI_MAX)
        self.assertLessEqual(blocked_ob["bb_z"], StrategyPolicy.MR_BB_Z_MAX)
        self.assertGreater(blocked_ob["atr_1h"], 0.0)

        # 직전 확정봉 음봉이면 차단
        bear_candles = [dict(c) for c in candles]
        bear_candles[1]["opening_price"] = bear_candles[1]["trade_price"] + 1.0
        blocked_bear = mean_reversion_signal_1h(bear_candles, orderbook=good_ob)
        self.assertFalse(blocked_bear["allow_buy"])

        # 비횡보 추세장(|BTC 7d| > 8%)이면 차단하되 관찰용 지표는 기록, 횡보(|BTC 7d| <= 8%)이면 통과
        blocked_trend = mean_reversion_signal_1h(candles, orderbook=good_ob, btc_7d_change_pct=-0.12)
        self.assertFalse(blocked_trend["allow_buy"])
        self.assertIn("비횡보", blocked_trend["reason"])
        self.assertLessEqual(blocked_trend["rsi_wilder"], StrategyPolicy.MR_RSI_MAX)
        self.assertLessEqual(blocked_trend["bb_z"], StrategyPolicy.MR_BB_Z_MAX)
        self.assertGreater(blocked_trend["atr_1h"], 0.0)
        allowed_sideways = mean_reversion_signal_1h(candles, orderbook=good_ob, btc_7d_change_pct=-0.05)
        self.assertTrue(allowed_sideways["allow_buy"])
        self.assertEqual(StrategyPolicy.MR_BB_Z_MAX, -2.0)
        self.assertEqual(StrategyPolicy.MR_BTC_7D_MAX_ABS_CHANGE_PCT, 0.08)

    def test_macro_bear_blocks_swing_and_observes_or_enforces_mr(self):
        tracker = TrailingStopTracker(data_dir=self.temp_dir)
        engine = _build_engine(tracker)
        candles_1h = _make_oversold_1h_candles()
        candles_5m = _make_daily_candles([76.0] * 30)
        candles_4h = _make_daily_candles([100.0] * 25)
        ob = {"total_bid_size": 120.0, "total_ask_size": 100.0}
        audit_calls = []

        def _audit(market, action, mode, reasons, payload):
            audit_calls.append((market, action, mode, reasons, payload))

        base_inputs = MarketEntryInputs(
            exchange=MagicMock(),
            market="KRW-ETH",
            korean_name="이더리움",
            candidate_type="SWING",
            candidate_metadata={"strategy_mode": "SWING"},
            analyzer=MagicMock(),
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=76.0,
            coin_value=0.0,
            krw_available=500_000.0,
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            orderbook=ob,
            btc_regime="RISK_OFF",
            btc_status_msg="RISK_OFF",
            is_btc_crashing=False,
            is_cooldown=False,
            is_extreme_fear=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_entry_ready=True,
            dyn_max_pos_pct=0.25,
            now_str="2026-12-22 20:00:00",
            audit_decision=_audit,
            macro_regime_state={
                "macro_regime": "MACRO_BEAR",
                "btc_close": 61_000_000.0,
                "ema100": 80_000_000.0,
                "btc_1d_candle_start": "2026-12-21T09:00:00+09:00",
                "btc_1d_candle_end": "2026-12-22T09:00:00+09:00",
                "btc_1d_cache_status": "REUSED",
                "allow_trend_swing": False,
                "reason": "BTC 일봉 하락",
            },
        )

        # 1) 기본 관찰 모드(MR_ENFORCEMENT_ENABLED=false) -> SHADOW_MR_BUY 기록만 하고 실주문 차단
        with patch.dict(os.environ, {"UPBIT_MACRO_REGIME_SWITCH_ENABLED": "true", "UPBIT_MR_ENFORCEMENT_ENABLED": "false"}, clear=False):
            res_obs = engine.process_entry_gating(base_inputs)
        self.assertTrue(res_obs.should_continue)
        self.assertEqual(audit_calls[-1][1], "SHADOW_MR_BUY")

        # 2) 소액 실주문 승인 모드 -> BUY 반환 및 비중 10% 캡
        with patch.dict(os.environ, {"UPBIT_MACRO_REGIME_SWITCH_ENABLED": "true", "UPBIT_MR_ENFORCEMENT_ENABLED": "true"}, clear=False):
            res_live = engine.process_entry_gating(base_inputs)
        self.assertFalse(res_live.should_continue)
        self.assertEqual(res_live.action, "BUY")
        self.assertEqual(res_live.effective_candidate_type, "MEAN_REVERSION")
        self.assertLessEqual(res_live.alloc_pct, StrategyPolicy.MR_MAX_ALLOC_PCT)

        # 3) MR 미충족 일반 코인은 MACRO_BEAR_SWING_BLOCK 차단
        no_mr_inputs = MarketEntryInputs(**{**base_inputs.__dict__, "candles_1h": _make_daily_candles([100.0] * 30)})
        with patch.dict(os.environ, {"UPBIT_MACRO_REGIME_SWITCH_ENABLED": "true", "UPBIT_MR_ENABLED": "true"}, clear=False):
            res_blk = engine.process_entry_gating(no_mr_inputs)
        self.assertTrue(res_blk.should_continue)
        self.assertEqual(audit_calls[-1][1], "BLOCKED")
        self.assertEqual(audit_calls[-1][2], "MACRO_BEAR_SWING_BLOCK")
        blk_payload = audit_calls[-1][4]
        self.assertTrue(blk_payload.get("mr_evaluated"))
        self.assertTrue(str(blk_payload.get("mr_reject_reason") or "").strip())
        self.assertIn("mr_rsi_wilder", blk_payload)
        self.assertIn("mr_bb_z", blk_payload)
        expected_audit = {
            "btc_1d_candle_start": "2026-12-21T09:00:00+09:00",
            "btc_1d_candle_end": "2026-12-22T09:00:00+09:00",
            "btc_1d_close": 61_000_000.0,
            "btc_1d_ema100": 80_000_000.0,
            "btc_1d_cache_status": "REUSED",
        }
        for _, action, _, _, payload in audit_calls:
            with self.subTest(action=action):
                self.assertEqual({key: payload[key] for key in expected_audit}, expected_audit)

    def test_mean_reversion_exit_isolation_tp_and_timestop(self):
        tracker = TrailingStopTracker(data_dir=self.temp_dir)
        tracker.set_strategy_mode("KRW-ETH", "MEAN_REVERSION")
        tracker.update_dynamic_exit("KRW-ETH", target_price=106.0, stop_loss=96.0, runner_mode=False)

        # 목표가 미도달 -> NONE (스윙/단타 분할익절·자동 본전 미간섭)
        action, *_ = tracker.check_position("KRW-ETH", 104.0, 100.0)
        self.assertEqual(action, "NONE")
        self.assertFalse(tracker.is_breakeven_active("KRW-ETH", avg_buy_price=100.0))

        # 목표가 도달 -> MR_TP
        action, *_ = tracker.check_position("KRW-ETH", 106.5, 100.0)
        self.assertEqual(action, "MR_TP")

        # 30시간 경과 -> MR_TIME_STOP
        engine = _build_engine(tracker)
        engine._is_bot_managed_position = lambda m: True
        engine.context.order_journal.has_active_exit_order.return_value = False
        tracker.set_entry_time("KRW-ETH", ts=1_000_000.0)
        tracker.update_dynamic_exit("KRW-ETH", target_price=120.0, stop_loss=96.0, runner_mode=False)
        with patch("trading_runtime.time.time", return_value=1_000_000.0 + StrategyPolicy.MR_MAX_HOLD_SECONDS + 10):
            exited = engine.process_priority_exits(MarketExitInputs(
                exchange=MagicMock(),
                market="KRW-ETH",
                korean_name="이더리움",
                coin_available=1.0,
                avg_buy_price=100.0,
                current_price=101.0,
                coin_value=10100.0,
                candles_5m=[],
                btc_regime="RISK_OFF",
                now_str="2026-12-22 20:00:00",
            ))
        self.assertTrue(exited)
        self.assertEqual(engine.context.order_executor.submit.call_args.kwargs["exit_reason"], "MR_TIME_STOP")

    def test_upbit_api_daily_candles_cache_and_orchestrator_fallback(self):
        api = UpbitAPI(access_key="", secret_key="")
        api._get_valid_markets_set = MagicMock(return_value={"KRW-BTC"})
        sample = _make_daily_candles([100.0] * 5)
        with patch.object(api, "_request", return_value=sample) as mock_req:
            first = api.get_daily_candles(count=5, market="KRW-BTC")
            second = api.get_daily_candles(count=5, market="KRW-BTC")
        self.assertEqual(len(first), 5)
        self.assertEqual(len(second), 5)
        self.assertEqual(mock_req.call_count, 1)

        # 미구현 클라이언트는 ExchangeAdapter에서 빈 리스트 -> 오케스트레이터 Fail-Closed
        adapter = ExchangeAdapter(SimpleNamespace(), ExchangeProfile("upbit", "업비트", self.temp_dir, 5001))
        self.assertEqual(adapter.get_daily_candles(count=200, market="KRW-BTC"), [])
        orch = TradingOrchestrator(logger=MagicMock())
        macro = orch.classify_macro_trend_regime(adapter)
        self.assertEqual(macro["macro_regime"], "MACRO_UNKNOWN")
        self.assertFalse(macro["allow_trend_swing"])

        # EMA 워밍업 확보를 위해 최소 200봉으로 일봉을 요청하는지 검증
        mock_exchange = MagicMock()
        mock_exchange.get_daily_candles_with_cache_status.return_value = ([], "UNAVAILABLE")
        orch.classify_macro_trend_regime(mock_exchange)
        mock_exchange.get_daily_candles_with_cache_status.assert_called_once_with(count=200, market="KRW-BTC")

    def test_macro_regime_refreshes_daily_candles_at_0900_kst(self):
        UpbitAPI.reset_shared_runtime_state_for_test()
        self.addCleanup(UpbitAPI.reset_shared_runtime_state_for_test)
        api = UpbitAPI()
        adapter = ExchangeAdapter(api, ExchangeProfile("upbit", "업비트", self.temp_dir, 5001))
        orchestrator = TradingOrchestrator(logger=MagicMock())
        rollover = datetime(2026, 12, 23, tzinfo=timezone.utc).timestamp()
        before = _make_daily_candles([10_200.0] + [10_000.0] * 119)
        after = [{
            **before[0],
            "candle_date_time_utc": "2026-12-23T00:00:00",
            "trade_price": 5_000.0,
        }, *before[:-1]]

        with (
            patch("upbit_api.time") as clock,
            patch.object(api, "_get_valid_markets_set", return_value={"KRW-BTC"}),
            patch.object(api, "_request", side_effect=[before, [], after]) as request,
        ):
            clock.time.return_value = rollover - 60
            previous = orchestrator.classify_macro_trend_regime(adapter)
            self.assertEqual(previous["btc_close"], 10_000.0)
            self.assertEqual(previous["ema100"], 10_000.0)
            self.assertEqual(previous["btc_1d_candle_start"], "2026-12-21T09:00:00+09:00")
            self.assertEqual(previous["btc_1d_candle_end"], "2026-12-22T09:00:00+09:00")
            self.assertEqual(previous["btc_1d_cache_status"], "REFRESHED")
            clock.time.return_value = rollover - 1
            self.assertEqual(
                orchestrator.classify_macro_trend_regime(adapter),
                {**previous, "btc_1d_cache_status": "REUSED"},
            )
            self.assertEqual(request.call_count, 1)

            clock.time.return_value = rollover
            unavailable = orchestrator.classify_macro_trend_regime(adapter)
            self.assertEqual(unavailable["macro_regime"], "MACRO_UNKNOWN")
            self.assertFalse(unavailable["allow_trend_swing"])
            self.assertEqual(unavailable["btc_1d_cache_status"], "UNAVAILABLE")
            self.assertIsNone(unavailable.get("btc_1d_candle_start"))
            self.assertIsNone(unavailable.get("btc_1d_candle_end"))
            self.assertEqual(request.call_count, 2)

            clock.time.return_value = rollover + 1
            current = orchestrator.classify_macro_trend_regime(adapter)
            self.assertEqual(current["btc_close"], 10_200.0)
            self.assertEqual(current["ema100"], 10_006.56)
            self.assertEqual(current["btc_1d_candle_start"], "2026-12-22T09:00:00+09:00")
            self.assertEqual(current["btc_1d_candle_end"], "2026-12-23T09:00:00+09:00")
            self.assertEqual(current["btc_1d_cache_status"], "REFRESHED")
            self.assertEqual(
                orchestrator.classify_macro_trend_regime(adapter),
                {**current, "btc_1d_cache_status": "REUSED"},
            )
            self.assertEqual(request.call_count, 3)

        # Wilder RSI 범위 Sanity Check (최신순: index 0 = 최저 -> 연속 하락)
        self.assertLess(calculate_rsi_wilder([float(70 + i) for i in range(30)], 14), 20.0)

    def test_macro_ema_period_and_system_instruction_sync(self):
        """StrategyPolicy.MACRO_BTC_EMA_PERIOD와 Gemini 시스템 지침이 일치하는지 검증한다."""
        from ai_provider import GeminiProvider

        self.assertEqual(StrategyPolicy.MACRO_BTC_EMA_PERIOD, 60)
        self.assertIn("BTC 1D 확정 EMA60", GeminiProvider.SYSTEM_INSTRUCTION)

    def test_trailing_tracker_persists_dynamic_targets_stops_and_runners(self):
        """재시작 후에도 dynamic_targets / dynamic_stop_losses / runner_markets가 복원되어야 한다."""
        t1 = TrailingStopTracker(data_dir=self.temp_dir)
        t1.set_strategy_mode("KRW-ETH", "MEAN_REVERSION")
        t1.update_dynamic_exit("KRW-ETH", target_price=2_200_000.0, stop_loss=1_950_000.0, runner_mode=True)

        t2 = TrailingStopTracker(data_dir=self.temp_dir)
        self.assertEqual(t2.get_strategy_mode("KRW-ETH"), "MEAN_REVERSION")
        self.assertEqual(t2.get_dynamic_target_price("KRW-ETH"), 2_200_000.0)
        self.assertEqual(t2.get_dynamic_stop_loss("KRW-ETH"), 1_950_000.0)
        self.assertTrue(t2.is_runner_mode("KRW-ETH"))

        # 손절선 하향 시도 차단 확인
        t2.update_dynamic_exit("KRW-ETH", stop_loss=1_800_000.0)
        t3 = TrailingStopTracker(data_dir=self.temp_dir)
        self.assertEqual(t3.get_dynamic_stop_loss("KRW-ETH"), 1_950_000.0)

    def test_scan_mean_reversion_markets_and_orchestrator_switch(self):
        """MACRO_BEAR에서는 scan_mean_reversion_markets가 과매도·고유동성 후보를 반환하고 오케스트레이터가 이를 사용한다."""
        mock_api = MagicMock()
        mock_api.exchange_name = "upbit"
        mock_api.get_all_markets.return_value = [
            {"market": "KRW-BTC"},
            {"market": "KRW-ETH"},
            {"market": "KRW-DIP"},
            {"market": "KRW-USDS"},
            {"market": "KRW-RLUSD"},
            {"market": "KRW-CRASH"},
            {"market": "KRW-PUMP"},
            {"market": "KRW-THIN"},
        ]
        mock_api.get_tickers.return_value = [
            {"market": "KRW-BTC", "trade_price": 60_000_000.0, "signed_change_rate": -0.04, "acc_trade_price_24h": 200_000_000_000.0},
            {"market": "KRW-ETH", "trade_price": 2_000_000.0, "signed_change_rate": -0.06, "acc_trade_price_24h": 100_000_000_000.0},
            {"market": "KRW-DIP", "trade_price": 105.0, "signed_change_rate": -0.08, "acc_trade_price_24h": 20_000_000_000.0},
            {"market": "KRW-USDS", "trade_price": 1350.0, "signed_change_rate": -0.01, "acc_trade_price_24h": 50_000_000_000.0},
            {"market": "KRW-RLUSD", "trade_price": 1350.0, "signed_change_rate": -0.01, "acc_trade_price_24h": 50_000_000_000.0},
            {"market": "KRW-CRASH", "trade_price": 105.0, "signed_change_rate": -0.30, "acc_trade_price_24h": 20_000_000_000.0},
            {"market": "KRW-PUMP", "trade_price": 105.0, "signed_change_rate": 0.08, "acc_trade_price_24h": 20_000_000_000.0},
            {"market": "KRW-THIN", "trade_price": 105.0, "signed_change_rate": -0.09, "acc_trade_price_24h": 20_000_000_000.0},
        ]
        mock_api.get_orderbooks.return_value = [
            {"market": "KRW-BTC", "orderbook_units": [{"ask_price": 60_010_000.0, "bid_price": 60_000_000.0, "ask_size": 1.0, "bid_size": 1.0}]},
            {"market": "KRW-ETH", "orderbook_units": [{"ask_price": 2_001_000.0, "bid_price": 2_000_000.0, "ask_size": 30.0, "bid_size": 30.0}]},
            {"market": "KRW-DIP", "orderbook_units": [{"ask_price": 105.1, "bid_price": 105.0, "ask_size": 300_000.0, "bid_size": 300_000.0}]},
            {"market": "KRW-THIN", "orderbook_units": [{"ask_price": 105.1, "bid_price": 105.0, "ask_size": 10_000.0, "bid_size": 10_000.0}]},
        ]
        screener = MarketScreener(mock_api)
        with (
            patch.object(StrategyPolicy, "is_macro_shock_active", return_value=(False, 0.0, "")),
            self.assertLogs("market_screener", level="INFO") as log_ctx,
        ):
            cands = screener.scan_mean_reversion_markets(top_count=4, held_markets=[], btc_regime="RISK_OFF")
        markets = [c["market"] for c in cands]
        self.assertIn("KRW-ETH", markets)
        self.assertIn("KRW-DIP", markets)
        self.assertNotIn("KRW-USDS", markets)
        self.assertNotIn("KRW-RLUSD", markets)
        self.assertNotIn("KRW-CRASH", markets)
        self.assertNotIn("KRW-PUMP", markets)
        self.assertNotIn("KRW-THIN", markets)
        self.assertEqual(cands[0]["candidate_type"], "MEAN_REVERSION")
        # major_bonus 편향 완화 후에는 더 크게 눌린 알트(KRW-DIP -8%)가 메이저(KRW-ETH -6%, KRW-BTC -4%)보다 먼저 정렬된다.
        self.assertLess(markets.index("KRW-DIP"), markets.index("KRW-ETH"))
        self.assertTrue(any("평균회귀 스캔 완료" in line for line in log_ctx.output))

        # BTC CRASH -> Fail-Closed 빈 리스트
        self.assertEqual(screener.scan_mean_reversion_markets(top_count=4, btc_regime="CRASH"), [])

        # 오케스트레이터: MACRO_BEAR에서는 scan_swing_markets 대신 scan_mean_reversion_markets 호출
        orch = TradingOrchestrator(logger=MagicMock())
        mock_exchange = MagicMock(exchange_name="upbit")
        mock_exchange.is_tradeable_market.return_value = True
        mock_sc = MagicMock()
        mock_sc.scan_mean_reversion_markets.return_value = [
            {"market": "KRW-ETH", "candidate_type": "MEAN_REVERSION", "strategy_mode": "MEAN_REVERSION"}
        ]
        with patch.dict(os.environ, {"UPBIT_MACRO_REGIME_SWITCH_ENABLED": "true", "UPBIT_MR_ENABLED": "true"}, clear=False):
            picked = orch.select_target_markets(
                mock_exchange,
                held_markets=[],
                is_auto_mode=True,
                raw_markets="",
                max_positions=4,
                top_count=4,
                create_screener=lambda: mock_sc,
                btc_regime="RISK_OFF",
                macro_regime_state={"macro_regime": "MACRO_BEAR", "allow_trend_swing": False},
            )
        self.assertEqual(picked, ["KRW-ETH"])
        mock_sc.scan_mean_reversion_markets.assert_called_once()
        mock_sc.scan_swing_markets.assert_not_called()

    def test_run_market_loop_passes_macro_regime_state(self):
        """run_market_loop가 prefix.macro_regime_state 및 fallback을 NameError 없이 전달한다."""
        engine = TradingCycleEngine.__new__(TradingCycleEngine)
        ctx = MagicMock()
        ctx.logger = MagicMock()
        ctx.order_journal.is_system_entry_ready.return_value = True
        ctx.order_journal.is_entry_ready.return_value = True
        ctx.orchestrator.load_market_snapshot.return_value = SimpleNamespace(
            market="KRW-ETH",
            korean_name="이더리움",
            coin_available=0.0,
            krw_available=1_000_000.0,
            avg_buy_price=0.0,
            current_price=3_000_000.0,
            coin_value=0.0,
            candles_5m=[],
            candles_1h=[],
            candles_4h=[],
            orderbook={},
            four_hour_history_status="OK",
            listing_maturity="MATURE",
        )
        engine.context = ctx
        engine.profile = SimpleNamespace(
            exchange_key="upbit",
            decision_exchange="UPBIT",
            skip_excluded_markets_in_loop=False,
            market_analysis_log_label="분석",
        )
        engine.config = SimpleNamespace(
            interval_minutes=5,
            is_bot_paused=lambda: False,
        )
        engine._swing_4h_unavailable_since = {}
        engine._macro_regime_state = {
            "macro_regime": "MACRO_BEAR",
            "allow_trend_swing": False,
            "reason": "fallback",
        }

        captured: list[MarketEntryInputs] = []

        def fake_process_priority_exits(*_args, **_kwargs):
            return False

        def fake_process_entry_gating(entry_inputs: MarketEntryInputs):
            captured.append(entry_inputs)
            return EntryGatingResult(should_continue=True)

        engine.process_priority_exits = fake_process_priority_exits
        engine.process_entry_gating = fake_process_entry_gating

        prefix_state = {
            "macro_regime": "MACRO_BEAR",
            "allow_trend_swing": False,
            "reason": "from_prefix",
        }
        prefix = CyclePrefixResult(
            exchange=MagicMock(),
            analyzer=None,
            now_dt=datetime.now(timezone.utc),
            now_str="2026-12-22 20:35:00",
            raw_markets="",
            is_auto_mode=True,
            min_trade_val=0.0,
            min_change=-1.0,
            max_change=1.0,
            btc_crash_pct=-0.05,
            is_btc_crashing=False,
            btc_regime="RISK_OFF",
            btc_status_msg="test",
            balances={},
            krw_available=1_000_000.0,
            current_total_equity=1_000_000.0,
            held_markets=[],
            is_kill_switch=False,
            daily_pnl=0.0,
            is_cooldown=False,
            cd_minutes=0,
            dyn_max_positions=4,
            dyn_max_pos_pct=0.25,
            dyn_top_count=4,
            target_markets=["KRW-ETH"],
            prefetched_market_inputs={},
            candle_prefetch_cache={},
            screened_candidate_metadata={
                "KRW-ETH": {"candidate_type": "MEAN_REVERSION", "strategy_mode": "MEAN_REVERSION"}
            },
            excluded_markets=frozenset(),
            cycle_id="20261222203500",
            audit_decision=lambda *_a, **_k: None,
            macro_regime_state=prefix_state,
        )

        with patch("gemini_telemetry.GeminiTelemetry.get_daily_quota_budget", return_value={}):
            # 1) prefix에 macro_regime_state가 있으면 우선 전달
            engine.run_market_loop(prefix)
            # 2) prefix에 없으면 self._macro_regime_state로 폴백
            prefix.macro_regime_state = None
            engine.run_market_loop(prefix)

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0].macro_regime_state, prefix_state)
        self.assertEqual(captured[1].macro_regime_state, engine._macro_regime_state)


if __name__ == "__main__":
    unittest.main()
