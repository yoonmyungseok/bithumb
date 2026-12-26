import os
import unittest
from unittest.mock import MagicMock, patch

from ai_provider import GeminiProvider
from gemini_analyzer import GeminiAnalyzer
from market_screener import MarketScreener
from strategy_engine import StrategyPolicy, entry_signal, evaluate_swing_trend_entry
from trading_orchestrator import TradingOrchestrator


def _make_candles(prices: list[float], volume: float = 1000.0) -> list[dict]:
    """최신순(index 0이 가장 최신) 캔들 리스트를 생성한다."""
    candles = []
    for i, price in enumerate(prices):
        candles.append(
            {
                "market": "KRW-TEST",
                "candle_date_time_kst": f"2026-12-13T{12 - (i % 12):02d}:00:00",
                "opening_price": price * 0.998,
                "high_price": price * 1.003,
                "low_price": price * 0.995,
                "trade_price": price,
                "candle_acc_trade_volume": volume,
                "candle_acc_trade_price": price * volume,
            }
        )
    return candles


class TestSwingOnlyTransition(unittest.TestCase):
    def test_strategy_policy_swing_only_and_regime_caps(self):
        self.assertTrue(StrategyPolicy.SWING_ONLY_MODE)
        self.assertEqual(StrategyPolicy.get_regime_swing_cap("BULL_TREND"), 8)
        self.assertEqual(StrategyPolicy.get_regime_swing_cap("NORMAL"), 4)
        self.assertEqual(StrategyPolicy.get_regime_swing_cap("RISK_OFF"), 2)
        self.assertEqual(StrategyPolicy.get_regime_swing_cap("CRASH"), 0)
        self.assertEqual(StrategyPolicy.SWING_MIN_TRADE_VALUE_KRW, 10_000_000_000.0)

        with patch.dict(os.environ, {"SWING_ONLY_MODE": "false"}, clear=False):
            self.assertFalse(StrategyPolicy.is_swing_only_mode("upbit"))

    def test_evaluate_swing_trend_entry_checks_1h_alignment(self):
        # 4H 확정봉: 최근 가격 105 (EMA20 약 100 상회)
        candles_4h = _make_candles([105.0] + [100.0] * 24)

        # 1H 정배열: 최근 105, 단기 103, 과거 95 -> EMA20 > EMA50 및 현재가 >= EMA20
        aligned_1h = _make_candles([105.0] * 5 + [103.0] * 15 + [95.0] * 35)
        ok, reason = evaluate_swing_trend_entry(candles_4h, 105.0, candles_1h=aligned_1h)
        self.assertTrue(ok)
        self.assertIn("1H/4H 추세 지지 확인", reason)

        # 1H 역배열: 최근 확정봉들은 108, 과거는 140 -> 현재가 112 >= EMA20(~110)이지만 EMA20 < EMA50(~120)
        reverse_1h = _make_candles([112.0] + [108.0] * 10 + [100.0] * 14 + [140.0] * 30)
        ok_rev, reason_rev = evaluate_swing_trend_entry(candles_4h, 112.0, candles_1h=reverse_1h)
        self.assertFalse(ok_rev)
        self.assertIn("1H EMA20/50 역배열", reason_rev)

    def test_entry_signal_swing_normal_and_risk_off_rs_gate(self):
        # 5분봉 현실적 등락 + 최근 고점(104.2) 대비 ~1.0% 눌림 반등 + 거래량 증가 (RSI <= 70, %B <= 0.75, 알파 60점 이상)
        pattern_5m = [103.2, 103.0, 104.2, 103.5, 103.8, 103.2, 103.5, 103.0, 103.3, 102.9] + [
            102.5 + (0.3 if i % 2 == 0 else -0.2) for i in range(20)
        ]
        candles_5m = _make_candles(pattern_5m, volume=1000.0)
        candles_5m[0]["candle_acc_trade_volume"] = 3500.0
        candles_5m[0]["opening_price"] = 103.0
        candles_5m[0]["high_price"] = 103.3
        candles_5m[0]["low_price"] = 102.9
        candles_5m[2]["high_price"] = 104.25
        candles_1h = _make_candles([104.2] * 5 + [102.0] * 15 + [95.0] * 35, volume=5000.0)
        orderbook = {
            "orderbook_units": [
                {"bid_price": 104.1, "ask_price": 104.2, "bid_size": 300.0, "ask_size": 100.0}
            ]
        }

        res_normal = entry_signal(
            candles=candles_5m,
            candles_1h=candles_1h,
            btc_regime="NORMAL",
            orderbook=orderbook,
            market="KRW-ALT",
            exchange="upbit",
            entry_type="SWING",
            is_night=False,
            relative_strength=0.005,
        )
        self.assertEqual(res_normal["entry_type"], "SWING")
        self.assertTrue(res_normal["allow_buy"], f"NORMAL swing blocked: {res_normal['reason']}")

        # RISK_OFF에서 RS < +1.5%(0.015)면 차단
        res_risk_off_weak = entry_signal(
            candles=candles_5m,
            candles_1h=candles_1h,
            btc_regime="RISK_OFF",
            orderbook=orderbook,
            market="KRW-ALT",
            exchange="upbit",
            entry_type="SWING",
            is_night=False,
            relative_strength=0.008,
        )
        self.assertFalse(res_risk_off_weak["allow_buy"])

        # RISK_OFF에서 RS >= +1.5%(0.015)면 허용
        res_risk_off_leader = entry_signal(
            candles=candles_5m,
            candles_1h=candles_1h,
            btc_regime="RISK_OFF",
            orderbook=orderbook,
            market="KRW-ALT",
            exchange="upbit",
            entry_type="SWING",
            is_night=False,
            relative_strength=0.025,
        )
        self.assertTrue(res_risk_off_leader["allow_buy"], f"RISK_OFF RS leader blocked: {res_risk_off_leader['reason']}")

    def test_screener_swing_100b_and_risk_off_flexible(self):
        mock_api = MagicMock()
        mock_api.get_all_markets.return_value = [
            {"market": "KRW-BTC"},
            {"market": "KRW-ALTA"},
            {"market": "KRW-ALTB"},
        ]
        # 150억 원 거래대금(100억 이상, 기존 300억 미만) 알트코인 테스트
        tickers = [
            {"market": "KRW-BTC", "trade_price": 100_000_000.0, "signed_change_rate": -0.005, "acc_trade_price_24h": 200_000_000_000.0},
            {"market": "KRW-ALTA", "trade_price": 105.0, "signed_change_rate": 0.025, "acc_trade_price_24h": 15_000_000_000.0},  # RS +3.0%
            {"market": "KRW-ALTB", "trade_price": 105.0, "signed_change_rate": 0.002, "acc_trade_price_24h": 15_000_000_000.0},  # RS +0.7%
        ]
        mock_api.get_tickers.return_value = tickers
        mock_api.get_candles.return_value = _make_candles([105.0] + [100.0] * 24)
        mock_api.get_orderbooks.return_value = [
            {
                "market": m,
                "orderbook_units": [
                    {"ask_price": 105.1, "bid_price": 105.0, "ask_size": 300_000.0, "bid_size": 300_000.0}
                ],
            }
            for m in ("KRW-BTC", "KRW-ALTA", "KRW-ALTB")
        ]

        screener = MarketScreener(mock_api)
        with patch.object(StrategyPolicy, "is_macro_shock_active", return_value=False):
            cands = screener.scan_swing_markets(top_count=4, held_markets=[], btc_regime="RISK_OFF")
        markets = [c["market"] for c in cands]
        self.assertIn("KRW-ALTA", markets)
        self.assertNotIn("KRW-ALTB", markets)

        # 매크로 쇼크 활성 시 RISK_OFF 스윙도 전면 중단
        with patch.object(StrategyPolicy, "is_macro_shock_active", return_value=True):
            cands_shock = screener.scan_swing_markets(top_count=4, held_markets=[], btc_regime="RISK_OFF")
        self.assertEqual(cands_shock, [])

    def test_orchestrator_swing_only_skips_scalp_scan_and_uses_expanded_caps(self):
        orchestrator = TradingOrchestrator(logger=MagicMock())
        mock_exchange = MagicMock()
        mock_exchange.exchange_name = "upbit"
        mock_exchange.is_tradeable_market.return_value = True

        mock_screener = MagicMock()
        mock_screener.scan_swing_markets.return_value = [
            {"market": "KRW-SOL", "candidate_type": "SWING", "strategy_mode": "SWING"}
        ]

        # NORMAL -> swing_top_count = 4, scan_markets 미호출
        candidates = orchestrator.select_target_markets(
            mock_exchange,
            held_markets=["KRW-ETH"],
            is_auto_mode=True,
            raw_markets="",
            max_positions=8,
            top_count=10,
            create_screener=lambda: mock_screener,
            btc_regime="NORMAL",
        )
        mock_screener.scan_markets.assert_not_called()
        mock_screener.scan_swing_markets.assert_called_once()
        self.assertEqual(mock_screener.scan_swing_markets.call_args.kwargs["top_count"], 4)
        self.assertIn("KRW-ETH", candidates)
        self.assertIn("KRW-SOL", candidates)

        # RISK_OFF -> swing_top_count = 2
        mock_screener.reset_mock()
        mock_screener.scan_swing_markets.return_value = []
        orchestrator.select_target_markets(
            mock_exchange,
            held_markets=["KRW-ETH"],
            is_auto_mode=True,
            raw_markets="",
            max_positions=8,
            top_count=10,
            create_screener=lambda: mock_screener,
            btc_regime="RISK_OFF",
        )
        self.assertEqual(mock_screener.scan_swing_markets.call_args.kwargs["top_count"], 2)

    @patch("requests.post")
    def test_swing_prompt_and_system_instruction_contract(self, mock_post):
        self.assertIn("1H/4H 추세 추종", GeminiProvider.SYSTEM_INSTRUCTION)
        self.assertIn("단타 신규 진입은 차단", GeminiProvider.SYSTEM_INSTRUCTION)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":1000,"TARGET_PRICE":1150,"STOP_LOSS":945,"ALLOC_PCT":0.0,"ALPHA_SCORE":60,"REASON":"테스트"}'
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        analyzer = GeminiAnalyzer(api_key="test-key")
        candles = _make_candles([1000.0] * 30)
        analyzer.analyze(
            market="KRW-TEST",
            current_price=1000.0,
            candles=candles,
            candles_1h=candles,
            krw_balance=1_000_000.0,
            coin_balance=0.0,
            avg_buy_price=0.0,
            btc_regime="RISK_OFF",
            candidate_type="SWING",
        )
        sent_payload = mock_post.call_args.kwargs["json"]
        sent_prompt = sent_payload["contents"][0]["parts"][0]["text"]
        self.assertIn("100억 원 이상", sent_prompt)
        self.assertIn("RS +1.5% 이상", sent_prompt)

    def test_screener_risk_off_uses_real_macro_shock_tuple_and_e2e_rs_unit(self):
        """실제 StrategyPolicy.is_macro_shock_active() 튜플 반환((False, 0.0, ''))에서도 RISK_OFF 스윙 스캔이 차단되지 않고
        스크리너의 소수 relative_strength가 entry_signal까지 End-to-End로 일치해야 한다."""
        mock_api = MagicMock()
        mock_api.get_all_markets.return_value = [
            {"market": "KRW-BTC"},
            {"market": "KRW-ALTA"},
        ]
        mock_api.get_tickers.return_value = [
            {"market": "KRW-BTC", "trade_price": 100_000_000.0, "signed_change_rate": -0.005, "acc_trade_price_24h": 200_000_000_000.0},
            {"market": "KRW-ALTA", "trade_price": 104.2, "signed_change_rate": 0.020, "acc_trade_price_24h": 15_000_000_000.0},
        ]
        mock_api.get_candles.return_value = _make_candles([105.0] + [100.0] * 24)
        mock_api.get_orderbooks.return_value = [
            {
                "market": m,
                "orderbook_units": [
                    {"ask_price": 104.3, "bid_price": 104.2, "ask_size": 300_000.0, "bid_size": 300_000.0}
                ],
            }
            for m in ("KRW-BTC", "KRW-ALTA")
        ]

        StrategyPolicy.clear_macro_shock("upbit")
        screener = MarketScreener(mock_api)
        cands = screener.scan_swing_markets(top_count=4, held_markets=[], btc_regime="RISK_OFF")
        self.assertEqual([c["market"] for c in cands], ["KRW-ALTA"])

        pattern_5m = [103.2, 103.0, 104.2, 103.5, 103.8, 103.2, 103.5, 103.0, 103.3, 102.9] + [
            102.5 + (0.3 if i % 2 == 0 else -0.2) for i in range(20)
        ]
        candles_5m = _make_candles(pattern_5m, volume=1000.0)
        candles_5m[0]["candle_acc_trade_volume"] = 3500.0
        candles_5m[0]["opening_price"] = 103.0
        candles_5m[0]["high_price"] = 103.3
        candles_5m[0]["low_price"] = 102.9
        candles_5m[2]["high_price"] = 104.25
        candles_1h = _make_candles([104.2] * 5 + [102.0] * 15 + [95.0] * 35, volume=5000.0)
        orderbook = {
            "orderbook_units": [
                {"bid_price": 104.1, "ask_price": 104.2, "bid_size": 300.0, "ask_size": 100.0}
            ]
        }
        sig = entry_signal(
            candles=candles_5m,
            candles_1h=candles_1h,
            btc_regime="RISK_OFF",
            orderbook=orderbook,
            market="KRW-ALTA",
            exchange="upbit",
            entry_type="SWING",
            is_night=False,
            relative_strength=cands[0]["relative_strength"],
        )
        self.assertTrue(sig["allow_buy"], f"E2E RISK_OFF swing blocked: {sig['reason']}")

    def test_reconcile_markets_restores_swing_mode_from_order_journal_for_altcoin(self):
        """상태 파일 유실 후 reconcile_markets() 복구 시 비메이저 알트코인도 order_journal의 SWING 모드를 복원한다."""
        import tempfile

        from risk_manager import TrailingStopTracker

        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = TrailingStopTracker(data_dir=tmpdir, exchange="upbit")
            mock_journal = MagicMock()
            mock_journal.has_active_bot_position.return_value = True
            mock_journal.orders = [
                {
                    "market": "KRW-ALTSWING",
                    "side": "bid",
                    "processed_executed_volume": 100.0,
                    "entry_strategy_snapshot": {"strategy_mode": "SWING"},
                }
            ]
            # reconcile_markets()는 데드락 방지를 위해 list_orders_snapshot()을 우선 호출함
            mock_journal.list_orders_snapshot.return_value = mock_journal.orders
            with patch.object(StrategyPolicy, "SWING_ONLY_MODE", False):
                tracker.reconcile_markets(["KRW-ALTSWING"], order_journal=mock_journal)
            self.assertTrue(tracker.is_swing_position("KRW-ALTSWING"))

    def test_entry_signal_swing_blocks_top_chase_and_short_term_overheat(self):
        """SWING 진입 분기가 직전 12봉 전고점 턱밑(0.3% 미만) 및 5분봉 %B/RSI 과열을 차단하는지 검증한다."""
        self.assertEqual(StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH, 0.003)
        self.assertEqual(StrategyPolicy.SWING_MAX_PCT_B, 0.75)
        self.assertEqual(StrategyPolicy.SWING_MAX_RSI, 70.0)

        # 직전 12봉 최고가와 동일한 꼭짓점(distance_below_recent_high == 0.0%) + %B > 0.75
        pattern_top = [104.2, 103.6, 103.9, 103.4, 103.7, 103.2, 103.5, 103.0, 103.3, 102.9] + [
            102.5 + (0.3 if i % 2 == 0 else -0.2) for i in range(20)
        ]
        candles_top = _make_candles(pattern_top, volume=1000.0)
        candles_top[0]["candle_acc_trade_volume"] = 3500.0
        candles_top[0]["opening_price"] = 103.5
        candles_top[0]["high_price"] = 104.2
        candles_top[0]["low_price"] = 103.4
        candles_1h = _make_candles([104.2] * 5 + [102.0] * 15 + [95.0] * 35, volume=5000.0)
        orderbook = {
            "orderbook_units": [
                {"bid_price": 104.1, "ask_price": 104.2, "bid_size": 300.0, "ask_size": 100.0}
            ]
        }

        res = entry_signal(
            candles=candles_top,
            candles_1h=candles_1h,
            btc_regime="NORMAL",
            orderbook=orderbook,
            market="KRW-ENA",
            exchange="upbit",
            entry_type="SWING",
            is_night=False,
            relative_strength=0.01,
        )
        self.assertFalse(res["allow_buy"])
        self.assertIn("스윙 전고점 근접 차단", res["reason"])
        self.assertIn("스윙 %B 과열 차단", res["reason"])

    def test_swing_prompt_and_system_instruction_include_option_a_guards(self):
        """SWING 프롬프트와 GeminiProvider.SYSTEM_INSTRUCTION에 방안 A 단기 과열/전고점 상한이 반영되는지 검증한다."""
        from unittest.mock import patch

        from gemini_analyzer import GeminiAnalyzer

        self.assertIn("RSI > 70", GeminiProvider.SYSTEM_INSTRUCTION)
        self.assertIn("%B > 0.75", GeminiProvider.SYSTEM_INSTRUCTION)
        self.assertIn("0.3%", GeminiProvider.SYSTEM_INSTRUCTION)

        analyzer = GeminiAnalyzer(api_key="fake_test_key")
        analyzer.get_candidate_models = MagicMock(return_value=["gemini-3.5-flash-lite"])
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{
                "text": '{"STATUS":"ACTIVE","ACTION":"HOLD","ENTRY_PRICE":100,"TARGET_PRICE":115,"STOP_LOSS":94.5,"ALLOC_PCT":0,"ALPHA_SCORE":70,"REASON":"대기"}'
            }]}}]
        }
        candles = _make_candles([100.0] * 30, volume=100.0)
        with patch("requests.post", return_value=mock_response) as mock_post:
            analyzer.analyze(
                market="KRW-ENA",
                current_price=100.0,
                candles=candles,
                krw_balance=100000.0,
                coin_balance=0.0,
                avg_buy_price=0.0,
                btc_regime="NORMAL",
                is_night=False,
                candidate_type="SWING",
                entry_policy_mode="SWING",
            )
        prompt = mock_post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("RSI <= 70", prompt)
        self.assertIn("%B <= 0.75", prompt)
        self.assertIn("0.3%", prompt)

    def test_evaluate_swing_trend_entry_require_1h_fail_closed(self):
        candles_4h = _make_candles([105.0] + [100.0] * 24)
        ok, reason = evaluate_swing_trend_entry(candles_4h, 105.0, candles_1h=None, require_1h=True)
        self.assertFalse(ok)
        self.assertIn("1H 확정봉 미제공", reason)


if __name__ == "__main__":
    unittest.main()
