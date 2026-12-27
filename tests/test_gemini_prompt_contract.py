"""Gemini 신규 진입 프롬프트의 전략·안전 계약을 검증한다."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

# 테스트 실행 위치와 무관하게 프로젝트 src 경로를 등록한다.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from gemini_analyzer import GeminiAnalyzer


class TestGeminiEntryPromptContract(unittest.TestCase):
    """신규 진입 AI 요청이 증거 우선·경로 분리 안전 계약을 포함하는지 검증한다."""

    def setUp(self):
        super().setUp()
        analyzer = GeminiAnalyzer(api_key="test-key")
        if hasattr(analyzer, "_analysis_cache"):
            analyzer._analysis_cache.clear()

    @patch("requests.post")
    def test_entry_prompt_requires_evidence_and_invalidation(self, mock_post):
        """실제 API 전송 본문에 판정불가 HOLD와 반증 절차가 포함되어야 한다."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,'
                '"TARGET_PRICE":1030,"STOP_LOSS":980,"ALLOC_PCT":0,'
                '"ALPHA_SCORE":0,"REASON":"판정불가"}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        analyzer = GeminiAnalyzer(api_key="test-key")
        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 995.0,
                "high_price": 1010.0,
                "low_price": 990.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-09-06T00:00:00",
            }
            for _ in range(30)
        ]

        analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            candidate_type="MOMENTUM_BREAKOUT",
            entry_policy_mode="STANDARD",
            momentum_phase="EXTENDED",
        )

        sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("증거 우선 의사결정 절차", sent_prompt)
        self.assertIn("판정불가", sent_prompt)
        self.assertIn("반대 근거", sent_prompt)
        self.assertIn("무효화 조건", sent_prompt)
        self.assertIn("MOMENTUM_BREAKOUT", sent_prompt)
        self.assertIn("모멘텀 단계: EXTENDED", sent_prompt)
        self.assertIn("신규 BUY는 EARLY 단계에서만", sent_prompt)
        self.assertIn("RECOVERY_REBOUND", sent_prompt)
        self.assertIn('"ALPHA_SCORE"', sent_prompt)
        self.assertIn('"REASON"', sent_prompt)
        self.assertIn("반드시 한국어로", sent_prompt)

    @patch("requests.post")
    def test_recovery_rebound_prompt_mentions_1b_min_trade_value(self, mock_post):
        """RECOVERY_REBOUND 모드에서 프롬프트에 10억 원 이상 거래대금 조건이 명시되는지 검증"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,'
                '"TARGET_PRICE":1030,"STOP_LOSS":980,"ALLOC_PCT":0,'
                '"ALPHA_SCORE":0,"REASON":"판정불가"}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        analyzer = GeminiAnalyzer(api_key="test-key")
        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 995.0,
                "high_price": 1010.0,
                "low_price": 990.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-09-06T00:00:00",
            }
            for _ in range(30)
        ]

        analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            btc_regime="RISK_OFF",
            entry_policy_mode="RECOVERY_REBOUND",
        )

        sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("24시간 거래대금 10억 원 이상", sent_prompt)

    @patch("requests.post")
    def test_new_listing_prompt_mentions_policy_and_alpha_threshold(self, mock_post):
        """NEW_LISTING 후보 유형에서 경로 조건·4H 면제·알파 기준·RISK_OFF 엄격 기준 문구가 포함되어야 한다."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,'
                '"TARGET_PRICE":1030,"STOP_LOSS":980,"ALLOC_PCT":0,'
                '"ALPHA_SCORE":0,"REASON":"판정불가"}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        analyzer = GeminiAnalyzer(api_key="test-key")
        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 995.0,
                "high_price": 1010.0,
                "low_price": 990.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-09-06T00:00:00",
            }
            for _ in range(30)
        ]

        analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            candidate_type="NEW_LISTING",
            entry_policy_mode="STANDARD",
            btc_regime="NORMAL",
            is_night=False,
        )

        sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("후보 유형: NEW_LISTING", sent_prompt)
        self.assertIn("신규 상장 단타(NEW_LISTING) 전용 경로", sent_prompt)
        self.assertIn("4H/1H MTF 게이트는 면제", sent_prompt)
        self.assertIn("현재 알파 승인 기준: 75점 이상", sent_prompt)
        self.assertIn("20억 원", sent_prompt)
        self.assertIn("1.5%~5%", sent_prompt)
        self.assertIn("MOMENTUM_BREAKOUT/RECOVERY_REBOUND/CONFIRMED 근거로 NEW_LISTING 조건을 대체하지 마세요", sent_prompt)
        self.assertIn("신규상장 초기 수급을 일반 확인형·모멘텀·반등 근거로 바꾸어 해석하지 마세요", sent_prompt)

        analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            candidate_type="NEW_LISTING",
            entry_policy_mode="STANDARD",
            btc_regime="RISK_OFF",
            is_night=True,
        )
        risk_off_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("현재 알파 승인 기준: 85점 이상", risk_off_prompt)
        self.assertIn("약세장 신규 상장 단타(NEW_LISTING) 경로", risk_off_prompt)
        self.assertIn("30억 원 이상", risk_off_prompt)
        self.assertIn("스크리너 단계에서도 동일 SSOT", risk_off_prompt)

    @patch("requests.post")
    def test_rank_candidate_prompt_mentions_new_listing_screener_prefilter(self, mock_post):
        """스크리너 AI 랭킹 프롬프트에 신규상장 사전 필터 문구가 포함되어야 한다."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"rankings":[{"market":"KRW-A","rank":1,"tier":"TIER_1","score":90,"reason":"테스트"}]}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        analyzer = GeminiAnalyzer(api_key="test-key")
        analyzer.rank_candidate_markets(
            [
                {"market": "KRW-A", "trade_price": 1000.0, "change_rate": 0.03, "acc_trade_price_24h": 5e9, "relative_strength": 0.02},
                {"market": "KRW-B", "trade_price": 900.0, "change_rate": 0.02, "acc_trade_price_24h": 4e9, "relative_strength": 0.01},
            ],
            btc_regime="RISK_OFF",
            btc_change_rate=-0.01,
        )
        sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("스크리너 단계 신규상장 사전 필터", sent_prompt)
        self.assertIn("is_new_listing_eligible()", sent_prompt)

    @patch("requests.post")
    def test_entry_prompt_relaxed_criteria_contract(self, mock_post):
        """실전형 수급 완화(체결강도 75%, 호가갭 0.50%, 1H 조정 유연화, 손익비 1:1.3) 계약 검증"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,'
                '"TARGET_PRICE":1030,"STOP_LOSS":980,"ALLOC_PCT":0,'
                '"ALPHA_SCORE":0,"REASON":"판정불가"}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        analyzer = GeminiAnalyzer(api_key="test-key")
        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 995.0,
                "high_price": 1010.0,
                "low_price": 990.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-09-06T00:00:00",
            }
            for _ in range(30)
        ]

        analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            candidate_type="SCALP",
            entry_policy_mode="STANDARD",
            btc_regime="NORMAL",
        )

        sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("호가 갭 <= 0.50%", sent_prompt)
        self.assertIn("체결강도 75% 이상", sent_prompt)
        self.assertIn("1시간봉이 약세/조정이더라도 5분봉 지지선 안착 및 기술적 반등 시그널이 확보될 것", sent_prompt)
        self.assertIn("음의 모멘텀이 둔화되어 반등 전환 조짐일 것", sent_prompt)
        self.assertIn("1.3 * (진입가 - 손절가)", sent_prompt)

    @patch("requests.post")
    def test_entry_prompt_low_point_dip_entry_contract(self, mock_post):
        """저점 눌림목 지정가 산출 및 상투 추격 금지 계약 검증"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"STATUS":"ACTIVE","ACTION":"BUY","ENTRY_PRICE":1050,'
                '"TARGET_PRICE":1100,"STOP_LOSS":950,"ALLOC_PCT":0.5,'
                '"ALPHA_SCORE":80,"REASON":"눌림목 반등"}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        analyzer = GeminiAnalyzer(api_key="test-key")
        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 995.0,
                "high_price": 1005.0,
                "low_price": 990.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-09-06T00:00:00",
            }
            for _ in range(30)
        ]

        res = analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            candidate_type="SCALP",
            entry_policy_mode="STANDARD",
            btc_regime="RISK_OFF",
        )

        sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("저점 눌림목 지정가", sent_prompt)
        self.assertIn("상투 추격 방지", sent_prompt)
        from strategy_engine import StrategyPolicy
        self.assertIn(f"%B <= {StrategyPolicy.PCT_B_MAX_RISK_OFF:.2f} (StrategyPolicy 동일 기준)", sent_prompt)

        # 현재가보다 높은 1050원으로 제시된 entry_price는 현재가(1000.0) 이하로 안전 클램핑되어야 함
        self.assertEqual(res["action"], "BUY")
        self.assertLessEqual(res["entry_price"], 1000.0)

    @patch("requests.post")
    def test_swing_prompt_uses_mtf_alpha_threshold_toggle(self, mock_post):
        """SWING 프롬프트의 현재 알파 승인 기준이 MTF 토글 및 레짐(60/65 ↔ 55/60)과 일치해야 한다."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": (
                '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,'
                '"TARGET_PRICE":1030,"STOP_LOSS":980,"ALLOC_PCT":0,'
                '"ALPHA_SCORE":0,"REASON":"판정불가"}'
            )}]}}]
        }
        mock_post.return_value = mock_response

        candles = [
            {
                "trade_price": 1000.0,
                "opening_price": 995.0,
                "high_price": 1005.0,
                "low_price": 990.0,
                "candle_acc_trade_volume": 100.0,
                "candle_date_time_utc": "2026-09-06T00:00:00",
            }
            for _ in range(30)
        ]

        cases = [
            ("true", "NORMAL", 60),
            ("true", "RISK_OFF", 65),
            ("false", "NORMAL", 55),
            ("false", "RISK_OFF", 60),
        ]
        for flag_val, regime, expected_score in cases:
            with self.subTest(mtf_enabled=flag_val, regime=regime):
                analyzer = GeminiAnalyzer(api_key="test-key")
                if hasattr(analyzer, "_analysis_cache"):
                    analyzer._analysis_cache.clear()
                with patch.dict(os.environ, {"SWING_MTF_ALPHA_ENABLED": flag_val}, clear=False):
                    analyzer.analyze(
                        market="KRW-TEST",
                        current_price=1000.0,
                        candles=candles,
                        krw_balance=1_000_000.0,
                        coin_balance=0.0,
                        avg_buy_price=0.0,
                        candidate_type="SWING",
                        entry_policy_mode="STANDARD",
                        btc_regime=regime,
                    )
                sent_prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
                self.assertIn(f"- 현재 알파 승인 기준: {expected_score}점 이상", sent_prompt)
                self.assertIn(f"현재 알파 승인 기준({expected_score}점) 이상", sent_prompt)

    def test_local_quant_swing_uses_mtf_alpha_threshold_toggle(self):
        """로컬 퀀트 폴백의 SWING 임계값도 MTF 토글 및 레짐(60/65 ↔ 55/60)과 일치해야 한다."""
        analyzer = GeminiAnalyzer(api_key="test-key")
        base_kwargs = {
            "current_price": 1000.0,
            "mtf_1h": {"trend": "BULLISH"},         # +15
            "disparity_ma20": 110.0,                # +0 (과열)
            "bb": {"pct_b": 0.95},
            "vol_info": {"is_spike": False},        # +5
            "candle_pattern": "양봉",
            "trade_strength": {"trade_power_pct": 80.0},  # +0
            "ob_info": {"spread_pct": 1.0},
            "dynamic_tp": 1050.0,
            "dynamic_sl": 970.0,
            "is_holding": False,
            "pnl_pct": 0.0,
            "vwap_info": {"is_above": True},        # +15
            "macd_acc": {"is_accelerating": True, "momentum_state": "POSITIVE"},  # +15
            "is_night": False,
            "candidate_type": "SWING",
        }
        # RSI 50(+15) => 총 65점, RSI 40(+10) => 총 60점, RSI 30(+0) => 총 50점
        # 수급 양호(spread 0.5, power 95 => +10) 대신 위 조합에 맞춰 rsi_val로 60/55점 경계를 직접 검증한다.
        cases = [
            # (mtf_enabled, regime, rsi_val, spread, t_power, expected_score, expected_action, expected_marker)
            ("true", "NORMAL", 40.0, 1.0, 80.0, 60, "BUY", "60/60점"),
            ("true", "RISK_OFF", 40.0, 1.0, 80.0, 60, "HOLD", "60/100점"),
            ("false", "RISK_OFF", 40.0, 1.0, 80.0, 60, "BUY", "60/60점"),
            ("true", "NORMAL", 30.0, 0.5, 95.0, 60, "BUY", "60/60점"),
        ]
        for flag_val, regime, rsi_val, spread, t_power, expected_score, expected_action, expected_marker in cases:
            with self.subTest(mtf_enabled=flag_val, regime=regime, rsi=rsi_val, spread=spread):
                with patch.dict(os.environ, {"SWING_MTF_ALPHA_ENABLED": flag_val}, clear=False):
                    res = analyzer._run_local_quant_engine(
                        **{
                            **base_kwargs,
                            "rsi_val": rsi_val,
                            "trade_strength": {"trade_power_pct": t_power},
                            "ob_info": {"spread_pct": spread},
                            "btc_regime": regime,
                        }
                    )
                self.assertEqual(res["alpha_score"], expected_score)
                self.assertEqual(res["action"], expected_action)
                self.assertIn(expected_marker, res["reason"])

        # 55점 경계: 1H(+15) + VWAP(+15) + MACD(+5) + RSI 40(+10) + 이격(+0) + 수급(+5? 없음 -> 0) + 거래량(+10) = 55점
        for flag_val, expected_action in [("true", "HOLD"), ("false", "BUY")]:
            with self.subTest(mtf_enabled=flag_val, regime="NORMAL", score=55):
                with patch.dict(os.environ, {"SWING_MTF_ALPHA_ENABLED": flag_val}, clear=False):
                    res = analyzer._run_local_quant_engine(
                        **{
                            **base_kwargs,
                            "macd_acc": {"is_accelerating": False, "momentum_state": "NEUTRAL"},  # +5
                            "rsi_val": 40.0,                                                      # +10
                            "vol_info": {"is_spike": True},                                       # +10
                            "btc_regime": "NORMAL",
                        }
                    )
                self.assertEqual(res["alpha_score"], 55)
                self.assertEqual(res["action"], expected_action)


if __name__ == "__main__":
    unittest.main()


