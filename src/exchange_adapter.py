"""Exchange-neutral boundary for the shared trading orchestrator.

The adapters deliberately wrap the existing API clients instead of translating
their responses.  That keeps the current order-journal and reconciliation
contracts intact while allowing the orchestration flow to become exchange
independent in a later migration step.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ExchangeClient(Protocol):
    """Minimum normalized client surface already shared by both exchanges."""

    def get_balances(self) -> dict[str, dict[str, float]]: ...
    def get_candles(self, unit: int = 5, count: int = 30, market: str = "KRW-BTC", to: str | None = None) -> list[dict[str, Any]]: ...
    def get_orderbook(self, market: str = "KRW-BTC") -> dict[str, Any]: ...
    def get_current_price(self, market: str = "KRW-BTC", force_refresh: bool = False) -> float: ...
    def adjust_price_to_tick(self, price: float, side: str = "bid", mode: str | None = None) -> float: ...
    def get_open_orders(self, market: str | None = None) -> list[dict[str, Any]]: ...
    def get_order(self, uuid_str: str = "", client_order_id: str = "") -> dict[str, Any]: ...
    def create_order(self, market: str, side: str, volume: float | None = None, price: float | None = None, ord_type: str = "limit", client_order_id: str = "") -> dict[str, Any]: ...
    def cancel_order(self, uuid_str: str = "", client_order_id: str = "") -> dict[str, Any]: ...


@dataclass(frozen=True)
class ExchangeProfile:
    """Exchange-specific values that must not leak into common orchestration."""

    key: str
    display_name: str
    data_dir: str
    web_port: int
    excluded_markets: frozenset[str] = field(default_factory=frozenset)


class ExchangeAdapter:
    """Thin, behavior-preserving wrapper around an existing exchange client."""

    def __init__(self, client: ExchangeClient, profile: ExchangeProfile):
        self.client = client
        self.profile = profile

    @property
    def key(self) -> str:
        return self.profile.key

    def is_tradeable_market(self, market: str) -> bool:
        return market.strip().upper() not in self.profile.excluded_markets

    def ensure_tradeable_market(self, market: str) -> None:
        if not self.is_tradeable_market(market):
            raise ValueError(f"{self.profile.display_name} 보호 종목은 자동매매할 수 없습니다: {market}")

    def get_balances(self) -> dict[str, dict[str, float]]:
        return self.client.get_balances()

    def get_candles(self, unit: int = 5, count: int = 30, market: str = "KRW-BTC", to: str | None = None) -> list[dict[str, Any]]:
        return self.client.get_candles(unit=unit, count=count, market=market, to=to)

    def get_daily_candles(self, count: int = 120, market: str = "KRW-BTC", to: str | None = None) -> list[dict[str, Any]]:
        """일봉 조회(선택적 지원). 미구현 클라이언트는 빈 리스트를 반환해 호출부가 Fail-Closed 처리한다."""
        fn = getattr(self.client, "get_daily_candles", None)
        if not callable(fn):
            return []
        try:
            return fn(count=count, market=market, to=to)
        except TypeError:
            return fn(count=count, market=market)

    def get_daily_candles_with_cache_status(self, count: int, market: str) -> tuple[list[dict[str, Any]], str]:
        """가능한 클라이언트에서는 일봉 응답의 캐시 상태를 함께 전달한다."""
        fetch = getattr(self.client, "get_daily_candles_with_cache_status", None)
        if callable(fetch):
            return fetch(count=count, market=market)
        candles = self.get_daily_candles(count=count, market=market)
        return candles, "UNKNOWN" if candles else "UNAVAILABLE"

    def get_orderbook(self, market: str = "KRW-BTC") -> dict[str, Any]:
        return self.client.get_orderbook(market=market)

    def get_current_price(self, market: str = "KRW-BTC", force_refresh: bool = False) -> float:
        try:
            return self.client.get_current_price(market=market, force_refresh=force_refresh)
        except TypeError:
            return self.client.get_current_price(market=market)

    def adjust_price_to_tick(self, price: float, side: str = "bid", mode: str | None = None) -> float:
        return self.client.adjust_price_to_tick(price, side=side, mode=mode)

    def get_open_orders(self, market: str | None = None) -> list[dict[str, Any]]:
        return self.client.get_open_orders(market=market)

    def get_order(self, uuid_str: str = "", client_order_id: str = "") -> dict[str, Any]:
        return self.client.get_order(uuid_str=uuid_str, client_order_id=client_order_id)

    def create_order(self, market: str, side: str, volume: float | None = None, price: float | None = None, ord_type: str = "limit", client_order_id: str = "") -> dict[str, Any]:
        self.ensure_tradeable_market(market)
        return self.client.create_order(
            market=market,
            side=side,
            volume=volume,
            price=price,
            ord_type=ord_type,
            client_order_id=client_order_id,
        )

    def cancel_order(self, uuid_str: str = "", client_order_id: str = "") -> dict[str, Any]:
        return self.client.cancel_order(uuid_str=uuid_str, client_order_id=client_order_id)

    def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any]:
        """Optional exchange capability normalized at the adapter edge."""
        method = getattr(self.client, "get_order_by_client_id", None)
        if callable(method):
            return method(client_order_id)
        # client_order_id 전용 메서드가 없으면 공통 get_order(client_order_id=...)로 위임해 UNKNOWN 복구 경로를 연결한다.
        get_order_fn = getattr(self.client, "get_order", None)
        if callable(get_order_fn):
            return get_order_fn(client_order_id=client_order_id)
        return {}

    def get_telemetry(self) -> dict[str, Any]:
        """REST API 일일 호출량 및 쿼터 텔레메트리 반환"""
        method = getattr(self.client, "get_telemetry", None)
        return method() if callable(method) else {}

    def get_korean_name(self, market: str) -> str:
        """Presentation metadata is explicit instead of escaping via __getattr__."""
        method = getattr(self.client, "get_korean_name", None)
        return str(method(market)) if callable(method) else market.split("-")[-1]

    def round_volume(self, market: str, volume: float) -> float:
        method = getattr(self.client, "round_volume", None)
        return float(method(market, volume)) if callable(method) else float(volume)

    def get_all_markets(self, is_details: bool = False) -> list[dict[str, Any]]:
        """Market catalog capability used by the shared screener."""
        method = getattr(self.client, "get_all_markets", None)
        if not callable(method):
            return []
        try:
            return method(is_details=is_details)
        except TypeError:
            return method()

    def get_tickers(self, markets: list[str]) -> list[dict[str, Any]]:
        method = getattr(self.client, "get_tickers", None)
        return method(markets) if callable(method) else []

    def get_ticker(self, market: str = "KRW-BTC") -> dict[str, Any]:
        method = getattr(self.client, "get_ticker", None)
        if callable(method):
            return method(market)
        tickers = self.get_tickers([market])
        return tickers[0] if tickers else {}

    def get_orderbooks(self, markets: list[str]) -> list[dict[str, Any]]:
        method = getattr(self.client, "get_orderbooks", None)
        return method(markets) if callable(method) else []


class UpbitAdapter(ExchangeAdapter):
    def __init__(self, client: ExchangeClient, data_dir: str = "data/upbit", web_port: int = 7980, excluded_markets: frozenset[str] | None = None):
        protected = excluded_markets or frozenset({"KRW-HOLO"})
        super().__init__(client, ExchangeProfile("upbit", "업비트", data_dir, web_port, protected))
