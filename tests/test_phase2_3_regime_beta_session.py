"""Phase 2-3 시장 폭(Breadth), 레짐 히스테리시스, 72H BTC 베타 캡, 18~05h 적응형 필터 테스트."""

from __future__ import annotations

import datetime
import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from order_safety import CooldownManager, OrderJournal
from risk_manager import DailyRiskManager
from strategy_engine import (
    KST,
    StrategyPolicy,
    calculate_btc_beta_72h,
    calculate_market_breadth,
    calculate_portfolio_effective_btc_beta,
    classify_btc_regime,
    classify_swing_entry_style,
    is_night_session,
    is_us_volatility_session,
)
from trading_orchestrator import RegimeHysteresisFilter, TradingOrchestrator
from trading_runtime import MarketBuyInputs, TradingCycleEngine


def _make_4h_series(returns: list[float], start_price: float = 100.0) -> list[dict]:
    """수익률 시퀀스로 확정 UTC 4H 캔들(최신순) 생성."""
    base = datetime.datetime(2026, 10, 1, 0, 0, tzinfo=datetime.timezone.utc)
    chrono = []
    price = start_price
    for idx in range(len(returns) + 1):
        if idx > 0:
            price = price * (1.0 + returns[idx - 1])
        ts = base + datetime.timedelta(hours=4 * idx)
        chrono.append({
            "candle_date_time_utc": ts.isoformat(),
            "opening_price": price * 0.995,
            "high_price": price * 1.01,
            "low_price": price * 0.99,
            "trade_price": price,
            "candle_acc_trade_volume": 100.0,
        })
    return chrono[::-1]


class Phase23RegimeBetaSessionTests(unittest.TestCase):
    def test_market_breadth_regimes(self):
        # 1) ALT_SEASON: 상승비율 80%, 상위20 평균 RS >= +0.8%
        alt_tickers = [
            {"market": "KRW-BTC", "signed_change_rate": 0.01, "acc_trade_price_24h": 5e11}
        ] + [
            {"market": f"KRW-ALT{i}", "signed_change_rate": 0.03 if i < 8 else -0.005, "acc_trade_price_24h": 5e10}
            for i in range(10)
        ]
        res_alt = calculate_market_breadth(alt_tickers)
        self.assertEqual(res_alt["breadth_regime"], "ALT_SEASON")
        self.assertEqual(res_alt["alt_alloc_multiplier"], 1.0)

        # 2) BTC_DOMINANCE: BTC +2.0%, 상승비율 20%, 상위20 평균 RS <= -1.0%
        dom_tickers = [
            {"market": "KRW-BTC", "signed_change_rate": 0.02, "acc_trade_price_24h": 5e11}
        ] + [
            {"market": f"KRW-DOM{i}", "signed_change_rate": -0.01 if i < 9 else 0.005, "acc_trade_price_24h": 4e10}
            for i in range(10)
        ]
        res_dom = calculate_market_breadth(dom_tickers)
        self.assertEqual(res_dom["breadth_regime"], "BTC_DOMINANCE")
        self.assertEqual(res_dom["alt_alloc_multiplier"], 0.75)

        # 3) BROAD_WEAKNESS: 상승비율 <= 30%, 상위20 평균 RS <= -1.5%
        weak_tickers = [
            {"market": "KRW-BTC", "signed_change_rate": -0.005, "acc_trade_price_24h": 5e11}
        ] + [
            {"market": f"KRW-WK{i}", "signed_change_rate": -0.03 if i < 9 else 0.002, "acc_trade_price_24h": 3e10}
            for i in range(10)
        ]
        res_weak = calculate_market_breadth(weak_tickers)
        self.assertEqual(res_weak["breadth_regime"], "BROAD_WEAKNESS")

        # 4) 표본 부족 -> NEUTRAL
        self.assertEqual(calculate_market_breadth([])["breadth_regime"], "NEUTRAL")

    def test_regime_hysteresis_requires_two_confirmations_except_immediate(self):
        filt = RegimeHysteresisFilter(confirm_count=2)
        # 초기 기동 첫 판정은 즉시 채택
        self.assertEqual(filt.apply("upbit", "NORMAL")[0], "NORMAL")
        # 1회 RISK_OFF 흔들림은 NORMAL 유지
        r1, held1, _ = filt.apply("upbit", "RISK_OFF")
        self.assertEqual(r1, "NORMAL")
        self.assertTrue(held1)
        # 연속 2회 RISK_OFF 확인 시 전환
        r2, held2, _ = filt.apply("upbit", "RISK_OFF")
        self.assertEqual(r2, "RISK_OFF")
        self.assertFalse(held2)
        # 긴급 CRASH/쇼크는 1회 즉시 전환
        r3, held3, _ = filt.apply("upbit", "CRASH", immediate=True)
        self.assertEqual(r3, "CRASH")
        self.assertFalse(held3)

    def test_classify_btc_regime_uses_completed_1h_for_non_emergency(self):
        # 25개 UTC 1H 봉(최신순): 진행 중 봉[0]만 -0.7% 흔들림(쇼크 -1.2% 미만), 확정 봉은 안정 상승
        base = datetime.datetime(2026, 10, 1, 0, 0, tzinfo=datetime.timezone.utc)
        c1h_chrono = []
        for i in range(26):
            ts = base + datetime.timedelta(hours=i)
            p = 100.0 + (i * 0.2)
            if i == 25:  # 최신 진행 중 1H 봉
                p = c1h_chrono[-1]["trade_price"] * 0.993  # -0.7% (일반 RISK_OFF 임계 -0.5% 초과, 쇼크 -1.2% 미만)
            c1h_chrono.append({
                "candle_date_time_utc": ts.isoformat(),
                "opening_price": p,
                "high_price": p * 1.002,
                "low_price": p * 0.998,
                "trade_price": p,
                "candle_acc_trade_volume": 100.0,
            })
        c5m = [{"trade_price": 105.0, "low_price": 104.8} for _ in range(10)]
        res = classify_btc_regime(c5m, c1h_chrono[::-1])
        self.assertNotEqual(res["regime"], "RISK_OFF")

    def test_btc_beta_72h_and_portfolio_cap(self):
        # BTC 수익률 패턴에 2배로 반응하는 고베타 알트
        btc_rets = [0.01, -0.008, 0.015, -0.012, 0.009, -0.005, 0.02, -0.015, 0.011, -0.007,
                    0.013, -0.010, 0.008, -0.006, 0.014, -0.009, 0.012, -0.011, 0.005, -0.004]
        alt_rets = [r * 2.0 for r in btc_rets]
        btc_4h = _make_4h_series(btc_rets, start_price=100_000_000.0)
        alt_4h = _make_4h_series(alt_rets, start_price=1000.0)

        self.assertEqual(calculate_btc_beta_72h(btc_4h, btc_4h, market="KRW-BTC"), 1.0)
        alt_beta = calculate_btc_beta_72h(alt_4h, btc_4h, market="KRW-HIGHBETA")
        self.assertAlmostEqual(alt_beta, 2.0, places=2)

        # 보유 포트폴리오 60%가 베타 2.0 알트 -> 유효 베타 1.20x, 상한 1.35x -> 잔여 헤드룸 0.15x
        with patch.dict(os.environ, {"PORTFOLIO_MAX_BTC_BETA": "1.35"}, clear=False):
            port_beta = calculate_portfolio_effective_btc_beta(
                held_valuations={"KRW-HIGHBETA": 600_000.0},
                total_equity=1_000_000.0,
                candles_4h_map={"KRW-HIGHBETA": alt_4h},
                btc_candles_4h=btc_4h,
            )
        self.assertAlmostEqual(port_beta["effective_beta"], 1.20, places=2)
        self.assertAlmostEqual(port_beta["headroom"], 0.15, places=2)

        # trading_runtime에서 베타 캡으로 신규 알트 예산 자동 축소 검증 (헤드룸 0.15 / 베타 2.0 = 7.5% = 75,000원)
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            journal.reconciliation_state = "READY"
            journal.reconciliation_metrics["last_completed_at"] = 9_999_999_999.0
            exchange = MagicMock()
            exchange.name = "upbit"
            exchange.get_tick_size.return_value = 1.0
            exchange.adjust_price_to_tick.side_effect = lambda p, side="bid", mode=None: float(p)
            exchange.round_volume.side_effect = lambda m, v: round(v, 8)
            exchange.get_current_price.return_value = 1000.0
            exchange.get_orderbook.return_value = {"orderbook_units": [{"ask_price": 1000.0, "bid_price": 999.0}]}

            ctx = MagicMock()
            ctx.logger = logging.getLogger("test")
            ctx.order_journal = journal
            ctx.risk_manager = DailyRiskManager(data_dir=tmpdir)
            ctx.risk_manager.get_risk_scale_factor = lambda: 1.0
            ctx.risk_manager.realized_pnl_krw = 0.0
            ctx.order_executor = MagicMock()
            ctx.order_executor.submit.return_value = {"uuid": "buy-beta-1"}
            ctx.risk_off_loss_reentry_guard = None
            ctx.ws_client = None
            ctx.cooldown_manager = CooldownManager(data_dir=tmpdir)
            ctx.risk_guard = MagicMock()
            ctx.risk_guard.dynamic_slots_enabled = True
            ctx.risk_guard.max_total_exposure_pct = 0.90
            ctx.risk_guard.validate_buy.return_value = (True, "")

            bp = MagicMock()
            bp.exchange_name = "upbit"
            bp.block_unresolved_market = False
            bp.enforce_pre_buy_safety_gates = False
            bp.block_duplicate_position = False
            bp.block_alt_on_btc_crash = False
            bp.use_slot_based_budget = True
            bp.use_entry_price_guard = True
            bp.max_total_exposure_pct = 0.90
            bp.enforce_night_cap = False
            bp.check_risk_guard = False
            bp.render_buy_chart = False
            bp.send_buy_alert = None

            cfg = MagicMock()
            cfg.min_order_krw = 5000.0
            cfg.profile = MagicMock()
            cfg.profile.exchange_key = "upbit"
            cfg.exit_profile = MagicMock()
            cfg.entry_profile = MagicMock()
            cfg.buy_profile = bp
            cfg.analyzer_factory = lambda: MagicMock()

            engine = TradingCycleEngine(config=cfg, context=ctx)
            # 스윙 4H EMA20 지지 가드 통과를 위해 alt_4h 최신가 상단 가격으로 설정
            test_price = float(alt_4h[0]["trade_price"]) * 1.05
            exchange.get_current_price.return_value = test_price
            exchange.get_orderbook.return_value = {"orderbook_units": [{"ask_price": test_price, "bid_price": test_price - 1.0}]}
            inputs = MarketBuyInputs(
                exchange=exchange,
                market="KRW-NEWALT",
                korean_name="신규알트",
                candidate_type="SWING",
                momentum_phase="EARLY",
                entry_price=test_price,
                target_price=test_price * 1.12,
                stop_loss=test_price * 0.955,
                alloc_pct=0.30,
                reason="스윙 베타 캡",
                use_recovery_rebound=False,
                selected_entry={"alpha_score": 72, "strategy_snapshot": {}},
                coin_available=0.0,
                coin_value=0.0,
                krw_available=400_000.0,
                current_price=test_price,
                orderbook={"orderbook_units": [{"ask_price": test_price, "bid_price": test_price - 1.0}]},
                candles_5m=[],
                is_bot_paused=False,
                is_kill_switch=False,
                is_entry_ready=True,
                is_btc_crashing=False,
                btc_status_msg="",
                current_total_equity=1_000_000.0,
                held_markets=["KRW-HIGHBETA"],
                dyn_max_positions=4,
                dyn_max_pos_pct=0.30,
                now_str="2026-12-22 12:00:00",
                audit_decision=MagicMock(),
                strategy_mode="SWING",
                btc_regime="NORMAL",
                candles_4h=alt_4h,
                btc_candles_4h=btc_4h,
                portfolio_beta_state=port_beta,
            )
            with patch("order_safety.pre_buy_gate.evaluate_pre_buy_submit_gate", return_value=(True, "", "", {})), \
                 patch("trading_runtime.evaluate_buy_orderbook_impact", return_value=(True, "", {})), \
                 patch("trading_runtime.is_night_session", return_value=False), \
                 patch.dict(os.environ, {"PORTFOLIO_MAX_BTC_BETA": "1.35"}, clear=False):
                engine.process_buy_execution(inputs)

            self.assertTrue(ctx.order_executor.submit.called)
            submitted_krw = ctx.order_executor.submit.call_args.kwargs["volume"] * test_price
            self.assertAlmostEqual(submitted_krw, 75_000.0, delta=1000.0)

    def test_us_volatility_session_and_swing_entry_style(self):
        self.assertTrue(is_us_volatility_session(datetime.datetime(2026, 12, 22, 18, 0, tzinfo=KST)))
        self.assertTrue(is_us_volatility_session(datetime.datetime(2026, 12, 23, 5, 59, tzinfo=KST)))
        self.assertFalse(is_us_volatility_session(datetime.datetime(2026, 12, 22, 12, 0, tzinfo=KST)))
        # 기존 is_night_session 계약 보존
        self.assertTrue(is_night_session(datetime.datetime(2026, 12, 23, 3, 0, tzinfo=KST)))
        self.assertFalse(is_night_session(datetime.datetime(2026, 12, 22, 19, 0, tzinfo=KST)))

        # 눌림목 지지 vs 돌파 추격
        self.assertEqual(classify_swing_entry_style(0.6, 0.55, 0.010), "PULLBACK_SUPPORT")
        self.assertEqual(classify_swing_entry_style(1.8, 0.72, 0.004), "BREAKOUT_CHASE")

    def test_orchestrator_breadth_escalation_with_hysteresis(self):
        orch = TradingOrchestrator(logging.getLogger("test_orch"))
        # 직전 사이클 티커 캐시에 전면 약세(BROAD_WEAKNESS) 주입
        orch._last_screener_ticker_seed = {
            "KRW-BTC": {"market": "KRW-BTC", "signed_change_rate": -0.005, "acc_trade_price_24h": 5e11},
            **{
                f"KRW-W{i}": {"market": f"KRW-W{i}", "signed_change_rate": -0.03, "acc_trade_price_24h": 4e10}
                for i in range(10)
            },
        }
        exchange = MagicMock()
        exchange.exchange_name = "upbit"
        exchange.get_candles.return_value = [{"trade_price": 100.0, "low_price": 99.9} for _ in range(30)]
        with patch("trading_orchestrator.MarketIntelligenceService") as mock_mi:
            mock_mi.get_instance.return_value.get_latest_intelligence.return_value = None
            is_crash, regime, reason = orch.classify_market_regime(
                exchange, interval_minutes=5, crash_threshold_pct=0.015
            )
        self.assertFalse(is_crash)
        self.assertEqual(regime, "RISK_OFF")
        self.assertIn("Breadth:", reason)
        self.assertEqual(orch.last_market_breadth["breadth_regime"], "BROAD_WEAKNESS")


if __name__ == "__main__":
    unittest.main()
