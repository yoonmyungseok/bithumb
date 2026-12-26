"""5분 사이클 손절 검사 위임 헬퍼.

`TradingCycleEngine.process_cycle_stop_loss()`의 본문 로직을 분리한 모듈이다.
모듈 전역 상태나 외부 함수에 의존하지 않고 호출자에서 주입된 프로필·컨텍스트·
입력 DTO만으로 동작하며, 기존 `TradingCycleEngine` 외부 인터페이스는 그대로 유지된다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from runtime.models import ExchangeBuyProfile, MarketStopLossInputs, TradingRuntimeContext


def execute_cycle_stop_loss(
    *,
    buy_profile: ExchangeBuyProfile,
    context: TradingRuntimeContext,
    min_order_krw: float,
    market_inputs: MarketStopLossInputs,
) -> bool:
    """5분 사이클 손절 검사. True면 마켓 루프 continue."""
    if not buy_profile.enable_cycle_stop_loss:
        return False

    ctx = context
    logger = ctx.logger

    market = market_inputs.market
    korean_name = market_inputs.korean_name
    exchange = market_inputs.exchange
    coin_available = market_inputs.coin_available
    avg_buy_price = market_inputs.avg_buy_price
    current_price = market_inputs.current_price
    coin_value = market_inputs.coin_value
    stop_loss = market_inputs.stop_loss

    if not (
        coin_value >= min_order_krw
        and stop_loss > 0
        and current_price <= stop_loss
        and not ctx.order_journal.has_active_exit_order(market)
    ):
        return False

    if ctx.trailing_tracker.acquire_exit_lock(market):
        try:
            logger.warning(
                f"🚨 [{market} 손절 발생] 현재가({current_price:,.8f}원) <= 손절가({stop_loss:,.8f}원). 전량 시장가 매도!"
            )
            ctx.cancel_bot_open_orders(exchange, market)
            ctx.order_executor.submit(
                exchange,
                market=market,
                side="ask",
                volume=coin_available,
                ord_type="market",
                position_id=market,
                exit_reason="STOP_LOSS",
                avg_buy_price=avg_buy_price,
                expected_price=current_price,
            )
            # 손절 주문도 REST 대사 전에는 쿨다운·손익을 기록하지 않는다.
        finally:
            ctx.trailing_tracker.release_exit_lock(market)

    if buy_profile.render_stop_loss_chart:
        ctx.chart_renderer.render_trade_chart(
            market=market,
            korean_name=korean_name,
            candles=market_inputs.candles_5m,
            entry_price=avg_buy_price,
            target_price=market_inputs.target_price,
            stop_loss=stop_loss,
            action="SELL",
            reason=market_inputs.reason,
        )
    return True


__all__ = ["execute_cycle_stop_loss"]
