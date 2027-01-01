"""평균회귀 호가 매도벽 차단 순서 및 소수점 표시 정밀도 단위 테스트."""

from datetime import datetime, timedelta, timezone

from src.strategy_engine import mean_reversion_signal_1h


def _make_oversold_bull_1h_candles() -> list[dict]:
    """직전 확정봉이 RSI<=25, BB z<=-2.0, 양봉 반등을 모두 충족하는 최신순 1H 캔들 생성."""
    base = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    chrono = [100.0] * 10 + [100.0 - i * 1.2 for i in range(1, 18)] + [72.0]
    candles_desc = [
        {
            "candle_date_time_utc": (base + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": 76.0,
            "high_price": 76.5,
            "low_price": 75.5,
            "trade_price": 76.2,
            "candle_acc_trade_volume": 100.0,
        }
    ]
    for idx, price in enumerate(reversed(chrono)):
        ts = base - timedelta(hours=idx)
        is_last_confirmed = idx == 0
        candles_desc.append(
            {
                "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
                "opening_price": price - 0.8 if is_last_confirmed else price + 0.5,
                "high_price": price + 0.9,
                "low_price": price - 1.0,
                "trade_price": price,
                "candle_acc_trade_volume": 100.0,
            }
        )
    return candles_desc


def _make_non_oversold_1h_candles() -> list[dict]:
    """과매도 기준(RSI<=25)에 미달하는 횡보성 최신순 1H 캔들 생성."""
    base = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    candles_desc = [
        {
            "candle_date_time_utc": (base + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
            "opening_price": 100.0,
            "high_price": 101.0,
            "low_price": 99.0,
            "trade_price": 100.0,
            "candle_acc_trade_volume": 100.0,
        }
    ]
    for idx in range(30):
        ts = base - timedelta(hours=idx)
        price = 100.0 + (1.0 if idx % 2 == 0 else -1.0)
        candles_desc.append(
            {
                "candle_date_time_utc": ts.strftime("%Y-%m-%dT%H:%M:%S"),
                "opening_price": price - 0.2,
                "high_price": price + 0.5,
                "low_price": price - 0.5,
                "trade_price": price,
                "candle_acc_trade_volume": 100.0,
            }
        )
    return candles_desc


def test_orderbook_block_reason_shows_four_decimals_at_boundary() -> None:
    """과매도·양봉 충족 후 0.999 경계값이 1.00 < 1.00 대신 0.9990 < 1.00으로 표시된다."""
    candles = _make_oversold_bull_1h_candles()
    orderbook = {"total_bid_size": 999.0, "total_ask_size": 1000.0}

    result = mean_reversion_signal_1h(
        candles,
        orderbook=orderbook,
        market="KRW-TEST",
        current_price=76.0,
    )

    assert result["allow_buy"] is False
    assert result["reason"] == "평균회귀 호가 매도벽 우세 차단 (0.9990 < 1.00)"


def test_orderbook_ratio_at_threshold_allows_buy_when_oversold() -> None:
    """과매도·양봉 충족 상태에서 호가 비율이 정확히 1.00이면 매도벽 차단 없이 통과한다."""
    candles = _make_oversold_bull_1h_candles()
    orderbook = {"total_bid_size": 1000.0, "total_ask_size": 1000.0}

    result = mean_reversion_signal_1h(
        candles,
        orderbook=orderbook,
        market="KRW-TEST",
        current_price=76.0,
    )

    assert result["allow_buy"] is True
    assert "호가 매도벽" not in result["reason"]


def test_rsi_checked_before_orderbook_block() -> None:
    """과매도 미달 종목은 호가 매도벽이 우세해도 RSI 미달 사유로 먼저 차단된다."""
    candles = _make_non_oversold_1h_candles()
    bad_orderbook = {"total_bid_size": 500.0, "total_ask_size": 1000.0}

    result = mean_reversion_signal_1h(
        candles,
        orderbook=bad_orderbook,
        market="KRW-TEST",
        current_price=100.0,
    )

    assert result["allow_buy"] is False
    assert "1H Wilder RSI 과매도 미달" in result["reason"]
