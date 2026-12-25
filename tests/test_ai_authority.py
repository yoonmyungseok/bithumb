import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from trading_runtime import (
    MarketEntryInputs,
    MarketExitInputs,
    StrategyPolicy,
    TradingCycleEngine,
)


class AIAuthorityTests(unittest.TestCase):
    """
    AI 권한 확대(AI Direct Entry 및 AI 자율 포지션 홀딩/타임스탑 유예) 단위 테스트
    """

    def setUp(self):
        self._swing_only_patcher = patch.object(StrategyPolicy, "SWING_ONLY_MODE", False)
        self._swing_only_patcher.start()
        self.addCleanup(self._swing_only_patcher.stop)
        self.mock_exchange = MagicMock()
        self.mock_exchange.min_order_krw = 5000.0
        self.mock_analyzer = MagicMock()
        self.mock_ctx = MagicMock()
        self.mock_ctx.trailing_tracker.is_new_listing_position.return_value = False
        self.mock_ctx.trailing_tracker.is_swing_position.return_value = False
        self.mock_ctx.order_journal.has_active_exit_order.return_value = False
        self.mock_ctx.order_journal.has_active_bot_position.return_value = True
        self.mock_ctx.order_journal.orders = [
            {"market": "KRW-TEST", "side": "bid", "status": "FILLED", "processed_executed_volume": 10.0}
        ]
        self.mock_ctx.cooldown_manager.check_reentry_allowed.return_value = (True, "재진입 허용")
        self.mock_ctx.order_journal.has_active_exit_order.return_value = False
        self.mock_ctx.trailing_tracker.check_position.return_value = ("NONE", 1000.0, 0.0, 0.0, 0.0)
        self.runtime = TradingCycleEngine(
            config=MagicMock(interval_minutes=5, dynamic_alloc_enabled=False, min_order_krw=5000.0),
            context=self.mock_ctx,
        )




    def test_ai_direct_entry_blocked_by_default_when_local_quant_holds(self):
        """
        기본 안전 정책(ENABLE_AI_DIRECT_ENTRY=False):
        로컬 퀀트 룰이 관망(allow_buy=False) 상태이면 AI가 BUY를 내더라도 안전하게 HOLD로 차단되는지 검증
        """
        self.mock_analyzer.analyze.return_value = {
            "status": "ACTIVE",
            "action": "BUY",
            "entry_price": 1000.0,
            "target_price": 1050.0,
            "stop_loss": 970.0,
            "alloc_pct": 0.35,
            "reason": "[gemini-3.5-flash-lite] 강력한 수급 및 추세 전환 확인",
            "alpha_score": 75,
        }

        self.mock_exchange.get_candles.return_value = [
            {"trade_price": 1000.0, "candle_acc_trade_volume": 100.0}
        ]

        inputs = MarketEntryInputs(
            exchange=self.mock_exchange,
            market="KRW-TEST",
            korean_name="테스트",
            candidate_type="HOT_CANDIDATE",
            candidate_metadata={"candidate_type": "HOT_CANDIDATE", "acc_trade_price_24h": 5000000000.0},
            analyzer=self.mock_analyzer,
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=1000.0,
            coin_value=0.0,
            krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []},
            btc_regime="BULL_TREND",
            btc_status_msg="정상",
            is_btc_crashing=False,
            is_cooldown=False,
            is_extreme_fear=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_entry_ready=True,
            dyn_max_pos_pct=0.35,
            now_str="2026-09-04 17:00:00",
            audit_decision=MagicMock(),
        )

        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("trading_runtime.entry_signal") as mock_entry_rules, \
             patch.object(StrategyPolicy, "ENABLE_AI_DIRECT_ENTRY", False), \
             patch.dict(os.environ, {"ENABLE_AI_DIRECT_ENTRY": "false"}):
            mock_entry_rules.return_value = {
                "allow_buy": False,
                "reason": "하드게이트 차단, 최근고점대비 관망",
                "alpha_score": 50,
                "entry_price": 1000.0,
                "target_price": 1035.0,
                "stop_loss": 980.0,
            }

            self.mock_ctx.trade_memory.is_reentry_allowed.return_value = (True, "재진입 허용")
            self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
            self.mock_ctx.decision_db.has_recovery_entry_since.return_value = False

            # When: 비활성화 설정(ENABLE_AI_DIRECT_ENTRY=False)
            res = self.runtime.process_entry_gating(inputs)

            # Then: 로컬 룰 관망 및 AI 단독 매수 차단 정책으로 인해 HOLD로 차단되어야 함
            self.assertEqual(res.action, "HOLD")
            self.assertIn("관망", res.reason)

    def test_ai_direct_entry_when_explicitly_enabled(self):
        """
        명시적으로 ENABLE_AI_DIRECT_ENTRY=True로 설정된 경우:
        기본 안전망 통과 및 AI가 심층 분석 후 BUY를 승인하면 AI Direct Entry로 매수 승인되는지 검증
        """
        self.mock_analyzer.analyze.return_value = {
            "status": "ACTIVE",
            "action": "BUY",
            "entry_price": 1000.0,
            "target_price": 1050.0,
            "stop_loss": 970.0,
            "alloc_pct": 0.35,
            "reason": "[gemini-3.5-flash-lite] 강력한 수급 및 추세 전환 확인",
            "alpha_score": 75,
        }

        self.mock_exchange.get_candles.return_value = [
            {"trade_price": 1000.0, "candle_acc_trade_volume": 100.0}
        ]

        inputs = MarketEntryInputs(
            exchange=self.mock_exchange,
            market="KRW-TEST",
            korean_name="테스트",
            candidate_type="HOT_CANDIDATE",
            candidate_metadata={"candidate_type": "HOT_CANDIDATE", "acc_trade_price_24h": 5000000000.0},
            analyzer=self.mock_analyzer,
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=1000.0,
            coin_value=0.0,
            krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []},
            btc_regime="BULL_TREND",
            btc_status_msg="정상",
            is_btc_crashing=False,
            is_cooldown=False,
            is_extreme_fear=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_entry_ready=True,
            dyn_max_pos_pct=0.35,
            now_str="2026-09-04 17:00:00",
            audit_decision=MagicMock(),
        )

        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("trading_runtime.entry_signal") as mock_entry_rules, \
             patch.object(StrategyPolicy, "ENABLE_AI_DIRECT_ENTRY", True), \
             patch.dict(os.environ, {"ENABLE_AI_DIRECT_ENTRY": "true"}):
            mock_entry_rules.return_value = {
                "allow_buy": False,
                "reason": "하드게이트 차단, 최근고점대비 관망",
                "alpha_score": 50,
                "entry_price": 1000.0,
                "target_price": 1035.0,
                "stop_loss": 980.0,
            }

            self.mock_ctx.trade_memory.is_reentry_allowed.return_value = (True, "재진입 허용")
            self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
            self.mock_ctx.decision_db.has_recovery_entry_since.return_value = False

            # When
            res = self.runtime.process_entry_gating(inputs)

            # Then: AI의 BUY가 채택되어 action이 BUY가 되어야 함
            self.assertEqual(res.action, "BUY")
            self.assertIn("[AI 단독 자율 승인]", res.reason)
            self.assertEqual(res.target_price, 1050.0)

    def test_ai_direct_entry_overheat_pct_b_blocks_buy_in_risk_off(self):
        """RISK_OFF 약세장에서 AI Direct Entry 시 %B가 0.65를 초과하면 상투 추격으로 판단하여 HOLD 차단"""
        self.mock_analyzer.analyze.return_value = {
            "status": "ACTIVE",
            "action": "BUY",
            "entry_price": 1000.0,
            "target_price": 1050.0,
            "stop_loss": 970.0,
            "alloc_pct": 0.35,
            "reason": "[gemini-3.5-flash-lite] 강력 모멘텀",
            "alpha_score": 85,
        }

        inputs = MarketEntryInputs(
            exchange=self.mock_exchange,
            market="KRW-TEST",
            korean_name="테스트",
            candidate_type="HOT_CANDIDATE",
            candidate_metadata={"candidate_type": "HOT_CANDIDATE", "acc_trade_price_24h": 5000000000.0},
            analyzer=self.mock_analyzer,
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=1000.0,
            coin_value=0.0,
            krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []},
            btc_regime="NORMAL",
            btc_status_msg="정상장",
            is_btc_crashing=False,
            is_cooldown=False,
            is_extreme_fear=False,
            is_bot_paused=False,
            is_kill_switch=False,
            is_entry_ready=True,
            dyn_max_pos_pct=0.35,
            now_str="2026-09-04 17:00:00",
            audit_decision=MagicMock(),
        )

        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("trading_runtime.entry_signal") as mock_entry_rules, \
             patch("trading_runtime.is_ai_direct_entry_eligible", return_value=True), \
             patch.object(StrategyPolicy, "ENABLE_AI_DIRECT_ENTRY", True), \
             patch.dict(os.environ, {"ENABLE_AI_DIRECT_ENTRY": "true"}):
            mock_entry_rules.return_value = {
                "allow_buy": False,
                "reason": "하드게이트 차단",
                "alpha_score": 50,
                "entry_price": 1000.0,
                "target_price": 1035.0,
                "stop_loss": 980.0,
                "pct_b": 0.85,  # 0.80 한도 초과
            }

            self.mock_ctx.trade_memory.is_reentry_allowed.return_value = (True, "재진입 허용")
            self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
            self.mock_ctx.decision_db.has_recovery_entry_since.return_value = False

            # When
            res = self.runtime.process_entry_gating(inputs)

            # Then: %B 과열(0.85 > 0.80)로 인해 HOLD로 차단되어야 함
            self.assertEqual(res.action, "HOLD")
            self.assertIn("AI 단독 매수 상투/과열 차단", res.reason)

    def test_extended_momentum_risk_off_buy_is_blocked_below_threshold(self):
        """RISK_OFF 확장 후반은 로컬·AI BUY여도 주간 70점 미만이면 추격 주문을 차단한다."""
        self.mock_analyzer.analyze.return_value = {
            "status": "ACTIVE", "action": "BUY", "entry_price": 1000.0,
            "target_price": 1040.0, "stop_loss": 980.0, "alloc_pct": 0.1,
            "reason": "[gemini-3.5-flash-lite] 모멘텀 확인", "alpha_score": 69,
        }
        inputs = MarketEntryInputs(
            exchange=self.mock_exchange, market="KRW-TEST", korean_name="테스트",
            candidate_type="MOMENTUM_BREAKOUT",
            candidate_metadata={"candidate_type": "MOMENTUM_BREAKOUT", "momentum_phase": "EXTENDED", "relative_strength": 0.01, "acc_trade_price_24h": 5_000_000_000.0},
            analyzer=self.mock_analyzer, coin_available=0.0, avg_buy_price=0.0,
            current_price=1000.0, coin_value=0.0, krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0, "opening_price": 995.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []}, btc_regime="RISK_OFF", btc_status_msg="약세",
            is_btc_crashing=False, is_cooldown=False, is_extreme_fear=False,
            is_bot_paused=False, is_kill_switch=False, is_entry_ready=True,
            dyn_max_pos_pct=0.35, now_str="2026-09-07 14:00:00", audit_decision=MagicMock(),
        )
        self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
        self.mock_ctx.decision_db.has_recovery_entry_since.return_value = False
        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("strategy_engine.calculate_macd_acceleration", return_value={"slope": 0.05, "momentum_state": "ACCELERATING_BULL", "is_accelerating": True}), \
             patch("trading_runtime.entry_signal", return_value={
                "allow_buy": True, "reason": "확정봉 돌파 통과", "alpha_score": 69,
                 "entry_price": 1000.0, "target_price": 1040.0, "stop_loss": 980.0,
             }):
            result = self.runtime.process_entry_gating(inputs)

        self.assertEqual(result.action, "HOLD")
        self.assertIn("필요 알파 70점", result.reason)

    def test_extended_momentum_risk_off_buy_uses_limited_chase_allocation(self):
        """RISK_OFF 확장 후반은 70점 이상과 로컬 게이트 통과 시 최대 포지션의 15%로만 진입한다."""
        self.mock_analyzer.analyze.return_value = {
            "status": "ACTIVE", "action": "BUY", "entry_price": 1000.0,
            "target_price": 1040.0, "stop_loss": 980.0, "alloc_pct": 0.1,
            "reason": "[gemini-3.5-flash-lite] 확정봉 추격 조건 확인", "alpha_score": 72,
        }
        inputs = MarketEntryInputs(
            exchange=self.mock_exchange, market="KRW-TEST", korean_name="테스트",
            candidate_type="MOMENTUM_BREAKOUT",
            candidate_metadata={"candidate_type": "MOMENTUM_BREAKOUT", "momentum_phase": "EXTENDED", "relative_strength": 0.01, "acc_trade_price_24h": 5_000_000_000.0},
            analyzer=self.mock_analyzer, coin_available=0.0, avg_buy_price=0.0,
            current_price=1000.0, coin_value=0.0, krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0, "opening_price": 995.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []}, btc_regime="RISK_OFF", btc_status_msg="약세",
            is_btc_crashing=False, is_cooldown=False, is_extreme_fear=False,
            is_bot_paused=False, is_kill_switch=False, is_entry_ready=True,
            dyn_max_pos_pct=0.35, now_str="2026-09-07 14:00:00", audit_decision=MagicMock(),
        )
        self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
        self.mock_ctx.decision_db.has_recovery_entry_since.return_value = False
        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("strategy_engine.is_weekend_session", return_value=False), \
             patch("trading_runtime.entry_signal", return_value={
                "allow_buy": True, "reason": "확정봉 돌파 통과", "alpha_score": 72,
                 "entry_price": 1000.0, "target_price": 1040.0, "stop_loss": 980.0,
                 "indicators": {
                     "macd_slope": 0.05,
                     "macd_is_accelerating": True,
                     "macd_momentum_state": "ACCELERATING_BULL",
                 },
                 "strategy_snapshot": {
                     "indicators": {
                         "macd_slope": 0.05,
                         "macd_is_accelerating": True,
                         "macd_momentum_state": "ACCELERATING_BULL",
                     },
                     "macd_acceleration": {"slope": 0.05, "momentum_state": "ACCELERATING_BULL", "is_accelerating": True}
                 },
             }):
            result = self.runtime.process_entry_gating(inputs)

        self.assertEqual(result.action, "BUY")
        self.assertIn("확정봉 제한 추격 진입", result.reason)
        self.assertAlmostEqual(result.alloc_pct, 0.35 * StrategyPolicy.MOMENTUM_EXTENDED_ALLOC_RATIO)

    def test_bithumb_ai_runtime_failure_blocks_momentum_direct_entry(self):
        """entry_safety 래치 중에도 진입 Gemini 복구 분석을 시도하고, 해제 전에는 모멘텀 직접 BUY를 막는다."""
        self.runtime.config.new_buy_block_reason = lambda: "빗썸 Gemini 분석 장애(http_error)로 신규 BUY를 차단합니다."
        self.mock_analyzer.analyze.return_value = {
            "status": "PAUSE",
            "action": "HOLD",
            "entry_price": 1000.0,
            "target_price": 1040.0,
            "stop_loss": 980.0,
            "alloc_pct": 0.0,
            "reason": "Gemini 실패(http_error) 신규 BUY 차단",
            "alpha_score": 0,
        }
        inputs = MarketEntryInputs(
            exchange=self.mock_exchange, market="KRW-TEST", korean_name="테스트",
            candidate_type="MOMENTUM_BREAKOUT",
            candidate_metadata={"candidate_type": "MOMENTUM_BREAKOUT", "momentum_phase": "EARLY", "acc_trade_price_24h": 5_000_000_000.0},
            analyzer=self.mock_analyzer, coin_available=0.0, avg_buy_price=0.0,
            current_price=1000.0, coin_value=0.0, krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0, "opening_price": 995.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []}, btc_regime="NORMAL", btc_status_msg="정상",
            is_btc_crashing=False, is_cooldown=False, is_extreme_fear=False,
            is_bot_paused=False, is_kill_switch=False, is_entry_ready=True,
            dyn_max_pos_pct=0.35, now_str="2026-09-07 14:00:00", audit_decision=MagicMock(),
        )
        self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("strategy_engine.calculate_macd_acceleration", return_value={"slope": 0.05, "momentum_state": "ACCELERATING_BULL", "is_accelerating": True}), \
             patch("trading_runtime.entry_signal", return_value={
                 "allow_buy": True, "reason": "확정봉 돌파 통과", "alpha_score": 90,
                 "entry_price": 1000.0, "target_price": 1040.0, "stop_loss": 980.0,
             }):
            result = self.runtime.process_entry_gating(inputs)

        self.assertTrue(result.should_continue)
        self.mock_analyzer.analyze.assert_called_once()
        inputs.audit_decision.assert_called_once()
        self.assertEqual(inputs.audit_decision.call_args.args[2], "AI_PROVIDER")

    def test_entry_safety_recovery_allows_buy_after_latch_cleared(self):
        """정상 분석으로 entry_safety가 해제되면 동일 사이클 후반 BUY 검증을 통과할 수 있다."""
        latch = {"active": True}

        def block_hook():
            return "빗썸 Gemini 분석 장애(http_error)로 신규 BUY를 차단합니다." if latch["active"] else ""

        self.runtime.config.new_buy_block_reason = block_hook
        def _analyze_and_clear_latch(**_kwargs):
            latch["active"] = False
            return {
                "status": "ACTIVE",
                "action": "BUY",
                "entry_price": 1000.0,
                "target_price": 1040.0,
                "stop_loss": 980.0,
                "alloc_pct": 0.35,
                "reason": "[gemini-3.5-flash-lite] 복구 확인",
                "alpha_score": 80,
            }

        self.mock_analyzer.analyze.side_effect = _analyze_and_clear_latch
        inputs = MarketEntryInputs(
            exchange=self.mock_exchange, market="KRW-TEST", korean_name="테스트",
            candidate_type="MOMENTUM_BREAKOUT",
            candidate_metadata={"candidate_type": "MOMENTUM_BREAKOUT", "momentum_phase": "EARLY", "acc_trade_price_24h": 5_000_000_000.0},
            analyzer=self.mock_analyzer, coin_available=0.0, avg_buy_price=0.0,
            current_price=1000.0, coin_value=0.0, krw_available=100000.0,
            candles_5m=[{"trade_price": 1000.0, "opening_price": 995.0} for _ in range(25)],
            candles_1h=[{"trade_price": 1000.0} for _ in range(20)],
            candles_4h=[{"trade_price": 1000.0} for _ in range(25)],
            orderbook={"orderbook_units": []}, btc_regime="NORMAL", btc_status_msg="정상",
            is_btc_crashing=False, is_cooldown=False, is_extreme_fear=False,
            is_bot_paused=False, is_kill_switch=False, is_entry_ready=True,
            dyn_max_pos_pct=0.35, now_str="2026-09-07 14:00:00", audit_decision=MagicMock(),
            allow_ai_analysis=True,
        )
        self.mock_ctx.ws_client.get_health_status.return_value = {"is_healthy": True}
        self.mock_ctx.decision_db.has_recovery_entry_since.return_value = False
        self.mock_ctx.risk_off_loss_reentry_guard = None
        with patch("trading_runtime.select_completed_candles", side_effect=lambda c, **kw: c), \
             patch("strategy_engine.calculate_macd_acceleration", return_value={"slope": 0.05, "momentum_state": "ACCELERATING_BULL", "is_accelerating": True}), \
             patch("trading_runtime.entry_signal", return_value={
                 "allow_buy": True, "reason": "확정봉 돌파 통과", "alpha_score": 90,
                 "entry_price": 1000.0, "target_price": 1040.0, "stop_loss": 980.0,
             }):
            result = self.runtime.process_entry_gating(inputs)

        self.mock_analyzer.analyze.assert_called_once()
        self.assertFalse(result.should_continue)
        self.assertEqual(result.action, "BUY")


    def test_time_stop_bypassed_when_ai_holds_position(self):
        """
        포지션 보유 중 15분 경과 및 추세 이평선 꺾임이 있더라도,
        AI가 evaluate_holding_position에서 'HOLD'를 판정한 경우 기계적 타임스탑 조기 손절이 유예되는지 검증
        """
        # Given: 보유시간 1800초 (30분), 현재 손익률 -0.8% (be_threshold_pct 미달)
        now_ts = time.time()
        entry_ts = now_ts - 1800.0

        self.mock_analyzer.evaluate_holding_position.return_value = {
            "action": "HOLD",
            "reason": "건강한 숨고르기 눌림목 지지선 유지 중",
            "adjusted_target_price": None,
            "adjusted_stop_loss": None,
            "confidence": 80,
        }

        # 5분봉 캔들 모의 (추세 이평선 꺾임 상태 모의)
        mock_candles = [{"trade_price": 990.0, "candle_acc_trade_volume": 10.0} for _ in range(25)]

        inputs = MarketExitInputs(
            exchange=self.mock_exchange,
            market="KRW-TEST",
            korean_name="테스트",
            coin_available=10.0,
            avg_buy_price=1000.0,
            current_price=992.0,
            coin_value=9920.0,
            candles_5m=mock_candles,
            candles_1h=mock_candles,
            orderbook={},
            btc_regime="NORMAL",
            now_str="2026-09-04 17:00:00",
            analyzer=self.mock_analyzer,
        )

        self.mock_ctx.order_journal.has_active_exit_order.return_value = False
        self.mock_ctx.order_journal.has_active_bot_position.return_value = True
        self.mock_ctx.order_journal.orders = [
            {"market": "KRW-TEST", "side": "bid", "status": "FILLED", "processed_executed_volume": 10.0}
        ]
        self.mock_ctx.risk_manager.entry_times = {"KRW-TEST": entry_ts}
        self.mock_ctx.trailing_tracker.get_entry_time.return_value = entry_ts
        self.mock_ctx.trailing_tracker.acquire_exit_lock.return_value = True
        self.mock_ctx.trailing_tracker.get_dynamic_stop_loss.return_value = None
        self.mock_ctx.order_journal.has_active_exit_order.return_value = False


        with patch("trading_runtime.calculate_vwap") as mock_vwap:
            mock_vwap.return_value = {"is_above": False, "vwap": 1005.0}

            # When
            exited = self.runtime.process_priority_exits(inputs)

            # Then: AI의 HOLD 진단으로 인해 기계적 타임스탑 손절이 유예되어 exited가 False여야 함
            self.assertFalse(exited)

    def test_emergency_exit_when_ai_diagnoses_dumping(self):
        """
        포지션 보유 중 세력 덤핑 등으로 AI가 EMERGENCY_EXIT를 판정하면 즉시 전량 시장가 탈출하는지 검증
        """
        now_ts = time.time()
        entry_ts = now_ts - 700.0

        self.mock_analyzer.evaluate_holding_position.return_value = {
            "action": "EMERGENCY_EXIT",
            "reason": "대량 매도벽 출회 및 세력 덤핑 감지",
            "confidence": 95,
        }

        mock_candles = [{"trade_price": 970.0} for _ in range(10)]

        inputs = MarketExitInputs(
            exchange=self.mock_exchange,
            market="KRW-TEST",
            korean_name="테스트",
            coin_available=10.0,
            avg_buy_price=1000.0,
            current_price=970.0,
            coin_value=9700.0,
            candles_5m=mock_candles,
            candles_1h=mock_candles,
            orderbook={},
            btc_regime="NORMAL",
            now_str="2026-09-04 17:00:00",
            analyzer=self.mock_analyzer,
        )

        self.mock_ctx.order_journal.has_active_exit_order.return_value = False
        self.mock_ctx.order_journal.has_active_bot_position.return_value = True
        self.mock_ctx.order_journal.orders = [
            {"market": "KRW-TEST", "side": "bid", "status": "FILLED", "processed_executed_volume": 10.0}
        ]
        self.mock_ctx.risk_manager.entry_times = {"KRW-TEST": entry_ts}
        self.mock_ctx.trailing_tracker.get_entry_time.return_value = entry_ts
        self.mock_ctx.trailing_tracker.acquire_exit_lock.return_value = True
        self.mock_ctx.trailing_tracker.get_dynamic_stop_loss.return_value = None
        self.mock_ctx.trailing_tracker.is_swing_position.return_value = False

        # When

        exited = self.runtime.process_priority_exits(inputs)

        # Then
        self.assertTrue(exited)
        self.mock_ctx.order_executor.submit.assert_called_once()
        call_kwargs = self.mock_ctx.order_executor.submit.call_args[1]
        self.assertEqual(call_kwargs["exit_reason"], "AI_EMERGENCY_EXIT")




if __name__ == "__main__":
    unittest.main()
