"""MACRO_BEAR 구간 알트 RS 주도주 관찰 전용(SHADOW_BEAR_RS_ALT) 회귀 테스트."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bear_rs_shadow_report as report_cli  # noqa: E402

from market_screener import MarketScreener  # noqa: E402
from strategy_engine import StrategyPolicy  # noqa: E402
from trading_orchestrator import TradingOrchestrator  # noqa: E402
from trading_runtime import (  # noqa: E402
    ExchangeBuyProfile,
    ExchangeCycleProfile,
    ExchangeEntryProfile,
    ExchangeExitProfile,
    MarketEntryInputs,
    TradingCycleEngine,
    TradingRuntimeConfig,
    TradingRuntimeContext,
)


def _make_candles_4h(count: int = 30, base: float = 1000.0, step: float = 10.0) -> list[dict]:
    """최신순(내림차순) 확정 4H 상승 추세 캔들을 생성한다."""
    start_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=8)
    candles = []
    for i in range(count):
        ts = start_dt - timedelta(hours=4 * i)
        close_p = base + step * (count - i)
        candles.append({
            "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": close_p - 5.0,
            "high_price": close_p + 10.0,
            "low_price": close_p - 10.0,
            "trade_price": close_p,
            "candle_acc_trade_volume": 1000.0,
            "candle_acc_trade_price": 1_000_000.0,
        })
    return candles


def _make_orderbook(price: float = 1000.0, bid_size: float = 30_000.0) -> dict:
    return {
        "orderbook_units": [
            {"ask_price": price + 1.0, "ask_size": bid_size, "bid_price": price, "bid_size": bid_size}
        ]
    }


def _make_engine(audit_fn) -> TradingCycleEngine:
    logger = logging.getLogger("test_bear_rs_shadow")
    config = TradingRuntimeConfig(
        profile=ExchangeCycleProfile(
            exchange_key="upbit",
            reconcile_label="업비트",
            decision_exchange="upbit",
            log_prefix="",
            extra_excluded_markets=frozenset(),
            create_screener=lambda ex: None,
            cycle_start_label="",
            tier_label="",
            tier_top_wording="상위",
            summary_label="",
            btc_crash_label="",
        ),
        exit_profile=ExchangeExitProfile(),
        entry_profile=ExchangeEntryProfile(
            signal_exchange="upbit",
            recovery_db_exchange="upbit",
        ),
        buy_profile=ExchangeBuyProfile(exchange_name="upbit"),
        env_file=None,
        interval_minutes=5,
        gemini_api_key="",
        is_bot_paused=lambda: False,
        min_order_krw=5000.0,
    )
    risk_guard = MagicMock()
    risk_guard.can_enter.return_value = (True, "")
    ctx = TradingRuntimeContext(
        logger=logger,
        orchestrator=MagicMock(),
        create_exchange_client=MagicMock(),
        order_journal=MagicMock(),
        fill_processor=MagicMock(),
        trailing_tracker=MagicMock(),
        realtime_engine=MagicMock(),
        risk_manager=MagicMock(),
        risk_guard=risk_guard,
        bot_controller=MagicMock(),
        ws_client=MagicMock(),
        decision_db=MagicMock(),
        calculate_total_equity=lambda balances, ex: 1_000_000.0,
        get_held_markets=lambda balances, ex: [],
        get_portfolio_tiers=lambda eq: (3, 0.30, 10),
        order_executor=MagicMock(),
        chart_renderer=MagicMock(),
        cancel_bot_open_orders=lambda ex, m=None: 0,
        cooldown_manager=MagicMock(),
        trade_memory=MagicMock(),
        latest_strategies={},
        strategy_cache_manager=MagicMock(),
    )
    ctx.cooldown_manager.check_reentry_allowed.return_value = (True, "")
    return TradingCycleEngine(config=config, context=ctx)


class TestBearRsAltShadow(unittest.TestCase):
    def test_policy_defaults_safe_opt_in(self):
        self.assertFalse(StrategyPolicy.MACRO_BEAR_RS_ALT_SHADOW_ENABLED)
        self.assertTrue(StrategyPolicy.MACRO_BEAR_RS_ALT_REQUIRE_4H_TREND)
        self.assertEqual(StrategyPolicy.MACRO_BEAR_RS_ALT_TOP_COUNT, 3)

    def test_screener_reuses_ticker_seed_and_filters_strictly(self):
        api = MagicMock()
        api.get_all_markets.return_value = [
            {"market": "KRW-BTC"},
            {"market": "KRW-ETH"},
            {"market": "KRW-ALT1"},
            {"market": "KRW-ALT2"},
            {"market": "KRW-WARN", "market_warning": "CAUTION"},
            {"market": "KRW-HELD"},
            {"market": "KRW-EXCL"},
            {"market": "KRW-LOWVOL"},
            {"market": "KRW-LESSDROP"},
            {"market": "KRW-TOOHIGH"},
        ]
        seed = [
            {"market": "KRW-BTC", "trade_price": 66_000_000, "signed_change_rate": -0.02, "acc_trade_price_24h": 500_000_000_000},
            {"market": "KRW-ETH", "trade_price": 3_000_000, "signed_change_rate": 0.05, "acc_trade_price_24h": 200_000_000_000},
            {"market": "KRW-ALT1", "trade_price": 1000, "signed_change_rate": 0.04, "acc_trade_price_24h": 50_000_000_000},
            {"market": "KRW-ALT2", "trade_price": 2000, "signed_change_rate": 0.02, "acc_trade_price_24h": 30_000_000_000},
            {"market": "KRW-WARN", "trade_price": 500, "signed_change_rate": 0.10, "acc_trade_price_24h": 40_000_000_000},
            {"market": "KRW-HELD", "trade_price": 500, "signed_change_rate": 0.10, "acc_trade_price_24h": 40_000_000_000},
            {"market": "KRW-EXCL", "trade_price": 500, "signed_change_rate": 0.10, "acc_trade_price_24h": 40_000_000_000},
            {"market": "KRW-LOWVOL", "trade_price": 500, "signed_change_rate": 0.08, "acc_trade_price_24h": 5_000_000_000},
            # BTC -2%, 코인 -0.1% -> RS=+1.9% 및 절대 상승률 음수로 배제
            {"market": "KRW-LESSDROP", "trade_price": 500, "signed_change_rate": -0.001, "acc_trade_price_24h": 40_000_000_000},
            # 당일 급등 +15% 초과 제외
            {"market": "KRW-TOOHIGH", "trade_price": 500, "signed_change_rate": 0.20, "acc_trade_price_24h": 40_000_000_000},
        ]
        screener = MarketScreener(exchange_api=api)
        with patch("market_screener.StrategyPolicy.is_macro_shock_active", return_value=(False, 0.0, "")), \
             patch("market_screener.get_excluded_manual_holdings", return_value=set()):
            res = screener.scan_bear_rs_alt_observe_markets(
                top_count=3,
                held_markets=["KRW-HELD"],
                excluded_markets={"KRW-EXCL"},
                btc_regime="RISK_OFF",
                ticker_seed=seed,
            )
            self.assertEqual([c["market"] for c in res], ["KRW-ALT1", "KRW-ALT2"])
            self.assertTrue(all(c["candidate_type"] == "BEAR_RS_ALT_OBSERVE" for c in res))
            api.get_tickers.assert_not_called()
            api.get_ticker.assert_not_called()

            # CRASH / 쇼크 시 Fail-Closed 빈 리스트
            self.assertEqual(
                screener.scan_bear_rs_alt_observe_markets(top_count=3, btc_regime="CRASH", ticker_seed=seed),
                [],
            )
        with patch("market_screener.StrategyPolicy.is_macro_shock_active", return_value=(True, 10.0, "shock")):
            self.assertEqual(
                screener.scan_bear_rs_alt_observe_markets(top_count=3, btc_regime="RISK_OFF", ticker_seed=seed),
                [],
            )

    def test_orchestrator_appends_bear_rs_observe_only_when_enabled_in_macro_bear(self):
        orch = TradingOrchestrator(logger=logging.getLogger("test_orch"))
        exchange = SimpleNamespace(
            exchange_name="upbit",
            is_tradeable_market=lambda m: True,
        )
        screener = MagicMock()
        screener.last_scan_tickers = [{"market": "KRW-BTC", "trade_price": 66_000_000}]
        screener.scan_mean_reversion_markets.return_value = [{"market": "KRW-MR1", "candidate_type": "MEAN_REVERSION"}]
        screener.scan_bear_rs_alt_observe_markets.return_value = [
            {"market": "KRW-ALT1", "candidate_type": "BEAR_RS_ALT_OBSERVE", "relative_strength": 0.05},
        ]
        captured = []
        macro_bear = {"macro_regime": "MACRO_BEAR", "allow_trend_swing": False, "recovery_eligible": False}
        with patch("trading_orchestrator.StrategyPolicy.is_swing_only_mode", return_value=True), \
             patch("trading_orchestrator.StrategyPolicy.is_macro_regime_switch_enabled", return_value=True), \
             patch("trading_orchestrator.StrategyPolicy.is_mr_enabled", return_value=True), \
             patch("trading_orchestrator.StrategyPolicy.is_macro_bear_rs_alt_shadow_enabled", return_value=True):
            markets = orch.select_target_markets(
                exchange=exchange,
                held_markets=[],
                is_auto_mode=True,
                raw_markets="AUTO",
                max_positions=3,
                top_count=3,
                create_screener=lambda: screener,
                btc_regime="RISK_OFF",
                on_screened_candidates=lambda items: captured.extend(items),
                macro_regime_state=macro_bear,
            )
        self.assertEqual(markets, ["KRW-MR1", "KRW-ALT1"])
        self.assertEqual(captured[-1]["candidate_type"], "BEAR_RS_ALT_OBSERVE")

        # 비활성화(기본 False) 또는 MACRO_BULL이면 호출되지 않는다.
        screener.scan_bear_rs_alt_observe_markets.reset_mock()
        with patch("trading_orchestrator.StrategyPolicy.is_swing_only_mode", return_value=True), \
             patch("trading_orchestrator.StrategyPolicy.is_macro_regime_switch_enabled", return_value=True), \
             patch("trading_orchestrator.StrategyPolicy.is_mr_enabled", return_value=True), \
             patch("trading_orchestrator.StrategyPolicy.is_macro_bear_rs_alt_shadow_enabled", return_value=False):
            orch.select_target_markets(
                exchange=exchange,
                held_markets=[],
                is_auto_mode=True,
                raw_markets="AUTO",
                max_positions=3,
                top_count=3,
                create_screener=lambda: screener,
                btc_regime="RISK_OFF",
                macro_regime_state=macro_bear,
            )
        screener.scan_bear_rs_alt_observe_markets.assert_not_called()

    def test_entry_gating_records_shadow_once_per_4h_and_never_trades(self):
        events = []

        def audit(market, action, policy_mode, reasons, payload):
            events.append((market, action, policy_mode, reasons, payload))

        engine = _make_engine(audit)
        candles_4h = _make_candles_4h(30, base=1000.0, step=10.0)
        btc_4h = _make_candles_4h(30, base=66_000_000.0, step=0.0)
        candles_1h = _make_candles_4h(60, base=1250.0, step=1.0)
        ob = _make_orderbook(1000.0, 30_000.0)
        inputs = MarketEntryInputs(
            exchange=MagicMock(),
            analyzer=MagicMock(),
            market="KRW-ALT1",
            korean_name="알트1",
            candidate_type="BEAR_RS_ALT_OBSERVE",
            candidate_metadata={
                "market": "KRW-ALT1",
                "candidate_type": "BEAR_RS_ALT_OBSERVE",
                "change_rate": 0.05,
                "relative_strength": 0.07,
                "acc_trade_price_24h": 50_000_000_000.0,
            },
            current_price=1310.0,
            candles_5m=[],
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            orderbook=ob,
            four_hour_history_status="AVAILABLE",
            coin_available=0.0,
            coin_value=0.0,
            avg_buy_price=0.0,
            krw_available=1_000_000.0,
            btc_regime="RISK_OFF",
            btc_status_msg="RISK_OFF",
            is_btc_crashing=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_cooldown=False,
            is_extreme_fear=False,
            is_entry_ready=True,
            dyn_max_pos_pct=0.30,
            now_str="2026-12-27 18:20:00",
            audit_decision=audit,
            macro_regime_state={
                "macro_regime": "MACRO_BEAR",
                "allow_trend_swing": False,
                "btc_close": 66_575_000.0,
                "ema100": 77_949_332.66,
                "gap_pct": -14.59,
                "recovery_eligible": False,
            },
            btc_candles_4h=btc_4h,
        )
        with patch("trading_runtime.StrategyPolicy.is_macro_regime_switch_enabled", return_value=True), \
             patch("trading_runtime.StrategyPolicy.is_macro_bear_rs_alt_shadow_enabled", return_value=True), \
             patch("trading_runtime.StrategyPolicy.is_macro_shock_active", return_value=(False, 0.0, "")), \
             patch("trading_runtime.evaluate_swing_trend_entry", return_value=(True, "4H 정배열")), \
             patch("trading_runtime.calculate_swing_dynamic_exit_plan", return_value={
                 "is_dynamic": True, "stop_dist_pct": 0.04, "stop_loss": 1257.6,
                 "tp1_pct": 0.08, "tp2_pct": 0.14, "target_price": 1414.8, "atr_4h_pct": 0.02,
             }):
            res1 = engine.process_entry_gating(inputs)
            res2 = engine.process_entry_gating(inputs)

        self.assertTrue(res1.should_continue)
        self.assertTrue(res2.should_continue)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1], "SHADOW_BEAR_RS_ALT")
        self.assertEqual(events[0][2], "MACRO_BEAR_RS_ALT_OBSERVE")
        payload = events[0][4]
        self.assertIn("ticker_rs_24h", payload)
        self.assertIn("rolling_rs_composite", payload)
        self.assertEqual(payload["ema_period"], 60)
        inputs.analyzer.analyze_market.assert_not_called()

        # 이중 가드: 거시 스위치가 꺼지거나 MACRO_BULL로 전환되어도 절대 실거래 진입하지 않는다.
        inputs_bull = MarketEntryInputs(
            **{
                **inputs.__dict__,
                "macro_regime_state": {"macro_regime": "MACRO_BULL", "allow_trend_swing": True},
            }
        )
        with patch("trading_runtime.StrategyPolicy.is_macro_regime_switch_enabled", return_value=False):
            res_off = engine.process_entry_gating(inputs_bull)
        self.assertTrue(res_off.should_continue)
        self.assertEqual(len(events), 1)

    def test_report_cli_dedup_and_segment_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trading.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE strategy_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_ts TEXT,
                    exchange TEXT,
                    market TEXT,
                    action TEXT,
                    policy_mode TEXT,
                    payload_json TEXT
                )
                """
            )
            sample_payload = {
                "macro_regime": "MACRO_BEAR",
                "btc_regime": "RISK_OFF",
                "recovery_eligible": False,
                "btc_1d_gap_pct": -14.5,
                "completed_4h_utc": "2026-12-27T04:00:00",
                "current_price": 1000.0,
                "change_rate_24h": 0.05,
                "ticker_rs_24h": 0.06,
                "rolling_rs_composite": 0.03,
                "rolling_rs_source": "4H_ROLLING",
                "swing_entry_ok": True,
                "exit_plan": {"stop_loss": 960.0, "target_price": 1080.0, "tp1_pct": 0.08},
            }
            conn.execute(
                "INSERT INTO strategy_decisions (decision_ts, exchange, market, action, policy_mode, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("2026-12-27T09:00:00+00:00", "upbit", "KRW-ALT1", "SHADOW_BEAR_RS_ALT", "MACRO_BEAR_RS_ALT_OBSERVE", json.dumps(sample_payload)),
            )
            # 동일 4H 확정봉 중복 적재(재시작 시뮬레이션)
            conn.execute(
                "INSERT INTO strategy_decisions (decision_ts, exchange, market, action, policy_mode, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("2026-12-27T09:05:00+00:00", "upbit", "KRW-ALT1", "SHADOW_BEAR_RS_ALT", "MACRO_BEAR_RS_ALT_OBSERVE", json.dumps(sample_payload)),
            )
            conn.commit()
            conn.close()

            loaded = report_cli.load_bear_rs_shadow_events(db_path, dedup=True)
            self.assertEqual(len(loaded), 1)
            loaded_all = report_cli.load_bear_rs_shadow_events(db_path, dedup=False)
            self.assertEqual(len(loaded_all), 2)

            summary = report_cli.build_segment_summaries(
                loaded,
                [{"outcome": "TP", "ret_pct": 7.8, "mfe_pct": 8.5, "mae_pct": -1.2}],
            )
            joined = "\n".join(summary)
            self.assertIn("btc_regime=RISK_OFF", joined)
            self.assertIn("EMA60 괴리 -10% 미만", joined)
            self.assertIn("ticker_rs >= +5%", joined)
            self.assertIn("rolling_rs +2% ~ +5%", joined)

            # --fetch-outcomes 실행 시 candle_cache와 request_interval_sec를 전달해야 한다.
            fake_outcome = {
                "bars_forward": 1,
                "outcome": "TP",
                "tp1_hit": True,
                "ret_pct": 7.8,
                "mfe_pct": 8.5,
                "mae_pct": -1.2,
            }
            with patch.object(report_cli, "fetch_forward_outcome", return_value=fake_outcome) as mock_fetch, \
                 patch.object(
                     sys,
                     "argv",
                     [
                         "bear_rs_shadow_report.py",
                         "--db",
                         str(db_path),
                         "--fetch-outcomes",
                         "--request-interval-sec",
                         "0.25",
                     ],
                 ):
                rc = report_cli.main()
            self.assertEqual(rc, 0)
            mock_fetch.assert_called_once()
            self.assertIsInstance(mock_fetch.call_args.kwargs["candle_cache"], dict)
            self.assertEqual(mock_fetch.call_args.kwargs["request_interval_sec"], 0.25)


if __name__ == "__main__":
    unittest.main()
