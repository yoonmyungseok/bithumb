"""5분 사이클 마켓 루프 사전 컨텍스트 준비 헬퍼.

`TradingCycleEngine.run_market_loop()` 상단의 AI 예산 산출, BTC 4H 캔들 확보,
AI 우선순위 큐 정렬, 포트폴리오 72H 유효 BTC 베타 산출 로직을 분리한 모듈이다.
`resolve_cycle_ai_budget`, `sort_markets_by_ai_priority`, `entry_signal`,
`select_completed_candles`, `is_night_session` 등 `trading_runtime` 네임스페이스
의존성은 인자로 주입받아 기존 `mock.patch` 호환성을 보존한다.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from runtime.models import CyclePrefixResult, ExchangeCycleProfile, TradingRuntimeContext


def prepare_market_loop_context(
    *,
    prefix: CyclePrefixResult,
    profile: ExchangeCycleProfile,
    context: TradingRuntimeContext,
    interval_minutes: int,
    is_bot_paused: bool,
    is_entry_ready: bool,
    fallback_macro_state: dict[str, Any] | None,
    strategy_policy: Any,
    resolve_cycle_ai_budget_fn: Callable[..., int],
    sort_markets_by_ai_priority_fn: Callable[..., list[str]],
    entry_signal_fn: Callable[..., dict[str, Any]],
    select_completed_candles_fn: Callable[..., list[dict[str, Any]]],
    is_night_session_fn: Callable[[], bool],
    calculate_portfolio_effective_btc_beta_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """마켓 루프 진입 전 AI 예산, 우선순위 정렬 마켓 목록, BTC 4H·유효 베타 상태를 준비한다."""
    ctx = context
    logger = ctx.logger
    exchange = prefix.exchange
    target_markets = prefix.target_markets
    screened_candidate_metadata = prefix.screened_candidate_metadata
    btc_regime = prefix.btc_regime
    is_btc_crashing = prefix.is_btc_crashing
    is_kill_switch = prefix.is_kill_switch
    held_markets = prefix.held_markets
    current_total_equity = prefix.current_total_equity

    # 업비트 전용 텔레메트리로부터 일일 쿼터 가드 상태 및 24시간 페이싱 예산을 도출한다.
    from gemini_telemetry import GeminiTelemetry

    quota_budget = GeminiTelemetry.get_daily_quota_budget()
    pacing_budget = GeminiTelemetry.get_pacing_budget() if hasattr(GeminiTelemetry, "get_pacing_budget") else {}
    default_max_ai = int(os.getenv("MAX_AI_CANDIDATES_PER_CYCLE", os.getenv("MAX_AI_CALLS_PER_CYCLE", "3")))
    krw_available_val = float(getattr(prefix, "krw_available", float("inf")) or 0.0)
    ai_budget_remaining = resolve_cycle_ai_budget_fn(
        quota_budget=quota_budget,
        pacing_budget=pacing_budget,
        default_max_ai=default_max_ai,
        krw_available=krw_available_val,
        min_order_krw=strategy_policy.MIN_ORDER_KRW,
        held_count=len(held_markets),
        is_bot_paused=is_bot_paused,
        is_kill_switch=is_kill_switch,
        is_btc_crashing=is_btc_crashing,
        is_entry_ready=is_entry_ready,
        logger=logger,
    )

    snapshot_cache: dict[str, Any] = {}
    candle_prefetch_cache = prefix.candle_prefetch_cache or {}
    btc_candles_5m = list(getattr(prefix, "btc_candles_5m", None) or [])
    btc_candles_4h: list[dict[str, Any]] = []
    try:
        # prefetch_cycle_candles()는 market 문자열 키로 저장한다.
        btc_pref = candle_prefetch_cache.get("KRW-BTC")
        cached_btc_4h = btc_pref.get("candles_4h") if isinstance(btc_pref, dict) else candle_prefetch_cache.get(("KRW-BTC", 240))
        if isinstance(cached_btc_4h, list) and cached_btc_4h:
            btc_candles_4h = list(cached_btc_4h)
        elif hasattr(exchange, "get_candles") and callable(getattr(exchange, "get_candles")):
            fetched_btc_4h = exchange.get_candles(unit=240, count=30, market="KRW-BTC")
            if isinstance(fetched_btc_4h, list):
                btc_candles_4h = fetched_btc_4h
                if isinstance(btc_pref, dict):
                    btc_pref["candles_4h"] = fetched_btc_4h
                else:
                    candle_prefetch_cache["KRW-BTC"] = {"candles_4h": fetched_btc_4h}
    except Exception as exc:
        logger.debug("BTC 4H 캔들 사이클 1회 조회 실패(롤링 RS 폴백 유지): %s", exc)

    macro_state = getattr(prefix, "macro_regime_state", None)
    if macro_state is None:
        macro_state = fallback_macro_state

    if ai_budget_remaining > 0 and len(target_markets) > 1:
        def _load_snapshot_for_priority(market: str):
            prefetched = prefix.prefetched_market_inputs.get(market)
            return ctx.orchestrator.load_priority_eval_snapshot(
                exchange,
                market,
                interval_minutes,
                prefetched,
                candle_cache=candle_prefetch_cache,
                load_4h=True,
            )

        target_markets = sort_markets_by_ai_priority_fn(
            target_markets=target_markets,
            held_markets=held_markets,
            snapshot_cache=snapshot_cache,
            load_snapshot=_load_snapshot_for_priority,
            screened_candidate_metadata=screened_candidate_metadata,
            exchange_key=profile.exchange_key,
            decision_exchange=profile.decision_exchange,
            btc_regime=btc_regime,
            btc_candles_4h=btc_candles_4h,
            entry_signal_fn=entry_signal_fn,
            select_completed_candles_fn=select_completed_candles_fn,
            is_night_session_fn=is_night_session_fn,
            logger=logger,
        )

    # 보유 포지션 72H 유효 BTC 베타 상태 (사이클당 1회 산출, 캐시 재사용)
    raw_breadth = getattr(ctx.orchestrator, "last_market_breadth", None)
    cycle_market_breadth = dict(raw_breadth) if isinstance(raw_breadth, dict) and raw_breadth else None
    cycle_beta_state: dict[str, Any] | None = None
    if current_total_equity > 0 and strategy_policy.is_portfolio_beta_cap_enabled(profile.exchange_key):
        held_valuations: dict[str, float] = {}
        held_4h_map: dict[str, list[dict[str, Any]]] = {}
        pref_balances = getattr(prefix, "balances", None) or {}
        if isinstance(pref_balances, dict):
            for hm in held_markets:
                hm_curr = hm.split("-")[-1] if "-" in hm else hm
                info = pref_balances.get(hm_curr)
                if not isinstance(info, dict):
                    continue
                bal = float(info.get("balance", 0.0) or 0.0) + float(info.get("locked", 0.0) or 0.0)
                avg_p = float(info.get("avg_buy_price", 0.0) or 0.0)
                snap_hm = snapshot_cache.get(hm)
                cur_p = float(getattr(snap_hm, "current_price", 0.0) or avg_p)
                if bal > 0 and cur_p > 0:
                    held_valuations[hm.upper()] = bal * cur_p
                hm_pref = candle_prefetch_cache.get(hm) or candle_prefetch_cache.get(hm.upper())
                c4h_hm = (
                    getattr(snap_hm, "candles_4h", None)
                    or (hm_pref.get("candles_4h") if isinstance(hm_pref, dict) else None)
                    or candle_prefetch_cache.get((hm, 240))
                    or candle_prefetch_cache.get((hm.upper(), 240))
                )
                if isinstance(c4h_hm, list) and c4h_hm:
                    held_4h_map[hm.upper()] = c4h_hm
        cycle_beta_state = calculate_portfolio_effective_btc_beta_fn(
            held_valuations=held_valuations,
            total_equity=current_total_equity,
            candles_4h_map=held_4h_map,
            btc_candles_4h=btc_candles_4h,
        )

    return {
        "ai_budget_remaining": ai_budget_remaining,
        "target_markets": target_markets,
        "snapshot_cache": snapshot_cache,
        "candle_prefetch_cache": candle_prefetch_cache,
        "btc_candles_5m": btc_candles_5m,
        "btc_candles_4h": btc_candles_4h,
        "macro_state": macro_state,
        "cycle_market_breadth": cycle_market_breadth,
        "cycle_beta_state": cycle_beta_state,
    }


__all__ = ["prepare_market_loop_context"]
