"""Phase 3(AI 레드팀 피처 보강·보유 평가/러너 실연동·자가학습 폐루프) 단위·통합 테스트."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from base_websocket import BasePublicWebSocketClient
from buy_consensus_shadow import (
    format_shadow_summary_markdown,
    generate_shadow_daily_summary,
    load_realized_trades_by_consensus_id,
    summarize_shadow_records,
)
from db_manager import DatabaseManager
from gemini_analyzer import ENTRY_JSON_SCHEMA, GeminiAnalyzer
from order_safety import CooldownManager, OrderFillProcessor, OrderJournal, OrderStatus
from risk_manager import DailyRiskManager, TrailingStopTracker
from trade_memory import MAX_FEEDBACK_CONTEXT_CHARS, TradeMemoryManager
from trading_runtime import (
    ExchangeCycleProfile,
    ExchangeEntryProfile,
    ExchangeExitProfile,
    MarketBuyInputs,
    MarketEntryInputs,
    MarketExitInputs,
    TradingCycleEngine,
    TradingRuntimeConfig,
    TradingRuntimeContext,
    _load_external_macro_event_context,
)


def _make_candles(count: int, *, step_sec: int, base_price: float = 1000.0, slope: float = 1.0) -> list[dict]:
    """최신순(index 0 = 최신) 합성 캔들 리스트 생성."""
    now_bucket = int(time.time() // step_sec) * step_sec
    rows = []
    for i in range(count):
        ts = now_bucket - i * step_sec
        price = base_price + (count - i) * slope
        rows.append({
            "candle_date_time_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)),
            "timestamp": ts * 1000,
            "opening_price": price * 0.995,
            "high_price": price * 1.01,
            "low_price": price * 0.99,
            "trade_price": price,
            "candle_acc_trade_volume": 1000.0 + i * 10.0,
            "candle_acc_trade_price": (1000.0 + i * 10.0) * price,
        })
    return rows


class _DummyWS(BasePublicWebSocketClient):
    def _build_subscribe_payload(self, markets):
        return []

    def _on_message(self, ws, message):
        pass


class _DummyProvider:
    name = "gemini"
    exchange = "upbit"
    is_entry_fail_closed = True

    def __init__(self, json_response):
        self.json_response = json_response
        self.last_prompt = ""
        self.last_schema = None

    def models_for(self, purpose: str, for_emergency_exit: bool = False):
        return ["gemini-3.5-flash-lite"]

    def complete_json(self, prompt, models, schema, *, context, timeout, max_tokens, schema_name="res", strict=True):
        self.last_prompt = prompt
        self.last_schema = schema
        return SimpleNamespace(value=self.json_response, model=models[0], error_kind="", status_code=200, error_code="")

    def complete_text(self, prompt, models, *, context, timeout, max_tokens):
        return SimpleNamespace(value="ok", model=models[0], error_kind="", status_code=200, error_code="")


class Phase3AiAndClosedLoopTests(unittest.TestCase):
    def test_ws_real_trade_flow_ring_buffer_5m_15m(self):
        ws = _DummyWS()
        now = 1_700_000_000.0
        # 최근 5분 내 매수 3억, 매도 1억 -> CVD +2억, 체결강도 300%
        ws.record_trade_flow("KRW-BTC", True, 300_000_000.0, ts=now - 60)
        ws.record_trade_flow("KRW-BTC", False, 100_000_000.0, ts=now - 30)
        # 10분 전 매도 2억 -> 15분 누적 매수 3억 / 매도 3억 -> CVD 0, 체결강도 100%
        ws.record_trade_flow("KRW-BTC", False, 200_000_000.0, ts=now - 600)
        # 20분 전 데이터는 15분 창 밖이라 제외
        ws.record_trade_flow("KRW-BTC", True, 999_000_000.0, ts=now - 1200)

        flow = ws.get_real_trade_flow("KRW-BTC", now_ts=now)
        self.assertTrue(flow["is_live_ws"])
        self.assertAlmostEqual(flow["cvd_5m_krw"], 200_000_000.0, places=1)
        self.assertAlmostEqual(flow["trade_power_5m_pct"], 300.0, places=1)
        self.assertAlmostEqual(flow["cvd_15m_krw"], 0.0, places=1)
        self.assertAlmostEqual(flow["trade_power_15m_pct"], 100.0, places=1)

        empty = ws.get_real_trade_flow("KRW-ETH", now_ts=now)
        self.assertFalse(empty["is_live_ws"])

    def test_analyze_orderbook_detects_spoofing_warning(self):
        units = []
        for idx in range(15):
            if idx < 3:
                # 근접 1~3호가는 매도 우위(약세)
                units.append({"bid_price": 1000 - idx, "bid_size": 10.0, "ask_price": 1001 + idx, "ask_size": 30.0})
            elif idx >= 9:
                # 원거리 10~15호가에 대량 허매수벽 집중
                units.append({"bid_price": 1000 - idx, "bid_size": 200.0, "ask_price": 1001 + idx, "ask_size": 5.0})
            else:
                units.append({"bid_price": 1000 - idx, "bid_size": 15.0, "ask_price": 1001 + idx, "ask_size": 15.0})
        ob = {"orderbook_units": units, "total_bid_size": 1320.0, "total_ask_size": 210.0}
        res = GeminiAnalyzer.analyze_orderbook(ob)
        self.assertTrue(res["spoofing_warning"])
        self.assertLess(res["near_bid_ask_ratio"], 0.85)
        self.assertGreaterEqual(res["far_bid_share"], 0.65)

    def test_entry_schema_and_analyze_prompt_enrichments(self):
        props = ENTRY_JSON_SCHEMA.get("properties", {})
        self.assertIn("CONFIDENCE", props)
        self.assertIn("RED_FLAGS", props)

        provider = _DummyProvider({
            "ACTION": "BUY",
            "ENTRY_PRICE": 1050.0,
            "TARGET_PRICE": 1150.0,
            "STOP_LOSS": 990.0,
            "REASON": "4H 지지 및 수급 양호",
            "ALPHA_SCORE": 74,
            "CONFIDENCE": 0.42,  # 하한 0.5로 클램핑 확인
            "RED_FLAGS": ["상단 저항 근접", "김프 확대"],
        })
        analyzer = GeminiAnalyzer(api_key="dummy-key", provider=provider)
        c5 = _make_candles(40, step_sec=300, base_price=1050.0, slope=0.0)
        for idx, row in enumerate(c5):
            # 과열 가드(RSI<=72, %B<=0.88, 이격<=104.5%) 통과용 완만한 횡보·눌림 캔들
            wave = -4.0 if idx % 2 == 0 else 4.0
            p = 1050.0 + wave
            row["opening_price"] = p - 1.0
            row["trade_price"] = p
            row["high_price"] = p + 3.0
            row["low_price"] = p - 3.0
        c1 = _make_candles(60, step_sec=3600, base_price=980.0, slope=1.2)
        c4 = _make_candles(25, step_sec=14400, base_price=950.0, slope=3.0)
        result = analyzer.analyze(
            market="KRW-SOL",
            current_price=1050.0,
            candles=c5,
            krw_balance=500_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            candles_1h=c1,
            candles_4h=c4,
            orderbook={"orderbook_units": [{"bid_price": 1049, "bid_size": 100, "ask_price": 1050, "ask_size": 50}]},
            real_trade_flow={"is_live_ws": True, "cvd_5m_krw": 150_000_000.0, "cvd_15m_krw": 400_000_000.0, "trade_power_5m_pct": 180.0, "trade_power_15m_pct": 150.0, "sample_count_5m": 42},
            portfolio_context={"held_markets": ["KRW-BTC", "KRW-ETH"], "total_exposure_pct": 52.0, "effective_beta": 0.85, "max_beta": 1.35},
            macro_event_context={"kimchi_premium_pct": 5.4, "kimchi_label": "과열 (+5.40%)", "event_window_active": True, "next_event_desc": "미국 CPI (0.4h 후)"},
            candidate_type="SWING",
        )
        self.assertEqual(result["action"], "BUY")
        self.assertEqual(result["confidence"], 0.5)
        self.assertEqual(result["red_flags"], ["상단 저항 근접", "김프 확대"])
        self.assertIn("4H 최근 6봉", provider.last_prompt)
        self.assertIn("KRW-BTC", provider.last_prompt)
        self.assertIn("5.40%", provider.last_prompt)
        self.assertIn("미국 CPI", provider.last_prompt)
        self.assertIn("[WS 실체결]", provider.last_prompt)

    def test_evaluate_holding_position_uses_1h_4h_and_context(self):
        provider = _DummyProvider({
            "ACTION": "RUNNER_HOLD",
            "REASON": "1H/4H 추세 견조",
            "ADJUSTED_TARGET_PRICE": 1300.0,
            "ADJUSTED_STOP_LOSS": 1020.0,
            "CONFIDENCE": 82,
        })
        analyzer = GeminiAnalyzer(api_key="dummy-key", provider=provider)
        if hasattr(analyzer, "_holding_eval_cache"):
            analyzer._holding_eval_cache.clear()
        c5 = _make_candles(30, step_sec=300, base_price=1050.0, slope=1.0)
        c1 = _make_candles(60, step_sec=3600, base_price=980.0, slope=1.5)
        c4 = _make_candles(25, step_sec=14400, base_price=920.0, slope=4.0)
        with (
            patch.object(analyzer, "_get_groq_provider", return_value=None),
            patch.object(analyzer, "analyze_1h_trend", wraps=analyzer.analyze_1h_trend) as spy_1h,
        ):
            res = analyzer.evaluate_holding_position(
                market="KRW-SOL",
                current_price=1090.0,
                avg_buy_price=1000.0,
                candles=c5,
                candles_1h=c1,
                candles_4h=c4,
                hold_duration_sec=7200.0,
                btc_context="BULL_TREND",
                strategy_mode="SWING",
                entry_reason="4H 눌림 돌파",
                peak_price=1120.0,
                partial_tp_stage=1,
                real_trade_flow={"is_live_ws": True, "cvd_5m_krw": 80_000_000.0, "cvd_15m_krw": 200_000_000.0, "trade_power_5m_pct": 140.0, "trade_power_15m_pct": 130.0, "sample_count_5m": 25},
            )
            spy_1h.assert_called_once()
        if hasattr(analyzer, "_holding_eval_cache"):
            analyzer._holding_eval_cache.clear()
        self.assertEqual(res["action"], "RUNNER_HOLD")
        self.assertIn("SWING", provider.last_prompt)
        self.assertIn("4H 눌림 돌파", provider.last_prompt)
        self.assertIn("4H 최근 6봉", provider.last_prompt)
        self.assertIn("분할익절 단계: 1차 완료", provider.last_prompt)

    def test_runner_mode_widens_trailing_and_raises_tp2(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit", start_profit_pct=0.03, trailing_drop_pct=0.04)
            tracker.set_strategy_mode("KRW-XRP", "SWING")
            tracker.mark_partial_take_profit_filled("KRW-XRP", 1, 0.3)
            tracker.update_dynamic_exit("KRW-XRP", target_price=1250.0, stop_loss=1010.0, runner_mode=True)

            # 고점 1100 (+10%), 기본 스윙 알트 TP2(15%) 미만, 동적 목표가(1250, +25%) 설정됨
            tracker.check_position("KRW-XRP", 1100.0, 1000.0)
            # 일반 스윙 드롭폭(4.0%)이라면 -4.5% 하락(1050.5)에 청산되지만, 러너(1.25배=5.0%)에서는 유지되어야 함
            action_hold, *_ = tracker.check_position("KRW-XRP", 1050.5, 1000.0)
            self.assertEqual(action_hold, "NONE")
            # -5.5% 하락(1039.5)에는 트레일링 청산 발동
            action_stop, *_ = tracker.check_position("KRW-XRP", 1039.5, 1000.0)
            self.assertEqual(action_stop, "TRAILING_STOP")
            # 동적 목표가(1250) 전인 1180(+18%)에서는 TP2 조기 발동하지 않음
            tracker2 = TrailingStopTracker(data_dir=tmpdir, exchange="upbit", start_profit_pct=0.03, trailing_drop_pct=0.04)
            action_tp2_hold, *_ = tracker2.check_position("KRW-XRP", 1180.0, 1000.0)
            self.assertNotEqual(action_tp2_hold, "PARTIAL_TP_2")
            action_tp2_hit, *_ = tracker2.check_position("KRW-XRP", 1255.0, 1000.0)
            self.assertEqual(action_tp2_hit, "PARTIAL_TP_2")

    def test_db_manager_persists_positions_extra_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "trading.db")
            db = DatabaseManager(db_path=db_path)
            db.save_position_state("upbit", {
                "peaks": {"KRW-SOL": 150000.0},
                "partial_tp_done": {"KRW-SOL": 1},
                "entry_times": {"KRW-SOL": 1700000000.0},
                "strategy_modes": {"KRW-SOL": "SWING"},
                "dynamic_stop_losses": {"KRW-SOL": 141000.0},
                "dynamic_targets": {"KRW-SOL": 180000.0},
                "runner_markets": ["KRW-SOL"],
                "position_risk_profiles": {"KRW-SOL": {"stop_dist_pct": 0.045, "tp1_pct": 0.09}},
            })
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT extra_json FROM positions WHERE exchange=? AND market=?",
                    ("upbit", "KRW-SOL"),
                ).fetchone()
            self.assertIsNotNone(row)
            extra = json.loads(row[0])
            self.assertEqual(extra["strategy_mode"], "SWING")
            self.assertEqual(extra["dynamic_stop_loss"], 141000.0)
            self.assertEqual(extra["dynamic_target"], 180000.0)
            self.assertTrue(extra["runner_mode"])
            self.assertEqual(extra["risk_profile"]["stop_dist_pct"], 0.045)

    def test_event_driven_holding_eval_gating(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            ctx = SimpleNamespace(trailing_tracker=tracker, logger=MagicMock())
            cfg = SimpleNamespace(
                profile=SimpleNamespace(exchange_key="upbit"),
                exit_profile=ExchangeExitProfile(),
                entry_profile=ExchangeEntryProfile(signal_exchange="upbit", recovery_db_exchange="upbit"),
                buy_profile=SimpleNamespace(exchange_name="upbit"),
                analyzer_factory=lambda: None,
                gemini_api_key="",
                min_order_krw=5000.0,
            )
            engine = TradingCycleEngine(cfg, ctx)
            engine._last_holding_eval_ts["KRW-SOL"] = time.time()

            with patch.dict(os.environ, {"UPBIT_EVENT_DRIVEN_HOLDING_EVAL_ENABLED": "true"}):
                # 조용한 중립 구간(+0.5%) -> 스킵
                run, reason = engine._should_run_holding_eval(
                    "KRW-SOL", current_price=1005.0, avg_buy_price=1000.0, peak_p=1008.0,
                    tp_stage=0, is_swing=False, candles_1h=None, candles_4h=None,
                )
                self.assertFalse(run)
                self.assertEqual(reason, "QUIET_MIDDLE_ZONE")

                # 1차 익절 완료 + 미러너 -> 즉시 트리거
                run_tp1, reason_tp1 = engine._should_run_holding_eval(
                    "KRW-SOL", current_price=1065.0, avg_buy_price=1000.0, peak_p=1070.0,
                    tp_stage=1, is_swing=False, candles_1h=None, candles_4h=None,
                )
                self.assertTrue(run_tp1)
                self.assertEqual(reason_tp1, "TP1_RUNNER_CHECK")

                # 수익권 고점 대비 되돌림 -> 트리거
                run_dd, reason_dd = engine._should_run_holding_eval(
                    "KRW-SOL", current_price=1035.0, avg_buy_price=1000.0, peak_p=1060.0,
                    tp_stage=0, is_swing=False, candles_1h=None, candles_4h=None,
                )
                self.assertTrue(run_dd)
                self.assertEqual(reason_dd, "PROFIT_DRAWDOWN")

                # 손실 심화(-3.0%) -> 트리거
                run_loss, reason_loss = engine._should_run_holding_eval(
                    "KRW-SOL", current_price=970.0, avg_buy_price=1000.0, peak_p=1000.0,
                    tp_stage=0, is_swing=False, candles_1h=None, candles_4h=None,
                )
                self.assertTrue(run_loss)
                self.assertEqual(reason_loss, "LOSS_THRESHOLD")

                # 60분 경과 하트비트 -> 트리거
                engine._last_holding_eval_ts["KRW-SOL"] = time.time() - 3605.0
                run_hb, reason_hb = engine._should_run_holding_eval(
                    "KRW-SOL", current_price=1005.0, avg_buy_price=1000.0, peak_p=1008.0,
                    tp_stage=0, is_swing=False, candles_1h=None, candles_4h=None,
                )
                self.assertTrue(run_hb)
                self.assertEqual(reason_hb, "HOURLY_HEARTBEAT")

    def test_fill_processor_propagates_consensus_id_and_bars_held_4h(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = OrderJournal(data_dir=tmpdir, exchange_scope="upbit")
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            memory = TradeMemoryManager(data_dir=tmpdir, exchange_scope="upbit", enable_ai_review=False)
            daily = DailyRiskManager(data_dir=tmpdir)
            cooldown = CooldownManager(data_dir=tmpdir)
            fp = OrderFillProcessor(
                order_journal=journal,
                risk_manager=daily,
                trade_memory=memory,
                trailing_tracker=tracker,
                cooldown_manager=cooldown,
                telegram=MagicMock(),
            )
            now_ts = time.time()
            # 확정 매수 주문 기록 (8시간 전, consensus_id 포함, 고유 position_id 사용)
            pos_id = "upbit:KRW-SOL:12345"
            buy_cid = journal.record_intent(
                "KRW-SOL", "bid", 1.0, 100_000.0, "limit",
                position_id=pos_id,
                entry_strategy_snapshot={
                    "strategy_mode": "SWING",
                    "entry_reason": "4H 돌파",
                    "consensus_id": "upbit:KRW-SOL:2026-12-22T01:00:00:1234",
                },
                exchange="upbit",
            )
            fp.process_order_fill(
                order_identifier=buy_cid,
                status=OrderStatus.FILLED,
                executed_volume=1.0,
                avg_price=100_000.0,
                fee=50.0,
                remaining_volume=0.0,
                rest_confirmed=True,
            )
            tracker.set_entry_time("KRW-SOL", now_ts - 8 * 3600)

            sell_cid = journal.record_intent(
                "KRW-SOL", "ask", 1.0, 110_000.0, "market",
                position_id=pos_id,
                exit_reason="TRAILING_STOP",
                avg_buy_price=100_000.0,
                exchange="upbit",
            )
            fp.process_order_fill(
                order_identifier=sell_cid,
                status=OrderStatus.FILLED,
                executed_volume=1.0,
                avg_price=110_000.0,
                fee=55.0,
                remaining_volume=0.0,
                rest_confirmed=True,
            )
            self.assertEqual(len(memory.trades), 1)
            trade = memory.trades[0]
            self.assertEqual(trade.get("consensus_id"), "upbit:KRW-SOL:2026-12-22T01:00:00:1234")
            self.assertGreaterEqual(int(trade.get("bars_held_4h", 0)), 1)

            # Shadow 실체결 조인 확인
            realized_map = load_realized_trades_by_consensus_id(os.path.join(tmpdir, "trading.db"))
            self.assertIn("upbit:KRW-SOL:2026-12-22T01:00:00:1234", realized_map)
            self.assertTrue(realized_map["upbit:KRW-SOL:2026-12-22T01:00:00:1234"]["is_win"])

    def test_trade_memory_independent_budgets_and_tag_summary(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mem = TradeMemoryManager(data_dir=tmpdir, exchange_scope="upbit", enable_ai_review=False)
            mem.trades = [
                {
                    "exchange": "upbit", "market": "KRW-XRP", "pnl_pct": -4.5, "is_win": False,
                    "entry_btc_regime": "RISK_OFF", "strategy_mode": "SWING",
                    "lesson": "가" * 300,
                    "lesson_review": {"root_cause_tag": "CHASE_TOP", "lesson_summary": "고점 추격 손절 " + "나" * 200},
                },
                {
                    "exchange": "upbit", "market": "KRW-ADA", "pnl_pct": -3.2, "is_win": False,
                    "entry_btc_regime": "RISK_OFF", "strategy_mode": "SWING",
                    "lesson": "다" * 300,
                    "lesson_review": {"root_cause_tag": "CHASE_TOP", "lesson_summary": "과열 추격 손절 " + "라" * 200},
                },
                {
                    "exchange": "upbit", "market": "KRW-SOL", "pnl_pct": 8.4, "is_win": True,
                    "entry_btc_regime": "RISK_OFF", "strategy_mode": "SWING",
                    "lesson": "지지 눌림 성공",
                    "lesson_review": {"root_cause_tag": "CLEAN_PULLBACK", "lesson_summary": "4H EMA20 지지 눌림 성공"},
                },
            ]
            mem._save_memory()
            # N=3 표본 부족: 개별 손절 규칙/자유 텍스트 주입 차단
            ctx_small = mem.get_feedback_context(btc_regime="RISK_OFF", strategy_mode="SWING")
            self.assertLessEqual(len(ctx_small), MAX_FEEDBACK_CONTEXT_CHARS)
            self.assertIn("표본 부족", ctx_small)
            self.assertNotIn("고점 추격 손절", ctx_small)

            # N=5 이상: JSON 통계 데이터 블록으로만 격리 주입
            mem.trades.extend([
                {
                    "exchange": "upbit", "market": "KRW-ETH", "pnl_pct": 4.2, "is_win": True,
                    "entry_btc_regime": "RISK_OFF", "strategy_mode": "SWING",
                    "lesson": "눌림 성공",
                    "lesson_review": {"root_cause_tag": "CLEAN_PULLBACK", "lesson_summary": "성공"},
                },
                {
                    "exchange": "upbit", "market": "KRW-AVAX", "pnl_pct": -2.1, "is_win": False,
                    "entry_btc_regime": "RISK_OFF", "strategy_mode": "SWING",
                    "lesson": "약세 이탈",
                    "lesson_review": {"root_cause_tag": "REGIME_MISMATCH", "lesson_summary": "이탈"},
                },
            ])
            mem._save_memory()
            ctx = mem.get_feedback_context(btc_regime="RISK_OFF", strategy_mode="SWING")
            self.assertLessEqual(len(ctx), MAX_FEEDBACK_CONTEXT_CHARS)
            self.assertIn("```json", ctx)
            self.assertIn('"CHASE_TOP": 2', ctx)
            self.assertNotIn("고점 추격 손절", ctx)

    def test_shadow_summary_with_realized_join_and_markdown(self):
        records = [
            {
                "consensus_id": "cid-1",
                "btc_regime": "NORMAL",
                "market": "KRW-SOL",
                "secondary": {"status": "SUCCESS", "verdict": "AGREE_BUY", "latency_ms": 500},
            },
            {
                "consensus_id": "cid-2",
                "btc_regime": "RISK_OFF",
                "market": "KRW-XRP",
                "secondary": {"status": "SUCCESS", "verdict": "VETO_HOLD", "latency_ms": 600},
            },
        ]
        realized = {
            "cid-1": {"pnl_pct": 5.0, "is_win": True},
            "cid-2": {"pnl_pct": -3.0, "is_win": False},
        }
        summary = summarize_shadow_records(records, realized_trades_by_consensus_id=realized)
        self.assertEqual(summary["groups"]["AGREE_BUY"]["realized_count"], 1)
        self.assertAlmostEqual(summary["groups"]["AGREE_BUY"]["realized_mean_pnl_pct"], 5.0)
        self.assertEqual(summary["groups"]["VETO_HOLD"]["realized_win_rate_pct"], 0.0)
        md = format_shadow_summary_markdown(summary)
        self.assertIn("AGREE_BUY", md)
        self.assertIn("VETO_HOLD", md)

        # 파일 부재 시 Fail-Open(None 반환)
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_sum = generate_shadow_daily_summary(
                os.path.join(tmpdir, "missing.jsonl"),
                db_path=os.path.join(tmpdir, "missing.db"),
                fetch_outcomes=False,
            )
            self.assertIsNone(empty_sum)


if __name__ == "__main__":
    unittest.main()
