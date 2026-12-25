import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from market_screener import MarketScreener
from order_safety.fill_processor import OrderFillProcessor
from order_safety.journal import OrderJournal
from order_safety.types import OrderStatus
from realtime_engine import RealtimeRiskEngine
from strategy_engine import StrategyPolicy, evaluate_swing_trend_entry


class SwingImprovementsTests(unittest.TestCase):
    """스윙 진입 과열 차단, 손절 전 잔고 재조회, 전략 태그 저장을 검증한다."""

    def test_evaluate_swing_trend_entry_blocks_overheated_4h_disparity(self):
        candles_4h = [{"trade_price": 1000.0} for _ in range(25)]
        # +5% 정상 지지 구간은 통과
        ok_normal, _ = evaluate_swing_trend_entry(candles_4h, 1050.0)
        self.assertTrue(ok_normal)

        # SWING_MAX_4H_EMA20_DISPARITY(+15%) 초과 과열 구간은 차단
        ok_hot, reason_hot = evaluate_swing_trend_entry(candles_4h, 1180.0)
        self.assertFalse(ok_hot)
        self.assertIn("과열 이격", reason_hot)

    def test_scan_swing_markets_filters_overheated_change_rate(self):
        class OverheatedSwingAPI:
            def get_all_markets(self, is_details=False):
                return [
                    {"market": "KRW-BTC"},
                    {"market": "KRW-HOT"},
                    {"market": "KRW-OK"},
                ]

            def get_tickers(self, markets):
                data = {
                    "KRW-BTC": {"market": "KRW-BTC", "trade_price": "100000000", "signed_change_rate": "0.01", "acc_trade_price_24h": "500000000000"},
                    "KRW-HOT": {"market": "KRW-HOT", "trade_price": "5000", "signed_change_rate": "0.22", "acc_trade_price_24h": "50000000000"},
                    "KRW-OK": {"market": "KRW-OK", "trade_price": "5000", "signed_change_rate": "0.06", "acc_trade_price_24h": "50000000000"},
                }
                return [data[m] for m in markets if m in data]

            def get_candles(self, unit=240, count=25, market="KRW-BTC"):
                # 4H 확정봉 지지선 사전 검증(Fail-Closed) 통과용 모의 캔들
                base = 100000000.0 if market == "KRW-BTC" else 4800.0
                return [{"trade_price": base} for _ in range(count)]

            def get_orderbooks(self, markets):
                # 호가 스프레드·유동성 필터 통과용 모의 호가창
                return [
                    {
                        "market": m,
                        "orderbook_units": [
                            {"ask_price": 5005.0, "bid_price": 5000.0, "ask_size": 300_000.0, "bid_size": 300_000.0}
                        ],
                    }
                    for m in markets
                ]

        screener = MarketScreener(OverheatedSwingAPI())
        results = screener.scan_swing_markets(top_count=5, btc_regime="NORMAL")
        markets = [item["market"] for item in results]
        self.assertNotIn("KRW-HOT", markets)
        self.assertIn("KRW-OK", markets)

    def test_realtime_stop_loss_refreshes_available_balance_after_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(Path(tmp) / "order_journal.json")
            buy_cid = journal.record_intent(
                market="KRW-BTC",
                side="bid",
                volume=1.0,
                price=100000.0,
                ord_type="limit",
                position_id="KRW-BTC",
            )
            journal.mark(
                buy_cid,
                OrderStatus.FILLED,
                executed_volume=1.0,
                processed_executed_volume=1.0,
                remaining_volume=0.0,
                avg_price=100000.0,
                fee=50.0,
            )

            trailing_tracker = MagicMock()
            trailing_tracker.is_exiting.return_value = False
            trailing_tracker.acquire_exit_lock.return_value = True
            trailing_tracker.is_swing_position.return_value = True
            trailing_tracker.is_new_listing_position.return_value = False
            trailing_tracker.auto_breakeven_active = {}
            trailing_tracker.current_btc_regime = "NORMAL"

            # 최초 잔고 조회 시에는 locked로 인해 가용 수량이 0.5, 취소 후 재조회 시 1.0으로 풀린 상황 모의
            balances_seq = [
                {"BTC": {"balance": "0.5", "locked": "0.5", "avg_buy_price": "100000"}},
                {"BTC": {"balance": "1.0", "locked": "0.0", "avg_buy_price": "100000"}},
            ]
            exchange = MagicMock()
            exchange.key = "upbit"
            exchange.get_balances.side_effect = balances_seq
            exchange.get_korean_name.return_value = "비트코인"

            engine = RealtimeRiskEngine(
                exchange_factory=lambda: exchange,
                order_executor=MagicMock(),
                order_journal=journal,
                risk_manager=MagicMock(),
                cooldown_manager=MagicMock(),
                trade_memory=MagicMock(),
                trailing_tracker=trailing_tracker,
                telegram=MagicMock(),
                min_order_krw=5000.0,
            )
            engine.cancel_bot_open_orders = MagicMock(return_value=1)
            engine.order_executor.submit.return_value = {"uuid": "sell-1"}
            engine._confirm_and_record_exit = MagicMock()

            # -8.0% 하드스탑을 즉시 유발해 3초/5틱 대기 없이 바로 실행
            engine.on_price_tick("KRW-BTC", 91000.0)

            engine.cancel_bot_open_orders.assert_called_once_with("KRW-BTC")
            engine.order_executor.submit.assert_called_once()
            submitted_vol = engine.order_executor.submit.call_args.kwargs["volume"]
            self.assertAlmostEqual(submitted_vol, 1.0, places=6)

    def test_fill_processor_passes_strategy_tags_to_trade_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(Path(tmp) / "order_journal.json")
            buy_cid = journal.record_intent(
                market="KRW-BTC",
                side="bid",
                ord_type="limit",
                price=100000.0,
                volume=1.0,
                expected_price=100000.0,
                position_id="KRW-BTC",
                entry_strategy_snapshot={
                    "strategy_mode": "SWING",
                    "candidate_type": "SWING",
                    "policy_mode": "DYNAMIC_SLOTS",
                    "entry_btc_regime": "NORMAL",
                },
            )
            journal.mark(
                buy_cid,
                OrderStatus.FILLED,
                executed_volume=1.0,
                processed_executed_volume=1.0,
                remaining_volume=0.0,
                avg_price=100000.0,
                fee=50.0,
            )

            sell_cid = journal.record_intent(
                market="KRW-BTC",
                side="ask",
                ord_type="market",
                price=105000.0,
                volume=1.0,
                expected_price=105000.0,
                position_id="KRW-BTC",
                exit_reason="TRAILING_STOP",
                avg_buy_price=100000.0,
            )
            trade_memory = MagicMock()
            processor = OrderFillProcessor(
                order_journal=journal,
                trade_memory=trade_memory,
                send_fill_alerts=False,
            )
            processor.process_order_fill(
                order_identifier=sell_cid,
                status=OrderStatus.FILLED,
                executed_volume=1.0,
                avg_price=105000.0,
                fee=52.5,
                remaining_volume=0.0,
                exchange_uuid="ex-sell-1",
                avg_buy_price=100000.0,
            )

            trade_memory.record_completed_trade.assert_called_once()
            kwargs = trade_memory.record_completed_trade.call_args.kwargs
            self.assertEqual(kwargs["strategy_tags"], ["SWING", "DYNAMIC_SLOTS"])


if __name__ == "__main__":
    unittest.main()
