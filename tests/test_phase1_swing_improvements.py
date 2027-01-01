"""Phase 1 스윙 손익비·안전성·정합성 개선 회귀 테스트."""

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from backtest import QuantBacktester
from market_screener import MarketScreener
from order_safety import OrderFillProcessor, OrderStatus
from realtime_engine import RealtimeRiskEngine
from risk_manager import TrailingStopTracker
from strategy_engine import (
    StrategyPolicy,
    calculate_atr,
    calculate_bollinger_bands,
    calculate_composite_alpha_score,
    calculate_macd,
    calculate_macd_acceleration,
    calculate_planned_entry_price_cap,
    calculate_realtime_severe_drop_threshold,
    calculate_vwap,
    evaluate_swing_trend_exit,
)
from trade_memory import TradeMemoryManager
from trading_runtime import (
    ExchangeBuyProfile,
    ExchangeEntryProfile,
    ExchangeExitProfile,
    MarketEntryInputs,
    TradingCycleEngine,
)


def _make_candles_with_ts(
    prices: list[float],
    *,
    step_minutes: int = 5,
    start_utc: datetime | None = None,
) -> list[dict]:
    """최신순(index 0 = 가장 최신) UTC 타임스탬프 캔들을 생성한다."""
    base = start_utc or datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    n = len(prices)
    candles = []
    for i, price in enumerate(prices):
        ts = base + timedelta(minutes=step_minutes * (n - 1 - i))
        candles.append({
            "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
            "candle_date_time_kst": (ts + timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": price,
            "high_price": price * 1.005,
            "low_price": price * 0.995,
            "trade_price": price,
            "candle_acc_trade_volume": 1000.0,
        })
    return candles


def _make_chronological_5m(count: int, base_price: float = 100.0) -> list[dict]:
    """시간 오름차순(UTC 5분 간격) 합성 캔들을 생성한다."""
    start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(count):
        ts = start + timedelta(minutes=5 * i)
        rows.append({
            "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": base_price,
            "high_price": base_price * 1.002,
            "low_price": base_price * 0.998,
            "trade_price": base_price,
            "candle_acc_trade_volume": 1000.0,
        })
    return rows


class TestPhase1SwingImprovements(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_auto_breakeven_ssot_helpers_for_alt_major_and_scalp(self):
        """알트 스윙(+5.0%/+0.5%→1차익절 후 +1.5%), 메이저 스윙(+1.8%/+0.5%), 단타(+3.0%/+0.5%) SSOT 검증."""
        self.assertEqual(StrategyPolicy.get_auto_breakeven_trigger_pct(True, False), 0.050)
        self.assertEqual(StrategyPolicy.get_auto_breakeven_trigger_pct(True, True), 0.018)
        self.assertEqual(StrategyPolicy.get_auto_breakeven_trigger_pct(False, False), 0.030)

        self.assertEqual(StrategyPolicy.get_breakeven_stop_pct(True, False, tp_stage=0), 0.005)
        self.assertEqual(StrategyPolicy.get_breakeven_stop_pct(True, False, tp_stage=1), 0.015)
        self.assertEqual(StrategyPolicy.get_breakeven_stop_pct(True, True, tp_stage=0), 0.005)
        self.assertEqual(StrategyPolicy.get_breakeven_stop_pct(False, False, tp_stage=0), StrategyPolicy.BREAKEVEN_STOP_PCT)

        tracker = TrailingStopTracker(data_dir=self.temp_dir)
        tracker.set_strategy_mode("KRW-ALT", "SWING")
        # 고점 +3.0%에서는 알트 스윙 본전 스탑이 켜지지 않는다.
        tracker.check_position("KRW-ALT", 103.0, 100.0)
        self.assertFalse(tracker.is_breakeven_active("KRW-ALT", avg_buy_price=100.0))
        # 고점 +5.0%에서 자동 본전 스탑 활성화.
        tracker.check_position("KRW-ALT", 105.0, 100.0)
        self.assertTrue(tracker.is_breakeven_active("KRW-ALT", avg_buy_price=100.0))

    def test_realtime_swing_stop_loss_whipsaw_buffer_restored(self):
        """스윙 손절(-5.5% ~ -7.0%)에서 3초/5틱 휩소 완충이 작동하고 -7.0% 초과는 즉시 청산된다."""
        self.assertAlmostEqual(calculate_realtime_severe_drop_threshold(True, False), 0.930, places=6)
        self.assertAlmostEqual(calculate_realtime_severe_drop_threshold(True, True), 0.930, places=6)
        self.assertAlmostEqual(calculate_realtime_severe_drop_threshold(False, True), 0.950, places=6)
        self.assertAlmostEqual(calculate_realtime_severe_drop_threshold(False, False), 0.975, places=6)

        tracker = TrailingStopTracker(data_dir=self.temp_dir)
        tracker.set_strategy_mode("KRW-ALT", "SWING")
        tracker.set_btc_regime("NORMAL")
        executor = MagicMock()
        journal = MagicMock()
        journal.has_active_exit_order.return_value = False
        journal.is_bot_managed_position.return_value = True
        journal.get_bot_position_volume.return_value = 10.0

        fake_exchange = MagicMock()
        fake_exchange.get_balances.return_value = {"ALT": {"balance": 10.0, "avg_buy_price": 1000.0}}
        engine = RealtimeRiskEngine(
            exchange_factory=lambda: fake_exchange,
            order_executor=executor,
            order_journal=journal,
            risk_manager=MagicMock(),
            cooldown_manager=MagicMock(),
            trade_memory=MagicMock(),
            trailing_tracker=tracker,
            telegram=MagicMock(),
        )
        engine._update_active_held({"ALT": {"balance": 10.0, "avg_buy_price": 1000.0}})

        with patch("realtime_engine.is_exit_allowed", return_value=True):
            # -6.0% (940원): 스윙 기본 손절(-5.5%) 이하이지만 -7.0% 급락 기준(930원) 초과 -> 1틱 즉시 청산 금지
            engine.on_price_tick("KRW-ALT", 940.0)
            executor.submit.assert_not_called()
            # -7.5% (925원): 급락 기준(-7.0%) 하회 -> 휩소 대기 우회 후 즉시 청산
            engine.on_price_tick("KRW-ALT", 925.0)
            executor.submit.assert_called_once()

    def test_evaluate_swing_trend_exit_with_1h_confirmation(self):
        """4H 확정 종가 이탈은 즉시 청산, 장중 이탈은 1H 확정봉 지지 시 보류/이탈 시 청산한다."""
        # 4H 확정봉 21개 모두 100.0 (EMA20 = 100.0, threshold = 98.5)
        candles_4h_support = _make_candles_with_ts([100.0] * 22, step_minutes=240)
        # 1H 확정봉 21개 모두 100.0 (EMA20 = 100.0)
        candles_1h_support = _make_candles_with_ts([100.0] * 22, step_minutes=60)
        # 1H 확정봉 최신(index 1)만 95.0 (EMA20 < last_1h_close=95.0 위반)
        candles_1h_broken = _make_candles_with_ts([100.0, 95.0] + [100.0] * 20, step_minutes=60)

        # 장중 이탈(97.0) + 1H 확정 지지(100.0 >= 100.0) -> 보류
        is_exit, reason = evaluate_swing_trend_exit(
            candles_4h_support, 97.0, candles_1h=candles_1h_support, confirm_with_1h=True,
        )
        self.assertFalse(is_exit)
        self.assertIn("보류", reason)

        # 장중 이탈(97.0) + 1H 확정 이탈(95.0 < EMA20) -> 청산
        is_exit, reason = evaluate_swing_trend_exit(
            candles_4h_support, 97.0, candles_1h=candles_1h_broken, confirm_with_1h=True,
        )
        self.assertTrue(is_exit)
        self.assertIn("1H 확정 이탈", reason)

        # 4H 확정봉 종가(index 1) 자체가 97.0(< 98.5)이면 1H가 지지해도 즉시 청산
        candles_4h_broken = _make_candles_with_ts([100.0, 97.0] + [100.0] * 20, step_minutes=240)
        is_exit, reason = evaluate_swing_trend_exit(
            candles_4h_broken, 99.0, candles_1h=candles_1h_support, confirm_with_1h=True,
        )
        self.assertTrue(is_exit)
        self.assertIn("4H 확정 종가", reason)

    def test_fill_processor_records_hold_duration_bars_and_exit_regime(self):
        """OrderFillProcessor가 clear() 이전에 보유 시간·봉 수·청산 BTC 레짐을 거래 메모리에 기록한다."""
        now_ts = time.time()
        entry_ts = now_ts - 1860.0  # 31분 = 6봉(5분봉 기준)

        class _MemJournal:
            def __init__(self):
                self._lock = threading.RLock()
                self.orders = [{
                    "client_order_id": "sell-phase1",
                    "market": "KRW-ETH",
                    "side": "ask",
                    "position_id": "pos-eth-1",
                    "avg_buy_price": 1000.0,
                    "expected_price": 1020.0,
                    "processed_executed_volume": 0.0,
                    "processed_fee": 0.0,
                    "executed_volume": 0.0,
                    "remaining_volume": 1.0,
                    "exit_reason": "SWING_TREND_STOP",
                }]

            def mark(self, client_order_id, status, **fields):
                self.orders[0]["status"] = status
                self.orders[0].update(fields)

            def get_entry_order_for_exit(self, _order):
                return {
                    "position_id": "pos-eth-1",
                    "created_at": entry_ts,
                    "entry_strategy_snapshot": {
                        "exchange": "upbit",
                        "entry_btc_regime": "BULL_TREND",
                        "strategy_mode": "SWING",
                        "candidate_type": "SWING",
                        "alpha_score": 71,
                    },
                }

        tracker = TrailingStopTracker(data_dir=self.temp_dir)
        tracker.set_entry_time("KRW-ETH", ts=entry_ts)
        tracker.set_btc_regime("RISK_OFF")
        memory = TradeMemoryManager(data_dir=self.temp_dir, exchange_scope="upbit")

        processor = OrderFillProcessor(_MemJournal(), trade_memory=memory, trailing_tracker=tracker)
        processor.process_order_fill("sell-phase1", OrderStatus.FILLED, 1.0, avg_price=1020.0, fee=0.4)

        trades = memory.get_recent_trades()
        self.assertEqual(len(trades), 1)
        rec = trades[0]
        self.assertEqual(rec["exit_btc_regime"], "RISK_OFF")
        self.assertGreaterEqual(rec["hold_duration_min"], 30.0)
        self.assertEqual(rec["bars_held"], 6)
        self.assertTrue(rec.get("entry_time"))
        # 전량 청산 완료 후 추적 상태는 정상 정리되어야 한다.
        self.assertEqual(tracker.get_entry_time("KRW-ETH"), 0.0)

    def test_backtest_portfolio_sorts_pending_entries_by_alpha_score(self):
        """포트폴리오 백테스트가 알파벳순이 아닌 alpha_score 내림차순으로 후보를 선택한다."""
        candles_a = _make_chronological_5m(30, 100.0)[::-1]
        candles_z = _make_chronological_5m(30, 100.0)[::-1]
        chosen_order = []

        def _fake_entry_signal(candles, **kwargs):
            market = kwargs.get("market")
            # KRW-AAA는 60점, KRW-ZZZ는 90점 -> max_positions=1이면 KRW-ZZZ가 먼저 매수되어야 함
            return {
                "allow_buy": True,
                "alpha_score": 90 if market == "KRW-ZZZ" else 60,
                "atr": 1.0,
                "alloc_multiplier": 1.0,
            }

        tester = QuantBacktester(initial_capital=1_000_000.0)
        with patch("backtest.entry_signal", side_effect=_fake_entry_signal):
            res = tester.run_portfolio_backtest(
                {"KRW-AAA": candles_a, "KRW-ZZZ": candles_z},
                max_positions=1,
            )
        # max_positions=1이므로 90점 KRW-ZZZ만 진입하고 60점 KRW-AAA는 진입하지 못해야 한다.
        self.assertGreaterEqual(res["market_breakdown"]["KRW-ZZZ"]["round_trip_count"], 1)
        self.assertEqual(res["market_breakdown"]["KRW-AAA"]["round_trip_count"], 0)

    def test_trading_runtime_swing_bypasses_scalp_guards_and_sweep_fallback(self):
        """SWING 후보는 단타 SHAKEOUT_SWEEP 우회와 RISK_OFF 단타 72점·%B 0.72·5m MACD 차단에 걸리지 않는다."""
        candles_5m = _make_candles_with_ts([100.0] * 30, step_minutes=5)
        candles_1h = _make_candles_with_ts([100.0] * 25, step_minutes=60)
        candles_4h = _make_candles_with_ts([100.0] * 25, step_minutes=240)
        orderbook = {"total_bid_size": 120.0, "total_ask_size": 100.0}

        tracker = MagicMock()
        tracker.is_swing_position.return_value = False
        tracker.is_new_listing_position.return_value = False
        tracker.is_breakeven_active.return_value = False
        cooldown = MagicMock()
        cooldown.check_reentry_allowed.return_value = (True, "")
        cooldown.is_in_cooldown.return_value = (False, 0.0)
        ws = MagicMock()
        ws.get_health_status.return_value = {"is_healthy": True, "status": "OK"}
        ws.get_whale_flow_summary.return_value = ""
        cache_mgr = MagicMock()
        cache_mgr.get_latest_strategy.return_value = None
        decision_db = MagicMock()
        analyzer = MagicMock()
        analyzer.analyze.return_value = {
            "status": "ACTIVE",
            "action": "BUY",
            "entry_price": 100.0,
            "target_price": 108.0,
            "stop_loss": 94.5,
            "alloc_pct": 0.3,
            "alpha_score": 65,
            "reason": "스윙 승인",
        }
        trade_memory = MagicMock()
        trade_memory.get_feedback_context.return_value = ""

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
            ws_client=ws,
            decision_db=decision_db,
            trade_memory=trade_memory,
            latest_strategies={},
            calculate_total_equity=lambda *_: 1_000_000.0,
            get_held_markets=lambda *_: [],
            get_portfolio_tiers=lambda *_: (4, 0.25, 0),
            order_executor=MagicMock(),
            strategy_cache_manager=cache_mgr,
            cooldown_manager=cooldown,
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
        engine = TradingCycleEngine(config, ctx)

        # local_entry는 allow_buy=True, alpha=65, pct_b=0.74(단타 RISK_OFF 0.72 초과 / 스윙 0.75 이내),
        # rebound_confirmed=False, macd_slope=-0.1 -> 스윙 전용 기준(60점, RS >= +1.5%)만 통과해야 함
        swing_local = {
            "allow_buy": True,
            "alpha_score": 65,
            "pct_b": 0.74,
            "rebound_confirmed": False,
            "entry_price": 100.0,
            "target_price": 108.0,
            "stop_loss": 94.5,
            "reason": "SWING 승인",
            "strategy_snapshot": {
                "indicators": {
                    "orderbook_smoothed_ratio": 1.2,
                    "rebound_confirmed": False,
                    "macd_slope": -0.1,
                    "macd_is_accelerating": False,
                }
            },
        }
        market_inputs = MarketEntryInputs(
            exchange=MagicMock(),
            market="KRW-ALT",
            korean_name="알트",
            candidate_type="SWING",
            candidate_metadata={"strategy_mode": "SWING", "relative_strength": 0.025},
            analyzer=analyzer,
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=100.0,
            coin_value=0.0,
            krw_available=500_000.0,
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            orderbook=orderbook,
            btc_regime="RISK_OFF",
            btc_status_msg="RISK_OFF",
            is_btc_crashing=False,
            candles_4h=candles_4h,
            now_str="2026-12-22 19:00:00",
            dyn_max_pos_pct=0.25,
            is_extreme_fear=False,
            allow_ai_analysis=True,
            is_cooldown=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_entry_ready=True,
            btc_candles_5m=candles_5m,
            audit_decision=lambda *args, **kwargs: None,
        )

        with patch("trading_runtime.entry_signal", return_value=swing_local) as mock_es, \
             patch("trading_runtime.evaluate_swing_entry_cached", return_value=(True, "OK")) as mock_swing_cache, \
             patch("trading_runtime.is_night_session", return_value=False):
            result = engine.process_entry_gating(market_inputs)

        self.assertEqual(result.action, "BUY")
        # 단타 SHAKEOUT_SWEEP 우회 평가가 호출되지 않고 SWING 1회만 호출되어야 한다.
        self.assertEqual(mock_es.call_count, 1)
        self.assertEqual(mock_es.call_args.kwargs.get("entry_type"), "SWING")
        # evaluate_swing_entry_cached 호출 모두가 candles_1h를 전달해야 한다.
        self.assertGreaterEqual(mock_swing_cache.call_count, 1)
        for call in mock_swing_cache.call_args_list:
            self.assertIn("candles_1h", call.kwargs)

    def test_low_price_indicator_precision_and_hard_gate_atr_populated(self):
        """100원 미만 저가 알트코인 지표가 0.0으로 소실되지 않고 factor_breakdown에 atr_pct가 기록된다."""
        low_prices = [0.5 + (i % 7) * 0.002 + i * 0.0005 for i in range(45)]
        candles = _make_candles_with_ts(low_prices, step_minutes=5)
        for c in candles:
            c["high_price"] = c["trade_price"] + 0.002
            c["low_price"] = c["trade_price"] - 0.002

        bb = calculate_bollinger_bands(low_prices, 20)
        macd = calculate_macd(low_prices)
        macd_acc = calculate_macd_acceleration(low_prices)
        atr_res = calculate_atr(candles, 14)
        vwap_res = calculate_vwap(candles)

        self.assertNotEqual(bb["upper"], bb["lower"])
        self.assertGreater(atr_res["atr"], 0.0)
        self.assertGreater(vwap_res["vwap"], 0.0)
        self.assertNotEqual(macd["macd"], 0.0)
        self.assertNotEqual(macd_acc["hist"], 0.0)

        alpha = calculate_composite_alpha_score(candles, btc_regime="NORMAL", market="KRW-LOW")
        self.assertIn("atr_pct", alpha["factor_breakdown"])
        self.assertIn("atr", alpha["factor_breakdown"])
        self.assertGreater(alpha["factor_breakdown"]["atr_pct"], 0.0)

    def test_scan_swing_markets_filters_orderbook_and_4h_fail_closed(self):
        """스윙 스크리너는 4H 미확보 종목과 호가/유동성 미달 종목을 Fail-Closed로 제외한다."""
        mock_api = MagicMock()
        mock_api.exchange_name = "upbit"
        mock_api.get_all_markets.return_value = [
            {"market": "KRW-BTC"},
            {"market": "KRW-GOOD"},
            {"market": "KRW-NO4H"},
            {"market": "KRW-THIN"},
            {"market": "KRW-WIDE"},
        ]
        mock_api.get_tickers.return_value = [
            {"market": "KRW-BTC", "trade_price": 100_000_000.0, "signed_change_rate": 0.0, "acc_trade_price_24h": 200_000_000_000.0},
            {"market": "KRW-GOOD", "trade_price": 105.0, "signed_change_rate": 0.03, "acc_trade_price_24h": 20_000_000_000.0},
            {"market": "KRW-NO4H", "trade_price": 105.0, "signed_change_rate": 0.05, "acc_trade_price_24h": 25_000_000_000.0},
            {"market": "KRW-THIN", "trade_price": 105.0, "signed_change_rate": 0.04, "acc_trade_price_24h": 20_000_000_000.0},
            {"market": "KRW-WIDE", "trade_price": 105.0, "signed_change_rate": 0.04, "acc_trade_price_24h": 20_000_000_000.0},
        ]
        good_4h = _make_candles_with_ts([105.0] + [100.0] * 24, step_minutes=240)
        mock_api.get_candles.side_effect = lambda unit=240, count=25, market="": [] if market == "KRW-NO4H" else good_4h
        mock_api.get_orderbooks.return_value = [
            {"market": "KRW-GOOD", "orderbook_units": [{"ask_price": 105.1, "bid_price": 105.0, "ask_size": 300_000.0, "bid_size": 300_000.0}]},
            {"market": "KRW-THIN", "orderbook_units": [{"ask_price": 105.1, "bid_price": 105.0, "ask_size": 10_000.0, "bid_size": 10_000.0}]},
            {"market": "KRW-WIDE", "orderbook_units": [{"ask_price": 108.0, "bid_price": 105.0, "ask_size": 300_000.0, "bid_size": 300_000.0}]},
        ]

        screener = MarketScreener(mock_api)
        with patch.object(StrategyPolicy, "is_macro_shock_active", return_value=False):
            cands = screener.scan_swing_markets(top_count=4, held_markets=[], btc_regime="NORMAL")
        markets = [c["market"] for c in cands]
        self.assertEqual(markets, ["KRW-GOOD"])

    def test_calculate_planned_entry_price_cap_respects_spread_and_conviction(self):
        """지정가 버퍼는 스윙/고확신 및 좁은 스프레드(<=0.50%)에서만 최대 +0.15% 상한을 부여한다."""
        tight_ob = {"orderbook_units": [{"ask_price": 100.1, "bid_price": 100.0}]}
        wide_ob = {"orderbook_units": [{"ask_price": 101.0, "bid_price": 100.0}]}

        # 스윙 + 좁은 스프레드 -> +0.15% 버퍼 상한 부여
        cap = calculate_planned_entry_price_cap(100.0, 100.0, tight_ob, is_swing=True)
        self.assertAlmostEqual(cap, 100.15, places=6)

        # 비스윙 저확신 -> 버퍼 미부여 (entry_price 유지)
        self.assertEqual(
            calculate_planned_entry_price_cap(100.0, 100.0, tight_ob, is_swing=False, is_high_conviction=False),
            100.0,
        )

        # 넓은 스프레드(>0.50%) -> 버퍼 미부여 (추격 차단)
        self.assertEqual(
            calculate_planned_entry_price_cap(100.0, 100.0, wide_ob, is_swing=True),
            100.0,
        )

        # 현재가가 더 낮아도 entry_price 하회 금지, 현재가 기준 +0.15% 캡핑
        self.assertEqual(
            calculate_planned_entry_price_cap(100.0, 99.5, tight_ob, is_swing=True),
            100.0,
        )


if __name__ == "__main__":
    unittest.main()
