import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from analytics_service import AnalyticsService


class AnalyticsServiceTests(unittest.TestCase):
    """전략 진단 분석 서비스(병목 퍼널 & 장기 KPI) 단위 테스트"""

    def _create_sample_db(self, db_path: str) -> None:
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE strategy_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_ts REAL,
                exchange TEXT,
                cycle_id TEXT,
                market TEXT,
                action TEXT,
                policy_mode TEXT,
                block_reasons_json TEXT,
                payload_json TEXT,
                created_at TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE trade_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exchange TEXT,
                market TEXT,
                entry_time TEXT,
                exit_time TEXT,
                entry_price REAL,
                exit_price REAL,
                pnl_krw REAL,
                pnl_pct REAL,
                hold_duration_min INTEGER,
                exit_reason TEXT,
                strategy_tags TEXT,
                market_regime TEXT,
                btc_trend TEXT,
                factor_scores TEXT,
                raw_data TEXT,
                created_at TEXT
            )
            """
        )

        now_ts = time.time()
        decisions = [
            (now_ts - 60, "upbit", "c1", "KRW-BTC", "BLOCKED", "SAFETY", json.dumps(["REST 대사 대기"]), "{}"),
            (
                now_ts - 50,
                "upbit",
                "c1",
                "KRW-ETH",
                "HOLD",
                "STANDARD",
                json.dumps(["1차 퀀트 관망 대기: 하드게이트 차단, 알파스코어 45점, MACD가속도 비양수차단"]),
                json.dumps({"candidate": {"alpha_score": 45}}),
            ),
            (
                now_ts - 40,
                "upbit",
                "c1",
                "KRW-SOL",
                "HOLD",
                "STANDARD",
                json.dumps(["모멘텀 확장 후반 추격 기준 미충족 | 알파스코어 62점"]),
                json.dumps({"candidate": {"alpha_score": 62}}),
            ),
            (
                now_ts - 30,
                "upbit",
                "c1",
                "KRW-XRP",
                "BUY_SUBMITTED",
                "STANDARD",
                json.dumps([]),
                json.dumps({"candidate": {"alpha_score": 78}}),
            ),
        ]
        cur.executemany(
            "INSERT INTO strategy_decisions (decision_ts, exchange, cycle_id, market, action, policy_mode, block_reasons_json, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            decisions,
        )

        trades = [
            ("upbit", "KRW-BTC", "", "2026-12-03 10:00:00", 100.0, 103.0, 3000.0, 3.0, 25, "1차 분할익절", "", "BULL_TREND"),
            ("upbit", "KRW-ETH", "", "2026-12-03 14:00:00", 100.0, 98.0, -2000.0, -2.0, 45, "손절 방어", "", "RISK_OFF"),
            ("upbit", "KRW-SOL", "", "2026-12-03 15:00:00", 100.0, 99.0, -500.0, -1.0, 0, "", "", ""),
        ]
        cur.executemany(
            "INSERT INTO trade_memory (exchange, market, entry_time, exit_time, entry_price, exit_price, pnl_krw, pnl_pct, hold_duration_min, exit_reason, strategy_tags, market_regime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            trades,
        )
        conn.commit()
        conn.close()

    def test_entry_funnel_and_kpi_aggregation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "trading.db")
            self._create_sample_db(db_path)

            svc = AnalyticsService(exchange="upbit", db_path=db_path, cache_ttl_sec=0.0)
            funnel = svc.get_entry_funnel(days=14)
            self.assertEqual(funnel["total_scans"], 4)
            self.assertEqual(funnel["buy_executed"], 1)
            stage_map = {s["key"]: s["count"] for s in funnel["stages"]}
            self.assertEqual(stage_map["total_scans"], 4)
            self.assertEqual(stage_map["safety_budget"], 3)
            self.assertEqual(stage_map["buy_executed"], 1)
            self.assertTrue(len(funnel["top_block_reasons"]) >= 2)
            hist_map = {h["bucket"]: h["count"] for h in funnel["alpha_histogram"]}
            self.assertEqual(hist_map["40~49"], 1)
            self.assertEqual(hist_map["60~69"], 1)
            self.assertEqual(hist_map["70+"], 1)

            kpi = svc.get_kpi_matrix(days=0)
            self.assertEqual(kpi["summary"]["total_trades"], 3)
            self.assertEqual(kpi["summary"]["win_trades"], 1)
            self.assertEqual(kpi["summary"]["total_pnl_krw"], 500.0)
            exit_labels = {x["label"] for x in kpi["by_exit_reason"]}
            self.assertIn("1차 분할익절", exit_labels)
            self.assertIn("손절 방어", exit_labels)
            self.assertIn("미분류(구버전)", exit_labels)

    def test_missing_db_returns_safe_empty_structure(self):
        svc = AnalyticsService(exchange="upbit", db_path="/nonexistent/path/trading.db", cache_ttl_sec=0.0)
        funnel = svc.get_entry_funnel(days=14)
        kpi = svc.get_kpi_matrix(days=90)
        self.assertEqual(funnel["total_scans"], 0)
        self.assertEqual(kpi["summary"]["total_trades"], 0)


if __name__ == "__main__":
    unittest.main()
