import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from groq_provider import GroqResult
from market_intelligence import MarketIntelligenceService
from strategy_engine import calculate_ema
from trading_orchestrator import TradingOrchestrator


class TestMarketIntelligence(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        MarketIntelligenceService._instances.clear()

    def tearDown(self):
        MarketIntelligenceService._instances.clear()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_ema_calculation(self):
        # 최신값이 index 0
        values = [100.0, 90.0, 80.0, 70.0, 60.0]
        ema = calculate_ema(values, 3)
        self.assertGreater(ema, 80.0)
        self.assertLess(ema, 100.0)

        # 100개 데이터 누적 시 20봉 EMA의 안정적 수렴 검증
        # 과거 80개는 50.0으로 일정하다가 최근 20개에서 100.0으로 상승한 케이스
        prices_100 = [100.0] * 20 + [50.0] * 80
        ema20 = calculate_ema(prices_100, 20)
        self.assertGreater(ema20, 50.0)
        self.assertLess(ema20, 100.0)
        # 100개 캔들에서 과거 데이터를 누적하여 안정적으로 계산됨을 확인
        self.assertAlmostEqual(ema20, 93.38, delta=1.0)

    def test_update_and_cache_flow(self):
        service = MarketIntelligenceService(exchange_scope="bithumb", data_dir=self.temp_dir)
        service.groq_provider = MagicMock()
        service.groq_provider.is_available = True
        service.groq_provider.complete_json.return_value = GroqResult(
            value={
                "regime": "CAUTION_PULLBACK",
                "risk_score": 65,
                "recommended_cash_ratio": 0.5,
                "market_summary": "단기 급등 후 과열 구간",
                "action_guideline": "보수적 운용",
            },
            model="llama-3.3-70b-versatile",
            success=True,
            latency_sec=0.25,
            status_code=200,
        )

        dummy_candles_1h = [{"trade_price": 95000000.0} for _ in range(25)]
        dummy_fng = {"value": "75", "desc": "75점 (탐욕)"}

        result = service.update_intelligence(
            btc_candles_1h=dummy_candles_1h,
            fng_index=dummy_fng,
            background=False,
        )

        self.assertIsNotNone(result)
        self.assertEqual(result["regime"], "CAUTION_PULLBACK")
        self.assertEqual(result["risk_score"], 65)
        self.assertEqual(result["latency_sec"], 0.25)

        # 디스크 파일 및 백업본 생성 확인
        self.assertTrue(os.path.exists(service.storage_path))
        self.assertTrue(os.path.exists(f"{service.storage_path}.bak"))
        with open(service.storage_path, "r", encoding="utf-8") as f:
            disk_data = json.load(f)
            self.assertEqual(disk_data["regime"], "CAUTION_PULLBACK")

        # 캐시 조회 확인
        cached = service.get_latest_intelligence(max_age_sec=300.0)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["regime"], "CAUTION_PULLBACK")

        # 만료 확인
        expired = service.get_latest_intelligence(max_age_sec=0.0)
        self.assertIsNone(expired)

    def test_atomic_persistence_and_backup_recovery(self):
        """원자적 저장 및 메인 파일 손상 시 .bak 자동 복구 동작을 검증합니다."""
        service = MarketIntelligenceService(exchange_scope="bithumb", data_dir=self.temp_dir)
        payload = {
            "regime": "BULL_TREND",
            "risk_score": 30,
            "recommended_cash_ratio": 0.2,
            "market_summary": "상승세 지속",
            "action_guideline": "분할 매수 유지",
            "analyzed_at": time.time(),
        }

        # 저장 수행
        service._save_to_storage(payload)

        # .json 및 .json.bak 생성 확인
        backup_path = f"{service.storage_path}.bak"
        self.assertTrue(os.path.exists(service.storage_path))
        self.assertTrue(os.path.exists(backup_path))

        with open(backup_path, "r", encoding="utf-8") as f:
            backup_data = json.load(f)
            self.assertEqual(backup_data["regime"], "BULL_TREND")

        # 메인 파일 손상 시뮬레이션
        with open(service.storage_path, "w", encoding="utf-8") as f:
            f.write("corrupted json invalid {[[")

        # 새 인스턴스로 복구 적재 검증
        MarketIntelligenceService._instances.clear()
        recovered_service = MarketIntelligenceService(exchange_scope="bithumb", data_dir=self.temp_dir)

        self.assertIsNotNone(recovered_service._cached_data)
        self.assertEqual(recovered_service._cached_data.get("regime"), "BULL_TREND")
        self.assertEqual(recovered_service._cached_data.get("risk_score"), 30)

        # 메인 파일이 백업본 내용으로 복구되었는지 확인
        with open(service.storage_path, "r", encoding="utf-8") as f:
            restored_data = json.load(f)
            self.assertEqual(restored_data["regime"], "BULL_TREND")

    def test_orchestrator_market_state_integration(self):
        import logging
        orchestrator = TradingOrchestrator(logger=logging.getLogger("test"))
        mock_exchange = MagicMock()
        mock_exchange.exchange_name = "bithumb"
        mock_exchange.get_candles.side_effect = [
            # 5m candles (20개)
            [{"trade_price": 95000000.0, "opening_price": 95000000.0, "high_price": 95100000.0, "low_price": 94900000.0} for _ in range(20)],
            # 1h candles (50개)
            [{"trade_price": 95000000.0, "opening_price": 95000000.0, "high_price": 95100000.0, "low_price": 94900000.0} for _ in range(50)],
        ]

        # Groq 시장 분석에서 CRASH 판정 시뮬레이션
        service = MarketIntelligenceService.get_instance(exchange_scope="bithumb")
        service._cached_data = {
            "regime": "CRASH",
            "risk_score": 90,
            "market_summary": "BTC 연쇄 청산 급락",
            "analyzed_at": time.time(),
        }

        blocked, regime, reason = orchestrator.classify_market_regime(
            mock_exchange,
            interval_minutes=5,
            crash_threshold_pct=1.0,
            analyzer=None,
            fng_index=None,
        )

        self.assertTrue(blocked)
        self.assertEqual(regime, "CRASH")
        self.assertIn("Groq 거시 위기 경보", reason)

        # Groq 시장 분석에서 CAUTION_PULLBACK(위험도 60 < 65) 판정 시 NORMAL 유지 검증
        service._cached_data = {
            "regime": "CAUTION_PULLBACK",
            "risk_score": 60,
            "market_summary": "단기 숨고르기",
            "analyzed_at": time.time(),
        }

        mock_exchange.get_candles.side_effect = [
            [{"trade_price": 95000000.0, "opening_price": 95000000.0, "high_price": 95100000.0, "low_price": 94900000.0} for _ in range(20)],
            [{"trade_price": 95000000.0, "opening_price": 95000000.0, "high_price": 95100000.0, "low_price": 94900000.0} for _ in range(50)],
        ]

        blocked2, regime2, reason2 = orchestrator.classify_market_regime(
            mock_exchange,
            interval_minutes=5,
            crash_threshold_pct=1.0,
            analyzer=None,
            fng_index=None,
        )

        self.assertFalse(blocked2)
        self.assertEqual(regime2, "NORMAL")
        self.assertIn("Groq 조정경계(위험도 60<65, 정상유지): 단기 숨고르기", reason2)

        # Groq 시장 분석에서 CAUTION_PULLBACK(위험도 65 >= 65) 판정 시 RISK_OFF 격상 검증
        # 연속 2봉 히스테리시스 정책상 1회차는 NORMAL로 보류되고, 2회 연속 확인 시 RISK_OFF로 전환된다.
        service._cached_data = {
            "regime": "CAUTION_PULLBACK",
            "risk_score": 65,
            "market_summary": "단기 조정 위험 확대",
            "analyzed_at": time.time(),
        }

        dummy_candles_5m = [{"trade_price": 95000000.0, "opening_price": 95000000.0, "high_price": 95100000.0, "low_price": 94900000.0} for _ in range(20)]
        dummy_candles_1h = [{"trade_price": 95000000.0, "opening_price": 95000000.0, "high_price": 95100000.0, "low_price": 94900000.0} for _ in range(50)]

        mock_exchange.get_candles.side_effect = [dummy_candles_5m, dummy_candles_1h]
        blocked3_first, regime3_first, reason3_first = orchestrator.classify_market_regime(
            mock_exchange,
            interval_minutes=5,
            crash_threshold_pct=1.0,
            analyzer=None,
            fng_index=None,
        )

        self.assertFalse(blocked3_first)
        self.assertEqual(regime3_first, "NORMAL")
        self.assertIn("Groq: 단기 조정 위험 확대", reason3_first)

        mock_exchange.get_candles.side_effect = [dummy_candles_5m, dummy_candles_1h]
        blocked3, regime3, reason3 = orchestrator.classify_market_regime(
            mock_exchange,
            interval_minutes=5,
            crash_threshold_pct=1.0,
            analyzer=None,
            fng_index=None,
        )

        self.assertFalse(blocked3)
        self.assertEqual(regime3, "RISK_OFF")
        self.assertIn("Groq: 단기 조정 위험 확대", reason3)

    def test_concurrent_update_deduplication(self):
        """동시에 update_intelligence 호출 시 중복 실행되지 않고 기존 작업이 완료될 때까지 단일 실행만 보장되는지 검증"""
        service = MarketIntelligenceService(exchange_scope="bithumb", data_dir=self.temp_dir)
        service.groq_provider = MagicMock()
        service.groq_provider.is_available = True

        call_count = 0
        def slow_complete_json(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            time.sleep(0.05)
            return GroqResult(
                value={"regime": "NORMAL", "risk_score": 40, "recommended_cash_ratio": 0.3, "market_summary": "정상", "action_guideline": "유지"},
                model="test-model",
                success=True,
                latency_sec=0.05,
            )

        service.groq_provider.complete_json = slow_complete_json

        candles_1h = [{"trade_price": 95000000.0} for _ in range(20)]

        # 2개의 스레드에서 동시에 update_intelligence 호출
        t1 = threading.Thread(target=service.update_intelligence, args=(candles_1h, None, None, False))
        t2 = threading.Thread(target=service.update_intelligence, args=(candles_1h, None, None, False))

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # 동시에 실행된 두 요청 중 하나는 _is_updating 락에 걸려 complete_json이 1회만 호출되어야 함
        self.assertEqual(call_count, 1)

    def test_macro_regime_injected_into_prompt(self):
        """BTC 1D EMA100 거시 레짐 상태가 Groq 분석 프롬프트에 정확히 주입되는지 검증합니다."""
        service = MarketIntelligenceService(exchange_scope="upbit", data_dir=self.temp_dir)
        service.groq_provider = MagicMock()
        service.groq_provider.is_available = True
        service.groq_provider.complete_json.return_value = GroqResult(
            value={
                "regime": "CAUTION_PULLBACK",
                "risk_score": 62,
                "recommended_cash_ratio": 0.6,
                "market_summary": "일봉 1D EMA100 하회(MACRO_BEAR) 속 단기 반등 경계 구간",
                "action_guideline": "보수적 관망 유지",
            },
            model="test-model",
            success=True,
            latency_sec=0.1,
            status_code=200,
        )

        candles_1h = [{"trade_price": 67000000.0} for _ in range(25)]
        macro_state = {
            "macro_regime": "MACRO_BEAR",
            "btc_close": 66164000.0,
            "ema100": 90247367.09,
            "gap_pct": -26.69,
            "allow_trend_swing": False,
            "reason": "BTC 일봉 확정 종가 66,164,000원 < 1D EMA100 90,247,367원 (-26.69%)",
        }

        result = service.update_intelligence(
            btc_candles_1h=candles_1h,
            fng_index={"desc": "15점 (극단적 공포)"},
            background=False,
            macro_regime_state=macro_state,
        )

        self.assertIsNotNone(result)
        prompt_sent = service.groq_provider.complete_json.call_args.args[0]
        from strategy_engine import StrategyPolicy
        ema_period = StrategyPolicy.MACRO_BTC_EMA_PERIOD
        self.assertIn(f"일봉 거시 레짐 스위치 (1D EMA{ema_period})", prompt_sent)
        self.assertIn("MACRO_BEAR (신규 추세 스윙 차단)", prompt_sent)
        self.assertIn("66,164,000원", prompt_sent)
        self.assertIn("90,247,367원", prompt_sent)
        self.assertIn("-26.69%", prompt_sent)
        self.assertIn("거시·단기 정합성 규칙", prompt_sent)
        # 대시보드 배지 표시용 macro_regime 요약 필드가 캐시/저장 결과에 포함되는지 검증
        self.assertIn("macro_regime", result)
        self.assertEqual(result["macro_regime"]["macro_regime"], "MACRO_BEAR")
        self.assertFalse(result["macro_regime"]["allow_trend_swing"])
        self.assertEqual(result["macro_regime"]["btc_close"], 66164000.0)
        self.assertEqual(result["macro_regime"]["ema100"], 90247367.09)
        self.assertEqual(result["macro_regime"]["gap_pct"], -26.69)

    def test_macro_regime_missing_fallback_text(self):
        """거시 레짐 상태가 없을 때에도 안전하게 기본 문구가 주입되는지 검증합니다."""
        service = MarketIntelligenceService(exchange_scope="upbit", data_dir=self.temp_dir)
        service.groq_provider = MagicMock()
        service.groq_provider.is_available = True
        service.groq_provider.complete_json.return_value = GroqResult(
            value={
                "regime": "NORMAL",
                "risk_score": 50,
                "recommended_cash_ratio": 0.3,
                "market_summary": "정상",
                "action_guideline": "유지",
            },
            model="test-model",
            success=True,
            latency_sec=0.1,
            status_code=200,
        )

        candles_1h = [{"trade_price": 67000000.0} for _ in range(25)]
        service.update_intelligence(btc_candles_1h=candles_1h, background=False)

        prompt_sent = service.groq_provider.complete_json.call_args.args[0]
        self.assertIn("일봉 거시 레짐 데이터 없음", prompt_sent)

    def test_periodic_updater_accepts_4_tuple(self):
        """정기 갱신 data_fetcher가 4-튜플(macro_regime_state 포함)을 반환할 때 정상 전달되는지 검증합니다."""
        service = MarketIntelligenceService(exchange_scope="upbit", data_dir=self.temp_dir)
        service.groq_provider = MagicMock()
        service.groq_provider.is_available = True
        done = threading.Event()

        def fake_update(c1h, c4h, fng, background=False, macro_regime_state=None):
            self.assertEqual(macro_regime_state.get("macro_regime"), "MACRO_BEAR")
            done.set()
            return None

        service.update_intelligence = fake_update  # type: ignore[method-assign]
        macro_state = {"macro_regime": "MACRO_BEAR", "allow_trend_swing": False}
        service.start_periodic_updater(
            interval_sec=0.05,
            data_fetcher=lambda: ([{"trade_price": 1.0}] * 15, None, None, macro_state),
        )
        self.assertTrue(done.wait(timeout=2.0))
        service.stop_periodic_updater()


if __name__ == "__main__":
    unittest.main()

