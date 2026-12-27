"""Shared five-minute cycle orchestration for dual-exchange entry points.

The cycle prefix, priority exit, entry gating, stop-loss, buy execution, and full
`run_cycle()` orchestration are centralized here.
"""

from __future__ import annotations

import time
from typing import Any

from dotenv import load_dotenv

from cycle_observability import CycleGeminiDerivedBlockAggregator, CyclePerformanceSlice
from gemini_analyzer import GeminiAnalyzer
from order_safety import (
    calculate_partial_take_profit_volume,
    calculate_risk_position_size,
    evaluate_buy_orderbook_impact,
)
from order_safety.orderbook import calculate_tick_ratio
from risk_controls import estimate_cost_adjusted_reward_risk
from risk_manager import get_fear_and_greed_index, get_kst_now, get_kst_now_str
from runtime import evaluate_swing_entry_cached
from runtime.ai_priority import resolve_cycle_ai_budget, sort_markets_by_ai_priority
from runtime.buy_execution import execute_buy_execution
from runtime.cycle_prefix import execute_cycle_prefix, load_cycle_environment
from runtime.cycle_stop_loss import execute_cycle_stop_loss
from runtime.entry_gating import execute_entry_gating
from runtime.guards import (
    _is_event_driven_holding_eval_enabled,
    _load_external_macro_event_context,
    validate_emergency_exit_safety,
)
from runtime.macro_warmup import run_macro_regime_warmup
from runtime.market_loop import prepare_market_loop_context
from runtime.models import (
    CyclePrefixResult,
    EntryGatingResult,
    MarketBuyInputs,
    MarketEntryInputs,
    MarketExitInputs,
    MarketStopLossInputs,
    TradingRuntimeConfig,
    TradingRuntimeContext,
    format_krw_display,
)
from runtime.models import (
    ExchangeBuyProfile as ExchangeBuyProfile,
)
from runtime.models import (
    ExchangeCycleProfile as ExchangeCycleProfile,
)
from runtime.models import (
    ExchangeEntryProfile as ExchangeEntryProfile,
)
from runtime.models import (
    ExchangeExitProfile as ExchangeExitProfile,
)
from runtime.priority_exits import execute_priority_exits, should_run_holding_eval
from runtime.shadow_bear_rs import record_shadow_bear_rs_alt
from runtime.shadow_recovery import record_shadow_recovery_swing
from runtime_config import get_exchange_env_setting, load_runtime_risk_settings
from strategy_engine import (
    StrategyPolicy,
    calculate_btc_beta_72h,
    calculate_ema,
    calculate_partial_tp_limit_price,
    calculate_planned_entry_price_cap,
    calculate_portfolio_effective_btc_beta,
    calculate_position_stop,
    calculate_relative_strength,
    calculate_rolling_relative_strength,
    calculate_swing_dynamic_exit_plan,
    calculate_vwap,
    classify_listing_maturity,
    entry_signal,
    evaluate_swing_trend_entry,
    evaluate_swing_trend_exit,
    get_momentum_extended_alpha_threshold,
    has_confirmed_swing_trend_candles,
    is_ai_direct_entry_eligible,
    is_major_market,
    is_new_listing_eligible,
    is_night_session,
    is_rs_leader,
    is_us_volatility_session,
    mean_reversion_signal_1h,
    recovery_rebound_signal,
    select_completed_candles,
    should_block_for_minimum_candles,
    should_force_swing_data_unavailable_exit,
)


class TradingCycleEngine:
    """Runs shared prefix and priority exit stages of each five-minute cycle."""

    def __init__(self, config: TradingRuntimeConfig, context: TradingRuntimeContext):
        self.config = config
        self.context = context
        self.profile = config.profile
        raw_scope = getattr(self.profile, "exchange_key", "")
        self.exchange_scope = raw_scope if isinstance(raw_scope, str) else ""
        self.exit_profile = config.exit_profile
        self.entry_profile = config.entry_profile
        self.buy_profile = config.buy_profile
        self.analyzer: GeminiAnalyzer | None = (
            self.config.analyzer_factory() if self.config.analyzer_factory else
            (GeminiAnalyzer(api_key=self.config.gemini_api_key) if self.config.gemini_api_key else None)
        )
        self._swing_entry_cycle_cache: dict[tuple[str, float, int], tuple[bool, str]] = {}
        self._swing_4h_unavailable_since: dict[str, tuple[float, float]] = {}
        self._last_holding_eval_ts: dict[str, float] = {}
        self._shadow_recovery_logged_keys: set[tuple[str, str]] = set()
        self._shadow_bear_rs_logged_keys: set[tuple[str, str]] = set()

    def _maybe_record_shadow_recovery_swing(
        self,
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
    ) -> None:
        """MACRO_RECOVERY 구간에서 차단된 스윙 후보를 읽기 전용 SHADOW_RECOVERY_SWING으로 기록한다."""
        record_shadow_recovery_swing(
            self,
            market=market,
            current_price=current_price,
            candles_4h=candles_4h,
            candles_1h=candles_1h,
            macro_state=macro_state,
            macro_audit=macro_audit,
            is_btc_crashing=is_btc_crashing,
            audit_decision=audit_decision,
            signal_exchange=signal_exchange,
            strategy_policy=StrategyPolicy,
            select_completed_candles_fn=select_completed_candles,
            evaluate_swing_trend_entry_fn=evaluate_swing_trend_entry,
            calculate_swing_dynamic_exit_plan_fn=calculate_swing_dynamic_exit_plan,
            is_major_market_fn=is_major_market,
        )

    def _maybe_record_shadow_bear_rs_alt(
        self,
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
    ) -> None:
        """MACRO_BEAR 구간 알트 RS 주도주를 읽기 전용 SHADOW_BEAR_RS_ALT로 기록한다."""
        record_shadow_bear_rs_alt(
            self,
            market=market,
            current_price=current_price,
            candles_4h=candles_4h,
            candles_1h=candles_1h,
            btc_candles_4h=btc_candles_4h,
            orderbook=orderbook,
            candidate_metadata=candidate_metadata,
            macro_state=macro_state,
            macro_audit=macro_audit,
            is_btc_crashing=is_btc_crashing,
            audit_decision=audit_decision,
            signal_exchange=signal_exchange,
            strategy_policy=StrategyPolicy,
            select_completed_candles_fn=select_completed_candles,
            evaluate_swing_trend_entry_fn=evaluate_swing_trend_entry,
            calculate_rolling_relative_strength_fn=calculate_rolling_relative_strength,
            calculate_swing_dynamic_exit_plan_fn=calculate_swing_dynamic_exit_plan,
            calculate_tick_ratio_fn=calculate_tick_ratio,
        )

    def _should_run_holding_eval(
        self,
        market: str,
        *,
        current_price: float,
        avg_buy_price: float,
        peak_p: float,
        tp_stage: int,
        is_swing: bool,
        candles_1h: list[dict[str, Any]] | None,
        candles_4h: list[dict[str, Any]] | None,
    ) -> tuple[bool, str]:
        """무의미한 15분 주기 헛호출을 줄이기 위해 이벤트 드리븐 트리거 여부를 판정한다."""
        return should_run_holding_eval(
            self,
            market,
            current_price=current_price,
            avg_buy_price=avg_buy_price,
            peak_p=peak_p,
            tp_stage=tp_stage,
            is_swing=is_swing,
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            is_event_driven_holding_eval_enabled_fn=_is_event_driven_holding_eval_enabled,
            strategy_policy=StrategyPolicy,
            is_major_market_fn=is_major_market,
            has_confirmed_swing_trend_candles_fn=has_confirmed_swing_trend_candles,
            select_completed_candles_fn=select_completed_candles,
            calculate_ema_fn=calculate_ema,
            time_mod=time,
        )

    def _load_cycle_environment(self) -> None:
        """공통 .env 로드 후 거래소 전용 env_file로 오버라이드하고 핫 리로드 설정을 재적용한다."""
        load_cycle_environment(
            config=self.config,
            profile=self.profile,
            context=self.context,
            load_dotenv_fn=load_dotenv,
        )

    def run_cycle_prefix(self, timings: dict[str, float] | None = None) -> CyclePrefixResult:
        """환경 로드 -> REST 대사 -> 포트폴리오 -> BTC 레짐 -> 스크리닝 -> WS -> audit."""
        return execute_cycle_prefix(
            self,
            timings=timings,
            load_runtime_risk_settings_fn=load_runtime_risk_settings,
            get_kst_now_fn=get_kst_now,
            get_kst_now_str_fn=get_kst_now_str,
            get_fear_and_greed_index_fn=get_fear_and_greed_index,
            get_exchange_env_setting_fn=get_exchange_env_setting,
            format_krw_display_fn=format_krw_display,
            gemini_analyzer_cls=GeminiAnalyzer,
        )

    def _is_bot_managed_position(self, market: str) -> bool:
        """주문 저널을 검사하여 해당 종목이 봇의 매수 주문으로 보유 중인 관리 포지션인지 확인."""
        from position_guard import is_bot_managed_position

        journal = getattr(self.context, "order_journal", None)
        tracker = getattr(self.context, "trailing_tracker", None)
        # 5분 사이클은 저널 미구성 테스트 호환을 위해 기존 fail-open을 유지한다.
        return is_bot_managed_position(
            journal,
            tracker,
            market,
            default_if_journal_missing=True,
        )

    def process_priority_exits(self, market_inputs: MarketExitInputs) -> bool:
        """최우선 청산(분할익절·트레일링·타임스탑) 처리. True면 마켓 루프 continue."""
        return execute_priority_exits(
            self,
            market_inputs,
            time_mod=time,
            strategy_policy=StrategyPolicy,
            has_confirmed_swing_trend_candles_fn=has_confirmed_swing_trend_candles,
            calculate_partial_take_profit_volume_fn=calculate_partial_take_profit_volume,
            calculate_partial_tp_limit_price_fn=calculate_partial_tp_limit_price,
            validate_emergency_exit_safety_fn=validate_emergency_exit_safety,
            is_night_session_fn=is_night_session,
            should_force_swing_data_unavailable_exit_fn=should_force_swing_data_unavailable_exit,
            evaluate_swing_trend_exit_fn=evaluate_swing_trend_exit,
            calculate_vwap_fn=calculate_vwap,
            calculate_ema_fn=calculate_ema,
        )

    def process_entry_gating(self, market_inputs: MarketEntryInputs) -> EntryGatingResult:
        """1차 퀀트 게이트 -> 반등/모멘텀/AI 전략 산출 및 audit 기록."""
        return execute_entry_gating(
            self,
            market_inputs,
            time_mod=time,
            strategy_policy=StrategyPolicy,
            mean_reversion_signal_1h_fn=mean_reversion_signal_1h,
            classify_listing_maturity_fn=classify_listing_maturity,
            should_block_for_minimum_candles_fn=should_block_for_minimum_candles,
            is_new_listing_eligible_fn=is_new_listing_eligible,
            select_completed_candles_fn=select_completed_candles,
            has_confirmed_swing_trend_candles_fn=has_confirmed_swing_trend_candles,
            evaluate_swing_entry_cached_fn=evaluate_swing_entry_cached,
            evaluate_swing_trend_entry_fn=evaluate_swing_trend_entry,
            entry_signal_fn=entry_signal,
            recovery_rebound_signal_fn=recovery_rebound_signal,
            calculate_relative_strength_fn=calculate_relative_strength,
            load_external_macro_event_context_fn=_load_external_macro_event_context,
            is_rs_leader_fn=is_rs_leader,
            is_night_session_fn=is_night_session,
            is_ai_direct_entry_eligible_fn=is_ai_direct_entry_eligible,
            get_momentum_extended_alpha_threshold_fn=get_momentum_extended_alpha_threshold,
            calculate_position_stop_fn=calculate_position_stop,
            is_major_market_fn=is_major_market,
            calculate_swing_dynamic_exit_plan_fn=calculate_swing_dynamic_exit_plan,
            is_us_volatility_session_fn=is_us_volatility_session,
        )

    def process_cycle_stop_loss(self, market_inputs: MarketStopLossInputs) -> bool:
        """5분 사이클 손절 검사. True면 마켓 루프 continue."""
        return execute_cycle_stop_loss(
            buy_profile=self.buy_profile,
            context=self.context,
            min_order_krw=self.config.min_order_krw,
            market_inputs=market_inputs,
        )

    def process_buy_execution(self, market_inputs: MarketBuyInputs) -> bool:
        """신규 매수 실행. True면 마켓 루프 continue(차단 또는 완료 후 다음 종목)."""
        return execute_buy_execution(
            self,
            market_inputs,
            time_mod=time,
            strategy_policy=StrategyPolicy,
            calculate_planned_entry_price_cap_fn=calculate_planned_entry_price_cap,
            calculate_risk_position_size_fn=calculate_risk_position_size,
            estimate_cost_adjusted_reward_risk_fn=estimate_cost_adjusted_reward_risk,
            is_major_market_fn=is_major_market,
            evaluate_swing_entry_cached_fn=evaluate_swing_entry_cached,
            evaluate_swing_trend_entry_fn=evaluate_swing_trend_entry,
            is_night_session_fn=is_night_session,
            calculate_btc_beta_72h_fn=calculate_btc_beta_72h,
            evaluate_buy_orderbook_impact_fn=evaluate_buy_orderbook_impact,
        )

    def _should_skip_market(self, market: str, excluded_markets: frozenset[str]) -> bool:
        """업비트 등 루프 선행 제외 종목 스킵 여부."""
        if not self.profile.skip_excluded_markets_in_loop:
            return False
        return market in excluded_markets or market.replace("KRW-", "") in excluded_markets

    def run_market_loop(
        self, prefix: CyclePrefixResult, slow_markets: list[tuple[str, float]] | None = None,
    ) -> None:
        """마켓별 스냅샷 로드 -> 청산 -> 진입 -> 손절 -> 매수 실행."""
        ctx = self.context
        profile = self.profile
        logger = ctx.logger
        interval_minutes = self.config.interval_minutes

        exchange = prefix.exchange
        analyzer = prefix.analyzer
        target_markets = prefix.target_markets
        screened_candidate_metadata = prefix.screened_candidate_metadata
        excluded_markets = prefix.excluded_markets
        audit_decision = prefix.audit_decision
        btc_regime = prefix.btc_regime
        btc_status_msg = prefix.btc_status_msg
        is_btc_crashing = prefix.is_btc_crashing
        is_kill_switch = prefix.is_kill_switch
        is_cooldown = prefix.is_cooldown
        is_extreme_fear = prefix.is_extreme_fear
        dyn_max_positions = prefix.dyn_max_positions
        dyn_max_pos_pct = prefix.dyn_max_pos_pct
        held_markets = prefix.held_markets
        for market in self._swing_4h_unavailable_since.keys() - set(held_markets):
            self._swing_4h_unavailable_since.pop(market)
        current_total_equity = prefix.current_total_equity
        now_str = prefix.now_str
        is_bot_paused = self.config.is_bot_paused()
        # 단일 종목의 대사 대기로 무관한 타 종목의 AI 심층 분석 기회가 상실되지 않도록 시스템 레벨 준비 상태를 확인한다.
        # 개별 종목의 실제 주문 가능 여부는 각 종목별 루프(is_entry_ready(market))에서 정밀하게 차단된다.
        is_entry_ready = (
            ctx.order_journal.is_system_entry_ready()
            if hasattr(ctx.order_journal, "is_system_entry_ready")
            else (bool(ctx.order_journal.is_entry_ready()) if hasattr(ctx.order_journal, "is_entry_ready") else True)
        )
        slow_markets = slow_markets if slow_markets is not None else []

        loop_ctx = prepare_market_loop_context(
            prefix=prefix,
            profile=profile,
            context=ctx,
            interval_minutes=interval_minutes,
            is_bot_paused=is_bot_paused,
            is_entry_ready=is_entry_ready,
            fallback_macro_state=getattr(self, "_macro_regime_state", None),
            strategy_policy=StrategyPolicy,
            resolve_cycle_ai_budget_fn=resolve_cycle_ai_budget,
            sort_markets_by_ai_priority_fn=sort_markets_by_ai_priority,
            entry_signal_fn=entry_signal,
            select_completed_candles_fn=select_completed_candles,
            is_night_session_fn=is_night_session,
            calculate_portfolio_effective_btc_beta_fn=calculate_portfolio_effective_btc_beta,
        )
        ai_budget_remaining = loop_ctx["ai_budget_remaining"]
        target_markets = loop_ctx["target_markets"]
        snapshot_cache = loop_ctx["snapshot_cache"]
        candle_prefetch_cache = loop_ctx["candle_prefetch_cache"]
        btc_candles_5m = loop_ctx["btc_candles_5m"]
        btc_candles_4h = loop_ctx["btc_candles_4h"]
        macro_state = loop_ctx["macro_state"]
        cycle_market_breadth = loop_ctx["cycle_market_breadth"]
        cycle_beta_state = loop_ctx["cycle_beta_state"]
        snapshot_cache_hits = 0
        snapshot_cache_misses = 0

        # 모멘텀 종목은 동조성이 높으므로 한 사이클에 초입 1개만 주문 경로로 보낸다.
        momentum_entry_slot_available = True
        for market in target_markets:
            if self._should_skip_market(market, excluded_markets):
                logger.warning(f"🛑 [보호 규칙 작동] 관리 제외 종목 ({market}) 분석 건너뜀")
                continue

            market_started_at = time.monotonic()
            try:
                candidate_metadata = screened_candidate_metadata.get(market, {})
                candidate_type = str(candidate_metadata.get("candidate_type", "CONFIRMED")).upper()
                market_snapshot = snapshot_cache.get(market)
                if market_snapshot is not None and not getattr(market_snapshot, "is_priority_eval_only", False):
                    snapshot_cache_hits += 1
                else:
                    snapshot_cache_misses += 1
                    market_snapshot = ctx.orchestrator.load_market_snapshot(
                        exchange,
                        market,
                        interval_minutes,
                        prefix.prefetched_market_inputs.get(market),
                        candle_cache=candle_prefetch_cache,
                        priority_snapshot=market_snapshot,
                        load_4h=True,
                    )
                    snapshot_cache[market] = market_snapshot
                korean_name = market_snapshot.korean_name
                logger.info(
                    f"--- [{korean_name} / {market} {profile.market_analysis_log_label}] ---"
                )
                krw_available = market_snapshot.krw_available
                coin_available = market_snapshot.coin_available
                avg_buy_price = market_snapshot.avg_buy_price
                current_price = market_snapshot.current_price
                coin_value = coin_available * current_price
                candles_5m = market_snapshot.candles_5m
                candles_1h = market_snapshot.candles_1h
                candles_4h = market_snapshot.candles_4h
                orderbook = market_snapshot.orderbook

                order_phase_started_at = time.monotonic()
                if self.process_priority_exits(MarketExitInputs(
                    exchange=exchange,
                    market=market,
                    korean_name=korean_name,
                    coin_available=coin_available,
                    avg_buy_price=avg_buy_price,
                    current_price=current_price,
                    coin_value=coin_value,
                    candles_5m=candles_5m,
                    btc_regime=btc_regime,
                    now_str=now_str,
                    candles_1h=candles_1h,
                    candles_4h=candles_4h,
                    orderbook=orderbook,
                    analyzer=analyzer,
                    is_btc_crashing=is_btc_crashing,
                )):
                    perf_slice = getattr(self, "_cycle_perf", None)
                    if perf_slice is not None:
                        perf_slice.add_order(time.monotonic() - order_phase_started_at)
                    continue

                allow_ai_for_market = (ai_budget_remaining > 0)
                entry = self.process_entry_gating(MarketEntryInputs(
                    exchange=exchange,
                    market=market,
                    korean_name=korean_name,
                    candidate_type=candidate_type,
                    candidate_metadata=candidate_metadata,
                    analyzer=analyzer,
                    coin_available=coin_available,
                    avg_buy_price=avg_buy_price,
                    current_price=current_price,
                    coin_value=coin_value,
                    krw_available=krw_available,
                    candles_5m=candles_5m,
                    candles_1h=candles_1h,
                    candles_4h=candles_4h,
                    four_hour_history_status=market_snapshot.four_hour_history_status,
                    orderbook=orderbook,
                    btc_regime=btc_regime,
                    btc_status_msg=btc_status_msg,
                    is_btc_crashing=is_btc_crashing,
                    is_cooldown=is_cooldown,
                    is_extreme_fear=is_extreme_fear,
                    is_bot_paused=is_bot_paused,
                    is_kill_switch=is_kill_switch,
                    is_entry_ready=(ctx.order_journal.is_entry_ready(market) if hasattr(ctx.order_journal, "is_entry_ready") else True),
                    dyn_max_pos_pct=dyn_max_pos_pct,
                    now_str=now_str,
                    audit_decision=audit_decision,
                    allow_ai_analysis=allow_ai_for_market,
                    momentum_entry_slot_available=momentum_entry_slot_available,
                    btc_candles_5m=btc_candles_5m,
                    ai_budget_remaining=ai_budget_remaining,
                    macro_regime_state=macro_state,
                    btc_candles_4h=btc_candles_4h,
                    held_markets=held_markets,
                    current_total_equity=current_total_equity,
                    portfolio_beta_state=cycle_beta_state,
                ))
                if getattr(entry, "called_ai", False):
                    ai_budget_remaining = max(0, ai_budget_remaining - 1)

                if entry.should_continue:
                    continue

                order_phase_started_at = time.monotonic()
                if self.process_cycle_stop_loss(MarketStopLossInputs(
                    exchange=exchange,
                    market=market,
                    korean_name=korean_name,
                    coin_available=coin_available,
                    avg_buy_price=avg_buy_price,
                    current_price=current_price,
                    coin_value=coin_value,
                    stop_loss=entry.stop_loss,
                    target_price=entry.target_price,
                    reason=entry.reason,
                    candles_5m=candles_5m,
                )):
                    perf_slice = getattr(self, "_cycle_perf", None)
                    if perf_slice is not None:
                        perf_slice.add_order(time.monotonic() - order_phase_started_at)
                    continue

                if entry.action == "BUY" and (
                    candidate_type == "MOMENTUM_BREAKOUT"
                    or entry.use_new_listing
                    or entry.effective_candidate_type == "NEW_LISTING"
                ):
                    # ACK 여부와 무관하게 같은 사이클의 복수 모멘텀/신규상장 주문 제출을 막는다.
                    momentum_entry_slot_available = False

                buy_candidate_type = entry.effective_candidate_type or candidate_type
                # 매수 실행 경계가 후보 메타데이터를 재참조하지 않도록 전략 모드를 여기서 확정한다.
                if buy_candidate_type == "MEAN_REVERSION":
                    strategy_mode = "MEAN_REVERSION"
                elif buy_candidate_type == "SWING" or candidate_metadata.get("strategy_mode") == "SWING":
                    strategy_mode = "SWING"
                elif buy_candidate_type == "NEW_LISTING":
                    strategy_mode = "NEW_LISTING"
                else:
                    strategy_mode = "SCALP"
                order_phase_started_at = time.monotonic()
                if entry.action == "BUY" and self.process_buy_execution(MarketBuyInputs(
                    exchange=exchange,
                    market=market,
                    korean_name=korean_name,
                    candidate_type=buy_candidate_type,
                    momentum_phase=str(candidate_metadata.get("momentum_phase", "CONFIRMED")).upper(),
                    entry_price=entry.entry_price,
                    target_price=entry.target_price,
                    stop_loss=entry.stop_loss,
                    alloc_pct=entry.alloc_pct,
                    reason=entry.reason,
                    use_recovery_rebound=entry.use_recovery_rebound,
                    selected_entry=entry.selected_entry,
                    coin_available=coin_available,
                    coin_value=coin_value,
                    krw_available=krw_available,
                    current_price=current_price,
                    orderbook=orderbook,
                    candles_5m=candles_5m,
                    is_bot_paused=is_bot_paused,
                    is_kill_switch=is_kill_switch,
                    is_entry_ready=(ctx.order_journal.is_entry_ready(market) if hasattr(ctx.order_journal, "is_entry_ready") else True),
                    is_btc_crashing=is_btc_crashing,
                    btc_status_msg=btc_status_msg,
                    current_total_equity=current_total_equity,
                    held_markets=held_markets,
                    dyn_max_positions=dyn_max_positions,
                    dyn_max_pos_pct=dyn_max_pos_pct,
                    now_str=now_str,
                    audit_decision=audit_decision,
                    strategy_mode=strategy_mode,
                    btc_regime=btc_regime,
                    candles_4h=candles_4h,
                    candles_1h=candles_1h,
                    btc_candles_4h=btc_candles_4h,
                    market_breadth=cycle_market_breadth,
                    portfolio_beta_state=cycle_beta_state,
                    consensus_id=getattr(entry, "consensus_id", ""),
                )):
                    perf_slice = getattr(self, "_cycle_perf", None)
                    if perf_slice is not None:
                        perf_slice.add_order(time.monotonic() - order_phase_started_at)
                    continue
            except Exception as exc:
                logger.error(f"[{market}] 매매 사이클 오류 발생: {exc}", exc_info=True)
            finally:
                market_elapsed = time.monotonic() - market_started_at
                # 정상 종목 전부를 남기지 않고 2초 이상 지연된 종목만 원인 분석 대상으로 보존한다.
                if market_elapsed >= 2.0:
                    slow_markets.append((market, market_elapsed))

        if (snapshot_cache_hits + snapshot_cache_misses) > 0:
            hit_rate = snapshot_cache_hits / float(snapshot_cache_hits + snapshot_cache_misses)
            ctx.orchestrator.record_latency("snapshot_cache_hit_rate", hit_rate)

    def run_cycle_suffix(self, prefix: CyclePrefixResult) -> None:
        """이번 사이클 대상 외 전략 캐시 정리 및 디스크 저장."""
        current_valid_markets = set(prefix.target_markets).union(prefix.held_markets)
        latest_strategies = self.context.latest_strategies
        for old_market in list(latest_strategies.keys()):
            if old_market not in current_valid_markets:
                latest_strategies.pop(old_market, None)
        self.context.strategy_cache_manager.save_cache(latest_strategies)

    def warmup_macro_regime(self) -> None:
        """봇 기동 시 백그라운드로 거시 레짐 진단을 선제 웜업하여 첫 사이클 지연을 방지한다."""
        run_macro_regime_warmup(
            profile=self.profile,
            context=self.context,
            analyzer=self.analyzer,
            fetch_fng_index=get_fear_and_greed_index,
        )

    def _capture_rest_metrics(self) -> dict[str, float]:
        """사이클 전후의 공용 REST 계측값을 비교하기 위한 안전한 스냅샷을 반환한다."""
        if self.profile.exchange_key == "upbit":
            try:
                from upbit_api import UpbitAPI
                return UpbitAPI.get_shared_runtime_metrics()
            except Exception as exc:
                self.context.logger.debug("업비트 REST 계측 스냅샷 실패 (무시): %s", exc)
                return {}
        return {}

    def run_cycle(self) -> None:
        """5분 사이클 전체(prefix -> market loop -> suffix) 실행."""
        logger = self.context.logger
        error_prefix = self.profile.cycle_error_log_prefix
        cycle_started_at = time.monotonic()
        api_metrics_before = self._capture_rest_metrics()
        timings: dict[str, float] = {}
        slow_markets: list[tuple[str, float]] = []
        cycle_id = "unknown"
        derived_agg: CycleGeminiDerivedBlockAggregator | None = None
        self._cycle_perf = CyclePerformanceSlice()
        self._cycle_derived_agg = None
        try:
            prefix = self.run_cycle_prefix(timings)
            cycle_id = prefix.now_str
            derived_agg = CycleGeminiDerivedBlockAggregator(
                exchange=self.profile.exchange_key,
                cycle_id=cycle_id,
                logger=logger,
            )
            self._cycle_derived_agg = derived_agg
            market_loop_started_at = time.monotonic()
            self.run_market_loop(prefix, slow_markets=slow_markets)
            timings["마켓루프"] = time.monotonic() - market_loop_started_at
            self.context.orchestrator.record_latency("market_loop", timings["마켓루프"])
            suffix_started_at = time.monotonic()
            self.run_cycle_suffix(prefix)
            timings["캐시저장"] = time.monotonic() - suffix_started_at
            self.context.orchestrator.record_latency("cycle_suffix", timings["캐시저장"])
        except Exception as exc:
            logger.error(
                f"{error_prefix}전체 트레이딩 사이클 예외 발생: {exc}",
                exc_info=True,
            )
        finally:
            perf_slice = getattr(self, "_cycle_perf", None)
            if perf_slice is not None:
                timings["AI분석"] = perf_slice.ai_analysis_sec
                timings["주문처리"] = perf_slice.order_processing_sec
                self.context.orchestrator.record_latency("cycle_ai_analysis", perf_slice.ai_analysis_sec)
                self.context.orchestrator.record_latency("cycle_order_processing", perf_slice.order_processing_sec)
            if derived_agg is not None:
                derived_agg.flush_cycle_summary()
            self._cycle_derived_agg = None
            self._cycle_perf = CyclePerformanceSlice()
            total_seconds = time.monotonic() - cycle_started_at
            self.context.orchestrator.record_latency("full_cycle", total_seconds)
            self.context.orchestrator.log_slow_cycle_detail(
                cycle_id=cycle_id,
                total_seconds=total_seconds,
                interval_seconds=self.config.interval_minutes * 60.0,
                timings=timings,
                slow_markets=slow_markets,
            )
            api_metrics_after = self._capture_rest_metrics()
            if api_metrics_before and api_metrics_after:
                # 누적 카운터 차이만 남겨 한 사이클의 캐시·제한기 효과를 운영 로그에서 확인한다.
                delta = {
                    key: max(0.0, api_metrics_after.get(key, 0.0) - value)
                    for key, value in api_metrics_before.items()
                }
                if self.profile.exchange_key == "upbit":
                    logger.info(
                        "[업비트 REST 사이클 계측] 캔들 캐시 적중=%d 미스=%d 동시대기=%d 제한대기=%.3fs(%d회)",
                        int(delta.get("candle_cache_hits", 0.0)),
                        int(delta.get("candle_cache_misses", 0.0)),
                        int(delta.get("candle_coalesced_waits", 0.0)),
                        delta.get("rate_limit_wait_seconds", 0.0),
                        int(delta.get("rate_limit_wait_count", 0.0)),
                    )
