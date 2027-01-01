"""거래 메모리 비동기 AI 사후 복기 및 레짐·전략별 교훈 선별 주입 테스트."""

from __future__ import annotations

import json
import tempfile
import threading
import types
import unittest
from typing import Any

from db_manager import get_db_manager, get_exchange_db_path
from trade_lesson_reviewer import (
    DEFAULT_PROVIDER_ORDER,
    DEFAULT_REVIEW_ENABLED,
    TradeLessonReviewer,
    build_review_prompt,
    build_sanitized_review_payload,
    validate_review_output,
)
from trade_memory import MAX_FEEDBACK_CONTEXT_CHARS, TradeMemoryManager


class _FakeProvider:
    """결정론적 테스트용 가짜 LLM Provider."""

    def __init__(self, *, available: bool = True, result: Any = None, exc: Exception | None = None):
        self._available = available
        self._result = result
        self._exc = exc
        self.calls: list[dict] = []

    def is_available(self) -> bool:
        return self._available

    def complete_json(self, prompt: str, **kwargs):
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        if self._exc is not None:
            raise self._exc
        return self._result


class _FakeResult:
    def __init__(self, *, success: bool, value=None, model: str = "gemini-3.5-flash-lite", error_kind: str = ""):
        self.success = success
        self.value = value
        self.model = model
        self.error_kind = error_kind


class TestTradeLessonReviewer(unittest.TestCase):
    def test_defaults_match_policy(self):
        self.assertTrue(DEFAULT_REVIEW_ENABLED)
        self.assertEqual(DEFAULT_PROVIDER_ORDER, ("gemini", "groq"))

    def test_sanitized_payload_excludes_sensitive_and_absolute_fields(self):
        record = {
            "market": "KRW-XRP",
            "is_win": False,
            "pnl_pct": -1.8,
            "pnl_krw": -123456,
            "fee": 500,
            "filled_volume": 100.5,
            "trade_id": "fill-secret-uuid-9999",
            "position_id": "pos-secret-1111",
            "api_key": "SUPER_SECRET_KEY",
            "entry_price": 1000.0,
            "target_price": 1040.0,
            "stop_loss": 980.0,
            "slippage": 0.0012,
            "entry_btc_regime": "RISK_OFF",
            "exit_btc_regime": "RISK_OFF",
            "strategy_mode": "SCALP",
            "candidate_type": "MOMENTUM_BREAKOUT",
            "policy_mode": "STANDARD",
            "alpha_score": 74,
            "entry_reason": "돌파 진입\n테스트",
            "indicators": {
                "rsi": 68.2,
                "pct_b": 0.78,
                "volume_ratio": 1.4,
                "secret_token": "DO_NOT_LEAK",
            },
        }
        payload = build_sanitized_review_payload(record)
        prompt = build_review_prompt(payload)

        for secret in ("SUPER_SECRET_KEY", "fill-secret-uuid-9999", "pos-secret-1111", "DO_NOT_LEAK", "-123456"):
            self.assertNotIn(secret, prompt)
        self.assertEqual(payload["target_pct"], 4.0)
        self.assertEqual(payload["stop_loss_pct"], -2.0)
        self.assertEqual(payload["planned_rr_ratio"], 2.0)
        self.assertEqual(payload["slippage_bps"], 12.0)
        self.assertEqual(payload["indicators"], {"rsi": 68.2, "pct_b": 0.78, "volume_ratio": 1.4})

    def test_validate_review_output_strict_and_truncates(self):
        self.assertIsNone(validate_review_output({"root_cause_tag": "INVALID", "lesson_summary": "a", "actionable_rule": "b", "confidence": "HIGH"}))
        self.assertIsNone(validate_review_output({"root_cause_tag": "OTHER", "lesson_summary": "", "actionable_rule": "b", "confidence": "HIGH"}))
        self.assertIsNone(validate_review_output({"root_cause_tag": "OTHER", "lesson_summary": "a", "actionable_rule": "b", "confidence": "MAYBE"}))

        ok = validate_review_output(
            {
                "root_cause_tag": "overextended_entry",
                "lesson_summary": "과열\n" + ("가" * 200),
                "actionable_rule": "규칙 " + ("나" * 150),
                "confidence": "high",
            }
        )
        self.assertIsNotNone(ok)
        self.assertEqual(ok["root_cause_tag"], "OVEREXTENDED_ENTRY")
        self.assertEqual(ok["confidence"], "HIGH")
        self.assertNotIn("\n", ok["lesson_summary"])
        self.assertLessEqual(len(ok["lesson_summary"]), 160)
        self.assertLessEqual(len(ok["actionable_rule"]), 100)

    def test_gemini_primary_then_groq_fallback_and_fail_open(self):
        sample_trade = {"trade_id": "t-1", "market": "KRW-SOL", "is_win": False, "pnl_pct": -1.5}
        good_value = {
            "root_cause_tag": "WEAK_VOLUME_SUPPORT",
            "lesson_summary": "거래량 둔화로 돌파 실패.",
            "actionable_rule": "거래량 1.5배 미만 돌파는 보류.",
            "confidence": "HIGH",
        }

        # 1) gemini 성공 시 groq 미호출
        local_ok = _FakeProvider(result=_FakeResult(success=True, value=good_value, model="gemini-3.5-flash-lite"))
        groq_unused = _FakeProvider(result=_FakeResult(success=True, value=good_value, model="openai/gpt-oss-120b"))
        reviewer = TradeLessonReviewer(
            enabled=True,
            provider_order=("gemini", "groq"),
            local_provider=local_ok,
            groq_provider=groq_unused,
        )
        res = reviewer.review_sync(sample_trade)
        self.assertEqual(res["lesson_source"], "gemini")
        self.assertEqual(res["lesson_review"]["root_cause_tag"], "WEAK_VOLUME_SUPPORT")
        self.assertEqual(len(local_ok.calls), 1)
        self.assertEqual(len(groq_unused.calls), 0)
        self.assertEqual(local_ok.calls[0]["kwargs"]["task"], "trade_review")

        # 2) gemini 실패 시 groq 폴백
        local_fail = _FakeProvider(result=_FakeResult(success=False, error_kind="TIMEOUT"))
        groq_ok = _FakeProvider(result=_FakeResult(success=True, value=good_value, model="openai/gpt-oss-120b"))
        reviewer_fb = TradeLessonReviewer(
            enabled=True,
            provider_order=("gemini", "groq"),
            local_provider=local_fail,
            groq_provider=groq_ok,
        )
        res_fb = reviewer_fb.review_sync(sample_trade)
        self.assertEqual(res_fb["lesson_source"], "groq")
        self.assertEqual(res_fb["lesson_review"]["model"], "openai/gpt-oss-120b")
        self.assertEqual(len(groq_ok.calls), 1)

        # 3) 모두 실패(예외 포함) 시 None 반환 (Fail-Open)
        local_exc = _FakeProvider(exc=RuntimeError("gemini down"))
        groq_bad = _FakeProvider(result=_FakeResult(success=True, value={"bad": "schema"}))
        reviewer_none = TradeLessonReviewer(
            enabled=True,
            provider_order=("gemini", "groq"),
            local_provider=local_exc,
            groq_provider=groq_bad,
        )
        self.assertIsNone(reviewer_none.review_sync(sample_trade))


class TestTradeMemoryAIReviewIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_async_review_updates_json_and_sqlite_without_blocking(self):
        done = threading.Event()
        good_value = {
            "root_cause_tag": "OVEREXTENDED_ENTRY",
            "lesson_summary": "RISK_OFF 과열 진입으로 -1.8% 손절.",
            "actionable_rule": "RISK_OFF에서는 %B 0.70 이하 대기.",
            "confidence": "HIGH",
        }
        local = _FakeProvider(result=_FakeResult(success=True, value=good_value, model="gemini-3.5-flash-lite"))
        reviewer = TradeLessonReviewer(
            enabled=True,
            provider_order=("gemini", "groq"),
            local_provider=local,
            groq_provider=_FakeProvider(available=False),
        )
        tm = TradeMemoryManager(
            data_dir=self.data_dir,
            exchange_scope="upbit",
            lesson_reviewer=reviewer,
        )
        orig_apply = tm.apply_lesson_review

        def _wrapped_apply(tid, fields):
            ok = orig_apply(tid, fields)
            done.set()
            return ok

        reviewer.on_review_complete = _wrapped_apply

        tm.record_completed_trade(
            market="KRW-XRP",
            side="STOP_LOSS",
            entry_price=1000.0,
            exit_price=982.0,
            pnl_pct=-1.8,
            pnl_krw=-1800.0,
            reason="STOP_LOSS",
            timestamp="2026-12-21T23:30:00+09:00",
            trade_id="fill-test-async-1",
            exchange="upbit",
            btc_regime="RISK_OFF",
            strategy_mode="SCALP",
        )

        self.assertTrue(done.wait(timeout=3.0), "비동기 사후 복기가 제한 시간 내 완료되지 않았습니다.")
        reviewer.stop()

        # JSON 메모리 반영 확인
        recent = tm.get_recent_trades(limit=1)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["lesson_source"], "gemini")
        self.assertEqual(recent[0]["lesson"], good_value["lesson_summary"])
        self.assertEqual(recent[0]["lesson_review"]["root_cause_tag"], "OVEREXTENDED_ENTRY")

        # SQLite raw_data 반영 확인
        db = get_db_manager(get_exchange_db_path(self.data_dir))
        rows = db.get_trades(exchange="upbit", limit=5)
        self.assertEqual(len(rows), 1)
        raw = json.loads(rows[0]["raw_data"])
        self.assertEqual(raw["lesson_source"], "gemini")
        self.assertEqual(raw["lesson_review"]["root_cause_tag"], "OVEREXTENDED_ENTRY")

    def test_reviewer_error_does_not_break_record_completed_trade(self):
        broken_reviewer = types.SimpleNamespace(
            enqueue=lambda _item: (_ for _ in ()).throw(RuntimeError("queue broken")),
            on_review_complete=None,
        )
        tm = TradeMemoryManager(
            data_dir=self.data_dir,
            exchange_scope="upbit",
            lesson_reviewer=broken_reviewer,
        )
        tm.record_completed_trade(
            market="KRW-BTC",
            side="TAKE_PROFIT",
            entry_price=100000.0,
            exit_price=103000.0,
            pnl_pct=3.0,
            pnl_krw=3000.0,
            reason="TAKE_PROFIT",
            timestamp="2026-12-21T23:31:00+09:00",
            trade_id="fill-test-safe-1",
            exchange="upbit",
        )
        recent = tm.get_recent_trades(limit=1)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["lesson_source"], "template")

    def test_apply_lesson_review_updates_sqlite_even_outside_json_window(self):
        tm = TradeMemoryManager(data_dir=self.data_dir, exchange_scope="upbit", enable_ai_review=False)
        for i in range(52):
            tm.record_completed_trade(
                market="KRW-ETH",
                side="STOP_LOSS",
                entry_price=1000.0,
                exit_price=990.0,
                pnl_pct=-1.0,
                pnl_krw=-1000.0,
                reason="STOP_LOSS",
                timestamp=f"2026-12-21T20:{i:02d}:00+09:00",
                trade_id=f"fill-old-{i}",
                exchange="upbit",
            )
        updated = tm.apply_lesson_review(
            "fill-old-0",
            {
                "lesson": "오래된 거래 복기 반영.",
                "lesson_source": "groq",
                "lesson_review": {
                    "root_cause_tag": "TIME_STOP_STALL",
                    "actionable_rule": "횡보 시 조기 정리.",
                    "confidence": "MEDIUM",
                },
            },
        )
        self.assertTrue(updated)
        db = get_db_manager(get_exchange_db_path(self.data_dir))
        with db._get_connection() as conn:
            row = conn.execute(
                "SELECT raw_data FROM trade_memory WHERE exchange = ? AND trade_id = ?",
                ("upbit", "fill-old-0"),
            ).fetchone()
        self.assertIsNotNone(row)
        raw = json.loads(row["raw_data"])
        self.assertEqual(raw["lesson_source"], "groq")
        self.assertEqual(raw["lesson_review"]["root_cause_tag"], "TIME_STOP_STALL")

    def test_contextual_feedback_selection_diversity_header_and_cap(self):
        tm = TradeMemoryManager(data_dir=self.data_dir, exchange_scope="upbit", enable_ai_review=False)

        def _add(tid, market, is_win, regime, mode, ctype, tag, lesson, rule, source="gemini"):
            tm.record_completed_trade(
                market=market,
                side="TAKE_PROFIT" if is_win else "STOP_LOSS",
                entry_price=1000.0,
                exit_price=1030.0 if is_win else 980.0,
                pnl_pct=3.0 if is_win else -2.0,
                pnl_krw=3000.0 if is_win else -2000.0,
                reason="TAKE_PROFIT" if is_win else "STOP_LOSS",
                timestamp="2026-12-21T22:00:00+09:00",
                trade_id=tid,
                exchange="upbit",
                btc_regime=regime,
                strategy_mode=mode,
                candidate_type=ctype,
            )
            if source != "template":
                tm.apply_lesson_review(
                    tid,
                    {
                        "lesson": lesson,
                        "lesson_source": source,
                        "lesson_review": {
                            "root_cause_tag": tag,
                            "actionable_rule": rule,
                            "confidence": "HIGH",
                        },
                    },
                )

        # 동일 태그 손절 2건 + 다른 태그 손절 1건 (RISK_OFF / SCALP)
        _add("t1", "KRW-XRP", False, "RISK_OFF", "SCALP", "PULLBACK", "OVEREXTENDED_ENTRY", "과열 손절 A" * 6, "규칙 A" * 6)
        _add("t2", "KRW-ADA", False, "RISK_OFF", "SCALP", "PULLBACK", "OVEREXTENDED_ENTRY", "과열 손절 B" * 6, "규칙 B" * 6)
        _add("t3", "KRW-SOL", False, "RISK_OFF", "SCALP", "PULLBACK", "WEAK_VOLUME_SUPPORT", "거래량 부족 손절" * 4, "거래량 확인" * 4)
        # 다른 레짐 승리 1건 + 매칭 레짐 승리 2건
        _add("t4", "KRW-BTC", True, "BULL_TREND", "SWING", "CONFIRMED", "CLEAN_TREND_FOLLOW", "강세장 스윙 익절", "추세 추종")
        _add("t5", "KRW-DOGE", True, "RISK_OFF", "SCALP", "SHAKEOUT_SWEEP", "SOLID_SUPPORT_BOUNCE", "지지 반등 익절" * 4, "분할익절 유지" * 4)
        _add("t6", "KRW-AVAX", True, "RISK_OFF", "SCALP", "PULLBACK", "DISCIPLINED_TP", "원칙 분할익절" * 3, "목표가 준수" * 3)

        # 인자 없는 하위 호환 호출
        legacy_ctx = tm.get_feedback_context()
        self.assertIn("최근 매매 학습 피드백", legacy_ctx)
        self.assertLessEqual(len(legacy_ctx), MAX_FEEDBACK_CONTEXT_CHARS)

        # 조건부 선별 호출
        ctx = tm.get_feedback_context(
            btc_regime="RISK_OFF",
            strategy_mode="SCALP",
            candidate_type="PULLBACK",
            market="KRW-SOL",
        )
        self.assertIn("기준: RISK_OFF / SCALP", ctx)
        self.assertIn("RISK_OFF 최근 5건 승률 40.0%", ctx)
        self.assertIn("WEAK_VOLUME_SUPPORT", ctx)
        self.assertIn("OVEREXTENDED_ENTRY", ctx)
        self.assertIn("SOLID_SUPPORT_BOUNCE", ctx)
        self.assertIn("DISCIPLINED_TP", ctx)
        self.assertNotIn("CLEAN_TREND_FOLLOW", ctx)
        self.assertLessEqual(len(ctx), MAX_FEEDBACK_CONTEXT_CHARS)

    def test_bot_controller_recent_trades_exposes_review_fields(self):
        from unittest.mock import MagicMock, patch

        from bot_controller import BotController

        fake_tm = MagicMock()
        fake_tm.get_recent_trades.return_value = [
            {
                "trade_id": "fill-bc-1",
                "market": "KRW-XRP",
                "side": "STOP_LOSS",
                "pnl_krw": -1800.0,
                "pnl_pct": -1.8,
                "timestamp": "2026-12-21T23:30:00+09:00",
                "lesson": "과열 진입으로 손절 발생.",
                "lesson_source": "gemini",
                "lesson_review": {
                    "root_cause_tag": "OVEREXTENDED_ENTRY",
                    "actionable_rule": "%B 0.70 이하 대기.",
                    "confidence": "HIGH",
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "reviewed_at": "2026-12-21T23:30:05+09:00",
                },
            },
            {
                "trade_id": "fill-bc-2",
                "market": "KRW-BTC",
                "side": "TAKE_PROFIT",
                "pnl_krw": 2500.0,
                "pnl_pct": 2.5,
                "timestamp": "2026-12-21T23:20:00+09:00",
            },
        ]
        fake_tm.get_position_level_stats.return_value = {}
        fake_exchange = MagicMock()
        fake_exchange.get_korean_name.side_effect = lambda m: {"KRW-XRP": "리플", "KRW-BTC": "비트코인"}.get(m, m)
        fake_exchange.get_balances.return_value = {"KRW": {"balance": 100000.0, "locked": 0.0}}
        fake_exchange.get_open_orders.return_value = []
        fake_exchange_factory = MagicMock(return_value=fake_exchange)
        fake_journal = MagicMock()
        fake_journal.get_recent_orders.return_value = []
        fake_journal.get_reconciliation_state.return_value = {"state": "READY"}
        fake_risk = MagicMock()
        fake_risk.daily_start_equity = 100000.0
        fake_risk.total_trades_today = 0
        fake_risk.win_trades_today = 0
        fake_risk.daily_pnl_krw = 0.0
        fake_risk.daily_realized_pnl_krw = 0.0
        fake_risk.realized_pnl_krw = 0.0
        fake_risk.consecutive_losses = 0
        fake_risk.is_kill_switch_active = False

        ctrl = BotController(
            exchange_factory=fake_exchange_factory,
            order_executor=MagicMock(),
            order_journal=fake_journal,
            risk_manager=fake_risk,
            trailing_tracker=MagicMock(),
            trade_memory=fake_tm,
            telegram=MagicMock(),
            get_is_paused=lambda: False,
            set_is_paused=lambda _v: None,
        )
        with patch("bot_controller.get_fear_and_greed_index", return_value={"value": 50, "classification": "Neutral"}):
            status = ctrl.get_dashboard_data()
        trades = status["recent_trades"]
        self.assertEqual(len(trades), 2)
        self.assertEqual(trades[0]["lesson_source"], "gemini")
        self.assertEqual(trades[0]["root_cause_tag"], "OVEREXTENDED_ENTRY")
        self.assertEqual(trades[0]["lesson"], "과열 진입으로 손절 발생.")
        self.assertEqual(trades[0]["actionable_rule"], "%B 0.70 이하 대기.")
        self.assertEqual(trades[1]["lesson_source"], "template")
        self.assertEqual(trades[1]["root_cause_tag"], "")


if __name__ == "__main__":
    unittest.main()
