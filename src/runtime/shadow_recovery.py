"""MACRO_RECOVERY 구간 스윙 후보 읽기 전용 관찰 기록 헬퍼.

`TradingCycleEngine._maybe_record_shadow_recovery_swing()`의 본문 로직을
분리한 모듈이다. `StrategyPolicy`, `select_completed_candles`,
`evaluate_swing_trend_entry` 등 `trading_runtime` 네임스페이스 의존성은
인자로 주입받아 기존 `mock.patch` 호환성을 보존한다.
"""

from __future__ import annotations

from typing import Any, Callable


def record_shadow_recovery_swing(
    engine: Any,
    *,
    market: str,
    current_price: float,
    candles_4h: list[dict[str, Any]] | None,
    candles_1h: list[dict[str, Any]] | None,
    macro_state: dict[str, Any],
    macro_audit: dict[str, Any],
    is_btc_crashing: bool,
    audit_decision: Any,
    signal_exchange: str | None,
    strategy_policy: Any,
    select_completed_candles_fn: Callable[..., list[dict[str, Any]]],
    evaluate_swing_trend_entry_fn: Callable[..., tuple[bool, str]],
    calculate_swing_dynamic_exit_plan_fn: Callable[..., dict[str, Any]],
    is_major_market_fn: Callable[[str], bool],
) -> None:
    """MACRO_RECOVERY 구간에서 차단된 스윙 후보를 읽기 전용 SHADOW_RECOVERY_SWING으로 기록한다."""
    logger = engine.context.logger
    try:
        if not strategy_policy.is_macro_recovery_shadow_enabled(signal_exchange):
            return
        if not bool(macro_state.get("recovery_eligible", False)):
            return
        is_shock_now, _, _ = strategy_policy.is_macro_shock_active(engine.exchange_scope)
        if is_btc_crashing or is_shock_now:
            return
        if not candles_4h or current_price <= 0:
            return
        completed_4h = select_completed_candles_fn(candles_4h, 20)
        if not completed_4h:
            return
        completed_4h_utc = str(
            completed_4h[0].get("candle_date_time_utc")
            or completed_4h[0].get("candle_date_time_kst")
            or ""
        )
        dedup_key = (market.upper(), completed_4h_utc)
        if completed_4h_utc and dedup_key in engine._shadow_recovery_logged_keys:
            return

        swing_ok, swing_reason = evaluate_swing_trend_entry_fn(
            candles_4h, current_price, candles_1h=candles_1h,
        )
        if not swing_ok:
            macro_audit["recovery_eval_reject"] = swing_reason
            return

        exit_plan = calculate_swing_dynamic_exit_plan_fn(
            current_price, candles_4h, market=market, enabled=True,
        )
        recovery_payload = {
            **macro_audit,
            "recovery_eligible": True,
            "recovery_reason": macro_state.get("recovery_reason", ""),
            "btc_1d_ema20": macro_state.get("btc_1d_ema20", 0.0),
            "ema20_gap_pct": macro_state.get("ema20_gap_pct", 0.0),
            "ema20_slope_1d": macro_state.get("ema20_slope_1d", 0.0),
            "btc_7d_change_pct": macro_state.get("btc_7d_change_pct"),
            "completed_4h_utc": completed_4h_utc,
            "is_major": bool(is_major_market_fn(market)),
            "current_price": current_price,
            "swing_entry_reason": swing_reason,
            "exit_plan": {
                "is_dynamic": bool(exit_plan.get("is_dynamic", False)),
                "stop_dist_pct": exit_plan.get("stop_dist_pct"),
                "stop_loss": exit_plan.get("stop_loss"),
                "tp1_pct": exit_plan.get("tp1_pct"),
                "tp2_pct": exit_plan.get("tp2_pct"),
                "target_price": exit_plan.get("target_price"),
                "atr_4h_pct": exit_plan.get("atr_4h_pct"),
            },
        }
        logger.info(
            "🧪 [%s] [MACRO_RECOVERY 관찰] %s (실거래 차단 유지)",
            market,
            swing_reason,
        )
        audit_decision(
            market,
            "SHADOW_RECOVERY_SWING",
            "MACRO_RECOVERY_OBSERVE",
            [],
            recovery_payload,
        )
        if completed_4h_utc:
            engine._shadow_recovery_logged_keys.add(dedup_key)
    except Exception as exc:
        logger.debug("[%s] SHADOW_RECOVERY_SWING 관찰 기록 예외(무시): %s", market, exc)


__all__ = ["record_shadow_recovery_swing"]
