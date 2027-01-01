"""scripts/mr_shadow_report.py 읽기 전용 단위 테스트."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import mr_shadow_report as report  # noqa: E402


def _create_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE strategy_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_ts TEXT,
                exchange TEXT,
                market TEXT,
                action TEXT,
                policy_mode TEXT,
                payload_json TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO strategy_decisions
            (decision_ts, exchange, market, action, policy_mode, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-12-30T04:00:00",
                "upbit",
                "KRW-BTC",
                "SHADOW_MR_BUY",
                "MEAN_REVERSION_OBSERVE",
                json.dumps({
                    "macro_regime": "MACRO_BEAR",
                    "current_price": 100.0,
                    "mr_signal": {
                        "rsi_wilder": 22.1,
                        "bb_z": -2.4,
                        "stop_loss": 95.0,
                        "target_price": 107.5,
                    },
                }),
            ),
        )
        # 다른 액션은 제외되어야 한다.
        conn.execute(
            """
            INSERT INTO strategy_decisions
            (decision_ts, exchange, market, action, policy_mode, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("2026-12-30T05:00:00", "upbit", "KRW-ETH", "SHADOW_RECOVERY_SWING", "MACRO_RECOVERY_OBSERVE", "{}"),
        )
        conn.commit()
    finally:
        conn.close()


class MrShadowReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "trading.db"
        _create_sample_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_shadow_events_filters_action(self):
        events = report.load_shadow_events(self.db_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["market"], "KRW-BTC")
        self.assertEqual(events[0]["decision_ts"], "2026-12-30T04:00:00")

    def test_fetch_forward_outcome_uses_utc_and_1h_candle_cache(self):
        # naive ISO 문자열("2026-12-30T04:00:00")은 UTC로 해석되어야 한다.
        # 이전 봉(2026-12-30T02:00:00)은 저가가 SL(95.0) 이하이지만 제외되어야 한다.
        api_candles_desc = [
            {"candle_date_time_utc": "2026-12-30T06:00:00", "low_price": 101.0, "high_price": 109.0, "trade_price": 108.0},
            {"candle_date_time_utc": "2026-12-30T05:00:00", "low_price": 99.0, "high_price": 102.0, "trade_price": 101.0},
            {"candle_date_time_utc": "2026-12-30T04:00:00", "low_price": 98.0, "high_price": 101.0, "trade_price": 100.0},
            {"candle_date_time_utc": "2026-12-30T02:00:00", "low_price": 90.0, "high_price": 99.0, "trade_price": 96.0},
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = api_candles_desc
        mock_resp.raise_for_status.return_value = None

        cache: dict[str, list[dict]] = {}
        with patch.object(report.requests, "get", return_value=mock_resp) as mock_get:
            out1 = report.fetch_forward_outcome(
                "KRW-BTC",
                "2026-12-30T04:00:00",
                100.0,
                95.0,
                107.5,
                candle_cache=cache,
                request_interval_sec=0.0,
            )
            out2 = report.fetch_forward_outcome(
                "KRW-BTC",
                "2026-12-30T05:00:00",
                101.0,
                95.0,
                107.5,
                candle_cache=cache,
                request_interval_sec=0.0,
            )

        self.assertEqual(mock_get.call_count, 1)
        self.assertIsNotNone(out1)
        self.assertEqual(out1["outcome"], "TP")
        self.assertEqual(out1["bars_forward"], 2)
        self.assertEqual(out1["ret_pct"], 7.5)
        self.assertIsNotNone(out2)
        self.assertEqual(out2["outcome"], "TP")
        self.assertEqual(out2["bars_forward"], 1)

    def test_fetch_forward_outcome_fetches_older_range_on_cache_miss(self):
        recent_desc = [
            {"candle_date_time_utc": "2026-12-30T08:00:00", "low_price": 99.0, "high_price": 101.0, "trade_price": 100.0},
        ]
        older_desc = [
            {"candle_date_time_utc": "2026-12-10T01:00:00", "low_price": 99.0, "high_price": 108.0, "trade_price": 107.5},
            {"candle_date_time_utc": "2026-12-10T00:00:00", "low_price": 98.0, "high_price": 101.0, "trade_price": 100.0},
        ]
        r1, r2 = MagicMock(), MagicMock()
        r1.json.return_value = recent_desc
        r2.json.return_value = older_desc

        cache: dict[str, list[dict]] = {}
        with patch.object(report.requests, "get", side_effect=[r1, r2]) as mock_get:
            out = report.fetch_forward_outcome(
                "KRW-BTC",
                "2026-12-10T00:00:00",
                100.0,
                95.0,
                107.5,
                candle_cache=cache,
                request_interval_sec=0.0,
            )

        self.assertEqual(mock_get.call_count, 2)
        self.assertIn("to", mock_get.call_args_list[1].kwargs["params"])
        self.assertIsNotNone(out)
        self.assertEqual(out["outcome"], "TP")

    def test_main_passes_candle_cache_and_request_interval(self):
        fake_outcome = {
            "bars_forward": 1,
            "outcome": "TP",
            "ret_pct": 7.5,
            "mfe_pct": 8.0,
            "mae_pct": -1.0,
        }
        with patch.object(report, "fetch_forward_outcome", return_value=fake_outcome) as mock_fetch, \
             patch.object(
                 sys,
                 "argv",
                 [
                     "mr_shadow_report.py",
                     "--db",
                     str(self.db_path),
                     "--fetch-outcomes",
                     "--request-interval-sec",
                     "0.25",
                 ],
             ):
            rc = report.main()

        self.assertEqual(rc, 0)
        mock_fetch.assert_called_once()
        self.assertIsInstance(mock_fetch.call_args.kwargs["candle_cache"], dict)
        self.assertEqual(mock_fetch.call_args.kwargs["request_interval_sec"], 0.25)


if __name__ == "__main__":
    unittest.main()
