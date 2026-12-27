"""5분 사이클 진입 게이팅(거시 레짐·평균회귀·반등·모멘텀·AI 전략 산출 및 감사) 위임 헬퍼.

`TradingCycleEngine.process_entry_gating()`의 본문 로직을 분리한 모듈이다.
`entry_signal`, `recovery_rebound_signal`, `select_completed_candles`,
`StrategyPolicy`, `time` 등 `trading_runtime` 네임스페이스 의존성은 인자로
주입받아 기존 `mock.patch` 호환성과 `entry_audit_payload` 계약을 100% 보존한다.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Callable

from runtime.models import EntryGatingResult

if TYPE_CHECKING:
    from runtime.models import MarketEntryInputs


def _evaluate_macro_regime_and_mr(
    engine: Any,
    market_inputs: MarketEntryInputs,
    *,
    is_holding_for_macro: bool,
    is_recovery_observe_only: bool,
    is_bear_rs_alt_observe_only: bool = False,
    strategy_policy: Any,
    mean_reversion_signal_1h_fn: Callable[..., dict[str, Any]],
) -> EntryGatingResult | None:
    """BTC 1D 거시 하락 레짐 스위치, 안 B 관찰, 1H 평균회귀(MR) 분기를 평가한다."""
    ctx = engine.context
    entry_profile = engine.entry_profile
    logger = ctx.logger

    market = market_inputs.market
    korean_name = market_inputs.korean_name
    current_price = market_inputs.current_price
    candles_1h = market_inputs.candles_1h
    candles_4h = market_inputs.candles_4h
    orderbook = market_inputs.orderbook
    btc_regime = market_inputs.btc_regime
    is_btc_crashing = market_inputs.is_btc_crashing
    dyn_max_pos_pct = market_inputs.dyn_max_pos_pct
    now_str = market_inputs.now_str
    audit_decision = market_inputs.audit_decision

    macro_state = market_inputs.macro_regime_state
    if macro_state is None:
        macro_state = getattr(engine, "_macro_regime_state", None)
    macro_switch_on = strategy_policy.is_macro_regime_switch_enabled(entry_profile.signal_exchange)
    if (
        macro_switch_on
        and isinstance(macro_state, dict)
        and not bool(macro_state.get("allow_trend_swing", True))
        and not is_holding_for_macro
    ):
        macro_reason = str(macro_state.get("reason") or "BTC 일봉 하락 레짐")
        macro_audit: dict[str, Any] = {
            "btc_regime": btc_regime,
            "macro_regime": macro_state.get("macro_regime"),
            "btc_1d_candle_start": macro_state.get("btc_1d_candle_start"),
            "btc_1d_candle_end": macro_state.get("btc_1d_candle_end"),
            "btc_1d_close": macro_state.get("btc_close"),
            "btc_1d_ema100": macro_state.get("ema100"),
            "btc_1d_cache_status": macro_state.get("btc_1d_cache_status", "UNKNOWN"),
        }
        # 안 B 관찰 전용 유입 메이저는 MR/실주문/AI 경로로 새어나가지 않도록 관찰 기록 후 즉시 종료한다.
        if is_recovery_observe_only:
            engine._maybe_record_shadow_recovery_swing(
                market=market,
                current_price=current_price,
                candles_4h=candles_4h,
                candles_1h=candles_1h,
                macro_state=macro_state,
                macro_audit=macro_audit,
                is_btc_crashing=is_btc_crashing,
                audit_decision=audit_decision,
                signal_exchange=entry_profile.signal_exchange,
            )
            return EntryGatingResult(should_continue=True)
        # 관찰 전용 알트 RS 주도주 마커 역시 MR/AI/실주문 경로로 새어나가지 않도록 기록 후 즉시 종료한다.
        if is_bear_rs_alt_observe_only:
            maybe_record_bear_rs = getattr(engine, "_maybe_record_shadow_bear_rs_alt", None)
            if callable(maybe_record_bear_rs):
                maybe_record_bear_rs(
                    market=market,
                    current_price=current_price,
                    candles_4h=candles_4h,
                    candles_1h=candles_1h,
                    btc_candles_4h=getattr(market_inputs, "btc_candles_4h", None),
                    orderbook=orderbook,
                    candidate_metadata=getattr(market_inputs, "candidate_metadata", None),
                    macro_state=macro_state,
                    macro_audit=macro_audit,
                    is_btc_crashing=is_btc_crashing,
                    audit_decision=audit_decision,
                    signal_exchange=entry_profile.signal_exchange,
                )
            return EntryGatingResult(should_continue=True)
        mr_enabled = strategy_policy.is_mr_enabled(entry_profile.signal_exchange)
        if mr_enabled and candles_1h:
            is_shock_now, _, _ = strategy_policy.is_macro_shock_active(engine.exchange_scope)
            mr_sig = mean_reversion_signal_1h_fn(
                candles_1h=candles_1h,
                orderbook=orderbook,
                market=market,
                current_price=current_price,
                is_btc_crashing=is_btc_crashing,
                is_macro_shock=is_shock_now,
                btc_7d_change_pct=macro_state.get("btc_7d_change_pct"),
            )
            # MR 미충족으로 MACRO_BEAR_SWING_BLOCK에 기록될 때 실제 탈락 원인을 감사 페이로드에서 추적할 수 있게 남긴다.
            macro_audit["mr_evaluated"] = True
            macro_audit["mr_reject_reason"] = str(mr_sig.get("reason") or "")
            macro_audit["mr_rsi_wilder"] = mr_sig.get("rsi_wilder")
            macro_audit["mr_bb_z"] = mr_sig.get("bb_z")
            macro_audit["mr_btc_7d_change_pct"] = mr_sig.get("btc_7d_change_pct")
            if mr_sig.get("allow_buy"):
                mr_payload = {
                    **macro_audit,
                    "current_price": current_price,
                    "mr_signal": mr_sig,
                }
                mr_enforce = strategy_policy.is_mr_enforcement_enabled(entry_profile.signal_exchange)
                get_mr_mkts = getattr(ctx.trailing_tracker, "get_mean_reversion_markets", None)
                open_mr_count = len(get_mr_mkts()) if callable(get_mr_mkts) else 0
                if not mr_enforce:
                    logger.info("🧪 [%s] [MEAN_REVERSION 관찰] %s (실주문 비활성화)", market, mr_sig["reason"])
                    audit_decision(market, "SHADOW_MR_BUY", "MEAN_REVERSION_OBSERVE", [], mr_payload)
                    return EntryGatingResult(should_continue=True)
                if (
                    not market_inputs.is_bot_paused
                    and not market_inputs.is_kill_switch
                    and market_inputs.is_entry_ready
                    and not is_btc_crashing
                    and not market_inputs.is_cooldown
                    and open_mr_count < strategy_policy.MR_MAX_OPEN_POSITIONS
                ):
                    mr_alloc = min(dyn_max_pos_pct, strategy_policy.MR_MAX_ALLOC_PCT)
                    mr_record = {
                        "market": market,
                        "korean_name": korean_name,
                        "status": "ACTIVE",
                        "action": "BUY",
                        "current_price": current_price,
                        "entry_price": mr_sig["entry_price"],
                        "target_price": mr_sig["target_price"],
                        "stop_loss": mr_sig["stop_loss"],
                        "alloc_pct": mr_alloc,
                        "reason": mr_sig["reason"],
                        "policy_mode": "MEAN_REVERSION",
                        "candidate_type": "MEAN_REVERSION",
                        "allow_buy": True,
                        "updated_at": now_str,
                    }
                    if hasattr(ctx, "latest_strategies") and isinstance(ctx.latest_strategies, dict):
                        ctx.latest_strategies[market] = mr_record
                    audit_decision(market, "BUY_APPROVED", "MEAN_REVERSION", [], mr_payload)
                    return EntryGatingResult(
                        should_continue=False,
                        status="ACTIVE",
                        action="BUY",
                        entry_price=mr_sig["entry_price"],
                        target_price=mr_sig["target_price"],
                        stop_loss=mr_sig["stop_loss"],
                        alloc_pct=mr_alloc,
                        reason=mr_sig["reason"],
                        effective_candidate_type="MEAN_REVERSION",
                        selected_entry=mr_sig,
                        latest_strategy_record=mr_record,
                    )

        engine._maybe_record_shadow_recovery_swing(
            market=market,
            current_price=current_price,
            candles_4h=candles_4h,
            candles_1h=candles_1h,
            macro_state=macro_state,
            macro_audit=macro_audit,
            is_btc_crashing=is_btc_crashing,
            audit_decision=audit_decision,
            signal_exchange=entry_profile.signal_exchange,
        )

        if strategy_policy.MACRO_REGIME_BEAR_BLOCK_SWING:
            audit_decision(
                market,
                "BLOCKED",
                "MACRO_BEAR_SWING_BLOCK",
                [f"거시 하락 레짐 추세 스윙 차단: {macro_reason}"],
                macro_audit,
            )
            return EntryGatingResult(should_continue=True)
    return None


def _extract_public_candles(candles: list[dict[str, Any]] | None, limit: int) -> list[dict[str, Any]]:
    """병행 평가 감사 페이로드용 공개 캔들 요약 목록을 추출한다."""
    out: list[dict[str, Any]] = []
    for c in (candles or [])[:limit]:
        if not isinstance(c, dict):
            continue
        out.append({
            "candle_date_time_utc": c.get("candle_date_time_utc", ""),
            "opening_price": c.get("opening_price"),
            "high_price": c.get("high_price"),
            "low_price": c.get("low_price"),
            "trade_price": c.get("trade_price"),
            "candle_acc_trade_price": c.get("candle_acc_trade_price"),
            "candle_acc_trade_volume": c.get("candle_acc_trade_volume"),
        })
    return out


def _extract_spread_pct(ob: dict[str, Any] | None) -> float | None:
    """호가 스냅샷에서 최우선 매도/매수 호가 스프레드(%)를 계산한다."""
    if not isinstance(ob, dict):
        return None
    units = ob.get("orderbook_units")
    if not isinstance(units, list) or not units or not isinstance(units[0], dict):
        return None
    ask = float(units[0].get("ask_price") or 0.0)
    bid = float(units[0].get("bid_price") or 0.0)
    if ask > 0 and bid > 0 and ask >= bid:
        return round((ask - bid) / bid * 100.0, 4)
    return None


def _populate_parallel_eval_audit_metadata(
    entry_audit_payload: dict[str, Any],
    *,
    market_inputs: MarketEntryInputs,
    completed_candles_5m: list[dict[str, Any]],
    completed_candles_1h: list[dict[str, Any]] | None,
    candles_4h: list[dict[str, Any]] | None,
    orderbook: dict[str, Any] | None,
    selected_entry: dict[str, Any],
    entry_indicators: dict[str, Any],
    allow_ai: bool,
    called_ai_flag: bool,
    entry_policy_mode: str,
    effective_candidate_type: str,
    base_safety_passed: bool,
    is_holding: bool,
    reentry_allowed: bool,
    ws_healthy: bool,
    is_btc_crashing: bool,
    is_macro_shock: bool,
    provider_block_reason: str,
    is_dip_support: bool,
    rebound_ok: bool,
    orderbook_ok: bool,
    risk_off_alpha_ok: bool,
    risk_off_macd_ok: bool,
    swing_entry_passed: bool,
    pre_qualification_passed: bool,
    is_candle_valid: bool,
    is_macro_valid: bool,
    rsi_valid: bool,
    is_1h_trend_valid: bool,
    is_quality_promising: bool,
    current_price: float,
    sel_pct_b: float,
    pct_b_cap: float,
    ob_ratio: float,
    min_ob_ratio: float,
    candidate_relative_strength: float,
    candidate_trade_value: float,
    candidate_metadata: dict[str, Any],
    logger: Any,
) -> None:
    """연구용 병행 평가(parallel_entry_eval)를 위한 공개 시장 특징과 게이트 상태를 기록한다."""
    try:
        ai_budget_rem = getattr(market_inputs, "ai_budget_remaining", None)
        bar_5m_utc = (
            str(completed_candles_5m[0].get("candle_date_time_utc", "") or "")
            if completed_candles_5m and isinstance(completed_candles_5m[0], dict)
            else ""
        )
        bar_5m_ts = (
            completed_candles_5m[0].get("timestamp")
            if completed_candles_5m and isinstance(completed_candles_5m[0], dict)
            else None
        )
        bar_1h_utc = (
            str(completed_candles_1h[0].get("candle_date_time_utc", "") or "")
            if completed_candles_1h and isinstance(completed_candles_1h[0], dict)
            else ""
        )
        bar_4h_utc = (
            str(candles_4h[0].get("candle_date_time_utc", "") or "")
            if candles_4h and isinstance(candles_4h[0], dict)
            else ""
        )
        hard_gates_dict = (
            selected_entry.get("checklist", {}).get("hard_gates", {})
            if isinstance(selected_entry.get("checklist"), dict)
            else {}
        )
        entry_audit_payload["allow_ai_analysis"] = bool(allow_ai)
        entry_audit_payload["ai_budget_remaining"] = int(ai_budget_rem) if ai_budget_rem is not None else None
        entry_audit_payload["ai_budget_exhausted"] = bool(
            not allow_ai and ai_budget_rem is not None and int(ai_budget_rem) <= 0
        )
        entry_audit_payload["called_ai"] = bool(called_ai_flag)
        entry_audit_payload["local_allow_buy"] = bool(selected_entry.get("allow_buy", False))
        entry_audit_payload["alpha_score"] = int(selected_entry.get("alpha_score", 0) or 0)
        entry_audit_payload["strategy_path"] = entry_policy_mode
        entry_audit_payload["candidate_group_hint"] = effective_candidate_type
        entry_audit_payload["safety_state"] = {
            "base_safety_passed": bool(base_safety_passed),
            "is_holding": bool(is_holding),
            "reentry_allowed": bool(reentry_allowed),
            "ws_healthy": bool(ws_healthy),
            "is_entry_ready": bool(market_inputs.is_entry_ready),
            "is_bot_paused": bool(market_inputs.is_bot_paused),
            "is_kill_switch": bool(market_inputs.is_kill_switch),
            "is_btc_crashing": bool(is_btc_crashing),
            "is_macro_shock": bool(is_macro_shock),
            "provider_blocked": bool(provider_block_reason),
        }
        entry_audit_payload["gating_checks"] = {
            "hard_gates_passed": bool(hard_gates_dict.get("all_passed", False)),
            "is_dip_support": bool(is_dip_support),
            "rebound_ok": bool(rebound_ok),
            "orderbook_ok": bool(orderbook_ok),
            "risk_off_alpha_ok": bool(risk_off_alpha_ok),
            "risk_off_macd_ok": bool(risk_off_macd_ok),
            "swing_entry_passed": bool(swing_entry_passed),
            "pre_qualification_passed": bool(pre_qualification_passed),
            "is_candle_valid": bool(is_candle_valid),
            "is_macro_valid": bool(is_macro_valid),
            "rsi_valid": bool(rsi_valid),
            "is_1h_trend_valid": bool(is_1h_trend_valid),
            "is_quality_promising": bool(is_quality_promising),
            "momentum_entry_slot_available": bool(market_inputs.momentum_entry_slot_available),
        }
        entry_audit_payload["public_market_features"] = {
            "bar_5m_utc": bar_5m_utc,
            "bar_5m_ts": bar_5m_ts,
            "bar_1h_utc": bar_1h_utc,
            "bar_4h_utc": bar_4h_utc,
            "current_price": current_price,
            "rsi": selected_entry.get("rsi"),
            "pct_b": sel_pct_b,
            "pct_b_cap": pct_b_cap,
            "atr_pct": selected_entry.get("atr_pct"),
            "orderbook_ratio": ob_ratio,
            "min_orderbook_ratio": min_ob_ratio,
            "rebound_confirmed": entry_indicators.get("rebound_confirmed", selected_entry.get("rebound_confirmed")),
            "macd_slope": entry_indicators.get("macd_slope"),
            "macd_is_accelerating": entry_indicators.get("macd_is_accelerating"),
            "relative_strength": candidate_relative_strength,
            "acc_trade_price_24h": candidate_trade_value,
            "change_rate_24h": float(candidate_metadata.get("change_rate", 0.0) or 0.0),
            "spread_pct": _extract_spread_pct(orderbook),
            "candles_5m_recent": _extract_public_candles(completed_candles_5m, 12),
            "candles_1h_recent": _extract_public_candles(completed_candles_1h, 8),
            "candles_4h_recent": _extract_public_candles(candles_4h, 6),
        }
    except Exception as audit_meta_exc:
        logger.debug("[%s] 병행 평가 감사 메타데이터 생성 생략: %s", market_inputs.market, audit_meta_exc)


def execute_entry_gating(
    engine: Any,
    market_inputs: MarketEntryInputs,
    *,
    time_mod: Any,
    strategy_policy: Any,
    mean_reversion_signal_1h_fn: Callable[..., dict[str, Any]],
    classify_listing_maturity_fn: Callable[..., str],
    should_block_for_minimum_candles_fn: Callable[..., bool],
    is_new_listing_eligible_fn: Callable[..., tuple[bool, str]],
    select_completed_candles_fn: Callable[..., list[dict[str, Any]]],
    has_confirmed_swing_trend_candles_fn: Callable[[list[dict[str, Any]] | None], bool],
    evaluate_swing_entry_cached_fn: Callable[..., tuple[bool, str]],
    evaluate_swing_trend_entry_fn: Callable[..., tuple[bool, str]],
    entry_signal_fn: Callable[..., dict[str, Any]],
    recovery_rebound_signal_fn: Callable[..., dict[str, Any]],
    calculate_relative_strength_fn: Callable[..., dict[str, Any]],
    load_external_macro_event_context_fn: Callable[[str], Any],
    is_rs_leader_fn: Callable[..., bool],
    is_night_session_fn: Callable[[], bool],
    is_ai_direct_entry_eligible_fn: Callable[..., bool],
    get_momentum_extended_alpha_threshold_fn: Callable[..., int],
    calculate_position_stop_fn: Callable[..., float],
    is_major_market_fn: Callable[[str], bool],
    calculate_swing_dynamic_exit_plan_fn: Callable[..., dict[str, Any]],
    is_us_volatility_session_fn: Callable[[], bool],
) -> EntryGatingResult:
    """1차 퀀트 게이트 -> 반등/모멘텀/AI 전략 산출 및 audit 기록."""
    ctx = engine.context
    entry_profile = engine.entry_profile
    buy_profile = engine.buy_profile
    logger = ctx.logger
    min_order_krw = engine.config.min_order_krw

    market = market_inputs.market
    korean_name = market_inputs.korean_name
    candidate_type = market_inputs.candidate_type
    candidate_metadata = market_inputs.candidate_metadata
    momentum_phase = str(candidate_metadata.get("momentum_phase", "CONFIRMED")).upper()
    analyzer = market_inputs.analyzer
    exchange = market_inputs.exchange
    coin_available = market_inputs.coin_available
    avg_buy_price = market_inputs.avg_buy_price
    current_price = market_inputs.current_price
    coin_value = market_inputs.coin_value
    krw_available = market_inputs.krw_available
    candles_5m = market_inputs.candles_5m
    candles_1h = market_inputs.candles_1h
    candles_4h = market_inputs.candles_4h
    orderbook = market_inputs.orderbook
    btc_regime = market_inputs.btc_regime
    btc_status_msg = market_inputs.btc_status_msg
    is_btc_crashing = market_inputs.is_btc_crashing
    is_cooldown = market_inputs.is_cooldown
    is_extreme_fear = market_inputs.is_extreme_fear
    dyn_max_pos_pct = market_inputs.dyn_max_pos_pct
    now_str = market_inputs.now_str
    audit_decision = market_inputs.audit_decision

    if entry_profile.enforce_pre_entry_safety_gates:
        if market_inputs.is_bot_paused or market_inputs.is_kill_switch or not market_inputs.is_entry_ready:
            if not market_inputs.is_entry_ready:
                logger.warning("[%s] REST 주문 대사 미완료로 신규 매수를 차단합니다.", market)
            logger.info(f"[{market}] 봇 일시정지 또는 킬스위치 상태로 신규 매수 생략")
            audit_decision(
                market, "BLOCKED", "SAFETY",
                ["봇 일시정지, 킬스위치 또는 REST 주문 대사 미완료"],
                {"btc_regime": btc_regime},
            )
            return EntryGatingResult(should_continue=True)

    # 가용 원화 예수금이 최소 주문 금액 미만인 경우 신규 매수 게이트 조기 차단
    if market_inputs.coin_available <= 0 and market_inputs.krw_available < strategy_policy.MIN_ORDER_KRW:
        logger.info(
            "[%s] 가용 원화(%.0f원) < 최소 주문(%.0f원) ➜ 신규 매수 게이트 조기 통과(HOLD)",
            market,
            market_inputs.krw_available,
            strategy_policy.MIN_ORDER_KRW,
        )
        audit_decision(
            market, "BLOCKED", "INSUFFICIENT_CASH",
            [f"가용 원화({market_inputs.krw_available:.0f}원) < 최소 주문({strategy_policy.MIN_ORDER_KRW:.0f}원)"],
            {"krw_available": market_inputs.krw_available, "min_order_krw": strategy_policy.MIN_ORDER_KRW},
        )
        return EntryGatingResult(should_continue=True)

    reentry_allowed = True
    reentry_reason = ""
    if entry_profile.block_on_reentry_denied:
        reentry_allowed, reentry_reason = ctx.cooldown_manager.check_reentry_allowed(market, current_price)
        if not reentry_allowed:
            logger.info(f"[{market}] {reentry_reason}으로 신규 매수 생략")
            audit_decision(
                market, "BLOCKED", "MARKET_COOLDOWN", [reentry_reason],
                {"btc_regime": btc_regime, "current_price": current_price},
            )
            return EntryGatingResult(should_continue=True)

    # BTC 1D EMA60 거시 레짐 스위치 (하락장 신규 추세 스윙 차단 + 1H 과매도 평균회귀 관찰/소액 모드)
    is_holding_for_macro = coin_value >= min_order_krw and avg_buy_price > 0
    is_recovery_observe_only = str(candidate_type or "").upper() == "RECOVERY_OBSERVE"
    is_bear_rs_alt_observe_only = str(candidate_type or "").upper() == "BEAR_RS_ALT_OBSERVE"
    macro_early_result = _evaluate_macro_regime_and_mr(
        engine,
        market_inputs,
        is_holding_for_macro=is_holding_for_macro,
        is_recovery_observe_only=is_recovery_observe_only,
        is_bear_rs_alt_observe_only=is_bear_rs_alt_observe_only,
        strategy_policy=strategy_policy,
        mean_reversion_signal_1h_fn=mean_reversion_signal_1h_fn,
    )
    if macro_early_result is not None:
        return macro_early_result

    # 거시 스위치 비활성화 또는 레짐 전환 직후에도 관찰 전용 마커는 절대 실거래 진입으로 진행하지 않는다.
    if is_recovery_observe_only or is_bear_rs_alt_observe_only:
        return EntryGatingResult(should_continue=True)

    listing_maturity = classify_listing_maturity_fn(
        candles_4h, candles_1h, candles_5m, market_inputs.four_hour_history_status,
    )
    if should_block_for_minimum_candles_fn(
        entry_profile.require_minimum_candles,
        listing_maturity,
        candles_5m,
    ):
        logger.warning("[%s] 캔들 데이터 부족으로 진입 생략", market)
        return EntryGatingResult(should_continue=True)
    effective_candidate_type = candidate_type
    use_new_listing_path = False
    completed_candles_1h: list[dict[str, Any]] | None = None
    night_session_active = is_night_session_fn()
    candidate_trade_value = float(candidate_metadata.get("acc_trade_price_24h", 0.0) or 0.0)
    candidate_relative_strength = float(candidate_metadata.get("relative_strength", 0.0) or 0.0)

    if listing_maturity == "INSUFFICIENT":
        logger.info("[%s] 캔들 데이터 부족으로 진입 생략", market)
        audit_decision(
            market, "BLOCKED", "INSUFFICIENT_CANDLES",
            ["신규상장·성숙 경로 모두 캔들 부족"],
            {"btc_regime": btc_regime},
        )
        return EntryGatingResult(should_continue=True)

    if listing_maturity == "NEW_LISTING":
        if not strategy_policy.is_new_listing_enabled(buy_profile.exchange_name):
            logger.warning("[%s] 신규상장 경로 비활성화로 신규 BUY 차단", market)
            return EntryGatingResult(should_continue=True)
        eligible, eligibility_reason = is_new_listing_eligible_fn(
            listing_maturity,
            acc_trade_price_24h=candidate_trade_value,
            change_rate=float(candidate_metadata.get("change_rate", 0.0) or 0.0),
            relative_strength=candidate_relative_strength,
            btc_regime=btc_regime,
            exchange=buy_profile.exchange_name,
        )
        if not eligible:
            if candidate_metadata.get("new_listing_screener_verified"):
                logger.warning(
                    "[%s] 신규상장 후보 자격 미충족(스크리너 사전검증 후 상태 변화): %s",
                    market, eligibility_reason,
                )
            else:
                logger.warning("[%s] 신규상장 후보 자격 미충족: %s", market, eligibility_reason)
            audit_decision(
                market, "BLOCKED", "NEW_LISTING_INELIGIBLE",
                [eligibility_reason],
                {"btc_regime": btc_regime, "listing_maturity": listing_maturity},
            )
            return EntryGatingResult(should_continue=True)
        completed_candles_5m = select_completed_candles_fn(
            candles_5m,
            minimum_count=strategy_policy.NEW_LISTING_MIN_5M_COMPLETED,
        )
        if not completed_candles_5m:
            logger.warning("[%s] 신규상장 5분 확정봉 부족으로 신규 BUY 차단", market)
            return EntryGatingResult(should_continue=True)
        use_new_listing_path = True
        effective_candidate_type = "NEW_LISTING"
        logger.info(
            "[%s] 신규상장 단타 경로 활성화(4H/1H 게이트 면제, 5분 확정 %d개)",
            market,
            len(completed_candles_5m),
        )
    else:
        if not has_confirmed_swing_trend_candles_fn(candles_4h):
            logger.warning("[%s] 4H 확정봉 데이터 부족 또는 조회 실패로 신규 BUY 차단", market)
            return EntryGatingResult(should_continue=True)
        completed_candles_5m = select_completed_candles_fn(candles_5m, minimum_count=25)
        completed_candles_1h = select_completed_candles_fn(candles_1h, minimum_count=20)
        if not completed_candles_5m or not completed_candles_1h:
            logger.warning("[%s] 5분/1시간 확정봉 데이터가 부족하거나 불일치하여 신규 매수 차단", market)
            return EntryGatingResult(should_continue=True)

        is_holding = coin_value >= min_order_krw and avg_buy_price > 0
        is_swing_candidate = (
            effective_candidate_type == "SWING"
            or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
        )
        if (
            strategy_policy.is_swing_only_mode(entry_profile.signal_exchange)
            and not is_swing_candidate
            and not is_holding
        ):
            logger.info("[%s] 스윙 전용 모드 활성화로 단타 신규 진입 차단 (candidate_type=%s)", market, effective_candidate_type)
            return EntryGatingResult(should_continue=True)
        if is_swing_candidate and not is_holding:
            is_swing_entry_ok, swing_entry_reason = evaluate_swing_entry_cached_fn(
                engine._swing_entry_cycle_cache,
                market,
                candles_4h,
                current_price,
                evaluate_swing_trend_entry_fn,
                candles_1h=completed_candles_1h,
            )
            if not is_swing_entry_ok:
                logger.info("[%s] %s", market, swing_entry_reason)
                return EntryGatingResult(should_continue=True)

    local_entry = entry_signal_fn(
        candles=completed_candles_5m,
        candles_1h=completed_candles_1h,
        btc_regime=btc_regime,
        orderbook=orderbook,
        market=market,
        exchange=entry_profile.signal_exchange,
        entry_type=effective_candidate_type,
        is_night=night_session_active,
        relative_strength=candidate_relative_strength,
        candles_4h=candles_4h,
        btc_candles_4h=market_inputs.btc_candles_4h,
    )

    if not entry_profile.block_on_reentry_denied:
        reentry_allowed, reentry_reason = ctx.cooldown_manager.check_reentry_allowed(market, current_price)

    is_holding = coin_value >= min_order_krw and avg_buy_price > 0
    # AI Provider 불확실성은 기존 포지션 보호를 건드리지 않고 신규 BUY 경로만 닫는다.
    provider_block_reason = ""
    provider_block_hook = getattr(engine.config, "new_buy_block_reason", None)
    if callable(provider_block_hook):
        # 테스트/레거시 설정 객체의 동적 Mock 값은 차단 사유로 해석하지 않는다.
        candidate_reason = provider_block_hook()
        provider_block_reason = candidate_reason.strip() if isinstance(candidate_reason, str) else ""
    # entry_safety 래치가 켜져도 여기서 return 하지 않는다. 업비트와 동일하게 종목별 진입
    # Gemini가 정상 JSON을 반환할 때만 entry_safety를 해제하고, 그 전까지는 아래에서 BUY만 막는다.
    entry_safety_recovery = bool(provider_block_reason) and not is_holding
    ws_health = (
        ctx.ws_client.get_health_status(market=market)
        if hasattr(ctx.ws_client, "get_health_status")
        else {"is_healthy": True, "status": "OK"}
    )
    ws_healthy = ws_health.get("is_healthy", True)

    is_swing_only_active = strategy_policy.is_swing_only_mode(entry_profile.signal_exchange)
    is_swing_candidate_pre = (
        effective_candidate_type == "SWING"
        or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
    )
    # 스윙 전용 모드 또는 스윙 후보는 단타 역매수(SHAKEOUT_SWEEP/RECOVERY_REBOUND)로 우회 진입하지 않는다.
    disable_scalp_bypass = is_swing_only_active or is_swing_candidate_pre

    if disable_scalp_bypass:
        recovery_entry = {"allow_buy": False, "reason": "스윙 전용/후보 경로에서 단타 반등 우회 비활성화"}
    else:
        recovery_entry = recovery_rebound_signal_fn(
            candles=completed_candles_5m,
            candles_1h=completed_candles_1h,
            btc_regime=btc_regime,
            orderbook=orderbook,
            market=market,
            exchange=entry_profile.signal_exchange,
            relative_strength=float(candidate_metadata.get("relative_strength", 0.0) or 0.0),
            candidate_trade_value=float(candidate_metadata.get("acc_trade_price_24h", 0.0) or 0.0),
            is_night=night_session_active,
        )
    recovery_slot_available = True
    should_check_recovery_slot = (
        not disable_scalp_bypass
        and getattr(strategy_policy, "RECOVERY_REBOUND_LIVE_ENABLED", False)
        and is_cooldown
        and not is_btc_crashing
        and ws_healthy
        and effective_candidate_type != "MOMENTUM_BREAKOUT"
        and not use_new_listing_path
        and not is_holding
        and not local_entry.get("allow_buy", False)
        and recovery_entry.get("allow_buy", False)
    )
    if should_check_recovery_slot:
        cooldown_ts = float(getattr(ctx.risk_manager, "cooldown_until_ts", 0.0) or 0.0)
        recovery_window_start = max(time_mod.time() - 1800.0, cooldown_ts - 1800.0) if cooldown_ts > 0 else (time_mod.time() - 1800.0)
        recovery_slot_available = not ctx.decision_db.has_recovery_entry_since(
            entry_profile.recovery_db_exchange, recovery_window_start,
        )
    # 개미털기 역매수(SHAKEOUT_SWEEP) 경로 평가
    is_sweep_enabled = (
        not disable_scalp_bypass
        and (
            strategy_policy.is_shakeout_sweep_enabled(entry_profile.signal_exchange)
            if hasattr(strategy_policy, "is_shakeout_sweep_enabled")
            else True
        )
    )
    shakeout_entry: dict[str, Any] = {}
    should_eval_shakeout = (
        is_sweep_enabled
        and completed_candles_5m
        and not is_btc_crashing
        and not is_holding
        and not use_new_listing_path
        and (effective_candidate_type == "SHAKEOUT_SWEEP" or not local_entry.get("allow_buy", False))
    )
    if effective_candidate_type == "SHAKEOUT_SWEEP":
        shakeout_entry = local_entry
    elif should_eval_shakeout:
        shakeout_entry = entry_signal_fn(
            candles=completed_candles_5m,
            candles_1h=completed_candles_1h,
            btc_regime=btc_regime,
            orderbook=orderbook,
            market=market,
            exchange=entry_profile.signal_exchange,
            entry_type="SHAKEOUT_SWEEP",
            is_night=night_session_active,
            relative_strength=candidate_relative_strength,
        )

    sweep_reentry_allowed = reentry_allowed
    if shakeout_entry.get("allow_buy", False):
        try:
            sweep_reentry_allowed, _ = ctx.cooldown_manager.check_reentry_allowed(
                market, current_price, allow_shakeout_reclaim=True
            )
        except TypeError:
            sweep_reentry_allowed, _ = ctx.cooldown_manager.check_reentry_allowed(
                market, current_price
            )

    use_shakeout_sweep = (
        is_sweep_enabled
        and shakeout_entry.get("allow_buy", False)
        and sweep_reentry_allowed
        and not is_btc_crashing
        and ws_healthy
        and not is_holding
        and not use_new_listing_path
    )

    use_recovery_rebound = (
        not disable_scalp_bypass
        and strategy_policy.RECOVERY_REBOUND_LIVE_ENABLED
        and is_cooldown and not is_btc_crashing and ws_healthy
        and effective_candidate_type != "MOMENTUM_BREAKOUT"
        and not use_new_listing_path
        and not use_shakeout_sweep
        and not local_entry.get("allow_buy", False)
        and recovery_entry.get("allow_buy", False) and recovery_slot_available
    )
    selected_entry = (
        shakeout_entry
        if use_shakeout_sweep
        else (recovery_entry if use_recovery_rebound else local_entry)
    )
    base_safety_passed = (
        not is_holding
        and (sweep_reentry_allowed if use_shakeout_sweep else reentry_allowed)
        and not is_btc_crashing
        and ws_healthy
        and current_price >= strategy_policy.MIN_ASSET_PRICE_KRW
    )
    use_momentum_breakout = (
        effective_candidate_type == "MOMENTUM_BREAKOUT"
        and base_safety_passed
        and local_entry.get("allow_buy", False)
    )
    # AI 직접 분석 자격 (무료 티어 500 RPD 쿼터 가드 및 1차 유효성 게이팅 적용)
    allow_ai = getattr(market_inputs, "allow_ai_analysis", True)

    # 1차 유효성 게이팅: 로컬 룰이 관망인 종목이 AI 검토를 받으려면 최소한의 싹수가 있어야 함
    # API 캔들은 최신순(index 0 = 최신봉)이므로 0번 봉 시가와 최근 20봉을 사용한다.
    curr_open = float(candles_5m[0].get("opening_price", current_price)) if candles_5m else current_price
    is_candle_valid = current_price >= (curr_open * 0.996)  # 5분봉이 -0.4% 초과 장대음봉 추락 중이 아닐 것
    is_macro_shock, _shock_until, _shock_reason = strategy_policy.is_macro_shock_active(engine.exchange_scope)
    is_macro_valid = not is_btc_crashing and btc_regime != "PANIC_SELL" and not is_macro_shock

    rsi_valid = True
    if candles_5m and len(candles_5m) >= 15:
        prices = [float(c.get("trade_price", 0)) for c in candles_5m[:20]]
        from gemini_analyzer import GeminiAnalyzer as GA
        rsi_val = GA.calculate_rsi(prices, 14)
        rsi_valid = (35.0 <= rsi_val <= 75.0) or (len(set(prices)) <= 1)

    # 1시간봉(MTF 1H) 대세 추세 사전 필터 (신규상장 경로는 1H 이력이 없어 면제)
    is_1h_trend_valid = True
    if not use_new_listing_path and completed_candles_1h and len(completed_candles_1h) >= 20:
        prices_1h = [float(c.get("trade_price", 0)) for c in completed_candles_1h]
        from gemini_analyzer import GeminiAnalyzer as GA
        ema20_1h = GA.calculate_ema(prices_1h, 20)
        ema50_1h = GA.calculate_ema(prices_1h, min(len(prices_1h), 50))
        # 1시간봉 역배열(EMA20 < EMA50)이면서 현재가가 EMA20 아래이거나, EMA20 대비 -1.5% 초과 이탈 시 차단
        if (ema20_1h < ema50_1h and current_price < ema20_1h) or (current_price < ema20_1h * 0.985):
            is_1h_trend_valid = False

    pre_qualification_passed = (
        is_candle_valid and is_macro_valid and rsi_valid and is_1h_trend_valid
    )

    # 로컬 퀀트 알파 스코어 기반 품질 게이트: 관망 종목은 최소 기준치(기본 65점) 이상일 때만 AI 심층 분석 요청 (쿼터 낭비 방지)
    local_alpha_score = int(selected_entry.get("alpha_score", 0))
    min_ai_alpha = (
        strategy_policy.get_ai_direct_entry_min_alpha()
        if hasattr(strategy_policy, "get_ai_direct_entry_min_alpha")
        else 65
    )
    is_quality_promising = (local_alpha_score >= min_ai_alpha)

    allow_ai_direct = (
        strategy_policy.is_ai_direct_entry_enabled()
        if hasattr(strategy_policy, "is_ai_direct_entry_enabled")
        else False
    )
    should_call_ai = (
        analyzer is not None
        and base_safety_passed
        and allow_ai
        and (
            selected_entry.get("allow_buy", False)
            or (
                use_new_listing_path
                and pre_qualification_passed
                and local_entry.get("allow_buy", False)
                and is_quality_promising
            )
            or (
                allow_ai_direct
                and btc_regime.upper() not in ("RISK_OFF", "CRASH", "BEAR_VOLATILE")
                and pre_qualification_passed
                and candidate_trade_value >= strategy_policy.MIN_TRADE_VALUE_RISK_OFF * 0.5
                and is_quality_promising
            )
            or entry_safety_recovery
        )
    )
    called_ai_flag = False

    if use_recovery_rebound:
        strategy = {
            "status": "ACTIVE", "action": "BUY",
            "entry_price": selected_entry.get("entry_price", current_price),
            "target_price": selected_entry.get("target_price", current_price * 1.03),
            "stop_loss": selected_entry.get("stop_loss", current_price * 0.98),
            "alloc_pct": dyn_max_pos_pct * strategy_policy.RECOVERY_REBOUND_ALLOC_RATIO,
            "reason": f"[급락 후 반등 전용·축소 비중] {selected_entry.get('reason', '')}",
        }
    elif should_call_ai and analyzer is not None:
        called_ai_flag = True
        entry_policy_mode = (
            "NEW_LISTING" if use_new_listing_path
            else (
                "SHAKEOUT_SWEEP" if use_shakeout_sweep
                else ("RECOVERY_REBOUND" if use_recovery_rebound else "STANDARD")
            )
        )
        entry_strategy_mode = (
            "SWING"
            if (
                not use_new_listing_path
                and (
                    effective_candidate_type == "SWING"
                    or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
                )
            )
            else "SCALP"
        )
        try:
            feedback_context = ctx.trade_memory.get_feedback_context(
                btc_regime=btc_regime,
                strategy_mode=entry_strategy_mode,
                candidate_type=effective_candidate_type,
                policy_mode=entry_policy_mode,
                market=market,
            )
        except TypeError:
            feedback_context = ctx.trade_memory.get_feedback_context()
        if entry_profile.whale_flow_requires_capability and hasattr(ctx.ws_client, "get_whale_flow_summary"):
            whale_flow_context = ctx.ws_client.get_whale_flow_summary(market)
        elif entry_profile.whale_flow_requires_capability:
            whale_flow_context = ""
        else:
            whale_flow_context = ctx.ws_client.get_whale_flow_summary(market)
        btc_candles_5m = market_inputs.btc_candles_5m
        if not isinstance(btc_candles_5m, list) or len(btc_candles_5m) < 10:
            btc_candles_5m = exchange.get_candles(
                unit=engine.config.interval_minutes, count=60, market="KRW-BTC",
            )
        rs_info = calculate_relative_strength_fn(completed_candles_5m, btc_candles_5m)
        ws_client_entry = getattr(ctx, "ws_client", None)
        real_trade_flow_entry = (
            ws_client_entry.get_real_trade_flow(market)
            if ws_client_entry is not None and callable(getattr(ws_client_entry, "get_real_trade_flow", None))
            else None
        )
        beta_state_entry = getattr(market_inputs, "portfolio_beta_state", None)
        held_list_entry = list(getattr(market_inputs, "held_markets", None) or [])
        eq_entry = float(getattr(market_inputs, "current_total_equity", 0.0) or 0.0)
        portfolio_context_entry: dict[str, Any] | None = None
        if held_list_entry or isinstance(beta_state_entry, dict):
            eff_beta = float(beta_state_entry.get("effective_beta", 0.0) or 0.0) if isinstance(beta_state_entry, dict) else 0.0
            total_exp = float(beta_state_entry.get("total_exposure_pct", 0.0) or 0.0) if isinstance(beta_state_entry, dict) else 0.0
            if total_exp <= 0 and eq_entry > 0 and isinstance(beta_state_entry, dict):
                total_exp = float(beta_state_entry.get("gross_exposure_pct", 0.0) or 0.0)
            portfolio_context_entry = {
                "held_markets": held_list_entry,
                "total_exposure_pct": total_exp,
                "effective_beta": eff_beta,
                "max_beta": strategy_policy.get_portfolio_max_btc_beta(),
            }
        macro_event_context_entry = load_external_macro_event_context_fn(engine.buy_profile.exchange_name)
        ai_started_at = time_mod.monotonic()
        try:
            strategy = analyzer.analyze(
                market=market,
                current_price=current_price,
                candles=completed_candles_5m,
                krw_balance=krw_available,
                coin_balance=coin_available,
                avg_buy_price=avg_buy_price,
                candles_1h=completed_candles_1h,
                candles_4h=candles_4h,
                orderbook=orderbook,
                trade_memory_context=feedback_context,
                btc_context=f"{btc_status_msg} ({'급락 위험 감지' if is_btc_crashing else '정상 안정세'})",
                whale_context=whale_flow_context,
                rs_context=rs_info.get("desc", ""),
                btc_regime=btc_regime,
                is_night=night_session_active,
                candidate_type=effective_candidate_type,
                entry_policy_mode=entry_policy_mode,
                momentum_phase=momentum_phase,
                real_trade_flow=real_trade_flow_entry,
                portfolio_context=portfolio_context_entry,
                macro_event_context=macro_event_context_entry,
            )
        except TypeError:
            strategy = analyzer.analyze(
                market=market,
                current_price=current_price,
                candles=completed_candles_5m,
                krw_balance=krw_available,
                coin_balance=coin_available,
                avg_buy_price=avg_buy_price,
                candles_1h=completed_candles_1h,
                orderbook=orderbook,
                trade_memory_context=feedback_context,
                btc_context=f"{btc_status_msg} ({'급락 위험 감지' if is_btc_crashing else '정상 안정세'})",
                whale_context=whale_flow_context,
                rs_context=rs_info.get("desc", ""),
                btc_regime=btc_regime,
                is_night=night_session_active,
                candidate_type=effective_candidate_type,
                entry_policy_mode=entry_policy_mode,
                momentum_phase=momentum_phase,
            )
        perf_slice = getattr(engine, "_cycle_perf", None)
        if perf_slice is not None:
            perf_slice.add_ai(time_mod.monotonic() - ai_started_at)
    elif use_shakeout_sweep:
        strategy = {
            "status": "ACTIVE", "action": "BUY",
            "entry_price": shakeout_entry.get("entry_price", current_price),
            "target_price": shakeout_entry.get("target_price", current_price * 1.04),
            "stop_loss": shakeout_entry.get("stop_loss", current_price * 0.985),
            "alloc_pct": dyn_max_pos_pct * strategy_policy.SHAKEOUT_SWEEP_ALLOC_RATIO,
            "reason": f"[개미털기 스윕 역매수] {shakeout_entry.get('reason', '')}",
        }
    elif use_momentum_breakout:
        strategy = {
            "status": "ACTIVE", "action": "BUY",
            "entry_price": local_entry.get("entry_price", current_price),
            "target_price": local_entry.get("target_price", current_price * 1.03),
            "stop_loss": local_entry.get("stop_loss", current_price * 0.98),
            "alloc_pct": dyn_max_pos_pct * (
                strategy_policy.get_momentum_breakout_alloc_ratio()
                if hasattr(strategy_policy, "get_momentum_breakout_alloc_ratio")
                else strategy_policy.MOMENTUM_BREAKOUT_ALLOC_RATIO
            ),
            "reason": f"[확정봉 모멘텀 돌파 진입] {local_entry.get('reason', '')}",
        }
    elif (
        (strategy_policy.is_local_autonomous_buy_enabled() if hasattr(strategy_policy, "is_local_autonomous_buy_enabled") else True)
        and selected_entry.get("allow_buy", False)
        and base_safety_passed
        and not is_holding
        and local_alpha_score >= (strategy_policy.get_local_autonomous_buy_min_alpha() if hasattr(strategy_policy, "get_local_autonomous_buy_min_alpha") else 60)
        and is_macro_valid
        and is_candle_valid
        and is_1h_trend_valid
    ):
        auto_alloc_ratio = (
            strategy_policy.get_local_autonomous_buy_alloc_ratio()
            if hasattr(strategy_policy, "get_local_autonomous_buy_alloc_ratio")
            else 1.00
        )
        strategy = {
            "status": "ACTIVE",
            "action": "BUY",
            "entry_price": selected_entry.get("entry_price", current_price),
            "target_price": selected_entry.get("target_price", current_price * 1.03),
            "stop_loss": selected_entry.get("stop_loss", current_price * 0.98),
            "alloc_pct": dyn_max_pos_pct * auto_alloc_ratio,
            "reason": f"[로컬 퀀트 고알파 자율 매수·AI예산보존] (알파:{local_alpha_score}점) {selected_entry.get('reason', '')}",
        }
    else:
        if entry_profile.use_hold_price_fallbacks:
            hold_entry_price = selected_entry.get("entry_price", current_price)
            hold_target_price = selected_entry.get("target_price", current_price * 1.03)
            hold_stop_loss = selected_entry.get("stop_loss", current_price * 0.98)
        else:
            hold_entry_price = selected_entry["entry_price"]
            hold_target_price = selected_entry["target_price"]
            hold_stop_loss = selected_entry["stop_loss"]

        hold_reason_tail = selected_entry.get("reason", entry_profile.hold_reason_fallback)
        quant_reason = (
            f"기보유 포지션 퀀트 감시 ({hold_reason_tail})"
            if is_holding
            else (
                f"{reentry_reason}"
                if not reentry_allowed
                else (
                    f"BTC 레짐 경보 ({btc_status_msg})"
                    if is_btc_crashing
                    else (
                        f"{entry_profile.ws_unhealthy_label} 데이터 불안정 ({ws_health.get('status', 'UNHEALTHY')}) 진입 차단"
                        if not ws_healthy
                        else f"1차 퀀트 관망 대기: {hold_reason_tail}"
                    )
                )
            )
        )
        strategy = {
            "status": "ACTIVE",
            "action": "HOLD",
            "entry_price": hold_entry_price,
            "target_price": hold_target_price,
            "stop_loss": hold_stop_loss,
            "alloc_pct": 0.0,
            "reason": quant_reason,
        }

    default_alloc = dyn_max_pos_pct if entry_profile.use_dynamic_default_alloc else entry_profile.static_default_alloc_pct
    status = strategy.get("status", "ACTIVE")
    action = strategy.get("action", "HOLD")
    entry_price = strategy.get("entry_price", current_price)
    if entry_profile.use_hold_price_fallbacks:
        target_price = strategy.get("target_price", selected_entry.get("target_price", current_price * 1.03))
        stop_loss = strategy.get("stop_loss", selected_entry.get("stop_loss", current_price * 0.98))
    else:
        target_price = strategy.get("target_price", selected_entry["target_price"])
        stop_loss = strategy.get("stop_loss", selected_entry["stop_loss"])
    alloc_pct = strategy.get("alloc_pct", default_alloc)
    reason = strategy.get("reason", "자동 분석")
    # Phase 3: AI 레드팀 심사 confidence(0.5~1.0)를 [0.7, 1.0] 범위로 안전 클램핑해 비중 보정
    raw_ai_conf = strategy.get("confidence")
    ai_confidence_val: float | None = None
    if isinstance(raw_ai_conf, (int, float)) and not isinstance(raw_ai_conf, bool) and math.isfinite(float(raw_ai_conf)):
        ai_confidence_val = max(0.5, min(1.0, float(raw_ai_conf)))
        if action == "BUY" and alloc_pct > 0:
            conf_scale = max(0.7, min(1.0, ai_confidence_val))
            alloc_pct = alloc_pct * conf_scale

    if not reentry_allowed and action == "BUY":
        action = "HOLD"
        reason = f"{reentry_reason} | {reason}"

    is_ai_buy_signal = (
        analyzer is not None
        and strategy.get("action") == "BUY"
        and (
            called_ai_flag
            or any(
                marker in strategy.get("reason", "")
                for marker in ("gemini", "Gemini", "AI", "Flash", "flash", "flash-lite")
            )
        )
    )
    ai_alpha = int(strategy.get("alpha_score", 0) or selected_entry.get("alpha_score", 0) or 0)
    is_ai_direct_adopted = False

    is_swing_candidate = (
        effective_candidate_type == "SWING"
        or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
    )
    # 상투/과열 차단 (%B 상한: 스윙은 SWING_MAX_PCT_B, 돌파는 0.90, RS 주도주는 entry_signal과 동일하게 최소 0.75 보장)
    sel_pct_b = float(selected_entry.get("pct_b", 0.5))
    cand_rs = float(candidate_metadata.get("relative_strength", 0.0) or getattr(market_inputs, "relative_strength", 0.0) or 0.0)
    is_breakout_mode = (
        effective_candidate_type == "MOMENTUM_BREAKOUT"
        or str(candidate_metadata.get("candidate_type", "")).upper() == "MOMENTUM_BREAKOUT"
    )
    is_rs_lead_coin = is_rs_leader_fn(cand_rs, btc_regime) or bool(selected_entry.get("is_rs_leader", False))
    base_pct_b_cap = (
        strategy_policy.PCT_B_MAX_RISK_OFF
        if btc_regime == "RISK_OFF"
        else strategy_policy.PCT_B_MAX
    )
    if is_swing_candidate:
        pct_b_cap = strategy_policy.SWING_MAX_PCT_B
    elif is_breakout_mode:
        pct_b_cap = 0.90
    elif is_rs_lead_coin:
        pct_b_cap = max(base_pct_b_cap, 0.75)
    else:
        pct_b_cap = base_pct_b_cap
    is_dip_support = sel_pct_b <= pct_b_cap

    # 전 레짐 공통 호가 잔량비 하드 가드 (매도벽 우위 추격 진입 차단) + 레짐별 추가 가드
    entry_indicators = selected_entry.get("strategy_snapshot", {}).get("indicators", {})
    rebound_ok = True
    orderbook_ok = True
    risk_off_alpha_ok = True
    risk_off_macd_ok = True
    risk_off_guard_reason = ""
    ob_ratio = float(entry_indicators.get("orderbook_smoothed_ratio") or entry_indicators.get("orderbook_raw_ratio") or 1.0)
    min_ob_ratio = (
        strategy_policy.get_min_orderbook_ratio(btc_regime)
        if hasattr(strategy_policy, "get_min_orderbook_ratio")
        else (getattr(strategy_policy, "RISK_OFF_MIN_ORDERBOOK_RATIO", 1.00) if btc_regime == "RISK_OFF" else 0.95)
    )
    if ob_ratio < min_ob_ratio:
        orderbook_ok = False
        risk_off_guard_reason = f"{btc_regime} 호가 잔량비 미달({ob_ratio:.2f} < {min_ob_ratio:.2f}) 매수 차단"

    if btc_regime == "RISK_OFF":
        cand_alpha = max(ai_alpha, local_alpha_score, int(selected_entry.get("alpha_score", 0) or 0))
        if is_swing_candidate:
            # 1차 entry_signal()과 동일하게 MTF 토글(65↔60) 및 rolling_rs_composite 우선 기준으로 단일화한다.
            use_swing_mtf_alpha = (
                bool(strategy_policy.is_swing_mtf_alpha_enabled(entry_profile.signal_exchange))
                if hasattr(strategy_policy, "is_swing_mtf_alpha_enabled")
                else False
            )
            min_swing_ro_alpha = (
                strategy_policy.SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF
                if use_swing_mtf_alpha
                else strategy_policy.SWING_MIN_ALPHA_SCORE_RISK_OFF
            )
            min_swing_ro_rs_ratio = strategy_policy.SWING_RISK_OFF_MIN_RS_PCT / 100.0
            snapshot_fb = selected_entry.get("strategy_snapshot", {}).get("factor_breakdown", {})
            rolling_rs_raw = snapshot_fb.get("rolling_rs_composite") if isinstance(snapshot_fb, dict) else None
            if use_swing_mtf_alpha and rolling_rs_raw is not None:
                eff_swing_rs = float(rolling_rs_raw)
                eff_swing_rs_label = "rolling_RS"
            else:
                eff_swing_rs = cand_rs
                eff_swing_rs_label = "RS"
            if cand_alpha < min_swing_ro_alpha:
                risk_off_alpha_ok = False
                risk_off_guard_reason = f"RISK_OFF 스윙 알파 점수 미달({cand_alpha}점 < {min_swing_ro_alpha}점) 매수 차단"
            elif eff_swing_rs < min_swing_ro_rs_ratio:
                risk_off_alpha_ok = False
                risk_off_guard_reason = (
                    f"RISK_OFF 스윙 상대강도 미달({eff_swing_rs_label} {eff_swing_rs * 100.0:+.2f}% < +{strategy_policy.SWING_RISK_OFF_MIN_RS_PCT:.1f}%) 매수 차단"
                )
        else:
            rebound_val = entry_indicators.get("rebound_confirmed", selected_entry.get("rebound_confirmed", True))
            if not rebound_val:
                rebound_ok = False
                risk_off_guard_reason = "RISK_OFF 약세장 반등 미확정(rebound_confirmed=False) 매수 차단"

            min_risk_off_alpha = getattr(strategy_policy, "ALPHA_BUY_THRESHOLD_RISK_OFF", 72)
            if cand_alpha < min_risk_off_alpha:
                risk_off_alpha_ok = False
                risk_off_guard_reason = f"RISK_OFF 알파 점수 미달({cand_alpha}점 < {min_risk_off_alpha}점) 매수 차단"

            # MACD 가속도 양수(POSITIVE: slope > 0) 필수 검증 (NEUTRAL / NEGATIVE 차단)
            macd_slope = float(entry_indicators.get("macd_slope", 0.0) or 0.0)
            macd_is_acc = bool(entry_indicators.get("macd_is_accelerating", False))
            if not (macd_slope > 0 or macd_is_acc):
                risk_off_macd_ok = False
                macd_state = str(entry_indicators.get("macd_momentum_state", "") or entry_indicators.get("macd_state", "NEUTRAL"))
                risk_off_guard_reason = f"RISK_OFF MACD 가속도 비양수({macd_state}, slope={macd_slope:+.4f}) 매수 차단"

    swing_entry_passed = True
    swing_fail_reason = ""
    if is_swing_candidate:
        swing_entry_passed, swing_fail_reason = evaluate_swing_entry_cached_fn(
            engine._swing_entry_cycle_cache,
            market,
            candles_4h,
            current_price,
            evaluate_swing_trend_entry_fn,
            candles_1h=completed_candles_1h,
        )

    if action == "BUY" and not selected_entry.get("allow_buy", False):
        # AI Direct Entry: 로컬 하드게이트는 관망이지만 기본 안전망을 통과하고 AI가 심층 분석으로 BUY를 승인한 경우
        # 승률 저조(20~30%) 방지를 위해 ENABLE_AI_DIRECT_ENTRY 기본 비활성화 정책을 준수한다.
        allow_ai_direct = (
            strategy_policy.is_ai_direct_entry_enabled()
            if hasattr(strategy_policy, "is_ai_direct_entry_enabled")
            else False
        )
        cd_res = (
            ctx.cooldown_manager.is_in_cooldown(market)
            if hasattr(ctx.cooldown_manager, "is_in_cooldown")
            else (False, 0.0)
        )
        if isinstance(cd_res, (tuple, list)) and len(cd_res) > 0:
            in_cd = bool(cd_res[0])
        elif isinstance(cd_res, (bool, int)):
            in_cd = bool(cd_res)
        else:
            in_cd = False
        can_enter_daily = not in_cd
        market_change_rate = float(
            candidate_metadata.get("change_rate")
            or getattr(market_inputs, "change_rate", 0.0)
            or selected_entry.get("change_rate", 0.0)
            or 0.0
        )

        if (
            allow_ai_direct
            and is_ai_buy_signal
            and base_safety_passed
            and can_enter_daily
            and is_dip_support
            and rebound_ok
            and orderbook_ok
            and risk_off_alpha_ok
            and risk_off_macd_ok
            and swing_entry_passed
            and is_ai_direct_entry_eligible_fn(ai_alpha, btc_regime, is_night_session_fn(), change_rate_24h=market_change_rate)
        ):
            logger.info(
                f"✨ [{market}] AI 단독 자율 승인 진입 (로컬 룰 관망 ➜ AI 적극 승인, 알파스코어: {ai_alpha}점, 레짐: {btc_regime}, %B: {sel_pct_b:.2f}, 24h변동: {market_change_rate * 100.0:+.2f}%)"
            )
            action = "BUY"
            reason = f"[AI 단독 자율 승인] {reason}"
            is_ai_direct_adopted = True
            if strategy.get("target_price", 0) > current_price:
                target_price = strategy["target_price"]
            if 0 < strategy.get("stop_loss", 0) < current_price:
                stop_loss = strategy["stop_loss"]

            # 로컬 룰이 스윙을 공식 승인하지 않은 AI 단독 매수 종목은 스윙 하드 손절(-5.5%) 허용을 금지하고
            # 레짐별 타이트 손절선(박스권 -1.5%, 일반 -1.8%)으로 강제 제한하여 대형 손실을 방어함
            if not is_swing_candidate or not swing_entry_passed:
                max_allowed_sl_pct = (
                    strategy_policy.STOP_LOSS_PCT_SIDEWAYS
                    if btc_regime in ("NORMAL", "SIDEWAYS")
                    else strategy_policy.STOP_LOSS_PCT
                )
                cap_stop = round(current_price * (1.0 - max_allowed_sl_pct), 4 if current_price < 1.0 else 2)
                if stop_loss < cap_stop:
                    stop_loss = cap_stop
        else:
            action = "HOLD"
            if not allow_ai_direct and is_ai_buy_signal:
                reason = f"로컬 퀀트 관망 종목 AI 단독 매수 차단(안전 정책): {selected_entry.get('reason', '')} | {reason}"
            elif market_change_rate > strategy_policy.AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT and is_ai_buy_signal:
                reason = f"AI 단독 매수 고점 과열 차단(당일 {market_change_rate * 100.0:+.1f}% > +8.0%): 상투 추격 방지 | {reason}"
            elif not swing_entry_passed and is_ai_buy_signal:
                reason = f"AI 단독 매수 스윙 추세 지지 미달 차단: {swing_fail_reason} | {reason}"
            elif not is_dip_support and is_ai_buy_signal:
                reason = f"AI 단독 매수 상투/과열 차단(%B {sel_pct_b:.2f} > 한도 {pct_b_cap:.2f}): 눌림목 지지 대기 | {reason}"
            elif not rebound_ok and is_ai_buy_signal:
                reason = f"AI 단독 매수 약세장 반등 미확정 차단: {risk_off_guard_reason} | {reason}"
            elif not orderbook_ok and is_ai_buy_signal:
                reason = f"AI 단독 매수 호가 매도벽 우세 차단: {risk_off_guard_reason} | {reason}"
            elif not risk_off_alpha_ok and is_ai_buy_signal:
                reason = f"AI 단독 매수 약세장 알파 점수 미달 차단: {risk_off_guard_reason} | {reason}"
            elif not risk_off_macd_ok and is_ai_buy_signal:
                reason = f"AI 단독 매수 약세장 MACD 가속도 비양수 차단: {risk_off_guard_reason} | {reason}"
            else:
                reason = f"정량 공통 진입 게이트 차단: {selected_entry.get('reason', '')} | {reason}"
    elif action == "BUY" and selected_entry.get("allow_buy", False):
        # 단타 로컬 승인 종목만 박스권/횡보 레짐에서 손절폭을 -1.5%로 제한 (스윙 -5.5% 보존)
        if (not is_swing_candidate) and btc_regime in ("NORMAL", "SIDEWAYS"):
            sideways_sl = round(current_price * (1.0 - strategy_policy.STOP_LOSS_PCT_SIDEWAYS), 4 if current_price < 1.0 else 2)
            if stop_loss < sideways_sl:
                stop_loss = sideways_sl
        if not is_dip_support:
            action = "HOLD"
            reason = f"로컬 매수 상투/과열 차단(%B {sel_pct_b:.2f} > 한도 {pct_b_cap:.2f}): 눌림목 지지 대기 | {reason}"
        elif not rebound_ok:
            action = "HOLD"
            reason = f"로컬 매수 약세장 반등 미확정 차단: {risk_off_guard_reason} | {reason}"
        elif not orderbook_ok:
            action = "HOLD"
            reason = f"로컬 매수 약세장 호가 매도벽 우세 차단: {risk_off_guard_reason} | {reason}"
        elif not risk_off_alpha_ok:
            action = "HOLD"
            reason = f"로컬 매수 약세장 알파 점수 미달 차단: {risk_off_guard_reason} | {reason}"
        elif not risk_off_macd_ok:
            action = "HOLD"
            reason = f"로컬 매수 약세장 MACD 가속도 비양수 차단: {risk_off_guard_reason} | {reason}"
        elif not swing_entry_passed:
            action = "HOLD"
            reason = f"로컬 매수 스윙 추세 지지 미달 차단: {swing_fail_reason} | {reason}"
        else:
            if entry_profile.use_hold_price_fallbacks:
                target_price = strategy.get("target_price") or selected_entry.get("target_price", target_price)
                stop_loss = strategy.get("stop_loss") or selected_entry.get("stop_loss", stop_loss)
            else:
                target_price = strategy.get("target_price") or selected_entry["target_price"]
                stop_loss = strategy.get("stop_loss") or selected_entry["stop_loss"]

    if effective_candidate_type == "MOMENTUM_BREAKOUT" and not is_holding:
        # EXTENDED는 확정봉 하드 게이트를 통과한 뒤에도 AI 확인을 요구하는 제한 추격 경로다.
        # RISK_OFF에서만 70/75점으로 완화하며, NORMAL/BULL 기준은 기존 고확신 정책을 유지한다.
        is_rs_leader_item = bool(selected_entry.get("is_rs_leader", False))
        if momentum_phase != "EARLY":
            required_alpha = get_momentum_extended_alpha_threshold_fn(
                btc_regime,
                is_night=night_session_active,
                relative_strength=float(candidate_metadata.get("relative_strength", 0.0) or 0.0),
            )
            is_high_conviction_ai_entry = (
                action == "BUY"
                and is_ai_buy_signal
                and ai_alpha >= required_alpha
                and selected_entry.get("allow_buy", False)
            )
            if not is_high_conviction_ai_entry:
                action = "HOLD"
                reason = (
                    f"모멘텀 확장 후반 추격 기준 미충족(필요 알파 {required_alpha}점, "
                    f"단계={momentum_phase}) | {reason}"
                )
            else:
                leader_label = "RS 주도주 " if is_rs_leader_item else ""
                reason = f"[{leader_label}확정봉 제한 추격 진입(알파 {ai_alpha}점)] {reason}"
        elif not market_inputs.momentum_entry_slot_available:
            action = "HOLD"
            reason = f"동일 5분 사이클 모멘텀 신규 주문 1건 제한 | {reason}"

    if is_holding:
        entry_price = avg_buy_price
        # 실시간 감시와 동일한 전략별/동적 프로필 손절을 사용한다.
        tracker = ctx.trailing_tracker
        is_swing = bool(getattr(tracker, "is_swing_position", lambda m: False)(market))
        is_listing = bool(getattr(tracker, "is_new_listing_position", lambda m: False)(market))
        get_swing_prof = getattr(tracker, "get_position_risk_profile", None)
        held_swing_prof = get_swing_prof(market) if (is_swing and callable(get_swing_prof)) else None
        if is_swing and isinstance(held_swing_prof, dict) and float(held_swing_prof.get("stop_dist_pct", 0.0) or 0.0) > 0:
            stop_loss = avg_buy_price * (1.0 - float(held_swing_prof["stop_dist_pct"]))
        else:
            stop_loss = calculate_position_stop_fn(avg_buy_price, is_swing, is_listing, btc_regime == "BULL_TREND")
        if ctx.trailing_tracker.is_breakeven_active(market, avg_buy_price=avg_buy_price):
            is_swing_m = getattr(ctx.trailing_tracker, "is_swing_position", lambda m: False)(market)
            get_tp_stage = getattr(ctx.trailing_tracker, "get_tp_stage", None)
            tp_stage = int(get_tp_stage(market) or 0) if callable(get_tp_stage) else 0
            if is_swing_m and isinstance(held_swing_prof, dict):
                be_pct = float(
                    held_swing_prof.get("breakeven_stop_post_tp1_pct", 0.0)
                    if tp_stage >= 1
                    else held_swing_prof.get("breakeven_stop_pre_tp1_pct", 0.0)
                )
                if be_pct <= 0:
                    be_pct = strategy_policy.get_breakeven_stop_pct(is_swing_m, is_major_market_fn(market), tp_stage=tp_stage)
            else:
                be_pct = strategy_policy.get_breakeven_stop_pct(is_swing_m, is_major_market_fn(market), tp_stage=tp_stage)
            stop_loss = max(stop_loss, avg_buy_price * (1.0 + be_pct))
        if is_swing:
            if isinstance(held_swing_prof, dict) and float(held_swing_prof.get("tp1_pct", 0.0) or 0.0) > 0:
                tp1_pct = float(held_swing_prof["tp1_pct"])
            else:
                tp1_pct = (
                    strategy_policy.SWING_MAJOR_PARTIAL_TP_1_PCT
                    if is_major_market_fn(market)
                    else strategy_policy.SWING_PARTIAL_TP_1_PCT
                )
        else:
            tp1_pct = getattr(strategy_policy, "PROFIT_TARGET_PCT", strategy_policy.PARTIAL_TP_1_PCT)
        target_price = avg_buy_price * (1.0 + tp1_pct)

    alpha_val = selected_entry.get("alpha_score", 70)
    if alpha_val >= 85 and action == "BUY":
        alloc_pct = min(dyn_max_pos_pct * 1.3, 0.65)
        reason = f"[🔥알파 {alpha_val}점 A+ 특급 셋업 비중 확대(65%)] {reason}"
    elif alpha_val < 75 and action == "BUY":
        alloc_pct = dyn_max_pos_pct * 0.7

    entry_alloc_multiplier = float(selected_entry.get("alloc_multiplier", 1.0) or 1.0)
    if action == "BUY" and 0.0 < entry_alloc_multiplier < 1.0:
        alloc_pct = alloc_pct * entry_alloc_multiplier
        reason = f"[타이밍 비중보정 {int(entry_alloc_multiplier * 100)}%] {reason}"

    if btc_regime == "RISK_OFF" and strategy_policy.RISK_OFF_ALLOC_RATIO < 1.0 and action == "BUY":
        alloc_ratio = strategy_policy.RISK_OFF_ALLOC_RATIO
        if alpha_val >= 80 or bool(selected_entry.get("is_rs_leader", False)):
            alloc_ratio = min(0.8, alloc_ratio * 1.3)
        alloc_pct = alloc_pct * alloc_ratio
        reason = f"[BTC 약세 레짐 비중 {int(alloc_ratio * 100)}% 적용 & 알파 {alpha_val}점 엄선] {reason}"

    if is_extreme_fear and action == "BUY":
        alloc_pct = min(alloc_pct, 0.4)

    if is_ai_direct_adopted and action == "BUY":
        ai_alloc_ratio = getattr(strategy_policy, "AI_DIRECT_ENTRY_ALLOC_RATIO", 0.50)
        alloc_pct = min(alloc_pct, dyn_max_pos_pct * ai_alloc_ratio)

    if use_new_listing_path and not is_holding:
        if momentum_phase == "EXTENDED":
            action = "HOLD"
            reason = f"신규상장 확장 후반 추격 차단(단계={momentum_phase}) | {reason}"
        elif action == "BUY" and not is_ai_buy_signal:
            action = "HOLD"
            reason = f"신규상장 경로는 AI BUY 확인 필수 | {reason}"
        elif action == "BUY" and not strategy_policy.is_new_listing_enforcement_enabled(buy_profile.exchange_name):
            action = "HOLD"
            reason = f"신규상장 관찰 모드(NEW_LISTING_ENFORCEMENT=false) | {reason}"
        elif action == "BUY" and not market_inputs.momentum_entry_slot_available:
            action = "HOLD"
            reason = f"동일 5분 사이클 신규상장/모멘텀 신규 주문 1건 제한 | {reason}"

    if effective_candidate_type == "MOMENTUM_BREAKOUT" and action == "BUY":
        if momentum_phase == "EXTENDED":
            momentum_alloc_ratio = (
                strategy_policy.get_momentum_extended_alloc_ratio()
                if hasattr(strategy_policy, "get_momentum_extended_alloc_ratio")
                else strategy_policy.MOMENTUM_EXTENDED_ALLOC_RATIO
            )
        else:
            momentum_alloc_ratio = (
                strategy_policy.get_momentum_breakout_alloc_ratio()
                if hasattr(strategy_policy, "get_momentum_breakout_alloc_ratio")
                else strategy_policy.MOMENTUM_BREAKOUT_ALLOC_RATIO
            )
        alloc_pct = min(alloc_pct, dyn_max_pos_pct * momentum_alloc_ratio)
        allocation_label = "확장 후반 제한 추격" if momentum_phase == "EXTENDED" else "모멘텀 돌파"
        reason = f"[⚡{allocation_label}] {reason}"
    elif (effective_candidate_type == "SHAKEOUT_SWEEP" or use_shakeout_sweep) and action == "BUY":
        alloc_pct = min(alloc_pct, dyn_max_pos_pct * strategy_policy.SHAKEOUT_SWEEP_ALLOC_RATIO)
        reason = f"[🎯개미털기 역매수] {reason}"

    risk_off_loss_reentry_blocked = False
    risk_off_loss_reentry_payload: dict[str, Any] = {}
    loss_reentry_guard = getattr(ctx, "risk_off_loss_reentry_guard", None)
    if (
        loss_reentry_guard is not None
        and not is_holding
        and action == "BUY"
        and hasattr(loss_reentry_guard, "applies_to_entry_path")
    ):
        try:
            if loss_reentry_guard.applies_to_entry_path(btc_regime, effective_candidate_type, market=market):
                guard_res = loss_reentry_guard.check_reentry_blocked(
                    market, btc_regime=btc_regime, candidate_type=effective_candidate_type,
                )
                if isinstance(guard_res, tuple) and len(guard_res) >= 2:
                    blocked, block_info = guard_res[0], guard_res[1]
                    if blocked:
                        risk_off_loss_reentry_blocked = True
                        risk_off_loss_reentry_payload = block_info if isinstance(block_info, dict) else {}
                        action = "HOLD"
                        reason = (
                            f"당일 손실 재진입 차단({risk_off_loss_reentry_payload.get('summary', '')}) "
                            f"| {reason}"
                        )
                        logger.info("[%s] 당일 손실 재진입 차단 (손실횟수=%d회)", market, risk_off_loss_reentry_payload.get("loss_count", 1))
        except Exception as exc:
            logger.warning("[%s] 손실 재진입 가드 판정 예외: %s", market, exc)

    if use_new_listing_path and action == "BUY":
        target_price = entry_price * (1.0 + strategy_policy.NEW_LISTING_TARGET_PCT)
        stop_loss = entry_price * (1.0 - strategy_policy.NEW_LISTING_STOP_LOSS_PCT)
        alloc_pct = min(alloc_pct, dyn_max_pos_pct * strategy_policy.NEW_LISTING_ALLOC_RATIO)
        reason = (
            f"[🆕신규상장 단타 소액(목표 +{strategy_policy.NEW_LISTING_TARGET_PCT * 100:.1f}%, "
            f"손절 -{strategy_policy.NEW_LISTING_STOP_LOSS_PCT * 100:.1f}%)] {reason}"
        )

    if (effective_candidate_type == "SWING" or candidate_metadata.get("strategy_mode") == "SWING") and action == "BUY":
        swing_ok, swing_reason = evaluate_swing_entry_cached_fn(
            engine._swing_entry_cycle_cache,
            market,
            candles_4h,
            current_price,
            evaluate_swing_trend_entry_fn,
            candles_1h=completed_candles_1h,
        )
        if not swing_ok:
            action = "HOLD"
            reason = f"스윙 전략 4H 추세 미달 최종 차단: {swing_reason} | {reason}"
            alloc_pct = 0.0
        else:
            swing_plan = calculate_swing_dynamic_exit_plan_fn(
                entry_price=entry_price,
                candles_4h=candles_4h,
                market=market,
                enabled=strategy_policy.is_swing_dynamic_risk_enabled(entry_profile.signal_exchange),
            )
            stop_dist_pct = float(swing_plan["stop_dist_pct"])
            swing_target_pct = float(swing_plan["tp2_pct"])
            target_price = entry_price * (1.0 + swing_target_pct)
            stop_loss = entry_price * (1.0 - stop_dist_pct)
            # 스윙 단일 종목 상한(메이저 35% / 알트 30%)을 사용해 100만 원↑ 20% 강제 절삭 충돌을 제거한다.
            swing_single_cap = (
                strategy_policy.SWING_MAJOR_MAX_SINGLE_POS_PCT
                if is_major_market_fn(market)
                else strategy_policy.SWING_ALT_MAX_SINGLE_POS_PCT
            )
            alloc_pct = min(max(dyn_max_pos_pct, swing_single_cap), strategy_policy.SWING_ALLOC_RATIO)
            selected_snap = selected_entry.setdefault("strategy_snapshot", {})
            if isinstance(selected_snap, dict):
                selected_snap["swing_risk_profile"] = dict(swing_plan)
            logger.info(
                f"[{market}] 🌊 {swing_reason} (동적ATR={'ON' if swing_plan['is_dynamic'] else 'OFF'}, "
                f"1R={stop_dist_pct * 100:.2f}%, 목표가: {target_price:,.2f}원, 손절가: {stop_loss:,.2f}원, 배분상한: {alloc_pct * 100:.0f}%)"
            )
            reason = f"[🌊중기/추세추종 스윙 전략(목표 +{swing_target_pct * 100:.1f}%, 손절 -{stop_dist_pct * 100:.2f}%)] {reason}"

    is_swing_action = (
        effective_candidate_type == "SWING"
        or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
    )
    swing_adaptive_on = (
        is_swing_action
        and strategy_policy.is_swing_adaptive_session_filter_enabled(entry_profile.signal_exchange)
    )
    if action == "BUY" and is_night_session_fn() and not swing_adaptive_on:
        alloc_pct = alloc_pct * strategy_policy.NIGHT_SESSION_ALLOC_RATIO
        reason = f"[🌙심야 세션 비중 {int(strategy_policy.NIGHT_SESSION_ALLOC_RATIO * 100)}% 적용] {reason}"
    elif action == "BUY" and swing_adaptive_on and is_us_volatility_session_fn():
        fb_style = str(
            (selected_entry.get("factor_breakdown") or {}).get("swing_entry_style", "PULLBACK_SUPPORT")
        )
        if fb_style == "BREAKOUT_CHASE":
            alloc_pct = alloc_pct * strategy_policy.SWING_US_SESSION_CHASE_ALLOC_RATIO
            reason = f"[🇺🇸미국장 추격 비중 {int(strategy_policy.SWING_US_SESSION_CHASE_ALLOC_RATIO * 100)}% 적용] {reason}"
        else:
            reason = f"[🇺🇸미국장 눌림 지지 정상 비중] {reason}"

    logger.info(
        f"[{market}] 전략: ACTION={action}, 진입가={entry_price:,.8f}, "
        f"목표가={target_price:,.8f}, 손절가={stop_loss:,.8f}, 비중={alloc_pct * 100:.0f}%"
    )
    logger.info(f"[{market}] 근거: {reason}")

    alpha_score_val = int(strategy.get("alpha_score") or selected_entry.get("alpha_score", 0) or 0)
    factor_breakdown = (
        selected_entry.get("factor_breakdown")
        or selected_entry.get("checklist_details", {}).get("factor_breakdown")
        or selected_entry.get("checklist", {}).get("factor_breakdown")
        or selected_entry.get("checklist", {})
        or {}
    )
    allow_buy_val = bool(selected_entry.get("allow_buy", False))
    target_pct_val = (
        ((target_price - current_price) / current_price * 100)
        if current_price > 0 and target_price > 0 else 0.0
    )
    stop_pct_val = (
        ((stop_loss - current_price) / current_price * 100)
        if current_price > 0 and stop_loss > 0 else 0.0
    )
    rr_denom_val = max(1e-6, current_price - stop_loss)
    rr_ratio_val = (
        ((target_price - current_price) / rr_denom_val)
        if current_price > stop_loss > 0 and target_price > current_price else 0.0
    )

    latest_strategy_record: dict[str, Any] = {
        "market": market,
        "korean_name": korean_name,
        "status": status,
        "action": action,
        "current_price": current_price,
        "entry_price": entry_price,
        "target_price": target_price,
        "stop_loss": stop_loss,
        "alloc_pct": alloc_pct,
        "reason": reason,
        "alpha_score": alpha_score_val,
        "policy_mode": (
            "RECOVERY_REBOUND"
            if use_recovery_rebound
            else (
                "SWING"
                if (effective_candidate_type == "SWING" or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING")
                else "STANDARD"
            )
        ),
        "momentum_phase": momentum_phase,
        "allow_buy": allow_buy_val,
        "factor_breakdown": factor_breakdown,
        "target_pct": round(target_pct_val, 2),
        "stop_pct": round(stop_pct_val, 2),
        "risk_reward_ratio": round(rr_ratio_val, 2),
        "updated_at": now_str,
        "ACTION": action,
        "TARGET_PRICE": target_price,
        "STOP_LOSS": stop_loss,
        "REASON": reason,
    }
    if entry_profile.include_candidate_metadata_in_latest:
        latest_strategy_record["candidate_type"] = effective_candidate_type
        latest_strategy_record["listing_maturity"] = listing_maturity
        latest_strategy_record["momentum_breakout"] = selected_entry.get("momentum_breakout", {})
        latest_strategy_record["shakeout_sweep"] = selected_entry.get("shakeout_sweep", {})

    ctx.latest_strategies[market] = latest_strategy_record

    is_swing_policy = (
        effective_candidate_type == "SWING"
        or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
    )
    entry_policy_mode = (
        "RISK_OFF_LOSS_REENTRY_BLOCK"
        if risk_off_loss_reentry_blocked
        else (
            "NEW_LISTING"
            if use_new_listing_path
            else (
                "SHAKEOUT_SWEEP"
                if use_shakeout_sweep
                else ("RECOVERY_REBOUND" if use_recovery_rebound else ("SWING" if is_swing_policy else "STANDARD"))
            )
        )
    )
    entry_audit_payload: dict[str, Any] = {
        "current_price": current_price,
        "btc_regime": btc_regime,
        "is_loss_recovery_mode": is_cooldown,
        "candidate": candidate_metadata,
        "momentum_phase": momentum_phase,
        "listing_maturity": listing_maturity,
        "local_checklist": selected_entry.get("checklist_details", {}),
        "recovery_checklist": recovery_entry.get("recovery_checklist", {}),
    }
    _populate_parallel_eval_audit_metadata(
        entry_audit_payload,
        market_inputs=market_inputs,
        completed_candles_5m=completed_candles_5m,
        completed_candles_1h=completed_candles_1h,
        candles_4h=candles_4h,
        orderbook=orderbook,
        selected_entry=selected_entry,
        entry_indicators=entry_indicators,
        allow_ai=allow_ai,
        called_ai_flag=called_ai_flag,
        entry_policy_mode=entry_policy_mode,
        effective_candidate_type=effective_candidate_type,
        base_safety_passed=base_safety_passed,
        is_holding=is_holding,
        reentry_allowed=reentry_allowed,
        ws_healthy=ws_healthy,
        is_btc_crashing=is_btc_crashing,
        is_macro_shock=is_macro_shock,
        provider_block_reason=provider_block_reason,
        is_dip_support=is_dip_support,
        rebound_ok=rebound_ok,
        orderbook_ok=orderbook_ok,
        risk_off_alpha_ok=risk_off_alpha_ok,
        risk_off_macd_ok=risk_off_macd_ok,
        swing_entry_passed=swing_entry_passed,
        pre_qualification_passed=pre_qualification_passed,
        is_candle_valid=is_candle_valid,
        is_macro_valid=is_macro_valid,
        rsi_valid=rsi_valid,
        is_1h_trend_valid=is_1h_trend_valid,
        is_quality_promising=is_quality_promising,
        current_price=current_price,
        sel_pct_b=sel_pct_b,
        pct_b_cap=pct_b_cap,
        ob_ratio=ob_ratio,
        min_ob_ratio=min_ob_ratio,
        candidate_relative_strength=candidate_relative_strength,
        candidate_trade_value=candidate_trade_value,
        candidate_metadata=candidate_metadata,
        logger=logger,
    )
    if risk_off_loss_reentry_blocked:
        entry_audit_payload.update(risk_off_loss_reentry_payload)

    refreshed_provider_block = ""
    if not is_holding and callable(provider_block_hook):
        candidate_reason = provider_block_hook()
        refreshed_provider_block = candidate_reason.strip() if isinstance(candidate_reason, str) else ""
    if refreshed_provider_block:
        if action == "BUY":
            action = "HOLD"
            alloc_pct = 0.0
            reason = f"{refreshed_provider_block} | {reason}"
        derived_agg = getattr(engine, "_cycle_derived_agg", None)
        if derived_agg is not None:
            derived_agg.record_derived_buy_block(market, refreshed_provider_block)
            from ai_provider import AIProviderTelemetry
            AIProviderTelemetry.record_derived_buy_block(buy_profile.exchange_name)
        else:
            logger.warning("[%s] %s", market, refreshed_provider_block)
        audit_decision(
            market, "BLOCKED", "AI_PROVIDER", [refreshed_provider_block],
            {"btc_regime": btc_regime},
        )
        return EntryGatingResult(should_continue=True, called_ai=called_ai_flag)

    # 최종 BUY 확정 건에 한해 실매매와 완전 분리된 관찰(Shadow) 2중 합의 검증을 비블로킹으로 적재한다.
    if ai_confidence_val is not None:
        entry_audit_payload["ai_confidence"] = round(ai_confidence_val, 3)
    raw_red_flags = strategy.get("red_flags")
    if isinstance(raw_red_flags, list) and raw_red_flags:
        entry_audit_payload["ai_red_flags"] = [str(x)[:80] for x in raw_red_flags[:5]]
    consensus_id = ""
    if action == "BUY" and not risk_off_loss_reentry_blocked and not is_holding:
        try:
            try:
                from buy_consensus_shadow import maybe_enqueue_buy_consensus_shadow
            except ImportError:
                from src.buy_consensus_shadow import maybe_enqueue_buy_consensus_shadow

            pub_features = entry_audit_payload.get("public_market_features")
            bar_5m_str = str(pub_features.get("bar_5m_utc", "")) if isinstance(pub_features, dict) else ""
            raw_reason = str(strategy.get("reason", "") or "")
            gemini_model_hint = ""
            if raw_reason.startswith("[") and "]" in raw_reason:
                gemini_model_hint = raw_reason[1:raw_reason.index("]")][:64]
            consensus_id = maybe_enqueue_buy_consensus_shadow(
                exchange_scope=buy_profile.exchange_name,
                market=market,
                bar_5m_utc=bar_5m_str,
                decision_ts=time_mod.time(),
                current_price=current_price,
                btc_regime=btc_regime,
                strategy_path=entry_policy_mode,
                candidate_type=effective_candidate_type,
                entry_price=entry_price,
                target_price=target_price,
                stop_loss=stop_loss,
                alloc_pct=alloc_pct,
                gemini_alpha_score=alpha_score_val,
                gemini_model=gemini_model_hint,
                public_market_features=pub_features if isinstance(pub_features, dict) else None,
            )
            if consensus_id:
                entry_audit_payload["buy_consensus_shadow"] = {
                    "enabled": True,
                    "mode": "SHADOW",
                    "consensus_id": consensus_id,
                }
        except Exception as shadow_exc:
            logger.debug("[%s] BUY 2중 합의 관찰 훅 생략: %s", market, shadow_exc)

    audit_decision(
        market,
        "BLOCKED" if risk_off_loss_reentry_blocked else ("BUY_APPROVED" if action == "BUY" else "HOLD"),
        entry_policy_mode,
        [reason] if risk_off_loss_reentry_blocked or action != "BUY" else [],
        entry_audit_payload,
    )

    if entry_profile.continue_on_inactive_status and status != "ACTIVE":
        return EntryGatingResult(should_continue=True, called_ai=called_ai_flag)

    return EntryGatingResult(
        should_continue=False,
        status=status,
        action=action,
        entry_price=entry_price,
        target_price=target_price,
        stop_loss=stop_loss,
        alloc_pct=alloc_pct,
        reason=reason,
        use_recovery_rebound=use_recovery_rebound,
        use_momentum_breakout=use_momentum_breakout,
        use_new_listing=use_new_listing_path,
        effective_candidate_type=effective_candidate_type,
        selected_entry=selected_entry,
        recovery_entry=recovery_entry,
        local_entry=local_entry,
        reentry_allowed=reentry_allowed,
        reentry_reason=reentry_reason,
        is_holding=is_holding,
        latest_strategy_record=latest_strategy_record,
        called_ai=called_ai_flag,
        consensus_id=consensus_id,
    )


__all__ = ["execute_entry_gating"]
