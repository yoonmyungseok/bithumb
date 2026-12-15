"""운영 DB나 주문 없이 평균 원가 수수료 배분과 재처리를 검증한다."""
import json
import unittest
from decimal import Decimal

from order_safety.fee_allocation import apply_confirmed_fill, confirmed_fill_delta


class FeeAllocationModelTests(unittest.TestCase):
    def test_cumulative_average_is_converted_to_incremental_price(self):
        # 누적 1개 100원 후 총 2개 평균 110원이면 두 번째 체결은 120원이다.
        old = {"volume": 1, "average": 100, "fee": 0.05}
        new = {"volume": 2, "average": 110, "fee": 0.11}
        delta = confirmed_fill_delta(old, new)
        self.assertEqual(Decimal(delta["price"]), Decimal("120"))
        self.assertEqual(Decimal(delta["fee"]), Decimal("0.06"))
        with self.assertRaises(ValueError):
            confirmed_fill_delta(new, old)
        with self.assertRaises(ValueError):
            confirmed_fill_delta(old, {"volume": 2, "average": 40, "fee": 0.11})

    def test_multiple_buys_partial_sales_and_restart(self):
        state, _ = apply_confirmed_fill(None, {"event_key": "a", "side": "buy", "volume": 4, "price": 100, "fee": 0.4})
        state, _ = apply_confirmed_fill(state, {"event_key": "b", "side": "buy", "volume": 6, "price": 110, "fee": 0.6})
        first = {"event_key": "c", "side": "sell", "volume": 4, "price": 120, "fee": 0.48}
        state, result = apply_confirmed_fill(state, first)
        self.assertEqual(Decimal(result["entry_fee"]), Decimal("0.4"))
        self.assertEqual(Decimal(result["net_pnl"]), Decimal("55.12"))
        state = json.loads(json.dumps(state))
        same, duplicate = apply_confirmed_fill(state, first)
        self.assertFalse(duplicate["processed"])
        self.assertEqual(same, state)
        state, result = apply_confirmed_fill(state, {"event_key": "d", "side": "sell", "volume": 6, "price": 90, "fee": 0.54})
        self.assertEqual(Decimal(result["entry_fee"]), Decimal("0.6"))
        self.assertEqual(Decimal(result["net_pnl"]), Decimal("-97.14"))
        self.assertEqual(Decimal(state["volume"]), 0)
        self.assertEqual(Decimal(state["entry_fee"]), 0)

    def test_conflicts_and_oversell_leave_original_unchanged(self):
        state, _ = apply_confirmed_fill(None, {"event_key": "a", "side": "buy", "volume": 1, "price": 10, "fee": 0.1})
        saved = json.dumps(state, sort_keys=True)
        with self.assertRaises(ValueError):
            apply_confirmed_fill(state, {"event_key": "a", "side": "buy", "volume": 2, "price": 10, "fee": 0.1})
        with self.assertRaises(ValueError):
            apply_confirmed_fill(state, {"event_key": "b", "side": "sell", "volume": 2, "price": 11, "fee": 0.1})
        self.assertEqual(json.dumps(state, sort_keys=True), saved)


if __name__ == "__main__":
    unittest.main()
