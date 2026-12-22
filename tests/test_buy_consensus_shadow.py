"""3단계: Gemini + Groq BUY 전용 2중 합의 검증(관찰/Shadow 모드) 단위·통합 테스트."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from buy_consensus_shadow import (
    BuyConsensusShadowEvaluator,
    assert_no_forbidden_keys,
    build_blind_snapshot,
    build_consensus_prompt,
    load_shadow_records,
    maybe_enqueue_buy_consensus_shadow,
    summarize_shadow_records,
    validate_consensus_response,
)
from groq_provider import GroqProvider, GroqResult
from groq_telemetry import GroqTelemetry
from trading_runtime import MarketEntryInputs, TradingCycleEngine


class TestBuyConsensusShadow(unittest.TestCase):
    """BUY 2중 합의 관찰 모드의 격리, Blind 프롬프트, 비동기 워커, 오류 분리 및 집계를 검증한다."""

    def setUp(self) -> None:
        self._orig_env = {
            k: os.environ.get(k)
            for k in (
                "AI_BUY_CONSENSUS_SHADOW_ENABLED",
                "UPBIT_GROQ_API_KEY",
                "GROQ_API_KEY",
            )
        }
        for k in self._orig_env:
            os.environ.pop(k, None)

        self.temp_dir = tempfile.mkdtemp()
        self.storage_path = os.path.join(self.temp_dir, "buy_consensus_shadow.jsonl")
        self.groq_tel_path = os.path.join(self.temp_dir, "groq_usage_daily.json")
        self.groq_cd_path = os.path.join(self.temp_dir, "groq_model_cooldowns.json")

        BuyConsensusShadowEvaluator.reset_instances()
        GroqTelemetry.reset_for_tests("upbit", storage_path=self.groq_tel_path)
        GroqProvider.configure_cooldown_store(self.groq_cd_path)
        GroqProvider.clear_cooldowns()

    def tearDown(self) -> None:
        BuyConsensusShadowEvaluator.reset_instances()
        GroqProvider.clear_cooldowns()
        GroqProvider.configure_cooldown_store(None)
        GroqTelemetry.configure_storage("upbit", None, reset_memory=True)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

        for k, v in self._orig_env.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def test_disabled_by_default_makes_zero_calls(self) -> None:
        """기본 비활성화 상태에서는 maybe_enqueue_buy_consensus_shadow가 아무 작업도 하지 않는다."""
        os.environ["UPBIT_GROQ_API_KEY"] = "gsk_upbit_dummy"
        cid = maybe_enqueue_buy_consensus_shadow(
            market="KRW-BTC",
            bar_5m_utc="2026-12-22T08:00:00",
            decision_ts=1797926400.0,
            current_price=100_000_000.0,
            btc_regime="NORMAL",
            strategy_path="SWING",
            candidate_type="SWING",
            entry_price=99_900_000.0,
            target_price=105_000_000.0,
            stop_loss=97_500_000.0,
            alloc_pct=0.25,
        )
        self.assertIsNone(cid)

    def test_blind_snapshot_and_forbidden_keys_guard(self) -> None:
        """Blind 프롬프트에 Gemini 결론 및 민감/계좌 키가 포함되지 않고 금지 키는 즉시 차단된다."""
        snapshot = build_blind_snapshot(
            market="KRW-ETH",
            bar_5m_utc="2026-12-22T08:05:00",
            current_price=4_000_000.0,
            btc_regime="NORMAL",
            strategy_path="SWING",
            candidate_type="SWING",
            entry_price=3_990_000.0,
            target_price=4_200_000.0,
            stop_loss=3_880_000.0,
            alpha_threshold=70,
            public_market_features={
                "rsi": 55.2,
                "pct_b": 0.48,
                "krw_balance": 9999999,  # 자동 제외
                "gemini_reason": "비밀 결론",  # 자동 제외
            },
        )
        prompt = build_consensus_prompt(snapshot)
        self.assertNotIn("krw_balance", prompt)
        self.assertNotIn("gemini_reason", prompt)
        self.assertNotIn("비밀 결론", prompt)
        self.assertIn("SCENARIO_SNAPSHOT=", prompt)
        self.assertIn("KRW-ETH", prompt)

        # 중첩된 민감/편향 키는 재귀 검사에서 즉시 ValueError 발생
        for bad_key in ("api_key", "order_id", "krw_available", "gemini_action", "trade_memory_context"):
            with self.assertRaises(ValueError):
                assert_no_forbidden_keys({"nested": {bad_key: "secret"}})

    def test_validate_consensus_response_strict_rejection(self) -> None:
        """비정상 응답은 절대 VETO_HOLD/AGREE_BUY로 변환하지 않고 실패를 반환한다."""
        ok, parsed, code = validate_consensus_response({
            "verdict": "VETO_HOLD",
            "confidence": 84,
            "alpha_score": 58,
            "red_flags": ["UPPER_WICK_DUMP", "WEAK_VOLUME"],
            "reason": "윗꼬리 매도벽과 거래량 약화로 추격 위험이 큽니다.",
        })
        self.assertTrue(ok)
        self.assertEqual(code, "OK")
        self.assertEqual(parsed["verdict"], "VETO_HOLD")

        for bad_payload, expected_err in (
            ("not-a-dict", "RESPONSE_NOT_OBJECT"),
            ({"verdict": "HOLD", "confidence": 50, "alpha_score": 50, "red_flags": [], "reason": "x"}, "INVALID_VERDICT"),
            ({"verdict": "AGREE_BUY", "confidence": True, "alpha_score": 50, "red_flags": [], "reason": "x"}, "INVALID_CONFIDENCE"),
            ({"verdict": "AGREE_BUY", "confidence": 80, "alpha_score": 70, "red_flags": "bad", "reason": "x"}, "INVALID_RED_FLAGS"),
            ({"verdict": "AGREE_BUY", "confidence": 80, "alpha_score": 70, "red_flags": [], "reason": "   "}, "EMPTY_REASON"),
        ):
            v_ok, _, v_err = validate_consensus_response(bad_payload)
            self.assertFalse(v_ok)
            self.assertEqual(v_err, expected_err)

    @patch("groq_provider.requests.post")
    def test_async_worker_records_agree_veto_dedup_and_key_isolation(self, mock_post: MagicMock) -> None:
        """비동기 워커가 AGREE_BUY/VETO_HOLD를 JSONL에 기록하고 동일 봉 중복과 공용 키를 차단한다."""
        # 1) 공용 GROQ_API_KEY만 있으면 Groq를 호출하지 않고 FAILED_CONFIG 기록
        os.environ["GROQ_API_KEY"] = "gsk_shared_forbidden"
        ev_no_key = BuyConsensusShadowEvaluator(storage_path=self.storage_path)
        ev_no_key.enqueue(
            market="KRW-SOL",
            bar_5m_utc="2026-12-22T08:00:00",
            decision_ts=1000.0,
            current_price=200_000.0,
            btc_regime="NORMAL",
            strategy_path="SWING",
            candidate_type="SWING",
            entry_price=199_500.0,
            target_price=212_000.0,
            stop_loss=194_000.0,
            alloc_pct=0.25,
        )
        self.assertTrue(ev_no_key.flush(timeout=3.0))
        ev_no_key.stop()
        mock_post.assert_not_called()
        recs0 = load_shadow_records(self.storage_path)
        self.assertEqual(len(recs0), 1)
        self.assertEqual(recs0[0]["secondary"]["status"], "FAILED_CONFIG")
        self.assertIsNone(recs0[0]["secondary"]["verdict"])

        # 2) UPBIT_GROQ_API_KEY 설정 시 정상 검증 + reasoning_effort=medium + 중복 봉 스킵
        os.environ["UPBIT_GROQ_API_KEY"] = "gsk_upbit_dummy"
        resp_veto = MagicMock(status_code=200)
        resp_veto.json.return_value = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "verdict": "VETO_HOLD",
                        "confidence": 81,
                        "alpha_score": 55,
                        "red_flags": ["UPPER_WICK_SELLING"],
                        "reason": "윗꼬리 매도벽 출회로 단기 과열 위험이 큽니다.",
                    }, ensure_ascii=False)
                }
            }],
            "usage": {"prompt_tokens": 200, "completion_tokens": 70, "total_tokens": 270},
        }
        mock_post.return_value = resp_veto

        ev = BuyConsensusShadowEvaluator(storage_path=self.storage_path)
        # 이미 기록된 KRW-SOL 08:00:00 봉은 재시작 후에도 중복 적재 차단
        dup_id = ev.enqueue(
            market="KRW-SOL",
            bar_5m_utc="2026-12-22T08:00:00",
            decision_ts=1010.0,
            current_price=200_000.0,
            btc_regime="NORMAL",
            strategy_path="SWING",
            candidate_type="SWING",
            entry_price=199_500.0,
            target_price=212_000.0,
            stop_loss=194_000.0,
            alloc_pct=0.25,
        )
        self.assertIsNone(dup_id)
        self.assertEqual(ev.dropped_duplicate, 1)

        # 신규 봉은 정상 처리
        cid = ev.enqueue(
            market="KRW-ETH",
            bar_5m_utc="2026-12-22T08:05:00",
            decision_ts=1300.0,
            current_price=4_000_000.0,
            btc_regime="RISK_OFF",
            strategy_path="SWING",
            candidate_type="SWING",
            entry_price=3_990_000.0,
            target_price=4_200_000.0,
            stop_loss=3_880_000.0,
            alloc_pct=0.20,
            gemini_alpha_score=82,
            gemini_model="gemini-3.5-flash-lite",
        )
        self.assertIsNotNone(cid)
        self.assertTrue(ev.flush(timeout=3.0))
        ev.stop()

        self.assertEqual(mock_post.call_count, 1)
        sent_json = mock_post.call_args[1]["json"]
        self.assertEqual(sent_json.get("reasoning_effort"), "medium")
        recs = load_shadow_records(self.storage_path)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[1]["secondary"]["status"], "SUCCESS")
        self.assertEqual(recs[1]["secondary"]["verdict"], "VETO_HOLD")
        self.assertEqual(recs[1]["secondary"]["red_flags"], ["UPPER_WICK_SELLING"])
        self.assertEqual(recs[1]["primary"]["model"], "gemini-3.5-flash-lite")

    def test_error_isolation_and_queue_overflow_drop_without_blocking(self) -> None:
        """타임아웃/쿼터/오류는 FAILED_*로 분리 저장되고, 큐 포화 시 블로킹 없이 드롭된다."""
        gate = threading.Event()

        class _SlowErrorProvider:
            is_available = True

            def complete_json(self, *args, **kwargs):
                gate.wait(timeout=2.0)
                return GroqResult(value=None, model="openai/gpt-oss-120b", success=False, latency_sec=0.1, error_kind="TIMEOUT")

        ev = BuyConsensusShadowEvaluator(
            storage_path=self.storage_path,
            groq_provider=_SlowErrorProvider(),
            max_queue=1,
        )
        # 1건은 워커가 꺼내 처리 대기 중, 2건은 큐 1칸 점유, 3건째는 즉시 드롭되어야 함
        c1 = ev.enqueue(
            market="KRW-A", bar_5m_utc="2026-12-22T08:00:00", decision_ts=1.0,
            current_price=100.0, btc_regime="NORMAL", strategy_path="SWING",
            candidate_type="SWING", entry_price=100.0, target_price=105.0, stop_loss=97.0, alloc_pct=0.2,
        )
        time.sleep(0.05)  # 워커가 c1을 꺼내게 대기
        c2 = ev.enqueue(
            market="KRW-B", bar_5m_utc="2026-12-22T08:00:00", decision_ts=2.0,
            current_price=100.0, btc_regime="NORMAL", strategy_path="SWING",
            candidate_type="SWING", entry_price=100.0, target_price=105.0, stop_loss=97.0, alloc_pct=0.2,
        )
        c3 = ev.enqueue(
            market="KRW-C", bar_5m_utc="2026-12-22T08:00:00", decision_ts=3.0,
            current_price=100.0, btc_regime="NORMAL", strategy_path="SWING",
            candidate_type="SWING", entry_price=100.0, target_price=105.0, stop_loss=97.0, alloc_pct=0.2,
        )
        self.assertIsNotNone(c1)
        self.assertIsNotNone(c2)
        self.assertIsNone(c3)
        self.assertEqual(ev.dropped_queue_full, 1)

        gate.set()
        self.assertTrue(ev.flush(timeout=3.0))
        ev.stop()

        recs = load_shadow_records(self.storage_path)
        self.assertEqual(len(recs), 2)
        for r in recs:
            self.assertEqual(r["secondary"]["status"], "FAILED_TIMEOUT")
            self.assertIsNone(r["secondary"]["verdict"])

    def test_trading_runtime_hook_triggers_only_on_approved_buy_and_preserves_buy(self) -> None:
        """process_entry_gating에서 최종 BUY일 때만 관찰 훅이 발동하며 Groq VETO가 실매매 BUY를 바꾸지 않는다."""
        from trading_runtime import ExchangeBuyProfile, ExchangeEntryProfile

        os.environ["AI_BUY_CONSENSUS_SHADOW_ENABLED"] = "true"

        mock_config = MagicMock()
        mock_config.min_order_krw = 5000.0
        mock_config.interval_minutes = 5
        mock_config.new_buy_block_reason = None
        mock_context = MagicMock()
        mock_context.cooldown_manager.check_reentry_allowed.return_value = (True, "")
        mock_context.risk_manager.cooldown_until_ts = 0.0
        mock_context.decision_db.has_recovery_entry_since.return_value = False
        mock_context.latest_strategies = {}
        mock_context.profile.exchange_name = "upbit"
        mock_context.profile.entry = ExchangeEntryProfile(
            signal_exchange="upbit",
            recovery_db_exchange="upbit",
            enforce_pre_entry_safety_gates=False,
            block_on_reentry_denied=False,
            require_minimum_candles=False,
        )
        mock_context.profile.buy = ExchangeBuyProfile(exchange_name="upbit")
        engine = TradingCycleEngine(mock_config, mock_context)

        candles_5m = [
            {
                "candle_date_time_utc": f"2026-12-22T07:{i:02d}:00",
                "opening_price": 1000.0, "high_price": 1015.0, "low_price": 995.0,
                "trade_price": 1010.0, "candle_acc_trade_volume": 1000.0,
            }
            for i in range(30)
        ]
        candles_1h = [
            {
                "candle_date_time_utc": f"2026-12-22T{i % 24:02d}:00:00",
                "opening_price": 990.0, "high_price": 1020.0, "low_price": 985.0,
                "trade_price": 1010.0, "candle_acc_trade_volume": 10000.0,
            }
            for i in range(25)
        ]

        mock_analyzer = MagicMock()
        mock_analyzer.analyze.return_value = {
            "status": "ACTIVE",
            "action": "BUY",
            "entry_price": 1008.0,
            "target_price": 1060.0,
            "stop_loss": 985.0,
            "alloc_pct": 0.30,
            "alpha_score": 82,
            "reason": "[gemini-3.5-flash-lite] 7대 팩터 충족",
        }
        audit_mock = MagicMock()

        candles_4h = [
            {
                "candle_date_time_utc": f"2026-12-{(i // 6) + 1:02d}T{(i % 6) * 4:02d}:00:00",
                "opening_price": 980.0, "high_price": 995.0, "low_price": 975.0,
                "trade_price": 985.0, "candle_acc_trade_volume": 50000.0,
            }
            for i in range(25)
        ]

        inputs = MarketEntryInputs(
            exchange=MagicMock(),
            market="KRW-TEST",
            korean_name="테스트",
            candidate_type="SWING",
            candidate_metadata={
                "strategy_mode": "SWING",
                "acc_trade_price_24h": 50_000_000_000.0,
                "relative_strength": 0.03,
            },
            analyzer=mock_analyzer,
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=1010.0,
            coin_value=0.0,
            krw_available=1_000_000.0,
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            orderbook={"total_bid_size": 200.0, "total_ask_size": 100.0, "orderbook_units": [{"ask_price": 1011.0, "bid_price": 1010.0, "ask_size": 10.0, "bid_size": 20.0}]},
            btc_regime="NORMAL",
            btc_status_msg="정상",
            is_btc_crashing=False,
            is_cooldown=False,
            is_extreme_fear=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_entry_ready=True,
            dyn_max_pos_pct=0.35,
            now_str="2026-12-22 16:50:00",
            audit_decision=audit_mock,
            allow_ai_analysis=True,
        )

        selected_signal = {
            "allow_buy": True,
            "alpha_score": 82,
            "rsi": 55.0,
            "pct_b": 0.55,
            "atr_pct": 1.2,
            "entry_price": 1008.0,
            "target_price": 1060.0,
            "stop_loss": 985.0,
            "reason": "1차 퀀트 통과",
            "checklist_details": {"hard_gates": {"all_passed": True}},
        }

        # 1) 최종 BUY 확정 시 관찰 훅이 호출되고 실매매 결과는 BUY 그대로 유지
        with patch("trading_runtime.entry_signal", return_value=selected_signal):
            with patch("buy_consensus_shadow.maybe_enqueue_buy_consensus_shadow", return_value="upbit:KRW-TEST:bar:1") as mock_shadow:
                res_buy = engine.process_entry_gating(inputs)

        self.assertEqual(res_buy.action, "BUY")
        mock_shadow.assert_called_once()
        audit_payload = audit_mock.call_args[0][4]
        self.assertEqual(audit_payload["buy_consensus_shadow"]["consensus_id"], "upbit:KRW-TEST:bar:1")
        self.assertEqual(audit_payload["buy_consensus_shadow"]["mode"], "SHADOW")

        # 2) HOLD 판정 시에는 관찰 훅이 절대 호출되지 않아야 함
        mock_analyzer.analyze.return_value = dict(mock_analyzer.analyze.return_value, action="HOLD", alloc_pct=0.0)
        with patch("trading_runtime.entry_signal", return_value=selected_signal):
            with patch("buy_consensus_shadow.maybe_enqueue_buy_consensus_shadow") as mock_shadow_hold:
                res_hold = engine.process_entry_gating(inputs)

        self.assertEqual(res_hold.action, "HOLD")
        mock_shadow_hold.assert_not_called()

        # 3) provider_block_hook 차단 시에도 관찰 훅이 호출되지 않아야 함
        mock_analyzer.analyze.return_value = dict(mock_analyzer.analyze.return_value, action="BUY", alloc_pct=0.30)
        mock_config.new_buy_block_reason = lambda: "Gemini 안전 차단"
        with patch("trading_runtime.entry_signal", return_value=selected_signal):
            with patch("buy_consensus_shadow.maybe_enqueue_buy_consensus_shadow") as mock_shadow_blocked:
                res_blocked = engine.process_entry_gating(inputs)

        self.assertTrue(res_blocked.should_continue)
        mock_shadow_blocked.assert_not_called()

    def test_summarize_shadow_records_and_cli_report(self) -> None:
        """AGREE_BUY vs VETO_HOLD vs FAILED 사후 성과 비교 집계 및 CLI JSON 출력을 검증한다."""
        records: list[dict] = []
        outcomes: dict[str, dict] = {}
        # AGREE_BUY 20건 (평균 +2.0%), VETO_HOLD 10건 (평균 -1.0%), FAILED 1건 (성공률 96.8%)
        for i in range(20):
            cid = f"upbit:KRW-A{i}:bar:{i}"
            records.append({
                "consensus_id": cid,
                "btc_regime": "NORMAL" if i < 12 else "RISK_OFF",
                "secondary": {"status": "SUCCESS", "verdict": "AGREE_BUY", "red_flags": [], "latency_ms": 1200.0},
            })
            outcomes[cid] = {
                "outcome_status": "COMPLETE",
                "return_1h_net": 0.01,
                "return_4h_net": 0.02,
                "mfe_4h_net": 0.03,
                "mae_4h_net": -0.005,
            }
        for i in range(10):
            cid = f"upbit:KRW-V{i}:bar:{i}"
            records.append({
                "consensus_id": cid,
                "btc_regime": "RISK_OFF",
                "secondary": {"status": "SUCCESS", "verdict": "VETO_HOLD", "red_flags": ["UPPER_WICK_DUMP"], "latency_ms": 1400.0},
            })
            outcomes[cid] = {
                "outcome_status": "COMPLETE",
                "return_1h_net": -0.005,
                "return_4h_net": -0.01,
                "mfe_4h_net": 0.004,
                "mae_4h_net": -0.025,
            }
        records.append({
            "consensus_id": "upbit:KRW-F0:bar:0",
            "btc_regime": "NORMAL",
            "secondary": {"status": "FAILED_TIMEOUT", "verdict": None, "red_flags": [], "latency_ms": 6000.0},
        })

        summary = summarize_shadow_records(records, outcomes_by_id=outcomes)
        self.assertEqual(summary["total_records"], 31)
        self.assertGreaterEqual(summary["success_rate_pct"], 95.0)
        self.assertEqual(summary["groups"]["AGREE_BUY"]["count"], 20)
        self.assertEqual(summary["groups"]["VETO_HOLD"]["count"], 10)
        self.assertEqual(summary["groups"]["FAILED"]["count"], 1)
        self.assertEqual(summary["top_red_flags"][0], ("UPPER_WICK_DUMP", 10))
        self.assertTrue(summary["ready_for_enforcement"])

        # CLI --json 출력 smoke test
        with open(self.storage_path, "w", encoding="utf-8") as fp:
            for r in records[:3]:
                fp.write(json.dumps(r, ensure_ascii=False) + "\n")
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script_path = os.path.join(project_root, "scripts", "buy_consensus_report.py")
        proc = subprocess.run(
            [sys.executable, script_path, "--path", self.storage_path, "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        cli_data = json.loads(proc.stdout)
        self.assertEqual(cli_data["total_records"], 3)
        self.assertEqual(cli_data["groups"]["AGREE_BUY"]["count"], 3)


if __name__ == "__main__":
    unittest.main()
