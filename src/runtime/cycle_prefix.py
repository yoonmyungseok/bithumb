"""5분 사이클 환경 로드 및 사전 준비(prefix) 위임 헬퍼.

`TradingCycleEngine._load_cycle_environment()` 및 `run_cycle_prefix()`의
본문 로직을 분리한 모듈이다. `load_dotenv`, `load_runtime_risk_settings`,
`get_fear_and_greed_index`, `GeminiAnalyzer` 등 `trading_runtime` 네임스페이스
의존성은 인자로 주입받아 기존 `mock.patch` 호환성을 100% 보존한다.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any, Callable

from runtime.models import CyclePrefixResult

if TYPE_CHECKING:
    from runtime.models import ExchangeCycleProfile, TradingRuntimeConfig, TradingRuntimeContext


def load_cycle_environment(
    *,
    config: TradingRuntimeConfig,
    profile: ExchangeCycleProfile,
    context: TradingRuntimeContext,
    load_dotenv_fn: Callable[..., Any],
) -> None:
    """공통 .env 로드 후 거래소 전용 env_file로 오버라이드하고 핫 리로드 설정을 재적용한다."""
    common_env = config.common_env_file
    if common_env and os.path.exists(common_env):
        load_dotenv_fn(common_env, override=True)
    env_file = config.env_file
    if env_file and os.path.exists(env_file):
        load_dotenv_fn(env_file, override=True)
    elif not (common_env and os.path.exists(common_env)):
        load_dotenv_fn(override=True)
    try:
        from runtime_config import apply_runtime_overrides_to_environ

        exchange_key = str(getattr(profile, "exchange_key", "upbit") or "upbit").strip().lower()
        apply_runtime_overrides_to_environ(exchange_key)
    except Exception as exc:
        context.logger.debug("핫 리로드 오버라이드 재적용 실패(무시): %s", exc)


def execute_cycle_prefix(
    engine: Any,
    *,
    timings: dict[str, float] | None = None,
    load_runtime_risk_settings_fn: Callable[[], Any],
    get_kst_now_fn: Callable[[], Any],
    get_kst_now_str_fn: Callable[[], str],
    get_fear_and_greed_index_fn: Callable[[], dict[str, Any]],
    get_exchange_env_setting_fn: Callable[..., Any],
    format_krw_display_fn: Callable[[float], str],
    gemini_analyzer_cls: type[Any],
) -> CyclePrefixResult:
    """환경 로드 -> REST 대사 -> 포트폴리오 -> BTC 레짐 -> 스크리닝 -> WS -> audit."""
    engine._swing_entry_cycle_cache.clear()
    ctx = engine.context
    profile = engine.profile
    logger = ctx.logger
    prefix_started_at = time.monotonic()
    timings = timings if timings is not None else {}
    # 마켓루프까지 유효한 전략 입력 prefetch TTL을 사이클 주기 기준으로 설정한다.
    ctx.orchestrator.configure_strategy_input_prefetch_ttl(engine.config.interval_minutes)

    engine._load_cycle_environment()

    raw_markets = os.getenv("MARKETS", "AUTO").strip()
    is_auto_mode = raw_markets.upper() == "AUTO"
    min_trade_val = float(os.getenv("MIN_TRADE_VALUE", "1000000000"))
    min_change = float(os.getenv("MIN_CHANGE_RATE", "0.005"))
    max_change = float(os.getenv("MAX_CHANGE_RATE", "0.06"))
    risk_settings = load_runtime_risk_settings_fn()
    btc_crash_pct = risk_settings.btc_crash_threshold_pct

    ctx.trailing_tracker.start_profit_pct = risk_settings.trailing_start_pct
    ctx.trailing_tracker.trailing_drop_pct = risk_settings.trailing_stop_pct
    ctx.risk_manager.max_loss_pct = risk_settings.max_daily_loss_pct

    now_dt = get_kst_now_fn()
    now_str = get_kst_now_str_fn()
    logger.info("============================================================")
    logger.info(f"🚀 [{profile.cycle_start_label} 사이클 가동: {now_str}]")
    logger.info("============================================================")

    exchange = ctx.create_exchange_client()
    # Provider Factory는 매 사이클 구성 유효성을 다시 읽되, 동일 자격증명에서는
    # 기존 분석기를 유지한다. 그래야 모델 목록 및 AI 응답 캐시가 프로세스 동안 보존된다.
    if engine.config.analyzer_factory:
        refreshed_analyzer = engine.config.analyzer_factory()
        previous_provider = getattr(engine.analyzer, "provider", None)
        refreshed_provider = getattr(refreshed_analyzer, "provider", None)
        previous_key = str(getattr(previous_provider, "api_key", ""))
        refreshed_key = str(getattr(refreshed_provider, "api_key", ""))
        provider_changed = type(previous_provider) is not type(refreshed_provider)
        key_changed = previous_key != refreshed_key
        if refreshed_analyzer is None or engine.analyzer is None or provider_changed or key_changed:
            # 키 누락·교체 또는 Provider 종류 변경은 새 인스턴스를 반영해 신규 BUY를 fail-closed로 보호한다.
            engine.analyzer = refreshed_analyzer
    elif engine.config.gemini_api_key:
        if engine.analyzer is None or getattr(engine.analyzer, "api_key", "") != engine.config.gemini_api_key:
            engine.analyzer = gemini_analyzer_cls(api_key=engine.config.gemini_api_key)
    else:
        engine.analyzer = None
    analyzer = engine.analyzer

    reconcile_started_at = time.monotonic()
    ctx.orchestrator.reconcile_orders(
        exchange,
        ctx.order_journal,
        ctx.fill_processor,
        label=profile.reconcile_label,
        ack_reconcile_scheduler=getattr(ctx, "ack_reconcile_scheduler", None),
    )
    timings["주문대사"] = time.monotonic() - reconcile_started_at
    ctx.orchestrator.record_latency("cycle_reconcile", timings["주문대사"])

    portfolio_started_at = time.monotonic()
    snapshot = ctx.orchestrator.refresh_portfolio(
        exchange,
        calculate_total_equity=ctx.calculate_total_equity,
        get_held_markets=ctx.get_held_markets,
        trailing_tracker=ctx.trailing_tracker,
        realtime_engine=ctx.realtime_engine,
        risk_manager=ctx.risk_manager,
        risk_guard=ctx.risk_guard,
        get_portfolio_tiers=ctx.get_portfolio_tiers,
        now=now_dt,
        order_journal=ctx.order_journal,
    )
    timings["포트폴리오"] = time.monotonic() - portfolio_started_at
    ctx.orchestrator.record_latency("cycle_portfolio", timings["포트폴리오"])

    balances = snapshot.balances
    krw_available = snapshot.krw_available
    current_total_equity = snapshot.total_equity
    held_markets = snapshot.held_markets

    if snapshot.stale_states:
        logger.info("보유 잔고와 불일치하는 과거 트레일링 상태 %d건 자동 정리", snapshot.stale_states)
    if snapshot.canceled_stale > 0 or snapshot.requoted > 0:
        logger.info(
            "%s미체결 주문 정리/정정: 취소 %d건, 정정 %d건",
            profile.stale_orders_log_prefix,
            snapshot.canceled_stale,
            snapshot.requoted,
        )

    is_kill_switch = snapshot.is_kill_switch
    daily_pnl = snapshot.daily_pnl
    is_cooldown = snapshot.is_cooldown
    cd_minutes = snapshot.cooldown_minutes
    dyn_max_positions = snapshot.max_positions
    dyn_max_pos_pct = snapshot.max_position_pct
    dyn_top_count = snapshot.top_count

    # 독립 시드 모드(ISOLATED_BOT_BUDGET_MODE) 및 수동 자산 분리 설정 로드
    from position_guard import get_bot_held_markets

    ex_scope = getattr(profile, "exchange_key", "upbit")
    isolated_bot_budget_mode = get_exchange_env_setting_fn(
        ex_scope, "ISOLATED_BOT_BUDGET_MODE", default=False, type_cast=bool,
    )
    bot_allocated_budget = float(get_exchange_env_setting_fn(
        ex_scope, "BOT_ALLOCATED_BUDGET", default=100000.0, type_cast=float,
    ))
    isolate_manual_assets = get_exchange_env_setting_fn(
        ex_scope, "ISOLATE_MANUAL_ASSETS_FROM_HEADROOM", default=True, type_cast=bool,
    )

    bot_held_markets = get_bot_held_markets(balances, ctx.order_journal, ctx.trailing_tracker)

    if isolated_bot_budget_mode:
        eval_equity = (
            bot_allocated_budget
            if bot_allocated_budget > 0
            else (snapshot.bot_equity if snapshot.bot_equity > 0 else current_total_equity)
        )
        dyn_max_positions, dyn_max_pos_pct, dyn_top_count = ctx.get_portfolio_tiers(eval_equity)
        ctx.risk_guard.update_limits(
            max_open_positions=dyn_max_positions,
            max_position_pct=dyn_max_pos_pct,
            isolated_budget_mode=True,
            bot_allocated_budget=bot_allocated_budget,
        )
        # 수동 자산을 비중 분모에서 완전 분리
        current_total_equity = eval_equity
        tot_disp = (
            f"독립예산 {format_krw_display_fn(eval_equity)} "
            f"(계좌전체 {format_krw_display_fn(snapshot.total_equity)})"
        )
    elif isolate_manual_assets and snapshot.bot_equity > 0 and snapshot.bot_equity < current_total_equity:
        ctx.risk_guard.update_limits(
            isolated_budget_mode=True,
            bot_allocated_budget=snapshot.bot_equity,
        )
        tot_disp = format_krw_display_fn(current_total_equity)
    else:
        tot_disp = format_krw_display_fn(current_total_equity)

    if isolated_bot_budget_mode or isolate_manual_assets:
        held_markets = bot_held_markets

    # 수동 포지션 스마트 모니터링 알림 (MANUAL_POSITION_OBSERVER)
    manual_observer_enabled = get_exchange_env_setting_fn(
        ex_scope, "MANUAL_POSITION_OBSERVER", default=True, type_cast=bool,
    )
    if manual_observer_enabled:
        try:
            from manual_position_observer import ManualPositionObserver

            observer = ManualPositionObserver(
                exchange=exchange,
                telegram=getattr(ctx, "telegram", None) or getattr(engine.config, "telegram", None),
                logger=logger,
                enabled=True,
            )
            observer.observe_manual_positions(
                balances=balances,
                order_journal=ctx.order_journal,
                trailing_tracker=ctx.trailing_tracker,
            )
        except Exception as obs_exc:
            logger.debug("[%s] 수동 포지션 스마트 모니터링 예외: %s", ex_scope, obs_exc)

    logger.info(
        f"📊 [{profile.tier_label}] 총 자산 {tot_disp} ➜ 최대 {dyn_max_positions}종목 분할 "
        f"(종목당 {dyn_max_pos_pct * 100:.0f}% 한도, {profile.tier_top_wording} {dyn_top_count}개)"
    )

    fng = get_fear_and_greed_index_fn()
    is_extreme_fear = bool(fng.get("is_extreme_fear", False))

    regime_started_at = time.monotonic()
    is_btc_crashing, btc_regime, btc_status_msg = ctx.orchestrator.classify_market_regime(
        exchange,
        interval_minutes=engine.config.interval_minutes,
        crash_threshold_pct=btc_crash_pct,
        analyzer=analyzer,
        fng_index=fng,
    )
    timings["레짐"] = time.monotonic() - regime_started_at
    ctx.orchestrator.record_latency("cycle_regime", timings["레짐"])
    if hasattr(ctx.risk_guard, "set_current_regime"):
        ctx.risk_guard.set_current_regime(btc_regime)
    ctx.trailing_tracker.set_macro_defensive_mode(is_btc_crashing)
    # BTC 1D EMA60(MACRO_BTC_EMA_PERIOD) 거시 추세를 사이클당 1회 판정한다.
    # 로그·감사 호환성을 위해 키 이름(btc_1d_ema100)은 유지하며 일봉 캐시는 09:00 KST에 만료된다.
    macro_state: dict[str, Any] | None = None
    if hasattr(ctx.orchestrator, "classify_macro_trend_regime"):
        macro_state = ctx.orchestrator.classify_macro_trend_regime(exchange)
        prev_macro = getattr(engine, "_macro_regime_state", None)
        engine._macro_regime_state = macro_state
        if (
            not isinstance(prev_macro, dict)
            or prev_macro.get("macro_regime") != macro_state.get("macro_regime")
        ):
            logger.info(
                "🌐 [거시 레짐 스위치] %s | 추세 스윙 허용=%s | %s",
                macro_state.get("macro_regime"),
                macro_state.get("allow_trend_swing"),
                macro_state.get("reason"),
            )
        logger.info(
            "[거시 레짐 감사] 거래소=%s 레짐=%s btc_1d_candle_start=%s btc_1d_candle_end=%s "
            "btc_1d_close=%s btc_1d_ema100=%s btc_1d_cache_status=%s",
            ex_scope,
            macro_state.get("macro_regime"),
            macro_state.get("btc_1d_candle_start"),
            macro_state.get("btc_1d_candle_end"),
            macro_state.get("btc_close"),
            macro_state.get("ema100"),
            macro_state.get("btc_1d_cache_status", "UNKNOWN"),
        )
    if is_btc_crashing:
        logger.warning(
            f"⚠️ [{profile.btc_crash_label}] 레짐: {btc_regime} ({btc_status_msg}) "
            f"➜ 보유 알트코인 비상 방어 모드 가동"
        )
    krw_disp = format_krw_display_fn(krw_available)
    logger.info(
        f"📊 [{profile.summary_label}] 총 자산: {tot_disp} | 원화: {krw_disp} | "
        f"당일 손익: {daily_pnl * 100:+.2f}% | 공포탐욕: {fng['desc']}"
    )

    is_paused = engine.config.is_bot_paused()
    if is_paused:
        bot_state_badge = "⏸️ 일시정지 중"
    elif is_kill_switch:
        bot_state_badge = "🛑 킬스위치 발동"
    elif is_cooldown:
        bot_state_badge = "❄️ 쿨다운 대기"
    else:
        bot_state_badge = "🟢 정상 가동 중"

    ctx.bot_controller.get_dashboard_data()

    screened_candidate_metadata: dict[str, dict[str, Any]] = {}

    def capture_screened_candidates(candidates: list[dict[str, Any]]) -> None:
        screened_candidate_metadata.clear()
        for candidate in candidates:
            market_code = str(candidate.get("market", "")).upper()
            if market_code:
                screened_candidate_metadata[market_code] = dict(candidate)

    # 아래 상태에서는 신규 매수가 불가능하므로 후보 순위용 외부 AI 호출만 생략한다.
    # 단일 종목의 대사 대기 등으로 전체 AI 랭킹이 중단되지 않도록 시스템 레벨(is_system_entry_ready)을 확인한다.
    # 보유 포지션의 청산·방어 및 REST 체결 재조정은 이 조건과 무관하게 계속 실행한다.
    is_entry_ready = (
        ctx.order_journal.is_system_entry_ready()
        if hasattr(ctx.order_journal, "is_system_entry_ready")
        else (bool(ctx.order_journal.is_entry_ready()) if hasattr(ctx.order_journal, "is_entry_ready") else True)
    )
    allow_ai_candidate_ranking = not (
        is_paused or is_kill_switch or is_btc_crashing or not is_entry_ready
    )
    screener_analyzer = analyzer if allow_ai_candidate_ranking else None
    if analyzer is not None and not allow_ai_candidate_ranking:
        logger.info("[성능 최적화] 신규 진입 차단 상태라 AI Provider 후보 랭킹을 생략합니다.")

    selection_started_at = time.monotonic()
    market_selection_metrics: dict[str, float] = {}
    target_markets = ctx.orchestrator.select_target_markets(
        exchange,
        held_markets=held_markets,
        is_auto_mode=is_auto_mode,
        raw_markets=raw_markets,
        max_positions=dyn_max_positions,
        top_count=dyn_top_count,
        create_screener=lambda: profile.create_screener(exchange),
        btc_regime=btc_regime,
        analyzer=screener_analyzer,
        on_screened_candidates=capture_screened_candidates,
        metrics=market_selection_metrics,
        macro_regime_state=macro_state,
    )
    selection_total = time.monotonic() - selection_started_at
    timings["마켓선정"] = selection_total
    sub_candidate_scan = max(0.0, market_selection_metrics.get("후보스캔", 0.0))
    sub_ai_ranking = max(0.0, market_selection_metrics.get("AI후보랭킹", 0.0))
    sub_swing_scan = max(0.0, market_selection_metrics.get("스윙스캔", 0.0))
    sub_other = max(0.0, selection_total - sub_candidate_scan - sub_ai_ranking - sub_swing_scan)
    timings["후보스캔"] = sub_candidate_scan
    timings["AI후보랭킹"] = sub_ai_ranking
    timings["스윙스캔"] = sub_swing_scan
    timings["기타"] = sub_other

    ctx.orchestrator.record_latency("market_selection", selection_total)
    ctx.orchestrator.record_latency("market_candidate_scan", sub_candidate_scan)
    ctx.orchestrator.record_latency("market_ai_ranking", sub_ai_ranking)
    ctx.orchestrator.record_latency("market_swing_scan", sub_swing_scan)
    ctx.orchestrator.record_latency("market_selection_overhead", sub_other)

    # 사이클 분석 종목 수 상한 (프로필 기본값 및 거래소/공통 환경변수 연동)
    # 업비트는 프로필 기본값을 수용하며, 빗썸은 프로필 하드코딩 없이 환경변수로 제어된다.
    max_cycle_markets = profile.max_cycle_markets if profile.exchange_key == "upbit" else None
    env_max_markets = get_exchange_env_setting_fn(
        profile.exchange_key,
        "MAX_CYCLE_MARKETS",
        default=None,
        type_cast=int,
    )
    if env_max_markets is not None:
        max_cycle_markets = env_max_markets if env_max_markets > 0 else None

    if max_cycle_markets is not None and max_cycle_markets > 0:
        original_count = len(target_markets)
        capped_markets = ctx.orchestrator.cap_cycle_target_markets(
            target_markets, held_markets, max_cycle_markets,
        )
        if len(capped_markets) < original_count:
            excluded = [market for market in target_markets if market not in capped_markets]
            ex_name = "업비트"
            logger.info(
                "📊 [%s 사이클 분석 상한] %d개→%d개 축소 (상한=%d, 제외=%s)",
                ex_name,
                original_count,
                len(capped_markets),
                max_cycle_markets,
                excluded,
            )
        target_markets = capped_markets

    logger.info(
        f"{profile.markets_log_prefix}이번 사이클 최종 분석 대상 마켓 "
        f"({len(target_markets)}개): {target_markets}"
    )

    subscription_started_at = time.monotonic()
    ctx.ws_client.update_subscriptions(list(dict.fromkeys(target_markets + held_markets + ["KRW-BTC"])))
    timings["구독갱신"] = time.monotonic() - subscription_started_at
    # 전략용 일괄 응답은 1초 이내에만 재사용하며, 이후 마켓은 기존 단건 조회로 폴백한다.
    ticker_seed = (
        ctx.orchestrator._last_screener_ticker_seed
        if is_auto_mode
        else None
    )
    input_prefetch_started_at = time.monotonic()
    prefetched_market_inputs = ctx.orchestrator.prefetch_market_inputs(
        exchange, target_markets, ticker_seed=ticker_seed,
    )
    timings["전략사전조회"] = time.monotonic() - input_prefetch_started_at
    candle_prefetch_cache: dict[str, dict[str, Any]] = {}
    # 캔들 병렬 사전 조회를 적용한다.
    prefetch_workers = 5
    candle_prefetch_started_at = time.monotonic()
    candle_prefetch_cache = ctx.orchestrator.prefetch_cycle_candles(
        exchange,
        target_markets,
        engine.config.interval_minutes,
        max_workers=prefetch_workers,
        prefetch_4h=True,
    )
    timings["캔들사전조회"] = time.monotonic() - candle_prefetch_started_at
    ctx.orchestrator.record_latency("cycle_candle_fetch", timings["캔들사전조회"])
    btc_candles_5m = ctx.orchestrator.resolve_cycle_btc_candles_5m(
        exchange, candle_prefetch_cache, engine.config.interval_minutes,
    )

    decision_retention_days = max(1, int(os.getenv("STRATEGY_DECISION_RETENTION_DAYS", "14") or 14))
    ctx.decision_db.purge_strategy_decisions(
        profile.decision_exchange, time.time() - decision_retention_days * 24 * 60 * 60,
    )
    cycle_id = now_dt.strftime("%Y%m%d%H%M%S")
    decision_exchange = profile.decision_exchange

    def audit_decision(
        market: str, action: str, policy_mode: str, reasons: list[str], payload: dict[str, Any],
    ) -> None:
        try:
            ctx.decision_db.record_strategy_decision(
                exchange=decision_exchange,
                cycle_id=cycle_id,
                market=market,
                action=action,
                policy_mode=policy_mode,
                block_reasons=reasons,
                payload=payload,
            )
        except Exception as exc:
            logger.warning("[%s] 전략 판단 이력 저장 실패: %s", market, exc)

    excluded_source = profile.extra_excluded_markets
    excluded_markets = excluded_source() if callable(excluded_source) else excluded_source
    # 공통 준비 단계가 전체 지연의 어느 정도를 차지하는지 시장 루프와 분리해 관찰한다.
    ctx.orchestrator.record_latency("cycle_prefix", time.monotonic() - prefix_started_at)

    return CyclePrefixResult(
        exchange=exchange,
        analyzer=analyzer,
        now_dt=now_dt,
        now_str=now_str,
        raw_markets=raw_markets,
        is_auto_mode=is_auto_mode,
        min_trade_val=min_trade_val,
        min_change=min_change,
        max_change=max_change,
        btc_crash_pct=btc_crash_pct,
        is_btc_crashing=is_btc_crashing,
        btc_regime=btc_regime,
        btc_status_msg=btc_status_msg,
        balances=balances,
        krw_available=krw_available,
        current_total_equity=current_total_equity,
        held_markets=held_markets,
        is_kill_switch=is_kill_switch,
        daily_pnl=daily_pnl,
        is_cooldown=is_cooldown,
        cd_minutes=cd_minutes,
        dyn_max_positions=dyn_max_positions,
        dyn_max_pos_pct=dyn_max_pos_pct,
        dyn_top_count=dyn_top_count,
        target_markets=target_markets,
        prefetched_market_inputs=prefetched_market_inputs,
        candle_prefetch_cache=candle_prefetch_cache,
        btc_candles_5m=btc_candles_5m,
        screened_candidate_metadata=screened_candidate_metadata,
        excluded_markets=excluded_markets,
        cycle_id=cycle_id,
        audit_decision=audit_decision,
        bot_state_badge=bot_state_badge,
        is_extreme_fear=is_extreme_fear,
        macro_regime_state=macro_state,
    )


__all__ = ["execute_cycle_prefix", "load_cycle_environment"]
