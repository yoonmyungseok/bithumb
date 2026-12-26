"""5분 사이클 신규 매수 실행 위임 헬퍼.

`TradingCycleEngine.process_buy_execution()`의 본문 로직을 분리한 모듈이다.
`calculate_risk_position_size`, `calculate_planned_entry_price_cap`,
`evaluate_buy_orderbook_impact`, `is_night_session`, `StrategyPolicy` 등
`trading_runtime` 네임스페이스 의존성은 인자로 주입받아 기존 `mock.patch`
호환성, Fail-Closed 게이트, 포지션 사이징, 호가 보정 불변식을 100% 보존한다.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from runtime.models import MarketBuyInputs


def execute_buy_execution(
    engine: Any,
    market_inputs: MarketBuyInputs,
    *,
    time_mod: Any,
    strategy_policy: Any,
    calculate_planned_entry_price_cap_fn: Callable[..., float],
    calculate_risk_position_size_fn: Callable[..., float],
    estimate_cost_adjusted_reward_risk_fn: Callable[..., float | None],
    is_major_market_fn: Callable[[str], bool],
    evaluate_swing_entry_cached_fn: Callable[..., tuple[bool, str]],
    evaluate_swing_trend_entry_fn: Callable[..., tuple[bool, str]],
    is_night_session_fn: Callable[[], bool],
    calculate_btc_beta_72h_fn: Callable[..., float],
    evaluate_buy_orderbook_impact_fn: Callable[..., tuple[bool, str, dict[str, Any]]],
) -> bool:
    """신규 매수 실행. True면 마켓 루프 continue(차단 또는 완료 후 다음 종목)."""
    ctx = engine.context
    buy_profile = engine.buy_profile
    logger = ctx.logger
    min_order_krw = engine.config.min_order_krw
    safe_order_krw = 5500.0

    market = market_inputs.market
    korean_name = market_inputs.korean_name
    exchange = market_inputs.exchange
    audit_decision = market_inputs.audit_decision

    if buy_profile.block_unresolved_market and ctx.order_journal.has_unresolved_market(market):
        logger.warning(
            "[%s] 이전 주문의 거래소 결과가 확정되지 않아 신규 매수를 차단합니다. data/order_journal.json을 확인하세요.",
            market,
        )
        return True

    if buy_profile.enforce_pre_buy_safety_gates:
        if market_inputs.is_bot_paused or not market_inputs.is_entry_ready:
            if not market_inputs.is_entry_ready:
                logger.warning("[%s] REST 주문 대사 미완료로 신규 매수를 차단합니다.", market)
            logger.info(f"[{korean_name} / {market}] 봇이 일시정지 상태이므로 신규 매수를 건너뜁니다.")
            return True
        if market_inputs.is_kill_switch:
            logger.info(f"[{korean_name} / {market}] 킬 스위치 발동 상태이므로 신규 매수를 건너뜁니다.")
            return True

    if buy_profile.block_duplicate_position and market_inputs.coin_value >= min_order_krw:
        logger.info(
            f"[{korean_name} / {market}] 이미 보유 중인 포지션({market_inputs.coin_value:,.0f}원)이므로 중복 매수를 건너뜁니다 (보유 유지)."
        )
        return True

    loss_reentry_guard = getattr(ctx, "risk_off_loss_reentry_guard", None)
    if (
        loss_reentry_guard is not None
        and hasattr(loss_reentry_guard, "applies_to_entry_path")
    ):
        try:
            if loss_reentry_guard.applies_to_entry_path(
                market_inputs.btc_regime,
                market_inputs.candidate_type,
                market=market,
            ):
                guard_res = loss_reentry_guard.check_reentry_blocked(
                    market,
                    btc_regime=market_inputs.btc_regime,
                    candidate_type=market_inputs.candidate_type,
                )
                if isinstance(guard_res, tuple) and len(guard_res) >= 2 and guard_res[0]:
                    block_info = guard_res[1] if isinstance(guard_res[1], dict) else {}
                    block_reason = block_info.get("summary", "당일 손실 재진입 차단")
                    logger.warning("[%s] 주문 직전 당일 손실 재진입 차단: %s", market, block_reason)
                    audit_decision(
                        market,
                        "BLOCKED",
                        "RISK_OFF_LOSS_REENTRY_BLOCK",
                        [block_reason],
                        {
                            "exchange": block_info.get("exchange", "upbit"),
                            "market": market,
                            "previous_exit_at": block_info.get("previous_exit_at"),
                            "exit_reason": block_info.get("exit_reason"),
                            "loss_count": block_info.get("loss_count", 1),
                            "next_allowed_at": block_info.get("next_allowed_at"),
                        },
                    )
                    return True
        except Exception as exc:
            logger.warning("[%s] 주문 직전 손실 재진입 가드 판정 예외: %s", market, exc)

    if (
        buy_profile.block_alt_on_btc_crash
        and market != "KRW-BTC"
        and market_inputs.is_btc_crashing
    ):
        logger.warning(
            f"[{korean_name} / {market}] 비트코인 급락세({market_inputs.btc_status_msg})로 인해 알트코인 매수를 방어적으로 차단합니다."
        )
        if buy_profile.send_btc_crash_block_alert is not None:
            buy_profile.send_btc_crash_block_alert(market, korean_name, market_inputs.btc_status_msg)
        return True

    alloc_pct = market_inputs.alloc_pct
    dyn_max_pos_pct = market_inputs.dyn_max_pos_pct
    dyn_max_positions = market_inputs.dyn_max_positions
    krw_available = market_inputs.krw_available
    current_total_equity = market_inputs.current_total_equity
    entry_price = market_inputs.entry_price
    stop_loss = market_inputs.stop_loss
    current_price = market_inputs.current_price

    # 스마트 오더 체결 (Smart Order Placement):
    # 고알파(>=65점), 모멘텀 돌파/신규상장, 또는 고확신 셋업의 경우,
    # 호가 스프레드가 0.50% 이하이고 최우선 매도호가가 현재가 대비 0.50% 이내이면
    # 최우선 매도호가(Ask 1)로 제출하여 즉시 체결 유도 (상승장 미체결 취소 방지)
    alpha_score = int(market_inputs.selected_entry.get("alpha_score", 0) or 0)
    cand_type = str(market_inputs.candidate_type or "").upper()
    eff_cand_type = str(getattr(market_inputs, "effective_candidate_type", "") or cand_type).upper()
    is_breakout_or_listing = (cand_type in ("MOMENTUM_BREAKOUT", "NEW_LISTING")) or (
        eff_cand_type in ("MOMENTUM_BREAKOUT", "NEW_LISTING")
    )
    is_high_conviction = (alpha_score >= 65) or is_breakout_or_listing
    strategy_mode_pre = str(market_inputs.strategy_mode or "SCALP").upper()
    is_swing_buy = strategy_mode_pre == "SWING"
    entry_tick_size = 0.0
    get_tick_fn = getattr(exchange, "get_tick_size", None)
    if callable(get_tick_fn) and entry_price > 0:
        try:
            entry_tick_size = float(get_tick_fn(entry_price) or 0.0)
        except (TypeError, ValueError):
            entry_tick_size = 0.0
    planned_entry_cap = calculate_planned_entry_price_cap_fn(
        entry_price=entry_price,
        current_price=current_price,
        orderbook=market_inputs.orderbook,
        is_swing=is_swing_buy,
        is_high_conviction=is_high_conviction,
        tick_size=entry_tick_size,
    )
    smart_taker_price = None
    if (is_high_conviction or is_swing_buy) and market_inputs.orderbook:
        ob_units = market_inputs.orderbook.get("orderbook_units") or []
        if ob_units:
            best_ask = float(ob_units[0].get("ask_price", 0.0) or 0.0)
            best_bid = float(ob_units[0].get("bid_price", 0.0) or 0.0)
            if best_ask > 0 and best_bid > 0:
                spread_ratio = (best_ask - best_bid) / best_bid
                # 스윙/고확신 주문은 계획가 상한(planned_entry_cap, 스프레드 0.50% 이내 추격 버퍼 포함) 이하까지만 허용한다.
                if (
                    spread_ratio <= 0.0050
                    and best_ask <= current_price * 1.005
                    and 0 < planned_entry_cap
                    and best_ask <= planned_entry_cap
                ):
                    smart_taker_price = best_ask

    if buy_profile.use_slot_based_budget:
        effective_capital = (
            current_total_equity
            if current_total_equity > 0
            else (krw_available + max(0.0, ctx.risk_manager.realized_pnl_krw))
        )
        max_slot_budget = effective_capital / max(1, dyn_max_positions)
        slot_budget = min(
            krw_available,
            max_slot_budget * (alloc_pct / dyn_max_pos_pct if alloc_pct < dyn_max_pos_pct else 1.0),
        )
        if smart_taker_price is not None:
            order_price = exchange.adjust_price_to_tick(smart_taker_price, side="bid", mode="round")
            logger.info(
                f"⚡ [{market}] 스마트 오더 발동 (알파={alpha_score}점, 후보={cand_type}): "
                f"최우선 매도호가(Ask 1) {order_price:,.2f}원으로 즉시 체결 유도"
            )
        elif buy_profile.use_entry_price_guard:
            order_price = entry_price if (0 < entry_price <= current_price * 1.002) else current_price
            order_price = exchange.adjust_price_to_tick(order_price, side="bid")
        else:
            order_price = entry_price or current_price
            order_price = exchange.adjust_price_to_tick(order_price, side="bid")
        risk_scale = ctx.risk_manager.get_risk_scale_factor()
        strategy_mode = str(market_inputs.strategy_mode or "SCALP").upper()
        risk_based_budget = calculate_risk_position_size_fn(
            total_equity=effective_capital,
            entry_price=order_price,
            stop_loss=stop_loss,
            risk_fraction=0.01,
            fee_rate=0.0004,
            slippage_rate=0.001,
            max_position_pct=dyn_max_pos_pct,
            min_order_krw=min_order_krw,
            risk_scale_factor=risk_scale,
            strategy_mode=strategy_mode,
            market=market,
        )
        # 스윙 + 동적 슬롯 경로에서는 자본 100만 원↑ 6슬롯 균등 분할(16.7%)로 리스크 패리티 결과를 강제 절삭하지 않고
        # 리스크 패리티 + 단일 종목 상한(메이저 35%/알트 30%) + 레짐 총 노출도 헤드룸으로 단일화한다.
        use_swing_risk_parity = (
            strategy_mode == "SWING"
            and hasattr(ctx, "risk_guard")
            and getattr(ctx.risk_guard, "dynamic_slots_enabled", False)
        )
        if use_swing_risk_parity:
            trade_budget = min(krw_available, risk_based_budget)
        else:
            # 리스크 기반 사이징이 최소 주문금액 미달(0.0)이면 슬롯 한도로 우회 진입하지 않고 차단한다.
            trade_budget = min(krw_available, slot_budget, risk_based_budget)
    else:
        if smart_taker_price is not None:
            order_price = exchange.adjust_price_to_tick(smart_taker_price, side="bid", mode="round")
            logger.info(
                f"⚡ [{market}] 스마트 오더 발동 (알파={alpha_score}점, 후보={cand_type}): "
                f"최우선 매도호가(Ask 1) {order_price:,.2f}원으로 즉시 체결 유도"
            )
        else:
            base_order_price = entry_price or current_price
            order_price = exchange.adjust_price_to_tick(base_order_price, side="bid")
        alloc_pct = alloc_pct or dyn_max_pos_pct
        max_slot_budget = current_total_equity * alloc_pct
        risk_scale = ctx.risk_manager.get_risk_scale_factor()
        strategy_mode = str(market_inputs.strategy_mode or "SCALP").upper()
        calculated_size = calculate_risk_position_size_fn(
            total_equity=current_total_equity,
            entry_price=order_price,
            stop_loss=stop_loss,
            max_position_pct=alloc_pct,
            min_order_krw=min_order_krw,
            risk_scale_factor=risk_scale,
            strategy_mode=strategy_mode,
            market=market,
        )
        trade_budget = min(krw_available, max_slot_budget, calculated_size)

    # 호가 보정과 일반 주문 경로까지 포함해 계획가 상한(planned_entry_cap)을 최종 확인한다.
    if (
        not all(math.isfinite(float(value)) and float(value) > 0 for value in (entry_price, planned_entry_cap, order_price))
        or order_price > planned_entry_cap
    ):
        logger.warning("[%s] 계획 진입가 상한을 확인할 수 없거나 주문가가 상한을 초과하여 매수를 차단합니다.", market)
        audit_decision(market, "BLOCKED", "PLANNED_ENTRY_PRICE", ["계획 진입가 상한 미충족"], {})
        return True

    # 백테스트의 기본 비용 가정을 사용한 관측값이며 신규 매수의 추가 차단 기준은 아니다.
    estimated_rr = estimate_cost_adjusted_reward_risk_fn(
        order_price, market_inputs.target_price, stop_loss, 0.0005, strategy_policy.SLIPPAGE_RATE
    )
    if estimated_rr is not None:
        logger.info(
            "[%s] 계획가 %.8f 주문가 %.8f 비용 가정 손익비 %.3f (편도 수수료 0.05%%, 청산 슬리피지 %.2f%%; 관측)",
            market,
            entry_price,
            order_price,
            estimated_rr,
            strategy_policy.SLIPPAGE_RATE * 100,
        )
    else:
        logger.info("[%s] 목표가·손절가 또는 비용 가정이 유효하지 않아 비용 가정 손익비를 산출하지 못했습니다.", market)

    if trade_budget <= 0:
        logger.info(
            f"[{korean_name} / {market}] 리스크 기반 포지션 사이징 한도 미달(0원) ➜ 신규 매수 차단"
        )
        audit_decision(
            market, "BLOCKED", "RISK_SIZING_ZERO", ["리스크 기반 포지션 사이징 한도 미달(최소 주문금액 미만)"], {},
        )
        return True

    # 알트코인 포지션 사이징 균등화 (10% ~ 15% 균등 분할 & 심야 10% 캡)
    # 특정 종목 몰빵 및 극소액 푼돈 진입 쏠림을 원천 차단
    is_major = is_major_market_fn(market)
    is_swing = strategy_mode == "SWING"
    if is_swing and getattr(market_inputs, "candles_4h", None):
        buy_candles_1h = getattr(market_inputs, "candles_1h", None) or None
        swing_entry_ok, swing_fail_reason = evaluate_swing_entry_cached_fn(
            engine._swing_entry_cycle_cache,
            market,
            market_inputs.candles_4h,
            current_price,
            evaluate_swing_trend_entry_fn,
            candles_1h=buy_candles_1h,
        )
        if not swing_entry_ok:
            logger.warning("[%s] 스윙 주문 실행 직전 4H 추세 미달 fail-closed 차단: %s", market, swing_fail_reason)
            audit_decision(market, "BLOCKED", "SWING_TREND_ENTRY_FAILED", [swing_fail_reason], {})
            return True

    if not is_major and current_total_equity > 0:
        is_risk_off = getattr(market_inputs, "btc_regime", "") == "RISK_OFF"
        if is_risk_off:
            # 약세장 RISK_OFF 시: 알트코인(단타/스윙 포함) 비중 및 40만 원 상한 일관 적용
            max_alt_alloc = (
                strategy_policy.get_risk_off_max_alt_alloc_pct()
                if hasattr(strategy_policy, "get_risk_off_max_alt_alloc_pct")
                else getattr(strategy_policy, "RISK_OFF_MAX_ALT_ALLOC_PCT", 0.12)
            )
            max_alt_budget = min(
                current_total_equity * max_alt_alloc,
                (
                    strategy_policy.get_risk_off_max_alt_budget_krw()
                    if hasattr(strategy_policy, "get_risk_off_max_alt_budget_krw")
                    else getattr(strategy_policy, "RISK_OFF_MAX_ALT_BUDGET_KRW", 200000.0)
                ),
            )
        elif not is_swing:
            max_alt_alloc = (
                getattr(strategy_policy, "NIGHT_SESSION_MAX_ALLOC_PCT", 0.10)
                if is_night_session_fn()
                else getattr(strategy_policy, "MAX_ALT_ALLOC_PCT", 0.15)
            )
            max_alt_budget = current_total_equity * max_alt_alloc
        else:
            swing_adaptive_on = strategy_policy.is_swing_adaptive_session_filter_enabled(buy_profile.exchange_name)
            if swing_adaptive_on:
                max_alt_alloc = strategy_policy.SWING_ALT_MAX_SINGLE_POS_PCT
            else:
                max_alt_alloc = (
                    getattr(strategy_policy, "NIGHT_SESSION_MAX_ALLOC_PCT", 0.20)
                    if is_night_session_fn()
                    else getattr(strategy_policy, "SWING_ALLOC_RATIO", 0.50)
                )
            max_alt_budget = current_total_equity * max_alt_alloc

        # 클램핑 적용 (가용 원화 한도 내에서 안전하게 제한)
        # 최소 비중은 리스크 계산 결과를 증액하는 근거로 쓰지 않는다.
        clamped_budget = min(krw_available, trade_budget, max_alt_budget)
        if abs(clamped_budget - trade_budget) > 100.0:
            logger.info(
                f"⚖️ [{korean_name} / {market} 알트 비중 {'RISK_OFF' if is_risk_off else '균등화'} 조정] "
                f"기존 {int(trade_budget):,d}원 ➜ 조정 {int(clamped_budget):,d}원 "
                f"(시드 {int(current_total_equity):,d}원 대비 {((clamped_budget / current_total_equity) * 100):.1f}% | "
                f"상한: {max_alt_alloc * 100:.0f}%, 최대 {int(max_alt_budget):,d}원)"
            )
        trade_budget = clamped_budget

    # 최소 주문금액을 맞추려고 리스크 기반 예산을 다시 늘리지 않는다.

    # 동적 슬롯 총 투자 비중(Total Exposure) 상한 사전 헤드룸 클램핑
    # (체결 직전 리스크 가드에서 총 비중 초과로 전면 차단되는 현상 방지)
    if current_total_equity > 0 and hasattr(ctx, "risk_guard") and getattr(ctx.risk_guard, "dynamic_slots_enabled", False):
        regime = getattr(market_inputs, "btc_regime", "NORMAL")
        guard_max_exp = getattr(ctx.risk_guard, "max_total_exposure_pct", 0.90)
        regime_max_exp = strategy_policy.get_regime_max_exposure(regime, guard_max_exp)
        effective_max_exp = min(guard_max_exp, regime_max_exp)
        max_headroom_order = max(0.0, krw_available - current_total_equity * (1.0 - effective_max_exp))
        if max_headroom_order < trade_budget:
            logger.info(
                f"🛡️ [{market}] 레짐({regime}) 총 투자 비중 상한({effective_max_exp * 100:.0f}%) 가용 헤드룸 클램핑: "
                f"기존 {int(trade_budget):,d}원 ➜ 가용 {int(max_headroom_order):,d}원"
            )
            trade_budget = max_headroom_order

    # 시장 폭 BTC 독주(BTC_DOMINANCE) 구간에서는 알트 비중을 절제한다.
    breadth_info = getattr(market_inputs, "market_breadth", None)
    if (
        not is_major
        and isinstance(breadth_info, dict)
        and strategy_policy.is_market_breadth_enabled(buy_profile.exchange_name)
    ):
        b_mult = float(breadth_info.get("alt_alloc_multiplier", 1.0) or 1.0)
        if 0.0 < b_mult < 1.0 and str(breadth_info.get("breadth_regime", "")) == "BTC_DOMINANCE":
            scaled_budget = trade_budget * b_mult
            logger.info(
                "🌐 [%s] 시장 폭 BTC 독주(BTC_DOMINANCE) 알트 비중 %.0f%% 조정: %s원 ➜ %s원",
                market,
                b_mult * 100.0,
                f"{int(trade_budget):,d}",
                f"{int(scaled_budget):,d}",
            )
            trade_budget = scaled_budget

    # 포트폴리오 72H 유효 BTC 베타 상한 캡 (동시 피격·상관 손실 통제)
    beta_state = getattr(market_inputs, "portfolio_beta_state", None)
    if (
        current_total_equity > 0
        and isinstance(beta_state, dict)
        and strategy_policy.is_portfolio_beta_cap_enabled(buy_profile.exchange_name)
    ):
        headroom_beta = float(beta_state.get("headroom", strategy_policy.get_portfolio_max_btc_beta()))
        max_beta = float(beta_state.get("max_beta", strategy_policy.get_portfolio_max_btc_beta()))
        eff_beta = float(beta_state.get("effective_beta", 0.0) or 0.0)
        cand_beta = calculate_btc_beta_72h_fn(
            getattr(market_inputs, "candles_4h", None),
            getattr(market_inputs, "btc_candles_4h", None),
            market=market,
        )
        max_budget_by_beta = current_total_equity * (headroom_beta / cand_beta) if cand_beta > 0 else trade_budget
        if max_budget_by_beta < safe_order_krw or (max_budget_by_beta * 0.995) < min_order_krw:
            logger.warning(
                "🛡️ [%s] 포트폴리오 72H BTC 베타 상한 도달 차단 (현재 %.2fx / 상한 %.2fx, 후보 β=%.2f)",
                market,
                eff_beta,
                max_beta,
                cand_beta,
            )
            audit_decision(
                market,
                "BLOCKED",
                "PORTFOLIO_BTC_BETA_CAP",
                [f"포트폴리오 유효 BTC 베타 상한({max_beta:.2f}x) 도달"],
                {"effective_beta": eff_beta, "max_beta": max_beta, "candidate_beta": cand_beta},
            )
            return True
        if max_budget_by_beta < trade_budget:
            logger.info(
                "🛡️ [%s] 포트폴리오 72H BTC 베타 캡 조정 (현재 %.2fx / 상한 %.2fx, 후보 β=%.2f): %s원 ➜ %s원",
                market,
                eff_beta,
                max_beta,
                cand_beta,
                f"{int(trade_budget):,d}",
                f"{int(max_budget_by_beta):,d}",
            )
            trade_budget = max_budget_by_beta

    if trade_budget < safe_order_krw or (trade_budget * 0.995) < min_order_krw:
        if buy_profile.use_slot_based_budget:
            logger.warning(
                f"[{korean_name} / {market}] 매수 예산 부족: "
                f"요청금액 {trade_budget:,.0f}원 < 안전최소주문금액 {safe_order_krw:,.0f}원"
            )
        else:
            logger.warning(
                f"[{korean_name} / {market}] 매수 예산 부족: "
                f"요청 {trade_budget:,.0f}원 < 최소 {safe_order_krw:,.0f}원"
            )
        audit_decision(market, "BLOCKED", "BUDGET", ["매수 예산 부족"], {"trade_budget": trade_budget})
        return True

    impact_ok, impact_reason, impact_details = evaluate_buy_orderbook_impact_fn(
        orderbook=market_inputs.orderbook,
        order_krw=trade_budget,
        reference_price=current_price,
    )
    if not impact_ok:
        if engine.config.orderbook_slippage_enforcement:
            logger.warning("[%s] %s", market, impact_reason)
            audit_decision(market, "BLOCKED", "ORDERBOOK_SLIPPAGE", [impact_reason], impact_details)
            return True
        logger.info("[%s] [관찰] %s", market, impact_reason)
        audit_decision(market, "OBSERVED", "ORDERBOOK_SLIPPAGE", [impact_reason], impact_details)

    held_swings = getattr(ctx.trailing_tracker, "get_swing_markets", lambda: [])()
    held_new_listings = getattr(ctx.trailing_tracker, "get_new_listing_markets", lambda: [])()
    is_safe, rejection_reason = ctx.risk_guard.validate_buy(
        market=market,
        order_krw=trade_budget,
        available_krw=krw_available,
        total_equity=current_total_equity,
        held_markets=market_inputs.held_markets,
        strategy_mode=strategy_mode,
        held_swing_markets=held_swings,
        held_new_listing_markets=held_new_listings,
    )
    if not is_safe:
        logger.warning(
            f"[{market}] {buy_profile.risk_guard_log_label}로 매수 차단: {rejection_reason}"
        )
        audit_decision(market, "BLOCKED", "RISK_GUARD", [rejection_reason], {"trade_budget": trade_budget})
        return True

    order_volume = (trade_budget * 0.995) / order_price
    formatted_volume = exchange.round_volume(market, order_volume)
    if formatted_volume <= 0:
        if buy_profile.use_slot_based_budget:
            logger.warning(f"[{market}] 계산된 수량이 너무 작아 주문 취소: {formatted_volume}")
        else:
            logger.warning(f"[{market}] 주문 수량 오류: {formatted_volume}")
        audit_decision(market, "BLOCKED", "ORDER_VALIDATION", ["주문 수량 오류"], {"volume": formatted_volume})
        return True

    candidate_type = market_inputs.candidate_type
    use_recovery_rebound = market_inputs.use_recovery_rebound
    if buy_profile.use_simple_buy_log:
        logger.info(
            f"🛒 [{buy_profile.buy_log_prefix}{korean_name} / {market} 신규 매수 실행] "
            f"주문가={order_price:,.2f}원, 수량={formatted_volume:.6f}, 투입금액={int(trade_budget):,d}원"
        )
    else:
        entry_label = (
            buy_profile.entry_label_recovery
            if use_recovery_rebound
            else (
                "신규상장 단타"
                if candidate_type == "NEW_LISTING"
                else (
                    buy_profile.entry_label_momentum
                    if candidate_type == "MOMENTUM_BREAKOUT"
                    else buy_profile.entry_label_default
                )
            )
        )
        logger.info(
            f"🛒 [{korean_name} / {market} {entry_label} 매수 실행] "
            f"주문가={order_price:,.2f}원, 수량={formatted_volume:.6f}, 투입금액={int(trade_budget):,d}원"
        )

    ctx.cancel_bot_open_orders(exchange, market)

    if buy_profile.enforce_pre_buy_safety_gates:
        from order_safety.pre_buy_gate import evaluate_pre_buy_submit_gate

        gate_ok, gate_code, gate_reason, gate_details = evaluate_pre_buy_submit_gate(
            market=market,
            exchange_name=buy_profile.exchange_name,
            order_journal=ctx.order_journal,
            current_price=current_price,
            ws_client=ctx.ws_client,
            cooldown_manager=ctx.cooldown_manager,
            check_cooldown=True,
        )
        if not gate_ok:
            logger.warning(
                "[%s] 주문 제출 직전 신규 BUY fail-closed(%s): %s",
                market,
                gate_code,
                gate_reason,
            )
            audit_decision(
                market,
                "BLOCKED",
                gate_code,
                [gate_reason],
                gate_details,
            )
            return True

    selected_entry = market_inputs.selected_entry
    entry_snapshot = dict(selected_entry.get("strategy_snapshot", {}))
    # 스마트 호가·재정정은 계획 진입가 상한(planned_entry_cap) 이하 불변식을 항상 유지한다.
    entry_snapshot.update({
        "exchange": buy_profile.exchange_name,
        "market": market,
        "entry_decision_at": market_inputs.now_str,
        "entry_reason": market_inputs.reason,
        "target_price": market_inputs.target_price,
        "stop_loss": stop_loss,
        "planned_entry_price": planned_entry_cap,
        "base_entry_price": entry_price,
        # 체결 이후에도 이 포지션이 초입 모멘텀 경로였음을 보존한다.
        "momentum_phase": market_inputs.momentum_phase,
        "strategy_mode": strategy_mode,
        "candidate_type": candidate_type,
        "policy_mode": "RECOVERY_REBOUND" if use_recovery_rebound else ("SWING" if is_swing else "STANDARD"),
    })
    if market_inputs.consensus_id:
        entry_snapshot["consensus_id"] = market_inputs.consensus_id
    position_id = f"{buy_profile.exchange_name}:{market}:{int(time_mod.time() * 1000)}"
    ctx.order_executor.submit(
        exchange,
        market=market,
        side="bid",
        price=order_price,
        volume=formatted_volume,
        ord_type="limit",
        position_id=position_id,
        expected_price=order_price,
        entry_strategy_snapshot=entry_snapshot,
        exchange_name=buy_profile.exchange_name,
    )
    audit_decision(
        market,
        "BUY_SUBMITTED",
        "RECOVERY_REBOUND" if use_recovery_rebound else ("SWING" if is_swing else "STANDARD"),
        [],
        {
            "order_price": order_price,
            "volume": formatted_volume,
            "trade_budget": trade_budget,
            "momentum_phase": market_inputs.momentum_phase,
        },
    )

    if buy_profile.render_buy_chart:
        ctx.chart_renderer.render_trade_chart(
            market=market,
            korean_name=korean_name,
            candles=market_inputs.candles_5m,
            entry_price=order_price,
            target_price=market_inputs.target_price,
            stop_loss=stop_loss,
            action="BUY",
            reason=market_inputs.reason,
        )
    return False


__all__ = ["execute_buy_execution"]
