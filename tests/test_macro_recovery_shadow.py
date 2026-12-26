"""안 B: MACRO_RECOVERY 관찰 전용(SHADOW_RECOVERY_SWING) 회귀 테스트.

실거래 allow_trend_swing 계약, MACRO_BEAR_SWING_BLOCK 감사, MR 경로 및 주문 차단이
전혀 변경되지 않았음을 함께 검증한다.
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from strategy_engine import classify_btc_macro_regime
from trading_orchestrator import TradingOrchestrator
from trading_runtime import (
    EntryGatingResult,
    ExchangeBuyProfile,
    ExchangeEntryProfile,
    ExchangeExitProfile,
    MarketEntryInputs,
    TradingCycleEngine,
)


def _make_daily_candles(prices_desc: list[float]) -> list[dict]:
    """최신순(index 0 = 미완성 진행봉) BTC 일봉 테스트 데이터를 생성한다."""
    base = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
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


def _make_bullish_4h_candles(count: int = 35, start_price: float = 100.0, step: float = 0.4) -> list[dict]:
    """최신순(index 0 = 미완성 진행봉) 완만 상승 4H 캔들 생성."""
    base = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)
    chrono = [start_price + i * step for i in range(count)]
    rows = []
    for idx, p in enumerate(reversed(chrono)):
        ts = base - timedelta(hours=idx * 4)
        rows.append({
            "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": p - 0.1,
            "high_price": p + 0.5,
            "low_price": p - 0.3,
            "trade_price": p,
            "candle_acc_trade_volume": 1000.0,
        })
    return rows


def _make_bullish_1h_candles(count: int = 60, start_price: float = 105.0, step: float = 0.15) -> list[dict]:
    """최신순(index 0 = 미완성 진행봉) 1H 정배열 캔들 생성."""
    base = datetime(2026, 12, 26, 5, 0, tzinfo=timezone.utc)
    chrono = [start_price + i * step for i in range(count)]
    rows = []
    for idx, p in enumerate(reversed(chrono)):
        ts = base - timedelta(hours=idx)
        rows.append({
            "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": p - 0.05,
            "high_price": p + 0.3,
            "low_price": p - 0.2,
            "trade_price": p,
            "candle_acc_trade_volume": 500.0,
        })
    return rows


def _build_engine() -> TradingCycleEngine:
    ctx = SimpleNamespace(
        logger=MagicMock(),
        orchestrator=MagicMock(),
        create_exchange_client=lambda: None,
        order_journal=MagicMock(),
        fill_processor=MagicMock(),
        trailing_tracker=MagicMock(get_mean_reversion_markets=lambda: []),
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


def _make_entry_inputs(
    *,
    market: str,
    korean_name: str,
    current_price: float,
    candles_4h: list[dict],
    candles_1h: list[dict],
    candidate_type: str,
    macro_regime_state: dict,
    audit_calls: list[tuple],
    is_btc_crashing: bool = False,
    btc_regime: str = "RISK_OFF",
) -> MarketEntryInputs:
    def _audit(mkt, action, policy_mode, reasons, payload):
        audit_calls.append((mkt, action, policy_mode, reasons, payload))

    return MarketEntryInputs(
        exchange=MagicMock(),
        market=market,
        korean_name=korean_name,
        candidate_type=candidate_type,
        candidate_metadata={},
        analyzer=MagicMock(),
        coin_available=0.0,
        avg_buy_price=0.0,
        current_price=current_price,
        coin_value=0.0,
        krw_available=500_000.0,
        candles_5m=[],
        candles_1h=candles_1h,
        candles_4h=candles_4h,
        orderbook=None,
        btc_regime=btc_regime,
        btc_status_msg=btc_regime,
        is_btc_crashing=is_btc_crashing,
        is_cooldown=False,
        is_extreme_fear=False,
        is_bot_paused=False,
        is_kill_switch=False,
        is_entry_ready=True,
        dyn_max_pos_pct=0.25,
        now_str="2026-12-26 10:00:00",
        audit_decision=_audit,
        macro_regime_state=macro_regime_state,
    )


class MacroRecoveryShadowTests(unittest.TestCase):
    def test_classify_macro_recovery_keeps_allow_trend_swing_false(self):
        # 과거(고점 120) -> 하락(60) -> 최근 반등(60 -> 73): EMA60 아래, EMA20 위, 7d>0, EMA20 기울기 양수
        chrono = [120.0] * 50 + [85.0] * 15 + [60.0] * 12 + [61.0, 62.5, 64.0, 66.0, 68.0, 70.0, 71.5, 73.0]
        candles_desc = _make_daily_candles([73.5] + list(reversed(chrono)))
        res = classify_btc_macro_regime(candles_desc, period=60)
        self.assertEqual(res["macro_regime"], "MACRO_BEAR")
        self.assertFalse(res["allow_trend_swing"])
        self.assertTrue(res["recovery_eligible"])
        self.assertGreater(res["btc_1d_ema20"], 0.0)
        self.assertGreater(res["ema20_slope_1d"], 0.0)
        self.assertGreater(res["btc_7d_change_pct"], 0.0)

    def test_classify_macro_bull_and_pure_bear_and_unknown_not_recovery(self):
        bull = _make_daily_candles([110.0] + [100.0 + i * 0.2 for i in range(90)][::-1])
        res_bull = classify_btc_macro_regime(bull, period=60)
        self.assertTrue(res_bull["allow_trend_swing"])
        self.assertFalse(res_bull["recovery_eligible"])

        bear = _make_daily_candles([50.0] + [100.0 - i * 0.5 for i in range(90)][::-1])
        res_bear = classify_btc_macro_regime(bear, period=60)
        self.assertFalse(res_bear["allow_trend_swing"])
        self.assertFalse(res_bear["recovery_eligible"])

        res_unk = classify_btc_macro_regime(_make_daily_candles([100.0] * 10), period=60)
        self.assertEqual(res_unk["macro_regime"], "MACRO_UNKNOWN")
        self.assertFalse(res_unk["allow_trend_swing"])
        self.assertFalse(res_unk["recovery_eligible"])

    def test_classify_macro_recovery_blocks_when_btc_7d_non_positive(self):
        chrono = [120.0] * 50 + [60.0] * 25 + [76.0, 75.0, 74.0, 73.0, 72.0, 71.0, 70.0, 70.0]
        candles_desc = _make_daily_candles([70.0] + list(reversed(chrono)))
        res = classify_btc_macro_regime(candles_desc, period=60)
        self.assertFalse(res["allow_trend_swing"])
        self.assertFalse(res["recovery_eligible"])

    def test_orchestrator_injects_missing_majors_as_recovery_observe_only(self):
        orch = TradingOrchestrator(MagicMock())
        exchange = MagicMock()
        exchange.exchange_name = "upbit"
        exchange.is_tradeable_market.return_value = True
        screener = MagicMock()
        screener.scan_markets.return_value = []
        screener.last_scan_tickers = []
        # 이미 KRW-ETH는 MR 후보로 들어있다고 가정
        screener.scan_mean_reversion_markets.return_value = [
            {"market": "KRW-ETH", "candidate_type": "MEAN_REVERSION", "strategy_mode": "MEAN_REVERSION"},
            {"market": "KRW-DOGE", "candidate_type": "MEAN_REVERSION", "strategy_mode": "MEAN_REVERSION"},
        ]
        captured: list[dict] = []
        macro_state = {
            "macro_regime": "MACRO_BEAR",
            "allow_trend_swing": False,
            "recovery_eligible": True,
        }
        with patch.dict(os.environ, {"UPBIT_MACRO_RECOVERY_SHADOW_ENABLED": "true"}, clear=False):
            markets = orch.select_target_markets(
                exchange,
                held_markets=["KRW-XRP"],
                is_auto_mode=True,
                raw_markets="AUTO",
                max_positions=4,
                top_count=4,
                create_screener=lambda: screener,
                btc_regime="RISK_OFF",
                on_screened_candidates=captured.extend,
                macro_regime_state=macro_state,
            )

        self.assertEqual(markets, ["KRW-XRP", "KRW-ETH", "KRW-DOGE", "KRW-BTC", "KRW-SOL"])
        by_mkt = {item["market"]: item["candidate_type"] for item in captured}
        self.assertEqual(by_mkt["KRW-ETH"], "MEAN_REVERSION")
        self.assertEqual(by_mkt["KRW-BTC"], "RECOVERY_OBSERVE")
        self.assertEqual(by_mkt["KRW-SOL"], "RECOVERY_OBSERVE")

    def test_orchestrator_skips_recovery_observe_when_disabled_or_not_eligible(self):
        orch = TradingOrchestrator(MagicMock())
        exchange = MagicMock()
        exchange.exchange_name = "upbit"
        exchange.is_tradeable_market.return_value = True
        screener = MagicMock()
        screener.scan_markets.return_value = []
        screener.last_scan_tickers = []
        screener.scan_mean_reversion_markets.return_value = [
            {"market": "KRW-DOGE", "candidate_type": "MEAN_REVERSION"},
        ]
        with patch.dict(os.environ, {"UPBIT_MACRO_RECOVERY_SHADOW_ENABLED": "false"}, clear=False):
            markets = orch.select_target_markets(
                exchange,
                held_markets=[],
                is_auto_mode=True,
                raw_markets="AUTO",
                max_positions=4,
                top_count=4,
                create_screener=lambda: screener,
                btc_regime="RISK_OFF",
                macro_regime_state={"allow_trend_swing": False, "recovery_eligible": True},
            )
        self.assertEqual(markets, ["KRW-DOGE"])

    def test_runtime_records_shadow_recovery_once_per_4h_bar_and_blocks_live_order(self):
        engine = _build_engine()
        audit_calls: list[tuple] = []
        c4h = _make_bullish_4h_candles()
        c1h = _make_bullish_1h_candles()
        macro_state = {
            "macro_regime": "MACRO_BEAR",
            "allow_trend_swing": False,
            "recovery_eligible": True,
            "recovery_reason": "1D 종가 >= EMA20",
            "btc_close": 67_253_000.0,
            "ema100": 78_334_212.0,
            "btc_1d_ema20": 65_910_877.0,
            "ema20_gap_pct": 2.04,
            "ema20_slope_1d": 0.0021,
            "btc_7d_change_pct": 0.0852,
            "btc_1d_candle_start": "2026-12-25T09:00:00+09:00",
            "btc_1d_candle_end": "2026-12-26T09:00:00+09:00",
            "btc_1d_cache_status": "HIT",
            "reason": "BTC 일봉 하락",
        }
        market_inputs = _make_entry_inputs(
            market="KRW-BTC",
            korean_name="비트코인",
            current_price=c4h[1]["trade_price"],
            candles_4h=c4h,
            candles_1h=c1h,
            candidate_type="RECOVERY_OBSERVE",
            macro_regime_state=macro_state,
            audit_calls=audit_calls,
        )
        with patch.dict(os.environ, {"UPBIT_MACRO_RECOVERY_SHADOW_ENABLED": "true"}, clear=False):
            res1 = engine.process_entry_gating(market_inputs)
            res2 = engine.process_entry_gating(market_inputs)

        self.assertIsInstance(res1, EntryGatingResult)
        self.assertTrue(res1.should_continue)
        self.assertNotEqual(res1.action, "BUY")
        self.assertTrue(res2.should_continue)
        self.assertEqual(len(audit_calls), 1)
        mkt, action, policy_mode, reasons, payload = audit_calls[0]
        self.assertEqual(mkt, "KRW-BTC")
        self.assertEqual(action, "SHADOW_RECOVERY_SWING")
        self.assertEqual(policy_mode, "MACRO_RECOVERY_OBSERVE")
        self.assertEqual(reasons, [])
        self.assertTrue(payload["is_major"])
        self.assertTrue(payload["completed_4h_utc"])
        self.assertIn("exit_plan", payload)
        self.assertGreater(payload["exit_plan"]["stop_loss"], 0.0)

    def test_runtime_records_both_shadow_and_block_for_normal_mr_candidate(self):
        engine = _build_engine()
        audit_calls: list[tuple] = []
        c4h = _make_bullish_4h_candles()
        market_inputs = _make_entry_inputs(
            market="KRW-ETH",
            korean_name="이더리움",
            current_price=c4h[1]["trade_price"],
            candles_4h=c4h,
            candles_1h=_make_bullish_1h_candles(),
            candidate_type="MEAN_REVERSION",
            macro_regime_state={
                "macro_regime": "MACRO_BEAR",
                "allow_trend_swing": False,
                "recovery_eligible": True,
                "recovery_reason": "1D 종가 >= EMA20",
                "btc_close": 67_253_000.0,
                "ema100": 78_334_212.0,
                "btc_1d_ema20": 65_910_877.0,
                "ema20_gap_pct": 2.04,
                "ema20_slope_1d": 0.0021,
                "btc_7d_change_pct": 0.0852,
                "reason": "BTC 일봉 하락",
            },
            audit_calls=audit_calls,
        )
        with patch.dict(os.environ, {"UPBIT_MACRO_RECOVERY_SHADOW_ENABLED": "true"}, clear=False):
            res = engine.process_entry_gating(market_inputs)

        self.assertTrue(res.should_continue)
        self.assertNotEqual(res.action, "BUY")
        actions = [(a, p) for _, a, p, _, _ in audit_calls]
        self.assertIn(("SHADOW_RECOVERY_SWING", "MACRO_RECOVERY_OBSERVE"), actions)
        self.assertIn(("BLOCKED", "MACRO_BEAR_SWING_BLOCK"), actions)

    def test_recovery_observe_never_trades_even_when_macro_switch_disabled(self):
        engine = _build_engine()
        audit_calls: list[tuple] = []
        market_inputs = _make_entry_inputs(
            market="KRW-SOL",
            korean_name="솔라나",
            current_price=200_000.0,
            candles_4h=[],
            candles_1h=[],
            candidate_type="RECOVERY_OBSERVE",
            macro_regime_state={"macro_regime": "MACRO_BULL", "allow_trend_swing": True},
            audit_calls=audit_calls,
            btc_regime="NORMAL",
        )
        with patch.dict(os.environ, {"UPBIT_MACRO_REGIME_SWITCH_ENABLED": "false"}, clear=False):
            res = engine.process_entry_gating(market_inputs)
        self.assertTrue(res.should_continue)
        self.assertNotEqual(res.action, "BUY")
        self.assertEqual(len(audit_calls), 0)

    def test_runtime_skips_shadow_recovery_during_btc_crash(self):
        engine = _build_engine()
        audit_calls: list[tuple] = []
        c4h = _make_bullish_4h_candles()
        market_inputs = _make_entry_inputs(
            market="KRW-BTC",
            korean_name="비트코인",
            current_price=c4h[1]["trade_price"],
            candles_4h=c4h,
            candles_1h=_make_bullish_1h_candles(),
            candidate_type="RECOVERY_OBSERVE",
            macro_regime_state={
                "macro_regime": "MACRO_BEAR",
                "allow_trend_swing": False,
                "recovery_eligible": True,
            },
            audit_calls=audit_calls,
            is_btc_crashing=True,
            btc_regime="CRASH",
        )
        with patch.dict(os.environ, {"UPBIT_MACRO_RECOVERY_SHADOW_ENABLED": "true"}, clear=False):
            res = engine.process_entry_gating(market_inputs)
        self.assertTrue(res.should_continue)
        self.assertEqual(len(audit_calls), 0)


if __name__ == "__main__":
    unittest.main()
