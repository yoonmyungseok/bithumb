"""Phase 2 백테스트 결정성 · 안전 오버라이드 · KPI 정합화 회귀 테스트."""

from __future__ import annotations

import datetime
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backtest_runner import CONFIG_TO_POLICY_MAP, BacktestRunner
from confirmed_fill_performance import format_24h_quant_telegram_block, get_24h_quant_summary
from strategy_engine import StrategyPolicy, get_time_stop_bars_5m, is_night_session
from trade_memory import TradeMemoryManager


class Phase2FixesTests(unittest.TestCase):
    def test_p2_1_fee_rate_matches_upbit_standard(self):
        """StrategyPolicy.FEE_RATE가 업비트 KRW 마켓 표준(0.0005)으로 통일되었는지 검증."""
        self.assertAlmostEqual(StrategyPolicy.FEE_RATE, 0.0005)

    def test_p2_1_time_stop_bars_respects_eval_dt_deterministically(self):
        """get_time_stop_bars_5m()이 현재 벽시계가 아닌 eval_dt 기준으로 결정론적 반환되는지 검증."""
        night_dt = datetime.datetime(2026, 12, 25, 2, 0, 0)
        day_dt = datetime.datetime(2026, 12, 25, 14, 0, 0)
        self.assertTrue(is_night_session(night_dt))
        self.assertFalse(is_night_session(day_dt))
        night_bars = get_time_stop_bars_5m("BULL_TREND", eval_dt=night_dt)
        day_bars = get_time_stop_bars_5m("BULL_TREND", eval_dt=day_dt)
        self.assertNotEqual(night_bars, day_bars)
        self.assertEqual(night_bars, get_time_stop_bars_5m("BULL_TREND", is_night=True))
        self.assertEqual(day_bars, get_time_stop_bars_5m("BULL_TREND", is_night=False))

    def test_p2_1_backtest_runner_nested_exposure_override_and_restore(self):
        """CONFIG_TO_POLICY_MAP의 MAX_TOTAL_EXPOSURE_PCT가 REGIME_MAX_EXPOSURE.NORMAL에 반영되고 원복되는지 검증."""
        self.assertEqual(CONFIG_TO_POLICY_MAP["MAX_TOTAL_EXPOSURE_PCT"], "REGIME_MAX_EXPOSURE.NORMAL")
        orig_normal = StrategyPolicy.REGIME_MAX_EXPOSURE["NORMAL"]
        prev = BacktestRunner._apply_policy_overrides({"MAX_TOTAL_EXPOSURE_PCT": 0.55})
        try:
            self.assertAlmostEqual(StrategyPolicy.REGIME_MAX_EXPOSURE["NORMAL"], 0.55)
        finally:
            BacktestRunner._restore_policy_overrides(prev)
        self.assertAlmostEqual(StrategyPolicy.REGIME_MAX_EXPOSURE["NORMAL"], orig_normal)

    def test_p2_2_24h_summary_no_hardcoded_equity_and_counts_even_trades(self):
        """daily_stats 미존재 시 120만원 하드코딩 없이 None을 반환하고 0원 손익 거래를 even_trades로 집계하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "trading.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE trade_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exchange TEXT, market TEXT, entry_time TEXT, exit_time TEXT,
                    entry_price REAL, exit_price REAL, pnl_krw REAL, pnl_pct REAL,
                    hold_duration_min REAL, exit_reason TEXT, strategy_tags TEXT,
                    market_regime TEXT, btc_trend TEXT, factor_scores TEXT, raw_data TEXT,
                    created_at TEXT, trade_id TEXT
                )
                """
            )
            conn.execute("CREATE TABLE daily_stats (date TEXT, start_equity REAL)")
            conn.executemany(
                "INSERT INTO trade_memory (exchange, market, exit_time, pnl_krw, raw_data) VALUES (?, ?, ?, ?, ?)",
                [
                    ("upbit", "KRW-BTC", "2026-12-25 10:00:00", 1000.0, "{}"),
                    ("upbit", "KRW-ETH", "2026-12-25 11:00:00", -500.0, "{}"),
                    ("upbit", "KRW-XRP", "2026-12-25 12:00:00", 0.0, "{}"),
                ],
            )
            conn.commit()
            conn.close()

            orig_connect = sqlite3.connect
            with patch("sqlite3.connect", side_effect=lambda *_args, **_kw: orig_connect(db_path)):
                summary = get_24h_quant_summary("upbit", end_dt=datetime.datetime(2026, 12, 26, 8, 59, 59))
            self.assertEqual(summary["total_trades"], 3)
            self.assertEqual(summary["win_trades"], 1)
            self.assertEqual(summary["loss_trades"], 1)
            self.assertEqual(summary["even_trades"], 1)
            self.assertEqual(summary["win_trades"] + summary["loss_trades"] + summary["even_trades"], 3)
            self.assertIsNone(summary["pnl_pct"])
            self.assertIsNone(summary["mdd_pct"])

            block = format_24h_quant_telegram_block(summary)
            self.assertIn("기준 자산 미확보", block)

    def test_p2_2_trade_memory_position_stats_does_not_merge_missing_position_id_by_market(self):
        """position_id 누락 시 동일 마켓의 서로 다른 거래를 하나의 포지션으로 병합하지 않는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = TradeMemoryManager(data_dir=tmpdir, exchange_scope="upbit")
            mgr.trades = [
                {"exchange": "upbit", "market": "KRW-BTC", "trade_id": "t1", "exit_time": "2026-12-20 10:00:00", "pnl_krw": 1000.0, "fee": 50.0},
                {"exchange": "upbit", "market": "KRW-BTC", "trade_id": "t2", "exit_time": "2026-12-21 10:00:00", "pnl_krw": -500.0, "fee": 50.0},
            ]
            mgr._save_memory()
            stats = mgr.get_position_level_stats()
            self.assertEqual(stats["total_positions"], 2)


if __name__ == "__main__":
    unittest.main()
