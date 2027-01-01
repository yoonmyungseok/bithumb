"""통합형 외부 시장 환경 + 봇 대응 복기 리포트 생성기 단위 테스트."""

from __future__ import annotations

import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import market_context_reporter as mcr


class TestMarketContextReporter(unittest.TestCase):
    """MarketContextReportGenerator 및 보조 함수 검증."""

    def test_normalize_block_reason(self) -> None:
        self.assertEqual(
            mcr._normalize_block_reason("1차 퀀트 관망 대기: 하드게이트 차단, 알파스코어 44점"),
            "1차 퀀트 관망 대기",
        )
        self.assertEqual(
            mcr._normalize_block_reason("모멘텀 확장 후반 추격 기준 미충족(필요 알파 75점) | 1차 퀀트 관망 대기"),
            "모멘텀 확장 후반 추격 기준 미충족",
        )
        self.assertEqual(mcr._normalize_block_reason(""), "기타 사유")

    def test_analyze_bot_decisions_aggregates_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "trading.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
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
                    created_at TEXT
                )
                """
            )
            ts_in = datetime.datetime(2026, 12, 9, 1, 0, 0, tzinfo=mcr.KST).timestamp()
            ts_out = datetime.datetime(2026, 12, 7, 1, 0, 0, tzinfo=mcr.KST).timestamp()
            conn.execute(
                "INSERT INTO strategy_decisions (decision_ts, exchange, market, action, policy_mode, block_reasons_json) VALUES (?, ?, ?, ?, ?, ?)",
                (ts_in, "upbit", "KRW-BTC", "HOLD", "STANDARD", json.dumps(["1차 퀀트 관망 대기: 알파스코어 부족"])),
            )
            conn.execute(
                "INSERT INTO strategy_decisions (decision_ts, exchange, market, action, policy_mode, block_reasons_json) VALUES (?, ?, ?, ?, ?, ?)",
                (ts_in, "upbit", "KRW-ETH", "BUY", "STANDARD", json.dumps([])),
            )
            conn.execute(
                "INSERT INTO strategy_decisions (decision_ts, exchange, market, action, policy_mode, block_reasons_json) VALUES (?, ?, ?, ?, ?, ?)",
                (ts_out, "upbit", "KRW-XRP", "HOLD", "DEFENSIVE", json.dumps(["과거 기간 데이터"])),
            )
            conn.commit()
            conn.close()

            res = mcr.analyze_bot_decisions(
                db_path,
                "2026-12-08 09:00:00",
                "2026-12-09 08:59:59",
            )
            self.assertTrue(res["available"])
            self.assertEqual(res["total_decisions"], 2)
            self.assertEqual(res["action_counts"], {"HOLD": 1, "BUY": 1})
            self.assertEqual(res["top_block_reasons"], [("1차 퀀트 관망 대기", 1)])

    def test_generate_template_fallback_and_exchange_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "reports"
            gen = mcr.MarketContextReportGenerator(
                output_dir=out_dir,
                gemini_api_key="",
                groq_api_key="",
                enabled_exchanges=["upbit"],
            )

            fake_ext = {
                "btc_macro": {
                    "open": 64000000.0,
                    "high": 66000000.0,
                    "low": 63500000.0,
                    "close": 65500000.0,
                    "change_pct": 2.34,
                    "summary": "02:00 급등(+1.15%)",
                },
                "krw_btc_price": 65500000.0,
                "global_btc_usd": 49500.0,
                "global_btc_source": "binance",
                "usd_krw_rate": 1315.0,
                "fx_source": "open.er-api",
                "kimchi_premium_pct": 0.63,
                "kimchi_status": "NORMAL",
                "kimchi_label": "정상 (+0.63%)",
                "fear_and_greed": {"available": True, "value": 28, "classification": "Fear", "prev_value": 25, "delta": 3},
                "derivatives": {"available": True, "funding_rate_pct": 0.0102, "open_interest_btc": 81234.56},
                "calendar": {"upcoming_events_24h": []},
            }
            fake_bot = {
                "exchange": "upbit",
                "label": "업비트 (Upbit)",
                "intelligence": {
                    "regime": "BULL_TREND",
                    "risk_score": 35,
                    "recommended_cash_ratio": 0.3,
                    "market_summary": "단기 정배열",
                    "action_guideline": "비중 유지",
                },
                "decisions": {
                    "available": True,
                    "total_decisions": 120,
                    "action_counts": {"HOLD": 119, "BUY": 1},
                    "policy_mode_counts": {"STANDARD": 120},
                    "top_block_reasons": [("1차 퀀트 관망 대기", 119)],
                },
                "trades": {
                    "total_trades": 1,
                    "win_trades": 1,
                    "loss_trades": 0,
                    "win_rate": 100.0,
                    "total_pnl": 3057.5,
                    "mdd_pct": 0.0,
                },
            }

            start_dt = datetime.datetime(2026, 12, 8, 9, 0, 0)
            end_dt = datetime.datetime(2026, 12, 9, 8, 59, 59)

            with (
                patch.object(mcr, "collect_external_market_context", return_value=fake_ext),
                patch.object(mcr, "collect_exchange_bot_reaction", return_value=fake_bot) as mock_bot,
                patch.object(gen, "_call_local_llm", return_value=(None, "LOCAL_LLM_UNAVAILABLE")),
            ):
                outcome = gen.generate(start_dt=start_dt, end_dt=end_dt)

            self.assertTrue(outcome.success)
            self.assertEqual(outcome.used_provider, "template")
            self.assertTrue(Path(outcome.report_filepath).exists())
            self.assertTrue(outcome.report_filepath.endswith("market_context_report_20261209.md"))
            mock_bot.assert_called_once_with("upbit", "2026-12-08 09:00:00", "2026-12-09 08:59:59")
            self.assertIn("업비트 (Upbit)", outcome.content)
            self.assertIn("BULL_TREND", outcome.content)
            self.assertIn("정상 (+0.63%)", outcome.content)

    def test_web_common_dated_markdown_reports_and_traversal_guard(self) -> None:
        import re

        from web_common import list_dated_markdown_reports, read_dated_markdown_report

        pattern = re.compile(r"^market_context_report_(\d{8})\.md$")
        date_pattern = re.compile(r"^\d{4}-?\d{2}-?\d{2}$")

        with tempfile.TemporaryDirectory() as tmpdir:
            reports_dir = Path(tmpdir) / "reports"
            reports_dir.mkdir()
            (reports_dir / "market_context_report_20261209.md").write_text("# 테스트 리포트", encoding="utf-8")
            (reports_dir / "daily_quant_report_20261209.md").write_text("# 퀀트 리포트", encoding="utf-8")

            listed = list_dated_markdown_reports(str(reports_dir), pattern, "외부 시장 + 봇 복기")
            self.assertTrue(listed["success"])
            self.assertEqual(listed["total"], 1)
            self.assertEqual(listed["reports"][0]["raw_date"], "20261209")

            loaded = read_dated_markdown_report(
                str(reports_dir),
                pattern,
                date_pattern,
                "market_context_report_",
                "외부 시장 + 봇 복기",
                "없음",
                target="2026-12-09",
            )
            self.assertTrue(loaded["success"])
            self.assertEqual(loaded["content"], "# 테스트 리포트")

            blocked = read_dated_markdown_report(
                str(reports_dir),
                pattern,
                date_pattern,
                "market_context_report_",
                "외부 시장 + 봇 복기",
                "없음",
                target="../secret.md",
            )
            self.assertFalse(blocked["success"])


    def test_gemini_flash_gate_requires_stop_and_section(self) -> None:
        """시장 리포트 STOP 종료·400자·섹션 게이트가 공용 헬퍼 경유 후에도 유지되는지 검증."""
        good = "## 3. 분석\n" + "본문 " * 200
        with tempfile.TemporaryDirectory() as tmpdir:
            gen = mcr.MarketContextReportGenerator(
                output_dir=tmpdir, gemini_api_key="dummy-key", groq_api_key=""
            )
            with patch.object(mcr, "request_gemini_flash_text", return_value=(good, "STOP")):
                content, model = gen._call_gemini_flash("prompt", timeout=5.0)
            self.assertEqual(content, good)
            self.assertEqual(model, "gemini-3.5-flash-lite")
            with patch.object(mcr, "request_gemini_flash_text", return_value=(good, "MAX_TOKENS")):
                content, error = gen._call_gemini_flash("prompt", timeout=5.0)
            self.assertIsNone(content)
            self.assertEqual(error, "GEMINI_FLASH_FAILED")


if __name__ == "__main__":
    unittest.main()
