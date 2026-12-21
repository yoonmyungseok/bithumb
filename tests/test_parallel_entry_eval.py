"""진입 후보 병행 평가 격리 테스트 및 실거래 회귀 검증."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from parallel_entry_eval.config import ParallelEvalConfig
from parallel_entry_eval.evaluator import (
    build_eval_prompt,
    evaluate_pending_candidates,
    validate_eval_response,
)
from parallel_entry_eval.outcomes import build_comparison_summary, compute_candidate_outcome
from parallel_entry_eval.selector import (
    read_strategy_decisions_readonly,
    select_candidates_and_controls,
)
from parallel_entry_eval.store import ParallelEvalStore, pt_date_for_timestamp


def _make_utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _make_5m_candle(ts: float, o: float, h: float, low: float, c: float) -> dict:
    return {
        "candle_date_time_utc": _make_utc_iso(ts),
        "opening_price": o,
        "high_price": h,
        "low_price": low,
        "trade_price": c,
        "candle_acc_trade_price": 1000000.0,
        "candle_acc_trade_volume": 100.0,
    }


def _valid_safety_state(**overrides) -> dict:
    state = {
        "base_safety_passed": True,
        "is_holding": False,
        "reentry_allowed": True,
        "ws_healthy": True,
        "is_entry_ready": True,
        "is_bot_paused": False,
        "is_kill_switch": False,
        "is_btc_crashing": False,
        "is_macro_shock": False,
        "provider_blocked": False,
    }
    state.update(overrides)
    return state


def _make_decision_row(
    *,
    market: str,
    decision_ts: float,
    bar_ts: float,
    alpha_score: int = 67,
    alpha_threshold: int = 70,
    local_allow_buy: bool = False,
    ai_budget_exhausted: bool = False,
    action: str = "HOLD",
    called_ai: bool = False,
    safety_state: dict | None = None,
    extra_candles_5m: list[dict] | None = None,
    block_reasons: list[str] | None = None,
) -> dict:
    candles = [_make_5m_candle(bar_ts, 100.0, 101.0, 99.5, 100.5)]
    if extra_candles_5m:
        candles.extend(extra_candles_5m)
    return {
        "id": 1,
        "decision_ts": decision_ts,
        "exchange": "upbit",
        "cycle_id": "20261221120000",
        "market": market,
        "action": action,
        "policy_mode": "STANDARD",
        "block_reasons": block_reasons if block_reasons is not None else ["알파 점수 근소 미달"],
        "payload": {
            "btc_regime": "NORMAL",
            "strategy_path": "STANDARD",
            "candidate_group_hint": "CONFIRMED",
            "alpha_score": alpha_score,
            "local_allow_buy": local_allow_buy,
            "ai_budget_exhausted": ai_budget_exhausted,
            "called_ai": called_ai,
            "momentum_phase": "CONFIRMED",
            "listing_maturity": "MATURE",
            "safety_state": _valid_safety_state() if safety_state is None else safety_state,
            "gating_checks": {"hard_gates_passed": True},
            "local_checklist": {
                "alpha_score": alpha_score,
                "alpha_threshold": alpha_threshold,
                "hard_gates": {"all_passed": True},
                "rsi_range": {"value": 52.0, "min": 35.0, "max": 75.0},
            },
            "public_market_features": {
                "bar_5m_utc": _make_utc_iso(bar_ts),
                "bar_1h_utc": _make_utc_iso(bar_ts - 3600),
                "bar_4h_utc": _make_utc_iso(bar_ts - 14400),
                "current_price": 100.5,
                "rsi": 52.0,
                "pct_b": 0.55,
                "pct_b_cap": 0.80,
                "orderbook_ratio": 1.1,
                "min_orderbook_ratio": 0.95,
                "candles_5m_recent": candles,
                "candles_1h_recent": [],
                "candles_4h_recent": [],
            },
        },
    }


class TestParallelEntryEval(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.eval_db = os.path.join(self.tmpdir.name, "eval.db")
        self.decision_db = os.path.join(self.tmpdir.name, "decision.db")
        self.store = ParallelEvalStore(self.eval_db)
        self.config = ParallelEvalConfig(
            enabled=True,
            exchange="upbit",
            decision_db_path=self.decision_db,
            eval_db_path=self.eval_db,
            gemini_api_key="dummy-exp-key",
            gemini_project_id="dummy-exp-project",
            gemini_model="gemini-3.1-flash-lite",
            daily_request_limit=20,
            min_interval_seconds=0.0,
            request_timeout_seconds=5.0,
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_21st_request_blocked_and_restart_persisted(self) -> None:
        base_ts = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc).timestamp()
        for i in range(20):
            res = self.store.reserve_request_slot(candidate_key=f"upbit:KRW-BTC:{i}", now_ts=base_ts + i)
            self.assertTrue(res.allowed, f"{i + 1}번째 요청은 허용되어야 한다")
            self.assertEqual(res.attempts_used, i + 1)

        # 재시작 시뮬레이션: 새 store 인스턴스로 열어도 21번째 요청 차단
        restarted = ParallelEvalStore(self.eval_db)
        res_21 = restarted.reserve_request_slot(candidate_key="upbit:KRW-BTC:20", now_ts=base_ts + 25)
        self.assertFalse(res_21.allowed)
        self.assertEqual(res_21.reason, "QUOTA_EXHAUSTED")
        self.assertEqual(res_21.attempts_used, 20)

    def test_pt_midnight_rollover_resets_quota(self) -> None:
        # 2026-12-21 PST (UTC-8): 자정 직전 = 2026-12-22T07:59:59Z, 직후 = 2026-12-22T08:00:01Z
        before_midnight = datetime(2026, 12, 22, 7, 59, 59, tzinfo=timezone.utc).timestamp()
        after_midnight = datetime(2026, 12, 22, 8, 0, 1, tzinfo=timezone.utc).timestamp()
        self.assertEqual(pt_date_for_timestamp(before_midnight), "2026-12-21")
        self.assertEqual(pt_date_for_timestamp(after_midnight), "2026-12-22")

        for i in range(20):
            self.assertTrue(self.store.reserve_request_slot(candidate_key=f"k:{i}", now_ts=before_midnight).allowed)
        self.assertFalse(self.store.reserve_request_slot(candidate_key="k:20", now_ts=before_midnight).allowed)
        # PT 자정 이후 새 날짜에서는 다시 허용
        new_day = self.store.reserve_request_slot(candidate_key="k:next", now_ts=after_midnight)
        self.assertTrue(new_day.allowed)
        self.assertEqual(new_day.attempts_used, 1)

    def test_concurrent_reservations_never_exceed_20(self) -> None:
        base_ts = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc).timestamp()
        allowed_count = 0
        lock = threading.Lock()

        def worker(idx: int) -> None:
            nonlocal allowed_count
            local_store = ParallelEvalStore(self.eval_db)
            res = local_store.reserve_request_slot(candidate_key=f"c:{idx}", now_ts=base_ts)
            if res.allowed:
                with lock:
                    allowed_count += 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(allowed_count, 20)
        self.assertEqual(self.store.get_quota_status(base_ts)["attempts_used"], 20)

    def test_config_validation_blocks_missing_and_live_reuse(self) -> None:
        cfg_disabled = ParallelEvalConfig.from_env({})
        self.assertFalse(cfg_disabled.enabled)
        self.assertEqual(cfg_disabled.validate_gemini_config(), (False, "DISABLED"))

        cfg_no_proj = ParallelEvalConfig.from_env({
            "PARALLEL_EVAL_ENABLED": "true",
            "PARALLEL_EVAL_GEMINI_API_KEY": "exp-only",
            "PARALLEL_EVAL_GEMINI_MODEL": "gemini-3.1-flash-lite",
        })
        self.assertEqual(cfg_no_proj.validate_gemini_config(), (False, "MISSING_PARALLEL_EVAL_GEMINI_PROJECT_ID"))

        cfg_same_key = ParallelEvalConfig.from_env({
            "PARALLEL_EVAL_ENABLED": "true",
            "UPBIT_GEMINI_API_KEY": "same-secret-dummy",
            "PARALLEL_EVAL_GEMINI_API_KEY": "same-secret-dummy",
            "PARALLEL_EVAL_GEMINI_PROJECT_ID": "exp-proj",
            "PARALLEL_EVAL_GEMINI_MODEL": "gemini-3.1-flash-lite",
        })
        self.assertEqual(cfg_same_key.validate_gemini_config(), (False, "GEMINI_KEY_MATCHES_LIVE_KEY"))

        cfg_same_proj = ParallelEvalConfig.from_env({
            "PARALLEL_EVAL_ENABLED": "true",
            "UPBIT_GEMINI_PROJECT_ID": "live-proj",
            "PARALLEL_EVAL_GEMINI_API_KEY": "exp-key-dummy",
            "PARALLEL_EVAL_GEMINI_PROJECT_ID": "live-proj",
            "PARALLEL_EVAL_GEMINI_MODEL": "gemini-3.1-flash-lite",
        })
        self.assertEqual(cfg_same_proj.validate_gemini_config(), (False, "GEMINI_PROJECT_MATCHES_LIVE_PROJECT"))

    def test_429_and_timeout_deduct_quota_and_never_convert_to_hold(self) -> None:
        base_ts = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc).timestamp()
        bar_ts = base_ts - 300
        rows = [
            _make_decision_row(market="KRW-BTC", decision_ts=base_ts, bar_ts=bar_ts, alpha_score=67),
            _make_decision_row(market="KRW-ETH", decision_ts=base_ts + 1, bar_ts=bar_ts, alpha_score=67),
            _make_decision_row(market="KRW-XRP", decision_ts=base_ts + 2, bar_ts=bar_ts + 300, alpha_score=67),
        ]
        # 2개 EVAL을 만들기 위해 대조군 없는 별도 구간을 추가
        rows[1]["payload"]["alpha_score"] = 68
        rows[1]["payload"]["local_checklist"]["alpha_score"] = 68
        rows[2]["payload"]["alpha_score"] = 69
        rows[2]["payload"]["local_checklist"]["alpha_score"] = 69
        # 모두 같은 구간이라 2번째는 대조군이 되므로 2번째 EVAL은 다른 alpha_band로 분리
        rows[1]["payload"]["alpha_score"] = 65
        rows[1]["payload"]["local_checklist"]["alpha_score"] = 65
        rows[1]["payload"]["local_checklist"]["alpha_threshold"] = 68
        rows[2]["payload"]["btc_regime"] = "RISK_OFF"
        selected, _ = select_candidates_and_controls(rows, max_eval_per_group=5)
        self.store.insert_candidates(selected)

        # 1) 타임아웃 발생
        def timeout_post(*args, **kwargs):
            raise requests.Timeout("timed out")

        res_to = evaluate_pending_candidates(
            config=self.config,
            store=self.store,
            max_items=1,
            now_fn=lambda: base_ts,
            http_post=timeout_post,
        )
        self.assertTrue(res_to["ok"])
        self.assertEqual(res_to["results"][0]["status"], "FAILED_TIMEOUT")
        self.assertIsNone(res_to["results"][0]["verdict"])
        self.assertEqual(self.store.get_quota_status(base_ts)["attempts_used"], 1)

        # 2) 429 발생 -> 해당 PT 날짜 차단 및 루프 즉시 중단
        def http_429_post(*args, **kwargs):
            resp = MagicMock()
            resp.status_code = 429
            return resp

        res_429 = evaluate_pending_candidates(
            config=self.config,
            store=self.store,
            max_items=5,
            now_fn=lambda: base_ts + 10,
            http_post=http_429_post,
        )
        self.assertEqual(res_429["results"][0]["status"], "FAILED_429")
        self.assertTrue(self.store.get_quota_status(base_ts)["blocked_429"])
        self.assertEqual(self.store.get_quota_status(base_ts)["attempts_used"], 2)

    def test_invalid_response_recorded_as_failed_invalid(self) -> None:
        self.assertEqual(validate_eval_response("not json")[0], False)
        self.assertEqual(validate_eval_response('{"verdict":"매수","reason_codes":["A"],"evidence_values":{}}')[2], "INVALID_VERDICT")
        self.assertEqual(validate_eval_response('{"verdict":"관망","reason_codes":[],"evidence_values":{}}')[2], "INVALID_REASON_CODES")
        ok, parsed, _ = validate_eval_response('{"verdict":"진입 우호","reason_codes":["LOW_RSI"],"evidence_values":{"rsi":45}}')
        self.assertTrue(ok)
        self.assertEqual(parsed["verdict"], "진입 우호")

    def test_selection_dedup_future_candle_filter_and_privacy(self) -> None:
        base_ts = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc).timestamp()
        bar_ts = base_ts - 300
        future_candle = _make_5m_candle(base_ts + 300, 110.0, 112.0, 109.0, 111.0)

        rows = [
            # Group A 평가 후보
            _make_decision_row(market="KRW-BTC", decision_ts=base_ts, bar_ts=bar_ts, alpha_score=67, extra_candles_5m=[future_candle]),
            # 동일 마켓 + 동일 5분봉 중복 -> 제외
            _make_decision_row(market="KRW-BTC", decision_ts=base_ts + 5, bar_ts=bar_ts, alpha_score=67),
            # Group A 대조군 (같은 regime, strategy_path, alpha_band)
            _make_decision_row(market="KRW-ETH", decision_ts=base_ts + 10, bar_ts=bar_ts, alpha_score=68),
            # Group B: 로컬 적격 + 명시적 AI 예산 소진
            _make_decision_row(
                market="KRW-SOL",
                decision_ts=base_ts + 20,
                bar_ts=bar_ts,
                alpha_score=76,
                local_allow_buy=True,
                ai_budget_exhausted=True,
                action="BUY_APPROVED",
            ),
            # 안전 상태 누락 -> 제외
            _make_decision_row(market="KRW-ADA", decision_ts=base_ts + 30, bar_ts=bar_ts, safety_state={}),
        ]
        # 민감 키를 주입해도 sanitize 단계에서 제거되어야 함
        rows[0]["payload"]["public_market_features"]["krw_available"] = 999999

        selected, summary = select_candidates_and_controls(rows, max_eval_per_group=5)
        self.assertEqual(summary["eligible_group_a"], 2)
        self.assertEqual(summary["eligible_group_b"], 1)
        self.assertEqual(summary["selected_eval_a"], 1)
        self.assertEqual(summary["selected_control_a"], 1)
        self.assertEqual(summary["exclusions"]["DUPLICATE_MARKET_5M_BAR"], 1)
        self.assertEqual(summary["exclusions"]["MISSING_SAFETY_STATE"], 1)

        # 미래 캔들 배제 및 민감 키 비노출 검증
        btc_cand = next(x for x in selected if x["market"] == "KRW-BTC")
        self.assertEqual(len(btc_cand["input_snapshot"]["candles_5m"]), 1)
        prompt = build_eval_prompt(btc_cand["input_snapshot"])
        self.assertNotIn("krw_available", prompt)
        self.assertNotIn("112.0", prompt)

        # 미매칭 Group B 상태 확인
        sol_cand = next(x for x in selected if x["market"] == "KRW-SOL")
        self.assertEqual(sol_cand["group_code"], "B")
        self.assertEqual(sol_cand["control_match_status"], "UNMATCHED")

        # 비공개 키 직접 주입 시 프롬프트 생성 차단
        with self.assertRaises(ValueError):
            build_eval_prompt({"market": "KRW-BTC", "krw_available": 100000})

    def test_readonly_db_access_and_outcomes_and_summary(self) -> None:
        conn = sqlite3.connect(self.decision_db)
        conn.execute("""
            CREATE TABLE strategy_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_ts REAL NOT NULL,
                exchange TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                market TEXT NOT NULL,
                action TEXT NOT NULL,
                policy_mode TEXT NOT NULL,
                block_reasons_json TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
        """)
        base_ts = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc).timestamp()
        bar_ts = base_ts - 300
        sample = _make_decision_row(market="KRW-BTC", decision_ts=base_ts, bar_ts=bar_ts)
        conn.execute(
            "INSERT INTO strategy_decisions (decision_ts, exchange, cycle_id, market, action, policy_mode, block_reasons_json, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (sample["decision_ts"], "upbit", sample["cycle_id"], sample["market"], sample["action"], sample["policy_mode"], json.dumps(sample["block_reasons"]), json.dumps(sample["payload"])),
        )
        conn.commit()
        conn.close()

        loaded = read_strategy_decisions_readonly(self.decision_db, exchange="upbit")
        self.assertEqual(len(loaded), 1)

        # 합성 5분봉 48개 생성 (진입가 100 -> 1시간 종가 102, 4시간 종가 105)
        candles = [
            _make_5m_candle(base_ts + i * 300, 100.0, 103.0 if i < 12 else 106.0, 99.0, 102.0 if i == 11 else (105.0 if i == 47 else 101.0))
            for i in range(48)
        ]
        cand = {
            "candidate_key": "upbit:KRW-BTC:test",
            "decision_ts": base_ts,
            "bar_5m_ts": bar_ts,
            "bar_5m_utc": _make_utc_iso(bar_ts),
        }
        out = compute_candidate_outcome(
            cand, candles, fee_rate_per_side=0.0005, slippage_rate_per_side=0.0010, now_ts=base_ts + 48 * 300 + 10,
        )
        self.assertEqual(out["outcome_status"], "COMPLETE")
        self.assertAlmostEqual(out["return_1h_gross"], 0.02, places=5)
        self.assertLess(out["return_1h_net"], out["return_1h_gross"])
        self.assertAlmostEqual(out["mfe_4h_gross"], 0.06, places=5)
        self.assertAlmostEqual(out["mae_4h_gross"], -0.01, places=5)

        # 누락 시 MISSING_DATA
        out_missing = compute_candidate_outcome(
            cand, candles[:5] + candles[10:], fee_rate_per_side=0.0005, slippage_rate_per_side=0.0010, now_ts=base_ts + 48 * 300 + 10,
        )
        self.assertEqual(out_missing["outcome_status"], "MISSING_DATA")

        # 비교 요약 확인
        records = [{
            "group_code": "A",
            "role": "EVAL",
            "judgment": {"verdict": "진입 우호"},
            "outcome": out,
        }]
        summary = build_comparison_summary(records)
        self.assertEqual(summary["A"]["진입 우호"]["count_1h"], 1)
        self.assertEqual(summary["A"]["진입 우호"]["positive_ratio_1h_net"], 1.0)

    def test_module_has_no_live_order_or_private_ws_imports(self) -> None:
        pkg_dir = Path(__file__).resolve().parents[1] / "src" / "parallel_entry_eval"
        forbidden = ("upbit_api", "order_safety", "private_ws", "trading_runtime", "trade_memory", "gemini_analyzer")
        for py_file in pkg_dir.glob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            for term in forbidden:
                self.assertNotIn(f"import {term}", content, f"{py_file.name} 에 금지 모듈 import({term}) 발견")
                self.assertNotIn(f"from {term}", content, f"{py_file.name} 에 금지 모듈 from-import({term}) 발견")

    def test_quota_store_error_fails_closed(self) -> None:
        base_ts = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc).timestamp()
        bar_ts = base_ts - 300
        rows = [_make_decision_row(market="KRW-BTC", decision_ts=base_ts, bar_ts=bar_ts)]
        selected, _ = select_candidates_and_controls(rows, max_eval_per_group=1)
        self.store.insert_candidates(selected)

        http_post = MagicMock()
        with patch.object(self.store, "reserve_request_slot", side_effect=sqlite3.OperationalError("disk error")):
            with self.assertRaises(sqlite3.OperationalError):
                evaluate_pending_candidates(
                    config=self.config,
                    store=self.store,
                    max_items=1,
                    now_fn=lambda: base_ts,
                    http_post=http_post,
                )
        http_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
