import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from exchange_adapter import ExchangeClient, UpbitAdapter
from trading_orchestrator import TradingOrchestrator


class FakeExchangeClient:
    def __init__(self):
        self.created_orders = []

    def get_balances(self): return {"KRW": {"balance": 1_000_000.0}}
    def get_candles(self, unit=5, count=30, market="KRW-BTC", to=None): return [{"market": market, "unit": unit, "count": count}]
    def get_orderbook(self, market="KRW-BTC"): return {"market": market}
    def get_current_price(self, market="KRW-BTC"): return 100.0
    def adjust_price_to_tick(self, price, side="bid", mode=None): return price
    def get_open_orders(self, market=None): return []
    def get_order(self, uuid_str="", client_order_id=""): return {"uuid": uuid_str, "client_order_id": client_order_id}
    def create_order(self, **kwargs):
        self.created_orders.append(kwargs)
        return {"uuid": "test-order", **kwargs}
    def cancel_order(self, uuid_str="", client_order_id=""): return {"uuid": uuid_str, "client_order_id": client_order_id}


class ExchangeAdapterContractTests(unittest.TestCase):
    def test_existing_clients_satisfy_the_shared_contract(self):
        self.assertIsInstance(FakeExchangeClient(), ExchangeClient)

    def test_common_market_data_and_order_contract_is_preserved(self):
        client = FakeExchangeClient()
        adapter = UpbitAdapter(client, data_dir="data/upbit", web_port=7980)

        self.assertEqual(adapter.key, "upbit")
        self.assertEqual(adapter.get_candles(market="KRW-BTC")[0]["market"], "KRW-BTC")
        order = adapter.create_order("KRW-BTC", "bid", volume=1.0, price=100.0, client_order_id="entry-1")
        self.assertEqual(order["client_order_id"], "entry-1")
        self.assertEqual(client.created_orders[0]["side"], "bid")

    def test_get_ticker_delegation_and_fallback(self):
        client = FakeExchangeClient()
        adapter = UpbitAdapter(client, data_dir="data/bithumb", web_port=7979)
        self.assertEqual(adapter.get_ticker("KRW-BTC"), {})

        client.get_tickers = lambda markets: [{"market": m, "trade_price": 50000.0} for m in markets]
        self.assertEqual(adapter.get_ticker("KRW-BTC")["trade_price"], 50000.0)

        client.get_ticker = lambda market="KRW-BTC": {"market": market, "trade_price": 99999.0}
        self.assertEqual(adapter.get_ticker("KRW-BTC")["trade_price"], 99999.0)

    def test_upbit_protected_market_is_rejected_at_the_adapter_boundary(self):
        client = FakeExchangeClient()
        adapter = UpbitAdapter(client)

        self.assertFalse(adapter.is_tradeable_market("krw-holo"))
        with self.assertRaises(ValueError):
            adapter.create_order("KRW-HOLO", "bid", volume=1.0, price=100.0)
        self.assertEqual(client.created_orders, [])

    def test_shared_orchestrator_reconciles_using_the_adapter_contract(self):
        class Journal:
            def __init__(self): self.completed = False
            def reconcile_exchange_statuses(self, **kwargs):
                self.get_order = kwargs["get_order"]
                return 2
            def complete_reconciliation_if_safe(self): self.completed = True

        journal = Journal()
        adapter = UpbitAdapter(FakeExchangeClient())
        reconciled = TradingOrchestrator(__import__("logging").getLogger("test")).reconcile_orders(adapter, journal, object())
        self.assertEqual(reconciled, 2)
        self.assertTrue(journal.completed)
        self.assertEqual(journal.get_order("uuid-1")["uuid"], "uuid-1")

    def test_shared_market_selection_merges_manual_and_held_markets(self):
        from unittest.mock import patch

        from strategy_engine import StrategyPolicy

        class Screener:
            def scan_markets(self, **kwargs): return [{"market": "KRW-XRP"}, {"market": "KRW-HOLO"}]

        orchestrator = TradingOrchestrator(__import__("logging").getLogger("test"))
        adapter = UpbitAdapter(FakeExchangeClient())
        with patch.object(StrategyPolicy, "SWING_ONLY_MODE", False):
            manual = orchestrator.select_target_markets(
                adapter, held_markets=["KRW-BTC"], is_auto_mode=False, raw_markets="KRW-ETH,KRW-HOLO",
                max_positions=2, top_count=3, create_screener=Screener,
            )
            automated = orchestrator.select_target_markets(
                adapter, held_markets=[], is_auto_mode=True, raw_markets="AUTO",
                max_positions=2, top_count=3, create_screener=Screener,
            )
        self.assertEqual(manual, ["KRW-BTC", "KRW-ETH"])
        self.assertEqual(automated, ["KRW-XRP"])

    def test_prefetched_input_is_used_only_within_the_short_safety_window(self):
        client = FakeExchangeClient()
        adapter = UpbitAdapter(client)
        orchestrator = TradingOrchestrator(__import__("logging").getLogger("test"))
        prefetched = {
            "price": 123.0,
            "orderbook": {"market": "KRW-BTC", "prefetched": True},
            "observed_at": __import__("time").monotonic(),
        }

        snapshot = orchestrator.load_market_snapshot(adapter, "KRW-BTC", 5, prefetched)

        self.assertEqual(snapshot.current_price, 123.0)
        self.assertTrue(snapshot.orderbook["prefetched"])

    def test_prefetched_input_still_fresh_within_cycle_ttl(self):
        client = FakeExchangeClient()
        adapter = UpbitAdapter(client)
        orchestrator = TradingOrchestrator(__import__("logging").getLogger("test"))
        orchestrator.configure_strategy_input_prefetch_ttl(5)
        aged = {
            "price": 123.0,
            "orderbook": {"market": "KRW-BTC", "prefetched": True},
            "observed_at": __import__("time").monotonic() - 10.0,
        }

        snapshot = orchestrator.load_market_snapshot(adapter, "KRW-BTC", 5, aged)

        self.assertEqual(snapshot.current_price, 123.0)
        self.assertTrue(snapshot.orderbook["prefetched"])

    def test_stale_prefetched_input_falls_back_to_exchange_lookup(self):
        client = FakeExchangeClient()
        adapter = UpbitAdapter(client)
        orchestrator = TradingOrchestrator(__import__("logging").getLogger("test"))
        orchestrator.configure_strategy_input_prefetch_ttl(5)
        stale = {
            "price": 123.0,
            "orderbook": {"market": "KRW-BTC", "prefetched": True},
            "observed_at": __import__("time").monotonic() - 50.0,
        }

        snapshot = orchestrator.load_market_snapshot(adapter, "KRW-BTC", 5, stale)

        self.assertEqual(snapshot.current_price, 100.0)
        self.assertNotIn("prefetched", snapshot.orderbook)

    def test_get_current_price_forwards_force_refresh_and_supports_fallback(self):
        # 1) force_refresh 지원 클라이언트: 플래그가 정상 전달되는지 검증
        class ClientWithForceRefresh:
            def __init__(self):
                self.received_force_refresh = None
            def get_current_price(self, market="KRW-BTC", force_refresh=False):
                self.received_force_refresh = force_refresh
                return 54321.0

        client_rf = ClientWithForceRefresh()
        adapter_rf = UpbitAdapter(client_rf)
        price_rf = adapter_rf.get_current_price("KRW-BTC", force_refresh=True)
        self.assertEqual(price_rf, 54321.0)
        self.assertTrue(client_rf.received_force_refresh)

        # 2) force_refresh 미지원 클라이언트: TypeError 없이 fallback 되는지 검증
        client_legacy = FakeExchangeClient()
        adapter_legacy = UpbitAdapter(client_legacy)
        price_legacy = adapter_legacy.get_current_price("KRW-BTC", force_refresh=True)
        self.assertEqual(price_legacy, 100.0)


if __name__ == "__main__":
    unittest.main()

