import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from backtest_runner import BacktestRunner
from strategy_engine import StrategyPolicy


class FakeBacktestApi:
    """네트워크 없이 결정적 캔들 데이터를 반환하는 테스트용 API 스텁."""

    def get_candles(self, unit: int = 5, count: int = 200, market: str = "KRW-BTC", to=None):
        candles = []
        base = 100_000.0 if market == "KRW-BTC" else 10_000.0
        latest = datetime.fromisoformat(to) - timedelta(minutes=unit) if to else datetime(2026, 12, 3, tzinfo=timezone.utc)
        for i in range(count):
            price = base + (i % 10) * 100.0
            candles.append(
                {
                    "market": market,
                    "opening_price": price,
                    "high_price": price * 1.01,
                    "low_price": price * 0.99,
                    "trade_price": price * 1.005,
                    "candle_acc_trade_volume": 1000.0,
                    "candle_acc_trade_price": price * 1000.0,
                    "candle_date_time_utc": (latest - timedelta(minutes=unit * i)).isoformat(),
                    "candle_date_time_kst": f"2026-12-03T{(i % 24):02d}:00:00",
                }
            )
        return candles


class BacktestRunnerTests(unittest.TestCase):
    """대시보드 백테스트 비교 실행기 단위 테스트"""

    def test_comparison_job_completes_and_restores_strategy_policy(self):
        orig_trailing_start = StrategyPolicy.TRAILING_START_PCT
        runner = BacktestRunner(api_factory=lambda ex: FakeBacktestApi())

        start_res = runner.start_comparison_job(
            exchange="upbit",
            current_params={"TRAILING_START_PCT": orig_trailing_start},
            candidate_params={"TRAILING_START_PCT": 0.05},
            days=1,
            markets=["KRW-BTC", "KRW-ETH"],
        )
        self.assertTrue(start_res["success"])
        job_id = start_res["job_id"]

        final_status = None
        for _ in range(50):
            st = runner.get_job_status(job_id)
            if st["status"] in ("done", "error"):
                final_status = st
                break
            time.sleep(0.05)

        self.assertIsNotNone(final_status)
        self.assertEqual(final_status["status"], "done", msg=final_status)
        self.assertIn("baseline", final_status)
        self.assertIn("candidate", final_status)
        self.assertIn("delta", final_status)
        # 시뮬레이션 종료 후 전역 StrategyPolicy 값이 반드시 원복되어야 한다.
        self.assertEqual(StrategyPolicy.TRAILING_START_PCT, orig_trailing_start)

    def test_swing_job_calls_portfolio_with_confirmed_bars(self):
        """대시보드 작업 옵션이 비교 양쪽의 스윙 실행에 전달되는지 검증한다."""
        class TimestampedApi(FakeBacktestApi):
            def get_candles(self, unit=5, count=200, market="KRW-BTC", to=None):
                if to:
                    return []
                bars = super().get_candles(unit, 40, market)
                start = datetime(2020, 1, 1, tzinfo=timezone.utc)
                for i, row in enumerate(bars):
                    row["candle_date_time_utc"] = (start - timedelta(minutes=5*i)).isoformat()
                return bars

        runner = BacktestRunner(api_factory=lambda exchange: TimestampedApi())
        with patch("backtest_runner.QuantBacktester.run_portfolio_backtest",
                   return_value={"candles_tested": 15, "total_return_pct": -0.65}) as run:
            job = runner.start_comparison_job(days=1, markets=["KRW-BTC", "KRW-ETH"], entry_type="SWING")
            for _ in range(50):
                status = runner.get_job_status(job["job_id"])
                if status["status"] in {"done", "error"}:
                    break
                time.sleep(0.02)
        self.assertEqual(status["status"], "done", status)
        self.assertEqual(status["entry_type"], "SWING")
        self.assertEqual(status["candles_tested"], 15)
        self.assertEqual(status["baseline"]["return_pct"], -0.65)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["entry_type"], "SWING")
            self.assertEqual(len(call.kwargs["btc_candles"]), 40)

    def test_concurrent_job_is_rejected_with_busy(self):
        runner = BacktestRunner(api_factory=lambda ex: FakeBacktestApi())
        gate = threading.Event()

        def slow_worker(*args, **kwargs):
            try:
                gate.wait(timeout=2.0)
            finally:
                runner._exec_lock.release()

        with patch.object(runner, "_run_worker", side_effect=slow_worker):
            first = runner.start_comparison_job(exchange="upbit", days=1)
            second = runner.start_comparison_job(exchange="upbit", days=1)
            gate.set()

        self.assertTrue(first["success"])
        self.assertFalse(second["success"])
        self.assertEqual(second["status"], "busy")


if __name__ == "__main__":
    unittest.main()
