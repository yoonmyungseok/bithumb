"""사이클별 AI 예산 산출 및 분석 우선순위 큐 정렬 헬퍼.

`TradingCycleEngine.run_market_loop()` 내부의 순수 예산 계산·정렬 로직을
분리한 모듈이다. `entry_signal`, `select_completed_candles`, `is_night_session`
같은 `trading_runtime` 네임스페이스 의존성은 인자로 주입받아 기존
`mock.patch` 호환성을 100% 보존한다.
"""

from __future__ import annotations

from typing import Any, Callable

from strategy_engine import StrategyPolicy


def resolve_cycle_ai_budget(
    *,
    quota_budget: dict[str, Any],
    pacing_budget: dict[str, Any],
    default_max_ai: int,
    krw_available: float,
    min_order_krw: float,
    held_count: int,
    is_bot_paused: bool,
    is_kill_switch: bool,
    is_btc_crashing: bool,
    is_entry_ready: bool,
    logger: Any,
) -> int:
    """일일 쿼터 가드, 24시간 페이싱 예산, 전역 진입 차단 상태를 종합해 사이클 AI 예산을 반환한다."""
    if quota_budget.get("is_critical"):
        max_ai_candidates = 0
        logger.info("🛑 [AI 쿼터 가드] 일일 호출 임계선(90%) 도달 ➜ 신규 매수 AI 분석 차단 (100% 로컬 퀀트 엔진 가동)")
    elif quota_budget.get("is_tight"):
        max_ai_candidates = 1
        logger.info("⚠️ [AI 쿼터 가드] 일일 호출 주의선(70%) 도달 ➜ 사이클당 AI 심층 분석 상위 1개 종목으로 압축")
    else:
        # 유망 종목의 적극적 AI 검토를 위해 기본 3개 및 최대 4개까지 환경변수 허용
        max_ai_candidates = max(1, min(4, int(default_max_ai)))
        if pacing_budget.get("is_pacing_restricted"):
            p_allowed = int(pacing_budget.get("allowed_candidates", max_ai_candidates))
            if p_allowed < max_ai_candidates:
                max_ai_candidates = p_allowed
                logger.info(
                    "⏱️ [24시간 쿼터 페이싱] 잔여 %d사이클 대비 예산(%d회, 사이클당 %.2f회) 조절 ➜ 이번 사이클 최대 %d개 분석",
                    pacing_budget.get("remaining_cycles", 0),
                    pacing_budget.get("remaining_budget", 0),
                    pacing_budget.get("ideal_per_cycle", 0.0),
                    max_ai_candidates,
                )

    # 확실한 전역 진입 차단 상태이거나 가용 원화가 최소 주문 금액 미만이면 개별 신규 진입 AI 분석도 수행하지 않는다.
    is_insufficient_cash = krw_available < min_order_krw
    if is_bot_paused or is_kill_switch or is_btc_crashing or not is_entry_ready or is_insufficient_cash:
        if is_insufficient_cash and held_count == 0:
            logger.info(
                "💤 [가용 예수금 Standby 가드] 가용 원화(%.0f원) < 최소 주문(%.0f원) ➜ 신규 매수 AI 분석 생략 및 Standby 유지",
                krw_available,
                min_order_krw,
            )
        return 0
    return max_ai_candidates


def sort_markets_by_ai_priority(
    *,
    target_markets: list[str],
    held_markets: list[str],
    snapshot_cache: dict[str, Any],
    load_snapshot: Callable[[str], Any],
    screened_candidate_metadata: dict[str, dict[str, Any]],
    exchange_key: str,
    decision_exchange: str,
    btc_regime: str,
    btc_candles_4h: list[dict[str, Any]],
    entry_signal_fn: Callable[..., dict[str, Any]],
    select_completed_candles_fn: Callable[..., list[dict[str, Any]]],
    is_night_session_fn: Callable[[], bool],
    logger: Any,
) -> list[str]:
    """로컬 퀀트 알파 점수·매수 적격성(allow_buy) 기준으로 AI 분석 우선순위 큐를 정렬한다."""
    if len(target_markets) <= 1:
        return target_markets

    def _eval_ai_priority(market: str) -> tuple[int, int, int]:
        if market in held_markets:
            return (0, 0, target_markets.index(market))
        try:
            snap = snapshot_cache.get(market)
            if snap is None:
                snap = load_snapshot(market)
                snapshot_cache[market] = snap
            c_meta = screened_candidate_metadata.get(market, {})
            c_rs = float(c_meta.get("relative_strength", 0.0) or 0.0)
            listing_maturity = snap.listing_maturity
            if (
                listing_maturity == "NEW_LISTING"
                and StrategyPolicy.is_new_listing_enabled(exchange_key)
            ):
                c_5m = select_completed_candles_fn(
                    snap.candles_5m,
                    minimum_count=StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED,
                )
                if not c_5m:
                    return (9, 0, target_markets.index(market))
                c_type = "NEW_LISTING"
                c_1h = None
            else:
                c_5m = select_completed_candles_fn(snap.candles_5m, minimum_count=25)
                c_1h = select_completed_candles_fn(snap.candles_1h, minimum_count=20)
                if not c_5m or not c_1h:
                    return (9, 0, target_markets.index(market))
                c_type = str(c_meta.get("candidate_type", "CONFIRMED")).upper()
            l_entry = entry_signal_fn(
                candles=c_5m,
                candles_1h=c_1h,
                btc_regime=btc_regime,
                orderbook=snap.orderbook,
                market=market,
                exchange=decision_exchange,
                entry_type=c_type,
                is_night=is_night_session_fn(),
                relative_strength=c_rs,
                candles_4h=getattr(snap, "candles_4h", None),
                btc_candles_4h=btc_candles_4h,
            )
            l_allow_buy = l_entry.get("allow_buy", False)
            l_alpha = int(l_entry.get("alpha_score", 0) or 0)
            l_hard = l_entry.get("checklist", {}).get("hard_gates", {}).get("all_passed", False)
            if l_allow_buy:
                tier = 1  # 1순위: 로컬 퀀트 즉시 매수 적격
            elif l_hard and l_alpha >= 50:
                tier = 2  # 2순위: 하드게이트 통과 유망 후보
            else:
                tier = 3  # 3순위: 관망/게이트 미달
            return (tier, -l_alpha, target_markets.index(market))
        except Exception as exc:
            logger.debug("[%s] AI 우선순위 사전 평가 예외: %s", market, exc)
            return (8, 0, target_markets.index(market))

    original_order = list(target_markets)
    sorted_markets = sorted(target_markets, key=_eval_ai_priority)
    if sorted_markets != original_order:
        logger.info(
            "📊 [AI 분석 우선순위 큐 정렬] 로컬 퀀트 알파/적격성 기반 재정렬 완료: %s",
            sorted_markets,
        )
    return sorted_markets


__all__ = [
    "resolve_cycle_ai_budget",
    "sort_markets_by_ai_priority",
]
