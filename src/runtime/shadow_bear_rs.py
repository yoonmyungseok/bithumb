"""MACRO_BEAR 구간 알트 RS 주도주 읽기 전용 관찰 기록 헬퍼.

`TradingCycleEngine._maybe_record_shadow_bear_rs_alt()`의 본문 로직을 분리한 모듈이다.
실거래 진입 규칙·`allow_trend_swing`·AI 분석 경로에는 일절 개입하지 않으며,
`strategy_decisions` 감사 테이블에 `SHADOW_BEAR_RS_ALT`만 기록한다.
"""

from __future__ import annotations

import os
from typing import Any, Callable


def _inspect_orderbook_snapshot(
    orderbook: dict[str, Any] | None,
    *,
    calculate_tick_ratio_fn: Callable[..., float] | None = None,
) -> tuple[bool, dict[str, float | None], str]:
    """관찰 표본의 실제 체결 가능성(스프레드·틱 비율·상위 5호가 유동성)을 점검한다."""
    empty_snap: dict[str, float | None] = {
        "spread_pct": None,
        "tick_ratio": None,
        "top5_bid_krw": None,
    }
    if not isinstance(orderbook, dict):
        return False, empty_snap, "호가 데이터 없음"
    units = orderbook.get("orderbook_units") or []
    if not units:
        return False, empty_snap, "호가 단위 비어 있음"
    top_ask = float(units[0].get("ask_price", 0.0) or 0.0)
    top_bid = float(units[0].get("bid_price", 0.0) or 0.0)
    if top_bid <= 0 or top_ask <= 0:
        return False, empty_snap, "최우선 호가 가격 이상"
    spread_pct = (top_ask - top_bid) / top_bid
    tick_ratio = float(calculate_tick_ratio_fn(top_bid, orderbook)) if callable(calculate_tick_ratio_fn) else 0.0
    top5_bid_krw = sum(
        float(u.get("bid_price", 0.0) or 0.0) * float(u.get("bid_size", 0.0) or 0.0)
        for u in units[:5]
    )
    snap: dict[str, float | None] = {
        "spread_pct": round(spread_pct, 6),
        "tick_ratio": round(tick_ratio, 6),
        "top5_bid_krw": round(top5_bid_krw, 0),
    }

    try:
        max_spread_pct = float(os.getenv("MAX_SPREAD_PCT", "0.005").strip() or "0.005")
    except ValueError:
        max_spread_pct = 0.005
    try:
        max_tick_ratio = float(os.getenv("MAX_TICK_RATIO", "0.0030").strip() or "0.0030")
    except ValueError:
        max_tick_ratio = 0.0030

    if spread_pct > max_spread_pct:
        return False, snap, f"스프레드 초과({spread_pct * 100:.2f}% > {max_spread_pct * 100:.2f}%)"
    if max_tick_ratio > 0 and tick_ratio > max_tick_ratio:
        return False, snap, f"틱 비율 초과({tick_ratio * 100:.2f}% > {max_tick_ratio * 100:.2f}%)"
    if top5_bid_krw < 20_000_000.0:
        return False, snap, f"상위 5호가 유동성 미달({top5_bid_krw:,.0f}원 < 20,000,000원)"
    return True, snap, ""


def record_shadow_bear_rs_alt(
    engine: Any,
    *,
    market: str,
    current_price: float,
    candles_4h: list[dict[str, Any]] | None,
    candles_1h: list[dict[str, Any]] | None,
    btc_candles_4h: list[dict[str, Any]] | None,
    orderbook: dict[str, Any] | None,
    candidate_metadata: dict[str, Any] | None,
    macro_state: dict[str, Any],
    macro_audit: dict[str, Any],
    is_btc_crashing: bool,
    audit_decision: Any,
    signal_exchange: str | None,
    strategy_policy: Any,
    select_completed_candles_fn: Callable[..., list[dict[str, Any]]],
    evaluate_swing_trend_entry_fn: Callable[..., tuple[bool, str]],
    calculate_rolling_relative_strength_fn: Callable[..., dict[str, Any]],
    calculate_swing_dynamic_exit_plan_fn: Callable[..., dict[str, Any]],
    calculate_tick_ratio_fn: Callable[..., float] | None = None,
) -> None:
    """MACRO_BEAR 구간 알트 RS 주도주 후보를 읽기 전용 SHADOW_BEAR_RS_ALT로 기록한다."""
    logger = engine.context.logger
    try:
        if not strategy_policy.is_macro_bear_rs_alt_shadow_enabled(signal_exchange):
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
        logged_keys = getattr(engine, "_shadow_bear_rs_logged_keys", None)
        if logged_keys is None:
            logged_keys = set()
            engine._shadow_bear_rs_logged_keys = logged_keys
        if completed_4h_utc and dedup_key in logged_keys:
            return

        ob_ok, ob_snap, ob_reason = _inspect_orderbook_snapshot(
            orderbook,
            calculate_tick_ratio_fn=calculate_tick_ratio_fn,
        )
        if not ob_ok:
            logger.debug("[%s] SHADOW_BEAR_RS_ALT 호가 조건 미달로 생략: %s", market, ob_reason)
            return

        swing_ok, swing_reason = evaluate_swing_trend_entry_fn(
            candles_4h, current_price, candles_1h=candles_1h,
        )
        if bool(getattr(strategy_policy, "MACRO_BEAR_RS_ALT_REQUIRE_4H_TREND", True)) and not swing_ok:
            return

        meta = candidate_metadata if isinstance(candidate_metadata, dict) else {}
        ticker_rs_24h = float(meta.get("relative_strength", 0.0) or 0.0)
        rolling_rs = calculate_rolling_relative_strength_fn(
            candles_4h=candles_4h,
            btc_candles_4h=btc_candles_4h,
            fallback_rs=ticker_rs_24h,
        )
        exit_plan = calculate_swing_dynamic_exit_plan_fn(
            current_price, candles_4h, market=market, enabled=True,
        )

        payload: dict[str, Any] = {
            **macro_audit,
            "ema_period": int(getattr(strategy_policy, "MACRO_BTC_EMA_PERIOD", 60)),
            "btc_1d_gap_pct": macro_state.get("gap_pct"),
            "recovery_eligible": bool(macro_state.get("recovery_eligible", False)),
            "completed_4h_utc": completed_4h_utc,
            "is_major": False,
            "current_price": current_price,
            "change_rate_24h": float(meta.get("change_rate", 0.0) or 0.0),
            "acc_trade_price_24h": float(meta.get("acc_trade_price_24h", 0.0) or 0.0),
            "ticker_rs_24h": round(ticker_rs_24h, 6),
            "rolling_rs_24h": float(rolling_rs.get("rs_24h", ticker_rs_24h)),
            "rolling_rs_72h": float(rolling_rs.get("rs_72h", ticker_rs_24h)),
            "rolling_rs_composite": float(rolling_rs.get("composite_rs", ticker_rs_24h)),
            "rolling_rs_source": str(rolling_rs.get("source", "FALLBACK")),
            "swing_entry_ok": bool(swing_ok),
            "swing_entry_reason": str(swing_reason or ""),
            "spread_pct": ob_snap["spread_pct"],
            "tick_ratio": ob_snap["tick_ratio"],
            "top5_bid_krw": ob_snap["top5_bid_krw"],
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
            "🧪 [%s] [MACRO_BEAR 알트 RS 관찰] chg=%+.1f%% ticker_RS=%+.1f%% rolling_RS=%+.1f%% (%s, 실거래 차단 유지)",
            market,
            payload["change_rate_24h"] * 100.0,
            payload["ticker_rs_24h"] * 100.0,
            payload["rolling_rs_composite"] * 100.0,
            "4H충족" if swing_ok else "4H미충족",
        )
        audit_decision(
            market,
            "SHADOW_BEAR_RS_ALT",
            "MACRO_BEAR_RS_ALT_OBSERVE",
            [],
            payload,
        )
        if completed_4h_utc:
            logged_keys.add(dedup_key)
    except Exception as exc:
        logger.debug("[%s] SHADOW_BEAR_RS_ALT 관찰 기록 예외(무시): %s", market, exc)


__all__ = ["record_shadow_bear_rs_alt"]
