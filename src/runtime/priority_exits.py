"""5분 사이클 최우선 청산(분할익절·트레일링·타임스탑·AI 보유평가) 위임 헬퍼.

`TradingCycleEngine._should_run_holding_eval()` 및 `process_priority_exits()`의
본문 로직을 분리한 모듈이다. `time`, `calculate_vwap`, `validate_emergency_exit_safety`,
`StrategyPolicy` 등 `trading_runtime` 네임스페이스 의존성은 인자로 주입받고,
`engine._is_bot_managed_position()` / `engine._should_run_holding_eval()`를 통해
호출하여 기존 `mock.patch` 호환성과 안전 락·수동 자산 보호 계약을 100% 보존한다.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from runtime.models import MarketExitInputs


def should_run_holding_eval(
    engine: Any,
    market: str,
    *,
    current_price: float,
    avg_buy_price: float,
    peak_p: float,
    tp_stage: int,
    is_swing: bool,
    candles_1h: list[dict[str, Any]] | None,
    candles_4h: list[dict[str, Any]] | None,
    is_event_driven_holding_eval_enabled_fn: Callable[[], bool],
    strategy_policy: Any,
    is_major_market_fn: Callable[[str], bool],
    has_confirmed_swing_trend_candles_fn: Callable[[list[dict[str, Any]] | None], bool],
    select_completed_candles_fn: Callable[..., list[dict[str, Any]]],
    calculate_ema_fn: Callable[[list[float], int], float],
    time_mod: Any,
) -> tuple[bool, str]:
    """무의미한 15분 주기 헛호출을 줄이기 위해 이벤트 드리븐 트리거 여부를 판정한다."""
    if not is_event_driven_holding_eval_enabled_fn():
        return True, "POLLING_FALLBACK"
    m_upper = market.upper()
    tracker = engine.context.trailing_tracker
    is_runner = bool(getattr(tracker, "is_runner_mode", lambda _m: False)(m_upper))
    pnl_rate = (current_price - avg_buy_price) / avg_buy_price if avg_buy_price > 0 else 0.0

    # 1) 1차 익절 도달 직후 또는 직전(85%)에서 RUNNER_HOLD 승격 여부 평가
    tp1_pct = float(getattr(strategy_policy, "PARTIAL_TP_1_PCT", 0.060))
    if is_swing:
        profile = getattr(tracker, "get_position_risk_profile", lambda _m: None)(m_upper)
        if isinstance(profile, dict) and float(profile.get("tp1_pct", 0.0) or 0.0) > 0:
            tp1_pct = float(profile["tp1_pct"])
        else:
            tp1_pct = float(
                getattr(strategy_policy, "SWING_MAJOR_TP1_PCT", 0.025)
                if is_major_market_fn(m_upper)
                else getattr(strategy_policy, "SWING_ALT_TP1_PCT", 0.080)
            )
    if tp_stage == 1 and not is_runner:
        return True, "TP1_RUNNER_CHECK"
    if tp_stage == 0 and tp1_pct > 0 and pnl_rate >= tp1_pct * 0.85:
        return True, "NEAR_TP1"

    # 2) 스윙 추세 이탈 임박(4H EMA20 * 1.005 근접 또는 1H 확정봉 EMA20 이탈)
    if is_swing:
        if has_confirmed_swing_trend_candles_fn(candles_4h):
            conf_4h = select_completed_candles_fn(candles_4h or [], 20)
            # calculate_ema()는 최신순(index 0 = 최신 확정봉) 입력을 기대하므로 역순 변환하지 않는다.
            closes_4h = [float(c.get("trade_price", 0.0) or 0.0) for c in conf_4h]
            if len(closes_4h) >= 20:
                ema20_4h = calculate_ema_fn(closes_4h, 20)
                if ema20_4h > 0 and current_price <= ema20_4h * 1.005:
                    return True, "SWING_4H_EMA20_PROXIMITY"
        if isinstance(candles_1h, list) and len(candles_1h) >= 22:
            conf_1h = select_completed_candles_fn(candles_1h, 20)
            closes_1h = [float(c.get("trade_price", 0.0) or 0.0) for c in conf_1h]
            if len(closes_1h) >= 20:
                ema20_1h = calculate_ema_fn(closes_1h, 20)
                if ema20_1h > 0 and closes_1h[0] < ema20_1h:
                    return True, "SWING_1H_EMA20_BREAK"

    # 3) 수익 구간(+3.0%↑) 고점 대비 1.5%↑ 되돌림
    if pnl_rate >= 0.03 and peak_p > 0 and (peak_p - current_price) / peak_p >= 0.015:
        return True, "PROFIT_DRAWDOWN"

    # 4) 손실 심화(-2.5% 이하)
    if pnl_rate <= -0.025:
        return True, "LOSS_THRESHOLD"

    # 5) 최소 60분 주기 하트비트 점검
    last_ts = float(engine._last_holding_eval_ts.get(m_upper, 0.0) or 0.0)
    if (time_mod.time() - last_ts) >= 3600.0:
        return True, "HOURLY_HEARTBEAT"

    return False, "QUIET_MIDDLE_ZONE"


def execute_priority_exits(
    engine: Any,
    market_inputs: MarketExitInputs,
    *,
    time_mod: Any,
    strategy_policy: Any,
    has_confirmed_swing_trend_candles_fn: Callable[[list[dict[str, Any]] | None], bool],
    calculate_partial_take_profit_volume_fn: Callable[..., float],
    calculate_partial_tp_limit_price_fn: Callable[..., float | None],
    validate_emergency_exit_safety_fn: Callable[..., tuple[bool, str, str]],
    is_night_session_fn: Callable[[], bool],
    should_force_swing_data_unavailable_exit_fn: Callable[[float], bool],
    evaluate_swing_trend_exit_fn: Callable[..., tuple[bool, str]],
    calculate_vwap_fn: Callable[[list[dict[str, Any]]], dict[str, Any]],
    calculate_ema_fn: Callable[[list[float], int], float],
) -> bool:
    """최우선 청산(분할익절·트레일링·타임스탑) 처리. True면 마켓 루프 continue."""
    ctx = engine.context
    exit_profile = engine.exit_profile
    logger = ctx.logger
    min_order_krw = engine.config.min_order_krw

    exchange = market_inputs.exchange
    market = market_inputs.market
    korean_name = market_inputs.korean_name
    coin_available = market_inputs.coin_available
    avg_buy_price = market_inputs.avg_buy_price
    current_price = market_inputs.current_price
    coin_value = market_inputs.coin_value
    candles_5m = market_inputs.candles_5m
    btc_regime = market_inputs.btc_regime
    now_str = market_inputs.now_str

    if not (coin_value >= min_order_krw and avg_buy_price > 0):
        engine._swing_4h_unavailable_since.pop(market, None)
        return False

    has_active_exit = ctx.order_journal.has_active_exit_order(market)
    # [거래 안전 규칙] 봇 매수 이력이 없는 수동 관리 포지션은 자동 매매/청산 대상에서 제외
    if not engine._is_bot_managed_position(market):
        engine._swing_4h_unavailable_since.pop(market, None)
        if has_active_exit:
            return False
        logger.info(
            f"🛡️ [{korean_name} / {market}] 봇 매수 이력이 없는 수동 관리 포지션으로 감지되어 자동 청산 대상에서 제외합니다."
        )
        return True

    entry_ts = ctx.trailing_tracker.get_entry_time(market)
    if entry_ts <= 0 and not has_active_exit:
        entry_ts = time_mod.time()
        ctx.trailing_tracker.set_entry_time(market, entry_ts)
        logger.info(
            exit_profile.entry_time_missing_log_template.format(market=market, now_str=now_str)
        )

    is_swing = getattr(ctx.trailing_tracker, "is_swing_position", lambda m: False)(market)
    candles_4h = market_inputs.candles_4h
    has_swing_candles = is_swing and has_confirmed_swing_trend_candles_fn(candles_4h)
    outage_duration_sec = 0.0
    if is_swing and not has_swing_candles and entry_ts > 0:
        # 부분 청산 중에도 관측을 이어가되, 새 포지션에는 이전 장애 시간을 넘기지 않는다.
        observed_at = time_mod.monotonic()
        tracked_entry_ts, unavailable_since = engine._swing_4h_unavailable_since.get(
            market, (entry_ts, observed_at)
        )
        if tracked_entry_ts != entry_ts:
            unavailable_since = observed_at
        engine._swing_4h_unavailable_since[market] = (entry_ts, unavailable_since)
        outage_duration_sec = observed_at - unavailable_since
    else:
        engine._swing_4h_unavailable_since.pop(market, None)

    if has_active_exit:
        return False

    action_type, peak_p, _trigger_p, peak_profit_pct, realized_profit_pct = (
        ctx.trailing_tracker.check_position(market, current_price, avg_buy_price)
    )

    # MEAN_REVERSION 전용 전량 익절(1.5R 목표가 도달)
    if action_type == "MR_TP" and ctx.trailing_tracker.acquire_exit_lock(market):
        try:
            logger.info(
                f"🎯 [{korean_name} / {market} 평균회귀 목표 익절(MR_TP)] "
                f"현재가 {current_price:,.2f}원(+{realized_profit_pct:.2f}%). 전량 시장가 익절!"
            )
            ctx.cancel_bot_open_orders(exchange, market)
            ctx.order_executor.submit(
                exchange,
                market=market,
                side="ask",
                volume=coin_available,
                ord_type="market",
                position_id=market,
                exit_reason="MR_TP",
                avg_buy_price=avg_buy_price,
            )
            return True
        finally:
            ctx.trailing_tracker.release_exit_lock(market)

    # MEAN_REVERSION 전용 30시간 타임스탑 (4H 추세 이탈·단타 타임스탑과 분리, Mock truthy 오판 방지 `is True`)
    is_mr_pos = getattr(ctx.trailing_tracker, "is_mean_reversion_position", lambda m: False)(market) is True
    if is_mr_pos:
        if coin_value >= min_order_krw and avg_buy_price > 0 and not has_active_exit:
            mr_hold_sec = time_mod.time() - entry_ts
            if mr_hold_sec >= strategy_policy.MR_MAX_HOLD_SECONDS and ctx.trailing_tracker.acquire_exit_lock(market):
                try:
                    logger.info(
                        f"⏱️ [{korean_name} / {market} 평균회귀 타임스탑(MR_TIME_STOP)] "
                        f"보유 {mr_hold_sec / 3600.0:.1f}h >= {strategy_policy.MR_MAX_HOLD_SECONDS / 3600.0:.1f}h. 전량 청산!"
                    )
                    ctx.cancel_bot_open_orders(exchange, market)
                    ctx.order_executor.submit(
                        exchange,
                        market=market,
                        side="ask",
                        volume=coin_available,
                        ord_type="market",
                        position_id=market,
                        exit_reason="MR_TIME_STOP",
                        avg_buy_price=avg_buy_price,
                    )
                    return True
                finally:
                    ctx.trailing_tracker.release_exit_lock(market)
        return False

    if action_type in ("PARTIAL_TP", "PARTIAL_TP_1", "PARTIAL_TP_2"):
        is_stage2 = action_type == "PARTIAL_TP_2"
        stage = 2 if is_stage2 else 1
        is_swing = ctx.trailing_tracker.is_swing_position(market)
        is_new_listing = getattr(ctx.trailing_tracker, "is_new_listing_position", lambda m: False)(market)
        original_filled = ctx.order_journal.get_latest_confirmed_entry_volume(market) if is_swing else 0.0
        if is_new_listing:
            scalp_ratio = strategy_policy.NEW_LISTING_PARTIAL_TP_RATIO
        elif is_stage2:
            scalp_ratio = exit_profile.partial_tp_stage2_ratio
        else:
            scalp_ratio = strategy_policy.PARTIAL_TP_1_RATIO
        sell_vol = calculate_partial_take_profit_volume_fn(
            is_swing=is_swing,
            stage=stage,
            available_volume=coin_available,
            original_filled_volume=original_filled,
            scalp_stage_ratio=scalp_ratio,
            current_price=current_price,
            min_order_krw=min_order_krw,
        )
        sell_val = sell_vol * current_price
        stage_name = exit_profile.partial_tp_stage2_name if is_stage2 else exit_profile.partial_tp_stage1_name
        if is_swing and sell_vol <= 0.0:
            logger.warning("[%s] 스윙 원보유 확정 수량을 찾지 못해 분할익절 주문을 보류합니다.", market)
            return False
        if sell_val >= min_order_krw and ctx.trailing_tracker.acquire_exit_lock(market):
            try:
                tp_ob = None
                try:
                    if hasattr(exchange, "get_orderbook") and callable(getattr(exchange, "get_orderbook")):
                        tp_ob = exchange.get_orderbook(market)
                except Exception:
                    tp_ob = None
                tp_limit_price = calculate_partial_tp_limit_price_fn(
                    tp_ob,
                    avg_buy_price=avg_buy_price,
                    adjust_price_fn=getattr(exchange, "adjust_price_to_tick", None),
                )
                tp_ord_type = "limit" if tp_limit_price is not None else "market"
                tp_mode_label = (
                    f"최우선 매도호가 지정가({tp_limit_price:,.2f}원, TTL {int(strategy_policy.PARTIAL_TP_LIMIT_TTL_SEC)}초)"
                    if tp_limit_price is not None
                    else "시장가(호가 미확보 폴백)"
                )
                logger.info(
                    f"🎉 [{korean_name} / {market} {exit_profile.partial_tp_log_prefix}{stage_name} 분할익절 발동] "
                    f"현재가 {current_price:,.2f}원(+{realized_profit_pct:.2f}%). {stage_name} {tp_mode_label} 익절!"
                )
                ctx.cancel_bot_open_orders(exchange, market)
                tp_submit_kwargs: dict[str, Any] = {
                    "market": market,
                    "side": "ask",
                    "volume": sell_vol,
                    "ord_type": tp_ord_type,
                    "position_id": market,
                    "exit_reason": f"PARTIAL_TP_{2 if is_stage2 else 1}",
                    "avg_buy_price": avg_buy_price,
                }
                if tp_limit_price is not None:
                    tp_submit_kwargs["price"] = tp_limit_price
                ctx.order_executor.submit(exchange, **tp_submit_kwargs)
            finally:
                ctx.trailing_tracker.release_exit_lock(market)
        return False

    if action_type == "TRAILING_STOP":
        if ctx.trailing_tracker.acquire_exit_lock(market):
            try:
                logger.info(
                    f"🎯 [{korean_name} / {market} 트레일링 스탑 익절 발동] "
                    f"최고점 {peak_p:,.2f}원(+{peak_profit_pct:.2f}%) ➜ "
                    f"현재 {current_price:,.2f}원(+{realized_profit_pct:.2f}%). 잔여 전량 시장가 익절!"
                )
                ctx.cancel_bot_open_orders(exchange, market)
                ctx.order_executor.submit(
                    exchange,
                    market=market,
                    side="ask",
                    volume=coin_available,
                    ord_type="market",
                    position_id=market,
                    exit_reason="TRAILING_STOP",
                    avg_buy_price=avg_buy_price,
                )
                if exit_profile.render_trailing_chart:
                    ctx.chart_renderer.render_trade_chart(
                        market=market,
                        korean_name=korean_name,
                        candles=candles_5m,
                        entry_price=avg_buy_price,
                        target_price=peak_p,
                        stop_loss=avg_buy_price,
                        action="SELL",
                    )
            finally:
                ctx.trailing_tracker.release_exit_lock(market)
        return True

    if not (coin_value >= min_order_krw and avg_buy_price > 0 and not ctx.order_journal.has_active_exit_order(market)):
        return False

    hold_duration_sec = time_mod.time() - entry_ts
    pnl_pct_current = ((current_price - avg_buy_price) / avg_buy_price) * 100.0

    # [1순위] 거래소별 AI Provider 기보유 포지션 동적 관리 (이벤트 드리븐: TP1/추세이탈/되돌림/손실/60분)
    ai_action = "HOLD"
    analyzer = getattr(market_inputs, "analyzer", None)
    if analyzer is not None and hasattr(analyzer, "evaluate_holding_position") and candles_5m:
        tp_stage = 0
        get_dash_state = getattr(ctx.trailing_tracker, "get_position_dashboard_state", None)
        if callable(get_dash_state):
            dash_state = get_dash_state(market)
            if isinstance(dash_state, dict):
                raw_tp_stage = dash_state.get("partial_tp_stage", 0)
                tp_stage = 1 if raw_tp_stage is True else (int(raw_tp_stage) if isinstance(raw_tp_stage, (int, float)) else 0)
        else:
            partial_map = getattr(ctx.trailing_tracker, "partial_tp_done", None)
            if isinstance(partial_map, dict):
                raw_tp_stage = partial_map.get(market, partial_map.get(market.upper(), 0))
                tp_stage = 1 if raw_tp_stage is True else (int(raw_tp_stage) if isinstance(raw_tp_stage, (int, float)) else 0)
        should_eval, eval_trigger = engine._should_run_holding_eval(
            market,
            current_price=current_price,
            avg_buy_price=avg_buy_price,
            peak_p=peak_p,
            tp_stage=tp_stage,
            is_swing=bool(is_swing),
            candles_1h=getattr(market_inputs, "candles_1h", None),
            candles_4h=candles_4h,
        )
        if should_eval:
            try:
                ws_client = getattr(ctx, "ws_client", None)
                real_trade_flow = (
                    ws_client.get_real_trade_flow(market)
                    if ws_client is not None and callable(getattr(ws_client, "get_real_trade_flow", None))
                    else None
                )
                holding_mode = "SWING" if is_swing else ("MEAN_REVERSION" if is_mr_pos else "SCALP")
                raw_entry_reason = getattr(ctx.trailing_tracker, "get_entry_reason", lambda _m: "")(market)
                entry_reason_ctx = str(raw_entry_reason or "")
                try:
                    ai_eval = analyzer.evaluate_holding_position(
                        market=market,
                        current_price=current_price,
                        avg_buy_price=avg_buy_price,
                        candles=candles_5m,
                        candles_1h=getattr(market_inputs, "candles_1h", None),
                        candles_4h=candles_4h,
                        orderbook=getattr(market_inputs, "orderbook", None),
                        hold_duration_sec=hold_duration_sec,
                        btc_context=btc_regime,
                        strategy_mode=holding_mode,
                        entry_reason=entry_reason_ctx,
                        peak_price=peak_p,
                        partial_tp_stage=tp_stage,
                        real_trade_flow=real_trade_flow,
                    )
                except TypeError:
                    ai_eval = analyzer.evaluate_holding_position(
                        market=market,
                        current_price=current_price,
                        avg_buy_price=avg_buy_price,
                        candles=candles_5m,
                        candles_1h=getattr(market_inputs, "candles_1h", None),
                        orderbook=getattr(market_inputs, "orderbook", None),
                        hold_duration_sec=hold_duration_sec,
                        btc_context=btc_regime,
                    )
                engine._last_holding_eval_ts[market.upper()] = time_mod.time()
                ai_action = ai_eval.get("action", "HOLD")
                if ai_action == "EMERGENCY_EXIT":
                    is_bot_pos = engine._is_bot_managed_position(market)
                    raw_swing = getattr(ctx.trailing_tracker, "is_swing_position", lambda m: False)(market)
                    is_swing = bool(raw_swing) if isinstance(raw_swing, (bool, int)) else False
                    is_safe_to_exit, guard_reason, fallback_action = validate_emergency_exit_safety_fn(
                        market=market,
                        korean_name=korean_name,
                        current_price=current_price,
                        avg_buy_price=avg_buy_price,
                        pnl_pct_current=pnl_pct_current,
                        hold_duration_sec=hold_duration_sec,
                        ai_eval=ai_eval,
                        candles_5m=candles_5m,
                        is_btc_crashing=market_inputs.is_btc_crashing,
                        is_bot_managed=is_bot_pos,
                        candles_1h=getattr(market_inputs, "candles_1h", None),
                        is_swing=is_swing,
                    )
                    if is_safe_to_exit and ctx.trailing_tracker.acquire_exit_lock(market):
                        try:
                            logger.warning(
                                f"🚨 [{korean_name} / {market} AI 긴급 전량 탈출 발동] "
                                f"현재가 {current_price:,.2f}원({pnl_pct_current:+.2f}%). "
                                f"트리거: {eval_trigger} | 가드: {guard_reason} | 사유: {ai_eval.get('reason')}"
                            )
                            ctx.cancel_bot_open_orders(exchange, market)
                            ctx.order_executor.submit(
                                exchange,
                                market=market,
                                side="ask",
                                volume=coin_available,
                                ord_type="market",
                                position_id=market,
                                exit_reason="AI_EMERGENCY_EXIT",
                                avg_buy_price=avg_buy_price,
                            )
                            if exit_profile.render_trailing_chart:
                                ctx.chart_renderer.render_trade_chart(
                                    market=market,
                                    korean_name=korean_name,
                                    candles=candles_5m,
                                    entry_price=avg_buy_price,
                                    target_price=current_price,
                                    stop_loss=current_price,
                                    action="SELL",
                                )
                            return True
                        finally:
                            ctx.trailing_tracker.release_exit_lock(market)
                    else:
                        logger.info(
                            f"🛡️ [{korean_name} / {market} AI 긴급 탈출 안전 가드 작동] "
                            f"{guard_reason} (행동 조정: {ai_action} ➜ {fallback_action})"
                        )
                        ai_action = fallback_action

                # AI가 동적 손절선을 갱신하는 두 경로에 같은 수익률과 가격 여유 기준을 적용한다.
                if ai_action in ("TIGHTEN_STOP", "RUNNER_HOLD"):
                    pnl_rate = (current_price - avg_buy_price) / avg_buy_price if avg_buy_price > 0 else 0.0
                    min_req_rate = getattr(strategy_policy, "BREAKEVEN_MIN_PROFIT_PCT", 0.020)
                    min_gap_pct = getattr(strategy_policy, "MIN_TRAILING_GAP_PCT", 0.015)

                    if pnl_rate < min_req_rate:
                        logger.info(
                            f"🛡️ [{korean_name} / {market} {ai_action} 안전 가드] "
                            f"현재 수익률 {pnl_rate * 100:+.2f}% < 최소 요구치 +{min_req_rate * 100:.1f}% 미달 ➜ "
                            f"조급한 휩쏘 털림 방지를 위해 손절선 상향을 취소하고 HOLD 유지"
                        )
                        ai_action = "HOLD"
                    else:
                        # 상향 손절선이 현재가에 너무 바짝 붙어 조기 털리지 않도록 여유 간격(최소 1.5%) 확보
                        max_allowed_sl = current_price * (1.0 - min_gap_pct)
                        min_guaranteed_sl = avg_buy_price * (1.0 + getattr(strategy_policy, "BREAKEVEN_STOP_PCT", 0.003))

                        if max_allowed_sl <= min_guaranteed_sl:
                            logger.info(
                                f"🛡️ [{korean_name} / {market} {ai_action} 여유 간격 부족] "
                                f"현재가 여유 상한({max_allowed_sl:,.2f}원) <= 본전 보장선({min_guaranteed_sl:,.2f}원) ➜ "
                                f"호가 노이즈 청산 방지를 위해 손절선 상향 보류(HOLD 유지)"
                            )
                            ai_action = "HOLD"
                        else:
                            proposed_sl = ai_eval.get("adjusted_stop_loss")
                            safe_sl = None
                            if proposed_sl is not None or ai_action == "TIGHTEN_STOP":
                                raw_sl = float(proposed_sl or 0.0)
                                if not math.isfinite(raw_sl):
                                    raise ValueError("AI 손절 제안이 유한한 가격이 아닙니다")
                                safe_sl = min(max(raw_sl, min_guaranteed_sl), max_allowed_sl)
                            ctx.trailing_tracker.update_dynamic_exit(
                                market,
                                target_price=ai_eval.get("adjusted_target_price"),
                                stop_loss=safe_sl,
                                runner_mode=(ai_action == "RUNNER_HOLD"),
                            )
                            if safe_sl is not None:
                                logger.info(
                                    f"🎯 [{korean_name} / {market} 손절선 상향 적용] "
                                    f"트리거: {eval_trigger} | 평단가 {avg_buy_price:,.2f}원 ➜ 상향 손절가 {safe_sl:,.2f}원 "
                                    f"(현재가 {current_price:,.2f}원 대비 -{((current_price - safe_sl) / current_price) * 100:.1f}% 여유 확보)"
                                )
            except Exception as e:
                ai_action = "HOLD"
                logger.debug(f"[{market}] AI 포지션 평가 예외 무시 (로컬 룰 유지): {e}")

    # AI 동적 손절선(Tightened Stop) 도달 여부 검사
    dynamic_sl = ctx.trailing_tracker.get_dynamic_stop_loss(market)
    if (
        isinstance(dynamic_sl, (int, float))
        and dynamic_sl > 0
        and current_price <= dynamic_sl
        and ctx.trailing_tracker.acquire_exit_lock(market)
    ):
        try:
            logger.info(
                f"🛡️ [{korean_name} / {market} AI 상향 손절선 도달 안착 청산] "
                f"현재가 {current_price:,.2f}원 <= 상향 손절가 {dynamic_sl:,.2f}원. 시장가 보호 청산!"
            )
            ctx.cancel_bot_open_orders(exchange, market)
            ctx.order_executor.submit(
                exchange,
                market=market,
                side="ask",
                volume=coin_available,
                ord_type="market",
                position_id=market,
                exit_reason="AI_TIGHTENED_STOP",
                avg_buy_price=avg_buy_price,
            )
            return True
        finally:
            ctx.trailing_tracker.release_exit_lock(market)

    # 최신 BTC 레짐을 트레일링 트래커에 동기화
    if hasattr(ctx.trailing_tracker, "set_btc_regime"):
        ctx.trailing_tracker.set_btc_regime(btc_regime)

    if btc_regime == "RISK_OFF":
        effective_time_stop = strategy_policy.TIME_STOP_SECONDS_RISK_OFF
        effective_max_hold = strategy_policy.TIME_STOP_MAX_HOLD_SECONDS
    elif btc_regime == "BULL_TREND":
        effective_time_stop = strategy_policy.BULL_TIME_STOP_SECONDS
        effective_max_hold = strategy_policy.BULL_TIME_STOP_MAX_HOLD_SECONDS
    elif is_night_session_fn():
        effective_time_stop = strategy_policy.NIGHT_TIME_STOP_SECONDS
        effective_max_hold = strategy_policy.TIME_STOP_MAX_HOLD_SECONDS
    else:
        effective_time_stop = strategy_policy.TIME_STOP_SECONDS_NORMAL
        effective_max_hold = strategy_policy.TIME_STOP_MAX_HOLD_SECONDS

    if is_swing:
        # 스윙 포지션은 4시간 확정봉 EMA20으로만 추세 청산을 판단한다.
        if not has_swing_candles:
            if not should_force_swing_data_unavailable_exit_fn(outage_duration_sec):
                logger.warning("[%s] 4H 확정봉 부족: 신규 BUY는 차단하고 기존 스윙 보호 주문만 유지합니다.", market)
                return False
            is_trend_exit = True
            trend_reason = "4H 데이터 불능이 12시간 지속되어 무기한 보유 방지 보호 청산"
        else:
            is_trend_exit, trend_reason = evaluate_swing_trend_exit_fn(
                candles_4h or [],
                current_price,
                candles_1h=market_inputs.candles_1h,
                confirm_with_1h=True,
            )
        if not is_trend_exit:
            return False  # 스윙 추세 지지 중이므로 홀딩 유지

        if ctx.trailing_tracker.acquire_exit_lock(market):
            try:
                logger.warning(f"🌊 [{korean_name} / {market} 스윙 추세 이탈 청산] {trend_reason}")
                canceled_cnt = ctx.cancel_bot_open_orders(exchange, market)
                sell_volume = coin_available
                if canceled_cnt:
                    try:
                        refreshed = exchange.get_balances() or {}
                        currency = market.split("-")[-1]
                        info = refreshed.get(currency, {}) if isinstance(refreshed, dict) else {}
                        avail = float(info.get("balance", 0.0) or 0.0) if isinstance(info, dict) else 0.0
                        if avail > 0.0:
                            get_bot_vol = getattr(ctx.order_journal, "get_bot_position_volume", None)
                            if callable(get_bot_vol):
                                bot_vol = float(get_bot_vol(market) or 0.0)
                                if bot_vol > 0.0:
                                    avail = min(avail, bot_vol)
                            sell_volume = avail
                    except Exception:
                        pass
                ctx.order_executor.submit(
                    exchange,
                    market=market,
                    side="ask",
                    volume=sell_volume,
                    ord_type="market",
                    position_id=market,
                    exit_reason="SWING_TREND_STOP",
                    avg_buy_price=avg_buy_price,
                )
                return True
            finally:
                ctx.trailing_tracker.release_exit_lock(market)
        return False

    is_new_listing = getattr(ctx.trailing_tracker, "is_new_listing_position", lambda m: False)(market)
    if is_new_listing:
        # 신규상장 단타: 60분 타임스탑·30분 조기탈출만 적용하고 일반 120분/모멘텀 조기탈출은 사용하지 않는다.
        is_early_new_listing_exit = (
            hold_duration_sec >= strategy_policy.NEW_LISTING_EARLY_EXIT_SECONDS
            and strategy_policy.NEW_LISTING_EARLY_EXIT_MIN_PNL_PCT <= pnl_pct_current <= strategy_policy.NEW_LISTING_EARLY_EXIT_MAX_PNL_PCT
        )
        is_time_stop_trigger = (
            hold_duration_sec >= strategy_policy.NEW_LISTING_TIME_STOP_SECONDS
            or is_early_new_listing_exit
        )
        if exit_profile.time_stop_recheck_active_exit:
            is_time_stop_trigger = is_time_stop_trigger and not ctx.order_journal.has_active_exit_order(market)

        if not is_time_stop_trigger:
            return False

        exit_reason_label = "NEW_LISTING_EARLY_EXIT" if is_early_new_listing_exit else "NEW_LISTING_TIME_STOP"
        if ctx.trailing_tracker.acquire_exit_lock(market):
            try:
                exit_desc = (
                    f"{strategy_policy.NEW_LISTING_EARLY_EXIT_SECONDS / 60:.0f}분 조기 횡보 탈출"
                    if is_early_new_listing_exit
                    else f"{strategy_policy.NEW_LISTING_TIME_STOP_SECONDS / 60:.0f}분 신규상장 타임스탑"
                )
                logger.info(
                    f"⏳ [{korean_name} / {market}] {exit_profile.time_stop_log_prefix}{exit_desc} 발동! "
                    f"(레짐: {btc_regime}, 손익률: {pnl_pct_current:+.2f}%, 보유시간: {hold_duration_sec / 60:.0f}분) "
                    f"➜ {exit_profile.time_stop_close_suffix}"
                )
                ctx.cancel_bot_open_orders(exchange, market)
                ctx.order_executor.submit(
                    exchange,
                    market=market,
                    side="ask",
                    volume=coin_available,
                    ord_type="market",
                    position_id=market,
                    exit_reason=exit_reason_label,
                    avg_buy_price=avg_buy_price,
                )
            finally:
                ctx.trailing_tracker.release_exit_lock(market)
        return True

    is_holding_support = False
    is_trend_broken = False
    is_above_vwap = True
    if candles_5m:
        vwap_data = calculate_vwap_fn(candles_5m)
        is_above_vwap = vwap_data.get("is_above", True)
        if len(candles_5m) >= 20:
            prices_5m = [float(c.get("trade_price", 0.0)) for c in candles_5m]
            ma20_5m = sum(prices_5m[:20]) / 20.0
            ma5_5m = sum(prices_5m[:5]) / 5.0
            is_holding_support = (current_price >= ma20_5m) or is_above_vwap
            is_trend_broken = (ma5_5m < ma20_5m * 0.995) and (not is_above_vwap)

    effective_be_pct = (
        strategy_policy.get_effective_breakeven_min_pct(current_price) * 100.0
        if hasattr(strategy_policy, "get_effective_breakeven_min_pct")
        else strategy_policy.TIME_STOP_BREAKEVEN_MIN_PNL_PCT * 100.0
    )
    be_threshold_pct = effective_be_pct
    is_breakeven_or_profit = pnl_pct_current >= be_threshold_pct
    is_time_stop_profit_trigger = (
        hold_duration_sec >= effective_time_stop
        and is_breakeven_or_profit
        and (not is_holding_support or hold_duration_sec >= effective_max_hold)
    )
    # 수익권(+0.3% 이상) 횡보 시 푼돈 조기 청산 대신 본전 보장(Auto Break-Even) 스탑 락인 후 목표가까지 홀딩 유지
    if hold_duration_sec >= effective_time_stop and is_breakeven_or_profit:
        if hasattr(ctx.trailing_tracker, "activate_breakeven") and not ctx.trailing_tracker.is_breakeven_active(market, avg_buy_price=avg_buy_price):
            ctx.trailing_tracker.activate_breakeven(market)
            logger.info(
                f"🛡️ [{korean_name} / {market}] 횡보 시간 경과({hold_duration_sec / 60:.0f}분) + 수익권({pnl_pct_current:+.2f}%) ➜ "
                f"푼돈 조기 청산 대신 [본전 보장 스탑(Auto Break-Even)] 활성화 후 목표가까지 홀딩 유지!"
            )
        # 지지선이 유지되거나 1H 추세가 살아있는 한, 푼돈 타임스탑 익절로 추세를 조기 차단하지 않고 트레일링/목표가까지 홀딩
        if is_holding_support or hold_duration_sec < effective_max_hold:
            is_time_stop_profit_trigger = False

    # 1H봉 MTF 추세 지지 확인
    is_1h_trend_alive = True
    candles_1h = getattr(market_inputs, "candles_1h", None)
    if candles_1h and len(candles_1h) >= 20:
        c1h_cur = float(candles_1h[0].get("trade_price", 0.0) or current_price)
        p1h = [float(c.get("trade_price", 0.0)) for c in candles_1h]
        ema20_1h = calculate_ema_fn(p1h, 20)
        is_1h_trend_alive = c1h_cur >= (ema20_1h * 0.985)

    is_time_stop_loss_trigger = (
        (hold_duration_sec >= effective_max_hold or (hold_duration_sec >= effective_time_stop and is_trend_broken))
        and (pnl_pct_current < be_threshold_pct)
    )
    # NORMAL/RISK_OFF에서 5분봉 추세 이탈과 1H 대세 추세 훼손이 동시에 발생하면 50% 경과 시점부터 손실 확대 전 조기 정리한다.
    if (
        btc_regime != "BULL_TREND"
        and is_trend_broken
        and (not is_1h_trend_alive)
        and hold_duration_sec >= (effective_time_stop * 0.5)
        and pnl_pct_current < be_threshold_pct
    ):
        is_time_stop_loss_trigger = True

    # 상승장(BULL_TREND)에서는 1H 추세가 살아있고 정상 눌림목(-1.5% 초과) 구간이면 5분봉 단기 이탈만으로 성급히 손절하지 않는다.
    if (
        btc_regime == "BULL_TREND"
        and is_1h_trend_alive
        and pnl_pct_current > -1.5
        and hold_duration_sec < effective_max_hold
    ):
        is_time_stop_loss_trigger = False

    # 상승장(BULL_TREND)에서는 단기 횡보 숨고르기가 정상적이므로 조기 모멘텀 탈출을 비활성화하여 털림 방지
    # 초저가주/일반주의 실질 수수료 BEP 마진 미달 구간(-0.50% ~ BEP 미만)에서 추세 이탈 시 모멘텀 조기 탈출
    is_early_momentum_exit = (
        (btc_regime != "BULL_TREND")
        and hold_duration_sec >= strategy_policy.MOMENTUM_EARLY_EXIT_SECONDS
        and (-0.50 <= pnl_pct_current < effective_be_pct)
        and (not is_above_vwap)
        and is_trend_broken
    )

    # AI가 명시적으로 보유(HOLD 또는 RUNNER_HOLD)를 유지하거나 1시간봉 대세 추세가 살아있는 경우,
    # 정규 손절선에 닿지 않은 상태에서 단순 시간 경과에 의한 조기 손절을 방지하여 휩쏘 털림 차단
    ai_holds_position = (ai_action in ("RUNNER_HOLD", "HOLD")) and (hold_duration_sec < effective_max_hold * 1.5)
    if (ai_holds_position or (is_1h_trend_alive and is_holding_support)) and not is_trend_broken:
        is_time_stop_loss_trigger = False
        is_early_momentum_exit = False

    is_time_stop_trigger = is_time_stop_profit_trigger or is_time_stop_loss_trigger or is_early_momentum_exit
    if exit_profile.time_stop_recheck_active_exit:
        is_time_stop_trigger = is_time_stop_trigger and not ctx.order_journal.has_active_exit_order(market)

    if not is_time_stop_trigger:
        return False

    exit_reason_label = "MOMENTUM_EARLY_EXIT" if is_early_momentum_exit else "TIME_STOP"
    if ctx.trailing_tracker.acquire_exit_lock(market):
        try:
            exit_desc = (
                "15분 모멘텀 소멸 조기 본전 탈출"
                if is_early_momentum_exit
                else f"{effective_time_stop / 60:.0f}분 횡보 타임스탑"
            )
            logger.info(
                f"⏳ [{korean_name} / {market}] {exit_profile.time_stop_log_prefix}{exit_desc} 발동! "
                f"(레짐: {btc_regime}, 손익률: {pnl_pct_current:+.2f}%, 보유시간: {hold_duration_sec / 60:.0f}분) "
                f"➜ {exit_profile.time_stop_close_suffix}"
            )
            ctx.cancel_bot_open_orders(exchange, market)
            ctx.order_executor.submit(
                exchange,
                market=market,
                side="ask",
                volume=coin_available,
                ord_type="market",
                position_id=market,
                exit_reason=exit_reason_label,
                avg_buy_price=avg_buy_price,
            )
        finally:
            ctx.trailing_tracker.release_exit_lock(market)
    return True


__all__ = ["execute_priority_exits", "should_run_holding_eval"]
