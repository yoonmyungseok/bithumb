"""scripts/recovery_shadow_report.py 읽기 전용 단위 테스트."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import recovery_shadow_report as report  # noqa: E402


def _create_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE strategy_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_ts REAL,
                exchange TEXT,
                market TEXT,
                action TEXT,
                policy_mode TEXT,
                block_reasons_json TEXT,
                payload_json TEXT
            )
            """
        )
        rows = [
            # 같은 (KRW-BTC, 4h 봉) 중복 2건 -> dedup 시 최초 1건만 남아야 함
            (
                1798245000.0, "upbit", "KRW-BTC", "SHADOW_RECOVERY_SWING", "MACRO_RECOVERY_OBSERVE", "[]",
                json.dumps({
                    "macro_regime": "MACRO_BEAR",
                    "completed_4h_utc": "2026-12-26T00:00:00",
                    "is_major": True,
                    "current_price": 100.0,
                    "exit_plan": {"stop_loss": 97.0, "tp1_pct": 0.06, "target_price": 110.5},
                }),
            ),
            (
                1798245300.0, "upbit", "KRW-BTC", "SHADOW_RECOVERY_SWING", "MACRO_RECOVERY_OBSERVE", "[]",
                json.dumps({
                    "macro_regime": "MACRO_BEAR",
                    "completed_4h_utc": "2026-12-26T00:00:00",
                    "is_major": True,
                    "current_price": 101.0,
                    "exit_plan": {"stop_loss": 98.0, "tp1_pct": 0.06, "target_price": 111.0},
                }),
            ),
            # 알트 1건
            (
                1798245600.0, "upbit", "KRW-XRP", "SHADOW_RECOVERY_SWING", "MACRO_RECOVERY_OBSERVE", "[]",
                json.dumps({
                    "macro_regime": "MACRO_BEAR",
                    "completed_4h_utc": "2026-12-26T00:00:00",
                    "is_major": False,
                    "current_price": 50.0,
                    "exit_plan": {"stop_loss": 47.0, "tp1_pct": 0.08, "target_price": 60.0},
                }),
            ),
            # 다른 액션은 제외되어야 함
            (
                1798245900.0, "upbit", "KRW-ETH", "SHADOW_MR_BUY", "MEAN_REVERSION_OBSERVE", "[]",
                json.dumps({"current_price": 200.0}),
            ),
        ]
        conn.executemany(
            """
            INSERT INTO strategy_decisions
            (decision_ts, exchange, market, action, policy_mode, block_reasons_json, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


class RecoveryShadowReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "trading.db"
        _create_sample_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_dedup_and_majors_only(self):
        events = report.load_shadow_events(self.db_path)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["market"], "KRW-BTC")
        self.assertEqual(events[0]["entry_price"], 100.0)  # 최초 기록 유지
        self.assertEqual(events[1]["market"], "KRW-XRP")

        all_events = report.load_shadow_events(self.db_path, dedup=False)
        self.assertEqual(len(all_events), 3)

        majors = report.load_shadow_events(self.db_path, majors_only=True)
        self.assertEqual(len(majors), 1)
        self.assertEqual(majors[0]["market"], "KRW-BTC")

    def test_evaluate_forward_candles_sl_first_and_tp_and_timestop(self):
        # 같은 봉에서 SL과 TP를 동시에 터치하면 보수적으로 SL 우선
        both = [{"low_price": 96.0, "high_price": 112.0, "trade_price": 105.0}]
        res_sl = report.evaluate_forward_candles(both, 100.0, 97.0, 110.5, tp1_pct=0.06)
        self.assertEqual(res_sl["outcome"], "SL")
        self.assertEqual(res_sl["ret_pct"], -3.0)

        # TP1 거친 후 TP 도달
        tp_bars = [
            {"low_price": 99.0, "high_price": 107.0, "trade_price": 106.0},
            {"low_price": 104.0, "high_price": 111.0, "trade_price": 110.8},
        ]
        res_tp = report.evaluate_forward_candles(tp_bars, 100.0, 97.0, 110.5, tp1_pct=0.06)
        self.assertEqual(res_tp["outcome"], "TP")
        self.assertTrue(res_tp["tp1_hit"])
        self.assertEqual(res_tp["ret_pct"], 10.5)

        # 90봉 도달 미청산 -> TIME_STOP_15D
        flat = [{"low_price": 99.0, "high_price": 101.0, "trade_price": 102.0} for _ in range(90)]
        res_ts = report.evaluate_forward_candles(flat, 100.0, 97.0, 110.5, max_bars=90)
        self.assertEqual(res_ts["outcome"], "TIME_STOP_15D")
        self.assertEqual(res_ts["ret_pct"], 2.0)

    def test_summarize_group_formats_metrics(self):
        items = [
            {"outcome": "TP", "ret_pct": 10.0, "mfe_pct": 11.0, "mae_pct": -1.0},
            {"outcome": "SL", "ret_pct": -5.0, "mfe_pct": 1.0, "mae_pct": -5.0},
            {"outcome": "OPEN", "ret_pct": 2.0, "mfe_pct": 2.0, "mae_pct": -0.5},
        ]
        text = report.summarize_group(items, "전체 종료 표본")
        self.assertIn("n=2", text)
        self.assertIn("승률=50.0%", text)
        self.assertIn("PF=2.00", text)

    def test_round_trip_fee_deduction_and_monthly_summary(self):
        tp_bars = [{"low_price": 99.0, "high_price": 111.0, "trade_price": 110.8}]
        res_fee = report.evaluate_forward_candles(
            tp_bars, 100.0, 97.0, 110.5, round_trip_fee_pct=0.20,
        )
        self.assertEqual(res_fee["outcome"], "TP")
        self.assertEqual(res_fee["ret_pct"], 10.3)

        self.assertEqual(report._resolve_month_key({"completed_4h_utc": "2026-12-26T00:00:00"}), "2026-12")
        lines = report.summarize_by_month({
            "2026-12": [{"outcome": "TP", "ret_pct": 10.0, "mfe_pct": 11.0, "mae_pct": -1.0}],
            "2026-11": [{"outcome": "SL", "ret_pct": -3.0, "mfe_pct": 1.0, "mae_pct": -3.0}],
        })
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("[월별 2026-11]"))
        self.assertTrue(lines[1].startswith("[월별 2026-12]"))


if __name__ == "__main__":
    unittest.main()
