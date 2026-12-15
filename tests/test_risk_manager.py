import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from risk_manager import (
    DailyRiskManager,
    TrailingStopTracker,
    build_positions_data,
    calculate_total_equity,
    get_held_markets,
)


class TrailingStopTrackerReconcileTests(unittest.TestCase):
    def test_reconcile_markets_adopts_orphan_positions_without_journal_backward_compat(self):
        """order_journal 매개변수가 없는 경우 하위 호환으로 자동 입양."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        tracker = TrailingStopTracker(data_dir=tmp)
        tracker.entry_times.clear()
        tracker.strategy_modes.clear()

        held_markets = ["KRW-BTC", "KRW-SOLV"]
        # 이 테스트는 스윙 전용 설정이 꺼진 경우의 기존 호환성을 확인한다.
        with patch("risk_manager.StrategyPolicy.is_swing_only_mode", return_value=False):
            tracker.reconcile_markets(held_markets)

        self.assertGreater(tracker.get_entry_time("KRW-BTC"), 0.0)
        self.assertEqual(tracker.get_strategy_mode("KRW-BTC"), "SWING")
        self.assertGreater(tracker.get_entry_time("KRW-SOLV"), 0.0)
        self.assertEqual(tracker.get_strategy_mode("KRW-SOLV"), "SCALP")

    def test_reconcile_markets_protects_manual_positions_with_journal(self):
        """주문 저널에 매수 이력이 없는 수동 포지션은 절대 입양하지 않고 격리 보호."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        tracker = TrailingStopTracker(data_dir=tmp)
        tracker.entry_times.clear()
        tracker.strategy_modes.clear()

        mock_journal = MagicMock()
        # KRW-BTC는 봇 매수 활성 포지션, KRW-CAP은 수동 매수 종목(저널 이력 없음)
        mock_journal.has_active_bot_position.side_effect = lambda m: m.upper() == "KRW-BTC"

        held_markets = ["KRW-BTC", "KRW-CAP"]
        tracker.reconcile_markets(held_markets, order_journal=mock_journal)

        # 봇 매수 종목인 KRW-BTC는 복구되어 트래커에 등록됨
        self.assertGreater(tracker.get_entry_time("KRW-BTC"), 0.0)
        self.assertEqual(tracker.get_strategy_mode("KRW-BTC"), "SWING")

        # 수동 매수 종목인 KRW-CAP은 절대 등록되지 않음 (수동 격리 보호)
        self.assertEqual(tracker.get_entry_time("KRW-CAP"), 0.0)
        self.assertNotIn("KRW-CAP", tracker.strategy_modes)


class RiskManagerPortfolioBatchTests(unittest.TestCase):
    def setUp(self):
        self.balances = {
            "KRW": {"balance": 1_000_000.0, "locked": 0.0, "avg_buy_price": 0.0},
            "BTC": {"balance": 0.01, "locked": 0.0, "avg_buy_price": 90_000_000.0},
            "ETH": {"balance": 0.5, "locked": 0.0, "avg_buy_price": 4_000_000.0},
        }
        self.mock_api = MagicMock()
        self.mock_api.get_tickers.return_value = [
            {"market": "KRW-BTC", "trade_price": 100_000_000.0},
            {"market": "KRW-ETH", "trade_price": 5_000_000.0},
        ]
        self.mock_api.get_korean_name.side_effect = lambda m: m.split("-")[-1]

    def test_portfolio_helpers_share_single_get_tickers_call(self):
        calculate_total_equity(self.balances, self.mock_api)
        get_held_markets(self.balances, self.mock_api)
        build_positions_data(self.balances, self.mock_api, strategies={})

        self.assertEqual(self.mock_api.get_tickers.call_count, 3)
        self.mock_api.get_current_price.assert_not_called()

    def test_shared_price_map_limits_get_tickers_to_one_call(self):
        price_map = {
            "KRW-BTC": 100_000_000.0,
            "KRW-ETH": 5_000_000.0,
        }

        calculate_total_equity(self.balances, self.mock_api, price_map=price_map)
        get_held_markets(self.balances, self.mock_api, price_map=price_map)
        build_positions_data(self.balances, self.mock_api, strategies={}, price_map=price_map)

        self.mock_api.get_tickers.assert_not_called()
        self.mock_api.get_current_price.assert_not_called()



class DailyRiskManagerDualTrackTests(unittest.TestCase):
    def test_daily_risk_manager_records_dual_track_equity(self):
        """DailyRiskManager가 bot_equity와 manual_isolated_equity를 분리 저장하고 로드함을 검증."""
        test_dir = ".test-tmp-current"
        os.makedirs(test_dir, exist_ok=True)
        stats_path = os.path.join(test_dir, "daily_stats.json")
        if os.path.exists(stats_path):
            os.remove(stats_path)

        manager = DailyRiskManager(data_dir=test_dir)
        import datetime
        now = datetime.datetime(2026, 10, 12, 10, 0, 0)

        # 총 자산 3,000,000원 중 봇 자산 1,000,000원, 수동 자산 2,000,000원
        manager.update_daily_equity(
            current_total_equity=3_000_000.0,
            now_kst=now,
            bot_unrealized_pnl_krw=0.0,
            bot_equity=1_000_000.0,
        )

        self.assertEqual(manager.last_known_equity, 3_000_000.0)
        self.assertEqual(manager.bot_equity, 1_000_000.0)
        self.assertEqual(manager.manual_isolated_equity, 2_000_000.0)

        # 새 인스턴스에서 파일로부터 2-트랙 자산이 복원되는지 검증
        restored = DailyRiskManager(data_dir=test_dir)
        self.assertEqual(restored.last_known_equity, 3_000_000.0)
        self.assertEqual(restored.bot_equity, 1_000_000.0)
        self.assertEqual(restored.manual_isolated_equity, 2_000_000.0)

    def test_daily_risk_manager_resets_consecutive_losses_on_kst_date_change(self):
        """KST 날짜가 변경되거나 이전 날짜 상태를 로드할 때 consecutive_losses가 0으로 리셋됨을 검증."""
        import datetime
        from unittest.mock import patch

        test_dir = ".test-tmp-current"
        os.makedirs(test_dir, exist_ok=True)
        stats_path = os.path.join(test_dir, "daily_stats.json")
        if os.path.exists(stats_path):
            os.remove(stats_path)

        day1 = datetime.datetime(2026, 10, 12, 23, 55, 0)
        day2 = datetime.datetime(2026, 10, 13, 0, 5, 0)

        with patch("risk_manager.get_kst_now", return_value=day1):
            manager = DailyRiskManager(data_dir=test_dir)
            manager.update_daily_equity(current_total_equity=1_000_000.0, now_kst=day1)
            manager.add_realized_trade(-5_000.0, is_win=False)
            manager.add_realized_trade(-5_000.0, is_win=False)
            self.assertEqual(manager.consecutive_losses, 2)
            self.assertEqual(manager.get_risk_scale_factor(), 0.5)

            # 같은 날짜 내에서는 연속 손실 유지
            manager.update_daily_equity(current_total_equity=990_000.0, now_kst=day1)
            self.assertEqual(manager.consecutive_losses, 2)
            self.assertEqual(manager.get_risk_scale_factor(), 0.5)

            # KST 자정이 지나 날짜가 바뀌면 연속 손실 및 자본 배율 리셋
            manager.update_daily_equity(current_total_equity=990_000.0, now_kst=day2)
            self.assertEqual(manager.consecutive_losses, 0)
            self.assertEqual(manager.get_risk_scale_factor(), 1.0)

        # 파일에 이전 날짜의 연속 손실이 남아있는 상태에서 다음 날 재시작 로드 시에도 리셋되는지 검증
        with patch("risk_manager.get_kst_now", return_value=day1):
            manager.add_realized_trade(-3_000.0, is_win=False)
            manager.add_realized_trade(-3_000.0, is_win=False)
            manager.current_date_str = "2026-10-12"
            manager._save_state()

        with patch("risk_manager.get_kst_now", return_value=day2):
            restarted = DailyRiskManager(data_dir=test_dir)
            self.assertEqual(restarted.consecutive_losses, 0)
            self.assertEqual(restarted.get_risk_scale_factor(), 1.0)


if __name__ == "__main__":
    unittest.main()

