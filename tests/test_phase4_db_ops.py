import os
import tempfile
import unittest

from db_manager import DatabaseManager, reset_db_manager_cache


class Phase4DbAndOpsTests(unittest.TestCase):
    def tearDown(self):
        reset_db_manager_cache()

    def test_db_trade_id_unique_index_and_upsert_position_state(self):
        """trade_id 기반 중복 방지와 save_position_state 차등 UPSERT/DELETE를 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "trading.db")
            db = DatabaseManager(db_path)

            row1 = db.insert_trade("bithumb", {
                "trade_id": "tid-100",
                "market": "KRW-BTC",
                "pnl_krw": 1500.0,
            })
            row2 = db.insert_trade("bithumb", {
                "trade_id": "tid-100",
                "market": "KRW-BTC",
                "pnl_krw": 1500.0,
            })
            self.assertGreater(row1, 0)
            self.assertEqual(row2, 0)

            db.save_position_state("bithumb", {
                "peaks": {"KRW-BTC": 100_000_000.0, "KRW-ETH": 4_000_000.0},
                "partial_tp_done": {"KRW-BTC": True},
                "entry_times": {"KRW-BTC": 1000.0, "KRW-ETH": 2000.0},
            })
            db.save_position_state("bithumb", {
                "peaks": {"KRW-BTC": 102_000_000.0},
                "partial_tp_done": {"KRW-BTC": True},
                "entry_times": {"KRW-BTC": 1000.0},
            })
            with db._get_connection() as conn:
                rows = conn.execute("SELECT market, peak_price FROM positions WHERE exchange = 'bithumb'").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["market"], "KRW-BTC")
                self.assertAlmostEqual(float(rows[0]["peak_price"]), 102_000_000.0)

            reclaim = db.reclaim_space()
            self.assertIn("free_after", reclaim)


if __name__ == "__main__":
    unittest.main()
