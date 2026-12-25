"""Shared five-minute cycle orchestration for dual-exchange entry points.

The cycle prefix, priority exit, entry gating, stop-loss, buy execution, and full
`run_cycle()` orchestration are centralized here.
"""

from __future__ import annotations

import json
import os
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from dotenv import load_dotenv

from cycle_observability import CycleGeminiDerivedBlockAggregator, CyclePerformanceSlice
from exchange_adapter import ExchangeAdapter
from gemini_analyzer import GeminiAnalyzer
from market_intelligence import MarketIntelligenceService
from order_safety import (
    calculate_partial_take_profit_volume,
    calculate_risk_position_size,
    evaluate_buy_orderbook_impact,
)
from risk_manager import get_fear_and_greed_index, get_kst_now, get_kst_now_str
from risk_controls import estimate_cost_adjusted_reward_risk
from runtime import evaluate_swing_entry_cached
from runtime_config import get_exchange_env_setting, load_runtime_risk_settings
from strategy_engine import (
    StrategyPolicy,
    calculate_btc_beta_72h,
    calculate_ema,
    calculate_partial_tp_limit_price,
    calculate_planned_entry_price_cap,
    calculate_portfolio_effective_btc_beta,
    calculate_relative_strength,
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
    calculate_position_stop,
)
from trading_orchestrator import TradingOrchestrator


def format_krw_display(amount: float) -> str:
    """Preserve the legacy small-balance decimal formatting used in cycle logs."""
    if (0 < amount < 100 or amount % 1 != 0) and amount < 1000:
        return f"{amount:,.2f}원"
    return f"{amount:,.0f}원"


@dataclass(frozen=True)
class ExchangeCycleProfile:
    """Exchange-specific labels and factories that must not be mixed."""

    exchange_key: str
    reconcile_label: str
    decision_exchange: str
    log_prefix: str
    extra_excluded_markets: frozenset[str] | Callable[[], frozenset[str]]
    create_screener: Callable[[ExchangeAdapter], Any]
    cycle_start_label: str
    tier_label: str
    tier_top_wording: str
    summary_label: str
    btc_crash_label: str
    markets_log_prefix: str = ""
    stale_orders_log_prefix: str = ""
    market_analysis_log_label: str = "AI 퀀트 분석 시작"
    skip_excluded_markets_in_loop: bool = False
    cycle_error_log_prefix: str = ""
    # 업비트만 사용: 스크리너 관찰 폭과 무관하게 런타임 분석·prefetch 상한
    max_cycle_markets: int | None = None


@dataclass(frozen=True)
class ExchangeExitProfile:
    """Exchange-specific exit labels and ratio overrides."""

    partial_tp_log_prefix: str = ""
    partial_tp_stage1_name: str = "1차 30%"
    partial_tp_stage2_name: str = "2차 30%"
    partial_tp_stage2_ratio: float = 30.0 / 70.0
    render_trailing_chart: bool = True
    time_stop_log_prefix: str = ""
    time_stop_close_suffix: str = "신규 기회를 위해 시장가 전량 청산"
    time_stop_recheck_active_exit: bool = False
    entry_time_missing_log_template: str = (
        "⏱️ [{market}] 진입 시점 미등록 포지션 감지 ➜ 현재 시간으로 보정 등록 ({now_str})"
    )


@dataclass(frozen=True)
class ExchangeEntryProfile:
    """Exchange-specific entry gating labels and pre-check behavior."""

    signal_exchange: str
    recovery_db_exchange: str
    ws_unhealthy_label: str = "웹소켓"
    hold_reason_fallback: str = ""
    static_default_alloc_pct: float = 0.3
    use_dynamic_default_alloc: bool = False
    enforce_pre_entry_safety_gates: bool = False
    block_on_reentry_denied: bool = False
    require_minimum_candles: bool = False
    include_candidate_metadata_in_latest: bool = True
    whale_flow_requires_capability: bool = False
    continue_on_inactive_status: bool = False
    use_hold_price_fallbacks: bool = False


@dataclass(frozen=True)
class ExchangeBuyProfile:
    """Exchange-specific stop-loss and buy execution behavior."""

    exchange_name: str
    enable_cycle_stop_loss: bool = False
    render_stop_loss_chart: bool = True
    render_buy_chart: bool = True
    enforce_pre_buy_safety_gates: bool = False
    block_unresolved_market: bool = False
    block_duplicate_position: bool = False
    block_alt_on_btc_crash: bool = False
    use_slot_based_budget: bool = False
    use_entry_price_guard: bool = False
    use_simple_buy_log: bool = False
    buy_log_prefix: str = ""
    risk_guard_log_label: str = "리스크 가드"
    entry_label_recovery: str = "반등 전용 축소"
    entry_label_momentum: str = "모멘텀 돌파 소액"
    entry_label_default: str = "AI 승인"
    send_btc_crash_block_alert: Callable[[str, str, str], None] | None = None


@dataclass(frozen=True)
class TradingRuntimeConfig:
    profile: ExchangeCycleProfile
    exit_profile: ExchangeExitProfile
    entry_profile: ExchangeEntryProfile
    buy_profile: ExchangeBuyProfile
    env_file: str | None
    interval_minutes: int
    gemini_api_key: str
    is_bot_paused: Callable[[], bool]
    min_order_krw: float
    common_env_file: str | None = None
    orderbook_slippage_enforcement: bool = False
    # 빗썸만 AI 구성/분석 실패 시 전체 신규 BUY를 닫는 별도 안전 훅을 주입한다.
    analyzer_factory: Callable[[], GeminiAnalyzer | None] | None = None
    new_buy_block_reason: Callable[[], str] | None = None


@dataclass
class TradingRuntimeContext:
    logger: Any
    orchestrator: TradingOrchestrator
    create_exchange_client: Callable[[], ExchangeAdapter]
    order_journal: Any
    fill_processor: Any
    trailing_tracker: Any
    realtime_engine: Any
    risk_manager: Any
    risk_guard: Any
    bot_controller: Any
    ws_client: Any
    decision_db: Any
    calculate_total_equity: Callable[[dict[str, Any], Any], float]
    get_held_markets: Callable[[dict[str, Any], Any], list[str]]
    get_portfolio_tiers: Callable[[float], tuple[int, float, int]]
    order_executor: Any
    chart_renderer: Any
    cancel_bot_open_orders: Callable[[ExchangeAdapter, str | None], int]
    cooldown_manager: Any
    trade_memory: Any
    latest_strategies: dict[str, dict[str, Any]]
    strategy_cache_manager: Any
    # 업비트 RISK_OFF 모멘텀 돌파 당일 손실 재진입 차단 (빗썸은 None).
    risk_off_loss_reentry_guard: Any = None
    ack_reconcile_scheduler: Any = None
    telegram: Any = None


@dataclass
class MarketExitInputs:
    exchange: ExchangeAdapter
    market: str
    korean_name: str
    coin_available: float
    avg_buy_price: float
    current_price: float
    coin_value: float
    candles_5m: list[dict[str, Any]]
    btc_regime: str
    now_str: str
    candles_1h: list[dict[str, Any]] | None = None
    orderbook: dict[str, Any] | None = None
    analyzer: GeminiAnalyzer | None = None
    is_btc_crashing: bool = False
    candles_4h: list[dict[str, Any]] | None = None


@dataclass
class MarketEntryInputs:
    exchange: ExchangeAdapter
    market: str
    korean_name: str
    candidate_type: str
    candidate_metadata: dict[str, Any]
    analyzer: GeminiAnalyzer | None
    coin_available: float
    avg_buy_price: float
    current_price: float
    coin_value: float
    krw_available: float
    candles_5m: list[dict[str, Any]]
    candles_1h: list[dict[str, Any]]
    orderbook: dict[str, Any]
    btc_regime: str
    btc_status_msg: str
    is_btc_crashing: bool
    is_cooldown: bool
    is_extreme_fear: bool
    is_bot_paused: bool
    is_kill_switch: bool
    is_entry_ready: bool
    dyn_max_pos_pct: float
    now_str: str
    audit_decision: Callable[[str, str, str, list[str], dict[str, Any]], None]
    allow_ai_analysis: bool = True
    # 같은 5분 사이클의 상관된 후발 모멘텀 동시 추격을 막는 단일 신규 주문 슬롯이다.
    momentum_entry_slot_available: bool = True
    # 4H 데이터 부재는 모든 신규 BUY를 fail-closed로 막기 위한 별도 입력이다.
    candles_4h: list[dict[str, Any]] = field(default_factory=list)
    # 조회 장애와 실제 희소 상장 이력을 구분해 빈 응답이 신규상장 경로로 우회하지 못하게 한다.
    four_hour_history_status: str | None = None
    # 사이클 prefix에서 1회 확보한 BTC 5분봉(RS 계산 공유용). 비어 있으면 per-market REST 폴백.
    btc_candles_5m: list[dict[str, Any]] | None = None
    # 병행 평가 연구용 감사 기록에서 AI 예산 소진을 명시적으로 판별하기 위한 선택적 잔여 예산.
    ai_budget_remaining: int | None = None
    # BTC 1D EMA100 거시 추세 레짐 판정 결과(하락장 추세 스윙 차단 및 1H 평균회귀 스위치용).
    macro_regime_state: dict[str, Any] | None = None
    # 사이클당 1회 조회한 BTC 4H 캔들(스윙 롤링 24H/72H RS 산출용, 종목별 추가 API 호출 0회).
    btc_candles_4h: list[dict[str, Any]] | None = None
    # AI 포트폴리오 맥락 주입용 선택적 보유·노출·베타 상태.
    held_markets: list[str] = field(default_factory=list)
    current_total_equity: float = 0.0
    portfolio_beta_state: dict[str, Any] | None = None


@dataclass
class EntryGatingResult:
    should_continue: bool
    status: str = "ACTIVE"
    action: str = "HOLD"
    entry_price: float = 0.0
    target_price: float = 0.0
    stop_loss: float = 0.0
    alloc_pct: float = 0.0
    reason: str = ""
    use_recovery_rebound: bool = False
    use_momentum_breakout: bool = False
    use_new_listing: bool = False
    effective_candidate_type: str = ""
    selected_entry: dict[str, Any] = field(default_factory=dict)
    recovery_entry: dict[str, Any] = field(default_factory=dict)
    local_entry: dict[str, Any] = field(default_factory=dict)
    reentry_allowed: bool = True
    reentry_reason: str = ""
    is_holding: bool = False
    latest_strategy_record: dict[str, Any] = field(default_factory=dict)
    called_ai: bool = False
    consensus_id: str = ""


@dataclass
class MarketStopLossInputs:
    exchange: ExchangeAdapter
    market: str
    korean_name: str
    coin_available: float
    avg_buy_price: float
    current_price: float
    coin_value: float
    stop_loss: float
    target_price: float
    reason: str
    candles_5m: list[dict[str, Any]]


@dataclass
class MarketBuyInputs:
    exchange: ExchangeAdapter
    market: str
    korean_name: str
    candidate_type: str
    momentum_phase: str
    entry_price: float
    target_price: float
    stop_loss: float
    alloc_pct: float
    reason: str
    use_recovery_rebound: bool
    selected_entry: dict[str, Any]
    coin_available: float
    coin_value: float
    krw_available: float
    current_price: float
    orderbook: dict[str, Any]
    candles_5m: list[dict[str, Any]]
    is_bot_paused: bool
    is_kill_switch: bool
    is_entry_ready: bool
    is_btc_crashing: bool
    btc_status_msg: str
    current_total_equity: float
    held_markets: list[str]
    dyn_max_positions: int
    dyn_max_pos_pct: float
    now_str: str
    audit_decision: Callable[[str, str, str, list[str], dict[str, Any]], None]
    # 주문 실행 경계는 후보 메타데이터를 다시 해석하지 않고 상위 게이트가 확정한 전략 모드만 사용한다.
    strategy_mode: str = "SCALP"
    btc_regime: str = "NORMAL"
    candles_4h: list[dict[str, Any]] = field(default_factory=list)
    candles_1h: list[dict[str, Any]] = field(default_factory=list)
    btc_candles_4h: list[dict[str, Any]] | None = None
    market_breadth: dict[str, Any] | None = None
    portfolio_beta_state: dict[str, Any] | None = None
    consensus_id: str = ""


@dataclass
class CyclePrefixResult:
    exchange: ExchangeAdapter
    analyzer: GeminiAnalyzer | None
    now_dt: Any
    now_str: str
    raw_markets: str
    is_auto_mode: bool
    min_trade_val: float
    min_change: float
    max_change: float
    btc_crash_pct: float
    is_btc_crashing: bool
    btc_regime: str
    btc_status_msg: str
    balances: dict[str, Any]
    krw_available: float
    current_total_equity: float
    held_markets: list[str]
    is_kill_switch: bool
    daily_pnl: float
    is_cooldown: bool
    cd_minutes: int
    dyn_max_positions: int
    dyn_max_pos_pct: float
    dyn_top_count: int
    target_markets: list[str]
    prefetched_market_inputs: dict[str, dict[str, Any]]
    candle_prefetch_cache: dict[str, dict[str, Any]]
    screened_candidate_metadata: dict[str, dict[str, Any]]
    excluded_markets: frozenset[str]
    cycle_id: str
    audit_decision: Callable[[str, str, str, list[str], dict[str, Any]], None]
    bot_state_badge: str = field(default="")
    is_extreme_fear: bool = False
    btc_candles_5m: list[dict[str, Any]] = field(default_factory=list)
    # 사이클 prefix에서 판정한 BTC 1D EMA100 거시 레짐 상태를 시장 루프로 전달한다.
    macro_regime_state: dict[str, Any] | None = None


def validate_emergency_exit_safety(
    market: str,
    korean_name: str,
    current_price: float,
    avg_buy_price: float,
    pnl_pct_current: float,
    hold_duration_sec: float,
    ai_eval: dict[str, Any],
    candles_5m: list[dict[str, Any]] | None,
    is_btc_crashing: bool = False,
    is_bot_managed: bool = True,
    candles_1h: list[dict[str, Any]] | None = None,
    is_swing: bool = False,
) -> tuple[bool, str, str]:
    """AI EMERGENCY_EXIT의 과민 반응 및 성급한 털림을 방지하는 확정적 6중 안전 가드.

    Returns:
        (is_approved, guard_reason, fallback_action)
        - is_approved: True면 긴급 탈출 시장가 매도 집행
        - guard_reason: 승인 또는 차단/완화 상세 사유
        - fallback_action: 차단 시 대체할 행동 ('HOLD' 또는 'TIGHTEN_STOP')
    """
    # [가드 1] 수동/외부 매수 포지션 보호: 봇이 진입하지 않은 종목은 자동 긴급 매도에서 완전 제외
    if not is_bot_managed:
        return (
            False,
            "수동 관리 포지션 보호: 봇 매수 이력이 없는 외부/수동 잔고는 자동 긴급 매도 대상에서 제외됩니다.",
            "HOLD",
        )

    # [가드 1-1] 스윙(SWING) 포지션 보호: 중기 추세 추종 종목은 5분봉 단기 AI 비상탈출을 차단하고 4H 추세/정규 스윙 손절선(-5.5%) 준수
    if is_swing:
        return (
            False,
            f"스윙 포지션 보호: 중기 추세추종 종목({korean_name})은 5분봉 단기 AI 비상탈출 대상에서 제외되며 정규 스윙 손절선(-5.5%) 및 4H EMA20 추세를 따릅니다.",
            "HOLD",
        )

    # [가드 2] AI 신뢰도(Confidence) 임계치 검증 (80점 미만 시 비상 탈출 불허)
    confidence = int(ai_eval.get("confidence") or 70)
    if confidence < 80 and not is_btc_crashing:
        return (
            False,
            f"AI 신뢰도 부족({confidence}점 < 기준 80점)으로 긴급 탈출 보류 (정상 추세 관망)",
            "HOLD",
        )

    # [가드 3] 진입 직후 노이즈 보호 (15분 / 900초 미만)
    # 진입 후 15분 이내의 잔파동/스프레드에 의한 조기 털림 방지
    if hold_duration_sec < 900.0:
        # 손실률이 -2.0% 이하로 급락하거나 대장주(BTC) 급락 경보가 아닌 한 차단
        if pnl_pct_current > -2.0 and not is_btc_crashing:
            return (
                False,
                f"진입 초기 노이즈 보호: 보유 {hold_duration_sec / 60.0:.1f}분 (<15분) 및 경미 손익({pnl_pct_current:+.2f}% > -2.00%) 구간으로 탈출 유보",
                "HOLD",
            )

    # [가드 4] 경미 손실/약보합 구간 시장가 투매 차단 (손익률 >= -1.20%)
    # -1.2% 이내의 경미한 손실에서 시장가로 매도하면 슬리피지/수수료로 손실이 확정되므로 차단하고 손절선 상향으로 완화
    if pnl_pct_current >= -1.20:
        return (
            False,
            f"약보합/경미 손실 구간 보호({pnl_pct_current:+.2f}% >= -1.20%): 시장가 투매 대신 TIGHTEN_STOP(방어 손절선)으로 완화",
            "TIGHTEN_STOP",
        )

    # [가드 5] 캔들/모멘텀 기술적 확인 (단순 호가창 일시 왜곡 필터링)
    if candles_5m and len(candles_5m) >= 2 and pnl_pct_current > -1.5 and not is_btc_crashing:
        latest_c = candles_5m[0]
        o_price = float(latest_c.get("opening_price", 0.0) or 0.0)
        c_price = float(latest_c.get("trade_price", 0.0) or 0.0)
        # 최신 5분봉이 양봉(종가 >= 시가)인 경우 일시적 호가 왜곡으로 판단하여 탈출 유보
        if o_price > 0 and c_price >= o_price:
            return (
                False,
                f"캔들 퀀트 검증: 최신 5분봉 양봉 지지 유지(시가 {o_price:,.0f} <= 종가 {c_price:,.0f})로 탈출 유보",
                "HOLD",
            )

    # [가드 6] MTF 1시간봉 대세 상승 지지 보호 (상위 타임프레임 추세 추종)
    # 1시간봉이 EMA20 위에서 우상향 지지 중이고 손실이 -2.0% 이내라면, 5분봉 단기 윗꼬리/체결강도 저하에 의한 털림 방지
    if candles_1h and len(candles_1h) >= 20 and pnl_pct_current > -2.0 and not is_btc_crashing:
        prices_1h = [float(c.get("trade_price", 0.0) or 0.0) for c in candles_1h]
        ema20_1h = calculate_ema(prices_1h, 20)
        curr_1h = prices_1h[0] if prices_1h else current_price
        if curr_1h >= ema20_1h * 0.998:
            return (
                False,
                f"MTF 1H 대세 상승 지지 유지 (1H {curr_1h:,.1f} >= EMA20 {ema20_1h:,.1f}): 5분봉 단기 흔들기 투매 방지 및 TIGHTEN_STOP으로 완화",
                "TIGHTEN_STOP",
            )

    # 모든 안전 가드 통과: 실제 급락/세력 덤핑 위험 확인
    return (
        True,
        f"다층 안전 가드 통과 (손익: {pnl_pct_current:+.2f}%, 신뢰도: {confidence}점, 보유: {hold_duration_sec / 60.0:.1f}분) ➜ 긴급 탈출 승인",
        "EMERGENCY_EXIT",
    )


def _load_external_macro_event_context(
    exchange_scope: str,
    *,
    max_age_sec: float = 3600.0,
) -> dict[str, Any] | None:
    """외부 매크로 브리핑 JSON에서 김치 프리미엄·거시 이벤트 정보를 읽기 전용으로 로드한다(Fail-Open)."""
    scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(repo_root, "data", scope, "external_macro_briefing.json")
    try:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        updated_at = float(data.get("updated_at", 0.0) or 0.0)
        if updated_at <= 0 or (time.time() - updated_at) > max_age_sec:
            return None
        cal = data.get("calendar") if isinstance(data.get("calendar"), dict) else {}
        next_ev = cal.get("next_event") if isinstance(cal.get("next_event"), dict) else None
        next_event_desc = "없음"
        if next_ev:
            ev_name = str(next_ev.get("name") or "").strip()
            hours_left = cal.get("hours_to_next_event")
            if ev_name:
                if isinstance(hours_left, (int, float)) and math.isfinite(float(hours_left)):
                    next_event_desc = f"{ev_name} ({float(hours_left):.1f}h 후)"
                else:
                    next_event_desc = ev_name
        return {
            "kimchi_premium_pct": data.get("kimchi_premium_pct"),
            "kimchi_label": str(data.get("kimchi_label") or ""),
            "event_window_active": bool(cal.get("event_window_active", False)),
            "upcoming_24h": bool(cal.get("upcoming_24h", False)),
            "next_event_desc": next_event_desc,
            "mood": str(data.get("mood") or ""),
        }
    except Exception:
        return None


def _is_event_driven_holding_eval_enabled() -> bool:
    """보유 포지션 이벤트 드리븐 AI 평가 활성 여부(롤백 토글)."""
    raw = os.getenv("UPBIT_EVENT_DRIVEN_HOLDING_EVAL_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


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
        if not _is_event_driven_holding_eval_enabled():
            return True, "POLLING_FALLBACK"
        m_upper = market.upper()
        tracker = self.context.trailing_tracker
        is_runner = bool(getattr(tracker, "is_runner_mode", lambda _m: False)(m_upper))
        pnl_rate = (current_price - avg_buy_price) / avg_buy_price if avg_buy_price > 0 else 0.0

        # 1) 1차 익절 도달 직후 또는 직전(85%)에서 RUNNER_HOLD 승격 여부 평가
        tp1_pct = float(getattr(StrategyPolicy, "PARTIAL_TP_1_PCT", 0.060))
        if is_swing:
            profile = getattr(tracker, "get_position_risk_profile", lambda _m: None)(m_upper)
            if isinstance(profile, dict) and float(profile.get("tp1_pct", 0.0) or 0.0) > 0:
                tp1_pct = float(profile["tp1_pct"])
            else:
                tp1_pct = float(
                    getattr(StrategyPolicy, "SWING_MAJOR_TP1_PCT", 0.025)
                    if is_major_market(m_upper)
                    else getattr(StrategyPolicy, "SWING_ALT_TP1_PCT", 0.080)
                )
        if tp_stage == 1 and not is_runner:
            return True, "TP1_RUNNER_CHECK"
        if tp_stage == 0 and tp1_pct > 0 and pnl_rate >= tp1_pct * 0.85:
            return True, "NEAR_TP1"

        # 2) 스윙 추세 이탈 임박(4H EMA20 * 1.005 근접 또는 1H 확정봉 EMA20 이탈)
        if is_swing:
            if has_confirmed_swing_trend_candles(candles_4h):
                conf_4h = select_completed_candles(candles_4h or [], 20)
                # calculate_ema()는 최신순(index 0 = 최신 확정봉) 입력을 기대하므로 역순 변환하지 않는다.
                closes_4h = [float(c.get("trade_price", 0.0) or 0.0) for c in conf_4h]
                if len(closes_4h) >= 20:
                    ema20_4h = calculate_ema(closes_4h, 20)
                    if ema20_4h > 0 and current_price <= ema20_4h * 1.005:
                        return True, "SWING_4H_EMA20_PROXIMITY"
            if isinstance(candles_1h, list) and len(candles_1h) >= 22:
                conf_1h = select_completed_candles(candles_1h, 20)
                closes_1h = [float(c.get("trade_price", 0.0) or 0.0) for c in conf_1h]
                if len(closes_1h) >= 20:
                    ema20_1h = calculate_ema(closes_1h, 20)
                    if ema20_1h > 0 and closes_1h[0] < ema20_1h:
                        return True, "SWING_1H_EMA20_BREAK"

        # 3) 수익 구간(+3.0%↑) 고점 대비 1.5%↑ 되돌림
        if pnl_rate >= 0.03 and peak_p > 0 and (peak_p - current_price) / peak_p >= 0.015:
            return True, "PROFIT_DRAWDOWN"

        # 4) 손실 심화(-2.5% 이하)
        if pnl_rate <= -0.025:
            return True, "LOSS_THRESHOLD"

        # 5) 최소 60분 주기 하트비트 점검
        last_ts = float(self._last_holding_eval_ts.get(m_upper, 0.0) or 0.0)
        if (time.time() - last_ts) >= 3600.0:
            return True, "HOURLY_HEARTBEAT"

        return False, "QUIET_MIDDLE_ZONE"

    def _load_cycle_environment(self) -> None:
        """공통 .env 로드 후 거래소 전용 env_file로 오버라이드하고 핫 리로드 설정을 재적용한다."""
        common_env = self.config.common_env_file
        if common_env and os.path.exists(common_env):
            load_dotenv(common_env, override=True)
        env_file = self.config.env_file
        if env_file and os.path.exists(env_file):
            load_dotenv(env_file, override=True)
        elif not (common_env and os.path.exists(common_env)):
            load_dotenv(override=True)
        try:
            from runtime_config import apply_runtime_overrides_to_environ
            exchange_key = str(getattr(self.profile, "exchange_key", "upbit") or "upbit").strip().lower()
            apply_runtime_overrides_to_environ(exchange_key)
        except Exception as exc:
            self.context.logger.debug("핫 리로드 오버라이드 재적용 실패(무시): %s", exc)

    def run_cycle_prefix(self, timings: dict[str, float] | None = None) -> CyclePrefixResult:
        """환경 로드 -> REST 대사 -> 포트폴리오 -> BTC 레짐 -> 스크리닝 -> WS -> audit."""
        self._swing_entry_cycle_cache.clear()
        ctx = self.context
        profile = self.profile
        logger = ctx.logger
        prefix_started_at = time.monotonic()
        timings = timings if timings is not None else {}
        # 마켓루프까지 유효한 전략 입력 prefetch TTL을 사이클 주기 기준으로 설정한다.
        ctx.orchestrator.configure_strategy_input_prefetch_ttl(self.config.interval_minutes)

        self._load_cycle_environment()

        raw_markets = os.getenv("MARKETS", "AUTO").strip()
        is_auto_mode = raw_markets.upper() == "AUTO"
        min_trade_val = float(os.getenv("MIN_TRADE_VALUE", "1000000000"))
        min_change = float(os.getenv("MIN_CHANGE_RATE", "0.005"))
        max_change = float(os.getenv("MAX_CHANGE_RATE", "0.06"))
        risk_settings = load_runtime_risk_settings()
        btc_crash_pct = risk_settings.btc_crash_threshold_pct

        ctx.trailing_tracker.start_profit_pct = risk_settings.trailing_start_pct
        ctx.trailing_tracker.trailing_drop_pct = risk_settings.trailing_stop_pct
        ctx.risk_manager.max_loss_pct = risk_settings.max_daily_loss_pct

        now_dt = get_kst_now()
        now_str = get_kst_now_str()
        logger.info("============================================================")
        logger.info(f"🚀 [{profile.cycle_start_label} 사이클 가동: {now_str}]")
        logger.info("============================================================")

        exchange = ctx.create_exchange_client()
        # Provider Factory는 매 사이클 구성 유효성을 다시 읽되, 동일 자격증명에서는
        # 기존 분석기를 유지한다. 그래야 모델 목록 및 AI 응답 캐시가 프로세스 동안 보존된다.
        if self.config.analyzer_factory:
            refreshed_analyzer = self.config.analyzer_factory()
            previous_provider = getattr(self.analyzer, "provider", None)
            refreshed_provider = getattr(refreshed_analyzer, "provider", None)
            previous_key = str(getattr(previous_provider, "api_key", ""))
            refreshed_key = str(getattr(refreshed_provider, "api_key", ""))
            provider_changed = type(previous_provider) is not type(refreshed_provider)
            key_changed = previous_key != refreshed_key
            if refreshed_analyzer is None or self.analyzer is None or provider_changed or key_changed:
                # 키 누락·교체 또는 Provider 종류 변경은 새 인스턴스를 반영해 신규 BUY를 fail-closed로 보호한다.
                self.analyzer = refreshed_analyzer
        elif self.config.gemini_api_key:
            if self.analyzer is None or getattr(self.analyzer, "api_key", "") != self.config.gemini_api_key:
                self.analyzer = GeminiAnalyzer(api_key=self.config.gemini_api_key)
        else:
            self.analyzer = None
        analyzer = self.analyzer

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
        isolated_bot_budget_mode = get_exchange_env_setting(
            ex_scope, "ISOLATED_BOT_BUDGET_MODE", default=False, type_cast=bool,
        )
        bot_allocated_budget = float(get_exchange_env_setting(
            ex_scope, "BOT_ALLOCATED_BUDGET", default=100000.0, type_cast=float,
        ))
        isolate_manual_assets = get_exchange_env_setting(
            ex_scope, "ISOLATE_MANUAL_ASSETS_FROM_HEADROOM", default=True, type_cast=bool,
        )

        bot_held_markets = get_bot_held_markets(balances, ctx.order_journal, ctx.trailing_tracker)

        if isolated_bot_budget_mode:
            eval_equity = bot_allocated_budget if bot_allocated_budget > 0 else (snapshot.bot_equity if snapshot.bot_equity > 0 else current_total_equity)
            dyn_max_positions, dyn_max_pos_pct, dyn_top_count = ctx.get_portfolio_tiers(eval_equity)
            ctx.risk_guard.update_limits(
                max_open_positions=dyn_max_positions,
                max_position_pct=dyn_max_pos_pct,
                isolated_budget_mode=True,
                bot_allocated_budget=bot_allocated_budget,
            )
            # 수동 자산을 비중 분모에서 완전 분리
            current_total_equity = eval_equity
            tot_disp = f"독립예산 {format_krw_display(eval_equity)} (계좌전체 {format_krw_display(snapshot.total_equity)})"
        elif isolate_manual_assets and snapshot.bot_equity > 0 and snapshot.bot_equity < current_total_equity:
            ctx.risk_guard.update_limits(
                isolated_budget_mode=True,
                bot_allocated_budget=snapshot.bot_equity,
            )
            tot_disp = format_krw_display(current_total_equity)
        else:
            tot_disp = format_krw_display(current_total_equity)

        if isolated_bot_budget_mode or isolate_manual_assets:
            held_markets = bot_held_markets

        # 수동 포지션 스마트 모니터링 알림 (MANUAL_POSITION_OBSERVER)
        manual_observer_enabled = get_exchange_env_setting(
            ex_scope, "MANUAL_POSITION_OBSERVER", default=True, type_cast=bool,
        )
        if manual_observer_enabled:
            try:
                from manual_position_observer import ManualPositionObserver
                observer = ManualPositionObserver(
                    exchange=exchange,
                    telegram=getattr(ctx, "telegram", None) or getattr(self.config, "telegram", None),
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

        fng = get_fear_and_greed_index()
        is_extreme_fear = bool(fng.get("is_extreme_fear", False))

        regime_started_at = time.monotonic()
        is_btc_crashing, btc_regime, btc_status_msg = ctx.orchestrator.classify_market_regime(
            exchange,
            interval_minutes=self.config.interval_minutes,
            crash_threshold_pct=btc_crash_pct,
            analyzer=analyzer,
            fng_index=fng,
        )
        timings["레짐"] = time.monotonic() - regime_started_at
        ctx.orchestrator.record_latency("cycle_regime", timings["레짐"])
        if hasattr(ctx.risk_guard, "set_current_regime"):
            ctx.risk_guard.set_current_regime(btc_regime)
        ctx.trailing_tracker.set_macro_defensive_mode(is_btc_crashing)
        # BTC 1D EMA100 거시 추세를 사이클당 1회 판정한다. 일봉 캐시는 09:00 KST에 만료된다.
        macro_state: dict[str, Any] | None = None
        if hasattr(ctx.orchestrator, "classify_macro_trend_regime"):
            macro_state = ctx.orchestrator.classify_macro_trend_regime(exchange)
            prev_macro = getattr(self, "_macro_regime_state", None)
            self._macro_regime_state = macro_state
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
        krw_disp = format_krw_display(krw_available)
        logger.info(
            f"📊 [{profile.summary_label}] 총 자산: {tot_disp} | 원화: {krw_disp} | "
            f"당일 손익: {daily_pnl * 100:+.2f}% | 공포탐욕: {fng['desc']}"
        )

        is_paused = self.config.is_bot_paused()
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
        env_max_markets = get_exchange_env_setting(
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
            self.config.interval_minutes,
            max_workers=prefetch_workers,
            prefetch_4h=True,
        )
        timings["캔들사전조회"] = time.monotonic() - candle_prefetch_started_at
        ctx.orchestrator.record_latency("cycle_candle_fetch", timings["캔들사전조회"])
        btc_candles_5m = ctx.orchestrator.resolve_cycle_btc_candles_5m(
            exchange, candle_prefetch_cache, self.config.interval_minutes,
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
        ctx = self.context
        exit_profile = self.exit_profile
        logger = ctx.logger
        min_order_krw = self.config.min_order_krw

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
            self._swing_4h_unavailable_since.pop(market, None)
            return False

        has_active_exit = ctx.order_journal.has_active_exit_order(market)
        # [거래 안전 규칙] 봇 매수 이력이 없는 수동 관리 포지션은 자동 매매/청산 대상에서 제외
        if not self._is_bot_managed_position(market):
            self._swing_4h_unavailable_since.pop(market, None)
            if has_active_exit:
                return False
            logger.info(
                f"🛡️ [{korean_name} / {market}] 봇 매수 이력이 없는 수동 관리 포지션으로 감지되어 자동 청산 대상에서 제외합니다."
            )
            return True

        entry_ts = ctx.trailing_tracker.get_entry_time(market)
        if entry_ts <= 0 and not has_active_exit:
            entry_ts = time.time()
            ctx.trailing_tracker.set_entry_time(market, entry_ts)
            logger.info(
                exit_profile.entry_time_missing_log_template.format(market=market, now_str=now_str)
            )

        is_swing = getattr(ctx.trailing_tracker, "is_swing_position", lambda m: False)(market)
        candles_4h = market_inputs.candles_4h
        has_swing_candles = is_swing and has_confirmed_swing_trend_candles(candles_4h)
        outage_duration_sec = 0.0
        if is_swing and not has_swing_candles and entry_ts > 0:
            # 부분 청산 중에도 관측을 이어가되, 새 포지션에는 이전 장애 시간을 넘기지 않는다.
            observed_at = time.monotonic()
            tracked_entry_ts, unavailable_since = self._swing_4h_unavailable_since.get(
                market, (entry_ts, observed_at)
            )
            if tracked_entry_ts != entry_ts:
                unavailable_since = observed_at
            self._swing_4h_unavailable_since[market] = (entry_ts, unavailable_since)
            outage_duration_sec = observed_at - unavailable_since
        else:
            self._swing_4h_unavailable_since.pop(market, None)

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
                mr_hold_sec = time.time() - entry_ts
                if mr_hold_sec >= StrategyPolicy.MR_MAX_HOLD_SECONDS and ctx.trailing_tracker.acquire_exit_lock(market):
                    try:
                        logger.info(
                            f"⏱️ [{korean_name} / {market} 평균회귀 타임스탑(MR_TIME_STOP)] "
                            f"보유 {mr_hold_sec / 3600.0:.1f}h >= {StrategyPolicy.MR_MAX_HOLD_SECONDS / 3600.0:.1f}h. 전량 청산!"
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
                scalp_ratio = StrategyPolicy.NEW_LISTING_PARTIAL_TP_RATIO
            elif is_stage2:
                scalp_ratio = exit_profile.partial_tp_stage2_ratio
            else:
                scalp_ratio = StrategyPolicy.PARTIAL_TP_1_RATIO
            sell_vol = calculate_partial_take_profit_volume(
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
                    tp_limit_price = calculate_partial_tp_limit_price(
                        tp_ob,
                        avg_buy_price=avg_buy_price,
                        adjust_price_fn=getattr(exchange, "adjust_price_to_tick", None),
                    )
                    tp_ord_type = "limit" if tp_limit_price is not None else "market"
                    tp_mode_label = (
                        f"최우선 매도호가 지정가({tp_limit_price:,.2f}원, TTL {int(StrategyPolicy.PARTIAL_TP_LIMIT_TTL_SEC)}초)"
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

        hold_duration_sec = time.time() - entry_ts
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
            should_eval, eval_trigger = self._should_run_holding_eval(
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
                    self._last_holding_eval_ts[market.upper()] = time.time()
                    ai_action = ai_eval.get("action", "HOLD")
                    if ai_action == "EMERGENCY_EXIT":
                        is_bot_pos = self._is_bot_managed_position(market)
                        raw_swing = getattr(ctx.trailing_tracker, "is_swing_position", lambda m: False)(market)
                        is_swing = bool(raw_swing) if isinstance(raw_swing, (bool, int)) else False
                        is_safe_to_exit, guard_reason, fallback_action = validate_emergency_exit_safety(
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
                        min_req_rate = getattr(StrategyPolicy, "BREAKEVEN_MIN_PROFIT_PCT", 0.020)
                        min_gap_pct = getattr(StrategyPolicy, "MIN_TRAILING_GAP_PCT", 0.015)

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
                            min_guaranteed_sl = avg_buy_price * (1.0 + getattr(StrategyPolicy, "BREAKEVEN_STOP_PCT", 0.003))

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
            effective_time_stop = StrategyPolicy.TIME_STOP_SECONDS_RISK_OFF
            effective_max_hold = StrategyPolicy.TIME_STOP_MAX_HOLD_SECONDS
        elif btc_regime == "BULL_TREND":
            effective_time_stop = StrategyPolicy.BULL_TIME_STOP_SECONDS
            effective_max_hold = StrategyPolicy.BULL_TIME_STOP_MAX_HOLD_SECONDS
        elif is_night_session():
            effective_time_stop = StrategyPolicy.NIGHT_TIME_STOP_SECONDS
            effective_max_hold = StrategyPolicy.TIME_STOP_MAX_HOLD_SECONDS
        else:
            effective_time_stop = StrategyPolicy.TIME_STOP_SECONDS_NORMAL
            effective_max_hold = StrategyPolicy.TIME_STOP_MAX_HOLD_SECONDS

        if is_swing:
            # 스윙 포지션은 4시간 확정봉 EMA20으로만 추세 청산을 판단한다.
            if not has_swing_candles:
                if not should_force_swing_data_unavailable_exit(outage_duration_sec):
                    logger.warning("[%s] 4H 확정봉 부족: 신규 BUY는 차단하고 기존 스윙 보호 주문만 유지합니다.", market)
                    return False
                is_trend_exit = True
                trend_reason = "4H 데이터 불능이 12시간 지속되어 무기한 보유 방지 보호 청산"
            else:
                is_trend_exit, trend_reason = evaluate_swing_trend_exit(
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
                hold_duration_sec >= StrategyPolicy.NEW_LISTING_EARLY_EXIT_SECONDS
                and StrategyPolicy.NEW_LISTING_EARLY_EXIT_MIN_PNL_PCT <= pnl_pct_current <= StrategyPolicy.NEW_LISTING_EARLY_EXIT_MAX_PNL_PCT
            )
            is_time_stop_trigger = (
                hold_duration_sec >= StrategyPolicy.NEW_LISTING_TIME_STOP_SECONDS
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
                        f"{StrategyPolicy.NEW_LISTING_EARLY_EXIT_SECONDS / 60:.0f}분 조기 횡보 탈출"
                        if is_early_new_listing_exit
                        else f"{StrategyPolicy.NEW_LISTING_TIME_STOP_SECONDS / 60:.0f}분 신규상장 타임스탑"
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
            vwap_data = calculate_vwap(candles_5m)
            is_above_vwap = vwap_data.get("is_above", True)
            if len(candles_5m) >= 20:
                prices_5m = [float(c.get("trade_price", 0.0)) for c in candles_5m]
                ma20_5m = sum(prices_5m[:20]) / 20.0
                ma5_5m = sum(prices_5m[:5]) / 5.0
                is_holding_support = (current_price >= ma20_5m) or is_above_vwap
                is_trend_broken = (ma5_5m < ma20_5m * 0.995) and (not is_above_vwap)

        effective_be_pct = (
            StrategyPolicy.get_effective_breakeven_min_pct(current_price) * 100.0
            if hasattr(StrategyPolicy, "get_effective_breakeven_min_pct")
            else StrategyPolicy.TIME_STOP_BREAKEVEN_MIN_PNL_PCT * 100.0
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
            ema20_1h = calculate_ema(p1h, 20)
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
            and hold_duration_sec >= StrategyPolicy.MOMENTUM_EARLY_EXIT_SECONDS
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

    def process_entry_gating(self, market_inputs: MarketEntryInputs) -> EntryGatingResult:
        """1차 퀀트 게이트 -> 반등/모멘텀/AI 전략 산출 및 audit 기록."""
        ctx = self.context
        entry_profile = self.entry_profile
        buy_profile = self.buy_profile
        logger = ctx.logger
        min_order_krw = self.config.min_order_krw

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
        if market_inputs.coin_available <= 0 and market_inputs.krw_available < StrategyPolicy.MIN_ORDER_KRW:
            logger.info(
                "[%s] 가용 원화(%.0f원) < 최소 주문(%.0f원) ➜ 신규 매수 게이트 조기 통과(HOLD)",
                market,
                market_inputs.krw_available,
                StrategyPolicy.MIN_ORDER_KRW,
            )
            audit_decision(
                market, "BLOCKED", "INSUFFICIENT_CASH",
                [f"가용 원화({market_inputs.krw_available:.0f}원) < 최소 주문({StrategyPolicy.MIN_ORDER_KRW:.0f}원)"],
                {"krw_available": market_inputs.krw_available, "min_order_krw": StrategyPolicy.MIN_ORDER_KRW},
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

        # BTC 1D EMA100 거시 레짐 스위치 (하락장 신규 추세 스윙 차단 + 1H 과매도 평균회귀 관찰/소액 모드)
        is_holding_for_macro = coin_value >= min_order_krw and avg_buy_price > 0
        macro_state = market_inputs.macro_regime_state
        if macro_state is None:
            macro_state = getattr(self, "_macro_regime_state", None)
        macro_switch_on = StrategyPolicy.is_macro_regime_switch_enabled(entry_profile.signal_exchange)
        if (
            macro_switch_on
            and isinstance(macro_state, dict)
            and not bool(macro_state.get("allow_trend_swing", True))
            and not is_holding_for_macro
        ):
            macro_reason = str(macro_state.get("reason") or "BTC 일봉 하락 레짐")
            macro_audit = {
                "btc_regime": btc_regime,
                "macro_regime": macro_state.get("macro_regime"),
                "btc_1d_candle_start": macro_state.get("btc_1d_candle_start"),
                "btc_1d_candle_end": macro_state.get("btc_1d_candle_end"),
                "btc_1d_close": macro_state.get("btc_close"),
                "btc_1d_ema100": macro_state.get("ema100"),
                "btc_1d_cache_status": macro_state.get("btc_1d_cache_status", "UNKNOWN"),
            }
            mr_enabled = StrategyPolicy.is_mr_enabled(entry_profile.signal_exchange)
            if mr_enabled and candles_1h:
                is_shock_now, _, _ = StrategyPolicy.is_macro_shock_active(self.exchange_scope)
                mr_sig = mean_reversion_signal_1h(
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
                    mr_enforce = StrategyPolicy.is_mr_enforcement_enabled(entry_profile.signal_exchange)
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
                        and open_mr_count < StrategyPolicy.MR_MAX_OPEN_POSITIONS
                    ):
                        mr_alloc = min(dyn_max_pos_pct, StrategyPolicy.MR_MAX_ALLOC_PCT)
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

            if StrategyPolicy.MACRO_REGIME_BEAR_BLOCK_SWING:
                audit_decision(
                    market,
                    "BLOCKED",
                    "MACRO_BEAR_SWING_BLOCK",
                    [f"거시 하락 레짐 추세 스윙 차단: {macro_reason}"],
                    macro_audit,
                )
                return EntryGatingResult(should_continue=True)

        listing_maturity = classify_listing_maturity(
            candles_4h, candles_1h, candles_5m, market_inputs.four_hour_history_status,
        )
        if should_block_for_minimum_candles(
            entry_profile.require_minimum_candles,
            listing_maturity,
            candles_5m,
        ):
            logger.warning("[%s] 캔들 데이터 부족으로 진입 생략", market)
            return EntryGatingResult(should_continue=True)
        effective_candidate_type = candidate_type
        use_new_listing_path = False
        completed_candles_1h: list[dict[str, Any]] | None = None
        night_session_active = is_night_session()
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
            if not StrategyPolicy.is_new_listing_enabled(buy_profile.exchange_name):
                logger.warning("[%s] 신규상장 경로 비활성화로 신규 BUY 차단", market)
                return EntryGatingResult(should_continue=True)
            eligible, eligibility_reason = is_new_listing_eligible(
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
            completed_candles_5m = select_completed_candles(
                candles_5m,
                minimum_count=StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED,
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
            if not has_confirmed_swing_trend_candles(candles_4h):
                logger.warning("[%s] 4H 확정봉 데이터 부족 또는 조회 실패로 신규 BUY 차단", market)
                return EntryGatingResult(should_continue=True)
            completed_candles_5m = select_completed_candles(candles_5m, minimum_count=25)
            completed_candles_1h = select_completed_candles(candles_1h, minimum_count=20)
            if not completed_candles_5m or not completed_candles_1h:
                logger.warning("[%s] 5분/1시간 확정봉 데이터가 부족하거나 불일치하여 신규 매수 차단", market)
                return EntryGatingResult(should_continue=True)

            is_holding = coin_value >= min_order_krw and avg_buy_price > 0
            is_swing_candidate = (
                effective_candidate_type == "SWING"
                or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
            )
            if (
                StrategyPolicy.is_swing_only_mode(entry_profile.signal_exchange)
                and not is_swing_candidate
                and not is_holding
            ):
                logger.info("[%s] 스윙 전용 모드 활성화로 단타 신규 진입 차단 (candidate_type=%s)", market, effective_candidate_type)
                return EntryGatingResult(should_continue=True)
            if is_swing_candidate and not is_holding:
                is_swing_entry_ok, swing_entry_reason = evaluate_swing_entry_cached(
                    self._swing_entry_cycle_cache,
                    market,
                    candles_4h,
                    current_price,
                    evaluate_swing_trend_entry,
                    candles_1h=completed_candles_1h,
                )
                if not is_swing_entry_ok:
                    logger.info("[%s] %s", market, swing_entry_reason)
                    return EntryGatingResult(should_continue=True)

        local_entry = entry_signal(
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
        provider_block_hook = getattr(self.config, "new_buy_block_reason", None)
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

        is_swing_only_active = StrategyPolicy.is_swing_only_mode(entry_profile.signal_exchange)
        is_swing_candidate_pre = (
            effective_candidate_type == "SWING"
            or str(candidate_metadata.get("strategy_mode", "")).upper() == "SWING"
        )
        # 스윙 전용 모드 또는 스윙 후보는 단타 역매수(SHAKEOUT_SWEEP/RECOVERY_REBOUND)로 우회 진입하지 않는다.
        disable_scalp_bypass = is_swing_only_active or is_swing_candidate_pre

        if disable_scalp_bypass:
            recovery_entry = {"allow_buy": False, "reason": "스윙 전용/후보 경로에서 단타 반등 우회 비활성화"}
        else:
            recovery_entry = recovery_rebound_signal(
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
            and getattr(StrategyPolicy, "RECOVERY_REBOUND_LIVE_ENABLED", False)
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
            recovery_window_start = max(time.time() - 1800.0, cooldown_ts - 1800.0) if cooldown_ts > 0 else (time.time() - 1800.0)
            recovery_slot_available = not ctx.decision_db.has_recovery_entry_since(
                entry_profile.recovery_db_exchange, recovery_window_start,
            )
        # 개미털기 역매수(SHAKEOUT_SWEEP) 경로 평가
        is_sweep_enabled = (
            not disable_scalp_bypass
            and (
                StrategyPolicy.is_shakeout_sweep_enabled(entry_profile.signal_exchange)
                if hasattr(StrategyPolicy, "is_shakeout_sweep_enabled")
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
            shakeout_entry = entry_signal(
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
            and StrategyPolicy.RECOVERY_REBOUND_LIVE_ENABLED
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
            and current_price >= StrategyPolicy.MIN_ASSET_PRICE_KRW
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
        is_macro_shock, shock_until, shock_reason = StrategyPolicy.is_macro_shock_active(self.exchange_scope)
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
            StrategyPolicy.get_ai_direct_entry_min_alpha()
            if hasattr(StrategyPolicy, "get_ai_direct_entry_min_alpha")
            else 65
        )
        is_quality_promising = (local_alpha_score >= min_ai_alpha)

        allow_ai_direct = (
            StrategyPolicy.is_ai_direct_entry_enabled()
            if hasattr(StrategyPolicy, "is_ai_direct_entry_enabled")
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
                    and candidate_trade_value >= StrategyPolicy.MIN_TRADE_VALUE_RISK_OFF * 0.5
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
                "alloc_pct": dyn_max_pos_pct * StrategyPolicy.RECOVERY_REBOUND_ALLOC_RATIO,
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
                    unit=self.config.interval_minutes, count=60, market="KRW-BTC",
                )
            rs_info = calculate_relative_strength(completed_candles_5m, btc_candles_5m)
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
                    "max_beta": StrategyPolicy.get_portfolio_max_btc_beta(),
                }
            macro_event_context_entry = _load_external_macro_event_context(self.buy_profile.exchange_name)
            ai_started_at = time.monotonic()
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
            perf_slice = getattr(self, "_cycle_perf", None)
            if perf_slice is not None:
                perf_slice.add_ai(time.monotonic() - ai_started_at)
        elif use_shakeout_sweep:
            strategy = {
                "status": "ACTIVE", "action": "BUY",
                "entry_price": shakeout_entry.get("entry_price", current_price),
                "target_price": shakeout_entry.get("target_price", current_price * 1.04),
                "stop_loss": shakeout_entry.get("stop_loss", current_price * 0.985),
                "alloc_pct": dyn_max_pos_pct * StrategyPolicy.SHAKEOUT_SWEEP_ALLOC_RATIO,
                "reason": f"[개미털기 스윕 역매수] {shakeout_entry.get('reason', '')}",
            }
        elif use_momentum_breakout:
            strategy = {
                "status": "ACTIVE", "action": "BUY",
                "entry_price": local_entry.get("entry_price", current_price),
                "target_price": local_entry.get("target_price", current_price * 1.03),
                "stop_loss": local_entry.get("stop_loss", current_price * 0.98),
                "alloc_pct": dyn_max_pos_pct * (
                    StrategyPolicy.get_momentum_breakout_alloc_ratio()
                    if hasattr(StrategyPolicy, "get_momentum_breakout_alloc_ratio")
                    else StrategyPolicy.MOMENTUM_BREAKOUT_ALLOC_RATIO
                ),
                "reason": f"[확정봉 모멘텀 돌파 진입] {local_entry.get('reason', '')}",
            }
        elif (
            (StrategyPolicy.is_local_autonomous_buy_enabled() if hasattr(StrategyPolicy, "is_local_autonomous_buy_enabled") else True)
            and selected_entry.get("allow_buy", False)
            and base_safety_passed
            and not is_holding
            and local_alpha_score >= (StrategyPolicy.get_local_autonomous_buy_min_alpha() if hasattr(StrategyPolicy, "get_local_autonomous_buy_min_alpha") else 60)
            and is_macro_valid
            and is_candle_valid
            and is_1h_trend_valid
        ):
            auto_alloc_ratio = (
                StrategyPolicy.get_local_autonomous_buy_alloc_ratio()
                if hasattr(StrategyPolicy, "get_local_autonomous_buy_alloc_ratio")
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
        # 상투/과열 차단 (%B 상한: 스윙은 SWING_MAX_PCT_B, 돌파/RS 주도주는 0.90, 일반 단타는 레짐별 상한)
        sel_pct_b = float(selected_entry.get("pct_b", 0.5))
        cand_rs = float(candidate_metadata.get("relative_strength", 0.0) or getattr(market_inputs, "relative_strength", 0.0) or 0.0)
        is_breakout_mode = (
            effective_candidate_type == "MOMENTUM_BREAKOUT"
            or str(candidate_metadata.get("candidate_type", "")).upper() == "MOMENTUM_BREAKOUT"
        )
        is_rs_lead_coin = is_rs_leader(cand_rs, btc_regime) or bool(selected_entry.get("is_rs_leader", False))
        if is_swing_candidate:
            pct_b_cap = StrategyPolicy.SWING_MAX_PCT_B
        elif is_breakout_mode or is_rs_lead_coin:
            pct_b_cap = 0.90
        elif btc_regime == "RISK_OFF":
            pct_b_cap = StrategyPolicy.PCT_B_MAX_RISK_OFF
        else:
            pct_b_cap = StrategyPolicy.PCT_B_MAX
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
            StrategyPolicy.get_min_orderbook_ratio(btc_regime)
            if hasattr(StrategyPolicy, "get_min_orderbook_ratio")
            else (getattr(StrategyPolicy, "RISK_OFF_MIN_ORDERBOOK_RATIO", 1.00) if btc_regime == "RISK_OFF" else 0.95)
        )
        if ob_ratio < min_ob_ratio:
            orderbook_ok = False
            risk_off_guard_reason = f"{btc_regime} 호가 잔량비 미달({ob_ratio:.2f} < {min_ob_ratio:.2f}) 매수 차단"

        if btc_regime == "RISK_OFF":
            cand_alpha = max(ai_alpha, local_alpha_score, int(selected_entry.get("alpha_score", 0) or 0))
            if is_swing_candidate:
                # 스윙 후보는 단타용 5m 반등·MACD·72점 허들 대신 스윙 전용 RISK_OFF 기준(60점, RS +1.5%)을 적용한다.
                min_swing_ro_alpha = StrategyPolicy.SWING_MIN_ALPHA_SCORE_RISK_OFF
                min_swing_ro_rs_ratio = StrategyPolicy.SWING_RISK_OFF_MIN_RS_PCT / 100.0
                if cand_alpha < min_swing_ro_alpha:
                    risk_off_alpha_ok = False
                    risk_off_guard_reason = f"RISK_OFF 스윙 알파 점수 미달({cand_alpha}점 < {min_swing_ro_alpha}점) 매수 차단"
                elif cand_rs < min_swing_ro_rs_ratio:
                    risk_off_alpha_ok = False
                    risk_off_guard_reason = (
                        f"RISK_OFF 스윙 상대강도 미달(RS {cand_rs * 100.0:+.2f}% < +{StrategyPolicy.SWING_RISK_OFF_MIN_RS_PCT:.1f}%) 매수 차단"
                    )
            else:
                rebound_val = entry_indicators.get("rebound_confirmed", selected_entry.get("rebound_confirmed", True))
                if not rebound_val:
                    rebound_ok = False
                    risk_off_guard_reason = "RISK_OFF 약세장 반등 미확정(rebound_confirmed=False) 매수 차단"

                min_risk_off_alpha = getattr(StrategyPolicy, "ALPHA_BUY_THRESHOLD_RISK_OFF", 72)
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
            swing_entry_passed, swing_fail_reason = evaluate_swing_entry_cached(
                self._swing_entry_cycle_cache,
                market,
                candles_4h,
                current_price,
                evaluate_swing_trend_entry,
                candles_1h=completed_candles_1h,
            )

        if action == "BUY" and not selected_entry.get("allow_buy", False):
            # AI Direct Entry: 로컬 하드게이트는 관망이지만 기본 안전망을 통과하고 AI가 심층 분석으로 BUY를 승인한 경우
            # 승률 저조(20~30%) 방지를 위해 ENABLE_AI_DIRECT_ENTRY 기본 비활성화 정책을 준수한다.
            allow_ai_direct = (
                StrategyPolicy.is_ai_direct_entry_enabled()
                if hasattr(StrategyPolicy, "is_ai_direct_entry_enabled")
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
                and is_ai_direct_entry_eligible(ai_alpha, btc_regime, is_night_session(), change_rate_24h=market_change_rate)
            ):
                logger.info(
                    f"✨ [{market}] AI 단독 자율 승인 진입 (로컬 룰 관망 ➜ AI 적극 승인, 알파스코어: {ai_alpha}점, 레짐: {btc_regime}, %B: {sel_pct_b:.2f}, 24h변동: {market_change_rate*100.0:+.2f}%)"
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
                        StrategyPolicy.STOP_LOSS_PCT_SIDEWAYS
                        if btc_regime in ("NORMAL", "SIDEWAYS")
                        else StrategyPolicy.STOP_LOSS_PCT
                    )
                    cap_stop = round(current_price * (1.0 - max_allowed_sl_pct), 4 if current_price < 1.0 else 2)
                    if stop_loss < cap_stop:
                        stop_loss = cap_stop
            else:
                action = "HOLD"
                if not allow_ai_direct and is_ai_buy_signal:
                    reason = f"로컬 퀀트 관망 종목 AI 단독 매수 차단(안전 정책): {selected_entry.get('reason', '')} | {reason}"
                elif market_change_rate > StrategyPolicy.AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT and is_ai_buy_signal:
                    reason = f"AI 단독 매수 고점 과열 차단(당일 {market_change_rate*100.0:+.1f}% > +8.0%): 상투 추격 방지 | {reason}"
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
                sideways_sl = round(current_price * (1.0 - StrategyPolicy.STOP_LOSS_PCT_SIDEWAYS), 4 if current_price < 1.0 else 2)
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
                required_alpha = get_momentum_extended_alpha_threshold(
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
                stop_loss = calculate_position_stop(avg_buy_price, is_swing, is_listing, btc_regime == "BULL_TREND")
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
                        be_pct = StrategyPolicy.get_breakeven_stop_pct(is_swing_m, is_major_market(market), tp_stage=tp_stage)
                else:
                    be_pct = StrategyPolicy.get_breakeven_stop_pct(is_swing_m, is_major_market(market), tp_stage=tp_stage)
                stop_loss = max(stop_loss, avg_buy_price * (1.0 + be_pct))
            if is_swing:
                if isinstance(held_swing_prof, dict) and float(held_swing_prof.get("tp1_pct", 0.0) or 0.0) > 0:
                    tp1_pct = float(held_swing_prof["tp1_pct"])
                else:
                    tp1_pct = (
                        StrategyPolicy.SWING_MAJOR_PARTIAL_TP_1_PCT
                        if is_major_market(market)
                        else StrategyPolicy.SWING_PARTIAL_TP_1_PCT
                    )
            else:
                tp1_pct = getattr(StrategyPolicy, "PROFIT_TARGET_PCT", StrategyPolicy.PARTIAL_TP_1_PCT)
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

        if btc_regime == "RISK_OFF" and StrategyPolicy.RISK_OFF_ALLOC_RATIO < 1.0 and action == "BUY":
            alloc_ratio = StrategyPolicy.RISK_OFF_ALLOC_RATIO
            if alpha_val >= 80 or bool(selected_entry.get("is_rs_leader", False)):
                alloc_ratio = min(0.8, alloc_ratio * 1.3)
            alloc_pct = alloc_pct * alloc_ratio
            reason = f"[BTC 약세 레짐 비중 {int(alloc_ratio * 100)}% 적용 & 알파 {alpha_val}점 엄선] {reason}"

        if is_extreme_fear and action == "BUY":
            alloc_pct = min(alloc_pct, 0.4)

        if is_ai_direct_adopted and action == "BUY":
            ai_alloc_ratio = getattr(StrategyPolicy, "AI_DIRECT_ENTRY_ALLOC_RATIO", 0.50)
            alloc_pct = min(alloc_pct, dyn_max_pos_pct * ai_alloc_ratio)

        if use_new_listing_path and not is_holding:
            if momentum_phase == "EXTENDED":
                action = "HOLD"
                reason = f"신규상장 확장 후반 추격 차단(단계={momentum_phase}) | {reason}"
            elif action == "BUY" and not is_ai_buy_signal:
                action = "HOLD"
                reason = f"신규상장 경로는 AI BUY 확인 필수 | {reason}"
            elif action == "BUY" and not StrategyPolicy.is_new_listing_enforcement_enabled(buy_profile.exchange_name):
                action = "HOLD"
                reason = f"신규상장 관찰 모드(NEW_LISTING_ENFORCEMENT=false) | {reason}"
            elif action == "BUY" and not market_inputs.momentum_entry_slot_available:
                action = "HOLD"
                reason = f"동일 5분 사이클 신규상장/모멘텀 신규 주문 1건 제한 | {reason}"

        if effective_candidate_type == "MOMENTUM_BREAKOUT" and action == "BUY":
            if momentum_phase == "EXTENDED":
                momentum_alloc_ratio = (
                    StrategyPolicy.get_momentum_extended_alloc_ratio()
                    if hasattr(StrategyPolicy, "get_momentum_extended_alloc_ratio")
                    else StrategyPolicy.MOMENTUM_EXTENDED_ALLOC_RATIO
                )
            else:
                momentum_alloc_ratio = (
                    StrategyPolicy.get_momentum_breakout_alloc_ratio()
                    if hasattr(StrategyPolicy, "get_momentum_breakout_alloc_ratio")
                    else StrategyPolicy.MOMENTUM_BREAKOUT_ALLOC_RATIO
                )
            alloc_pct = min(alloc_pct, dyn_max_pos_pct * momentum_alloc_ratio)
            allocation_label = "확장 후반 제한 추격" if momentum_phase == "EXTENDED" else "모멘텀 돌파"
            reason = f"[⚡{allocation_label}] {reason}"
        elif (effective_candidate_type == "SHAKEOUT_SWEEP" or use_shakeout_sweep) and action == "BUY":
            alloc_pct = min(alloc_pct, dyn_max_pos_pct * StrategyPolicy.SHAKEOUT_SWEEP_ALLOC_RATIO)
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
            target_price = entry_price * (1.0 + StrategyPolicy.NEW_LISTING_TARGET_PCT)
            stop_loss = entry_price * (1.0 - StrategyPolicy.NEW_LISTING_STOP_LOSS_PCT)
            alloc_pct = min(alloc_pct, dyn_max_pos_pct * StrategyPolicy.NEW_LISTING_ALLOC_RATIO)
            reason = f"[🆕신규상장 단타 소액(목표 +{StrategyPolicy.NEW_LISTING_TARGET_PCT * 100:.1f}%, 손절 -{StrategyPolicy.NEW_LISTING_STOP_LOSS_PCT * 100:.1f}%)] {reason}"

        if (effective_candidate_type == "SWING" or candidate_metadata.get("strategy_mode") == "SWING") and action == "BUY":
            swing_ok, swing_reason = evaluate_swing_entry_cached(
                self._swing_entry_cycle_cache,
                market,
                candles_4h,
                current_price,
                evaluate_swing_trend_entry,
                candles_1h=completed_candles_1h,
            )
            if not swing_ok:
                action = "HOLD"
                reason = f"스윙 전략 4H 추세 미달 최종 차단: {swing_reason} | {reason}"
                alloc_pct = 0.0
            else:
                swing_plan = calculate_swing_dynamic_exit_plan(
                    entry_price=entry_price,
                    candles_4h=candles_4h,
                    market=market,
                    enabled=StrategyPolicy.is_swing_dynamic_risk_enabled(entry_profile.signal_exchange),
                )
                stop_dist_pct = float(swing_plan["stop_dist_pct"])
                swing_target_pct = float(swing_plan["tp2_pct"])
                target_price = entry_price * (1.0 + swing_target_pct)
                stop_loss = entry_price * (1.0 - stop_dist_pct)
                # 스윙 단일 종목 상한(메이저 35% / 알트 30%)을 사용해 100만 원↑ 20% 강제 절삭 충돌을 제거한다.
                swing_single_cap = (
                    StrategyPolicy.SWING_MAJOR_MAX_SINGLE_POS_PCT
                    if is_major_market(market)
                    else StrategyPolicy.SWING_ALT_MAX_SINGLE_POS_PCT
                )
                alloc_pct = min(max(dyn_max_pos_pct, swing_single_cap), StrategyPolicy.SWING_ALLOC_RATIO)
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
            and StrategyPolicy.is_swing_adaptive_session_filter_enabled(entry_profile.signal_exchange)
        )
        if action == "BUY" and is_night_session() and not swing_adaptive_on:
            alloc_pct = alloc_pct * StrategyPolicy.NIGHT_SESSION_ALLOC_RATIO
            reason = f"[🌙심야 세션 비중 {int(StrategyPolicy.NIGHT_SESSION_ALLOC_RATIO * 100)}% 적용] {reason}"
        elif action == "BUY" and swing_adaptive_on and is_us_volatility_session():
            fb_style = str(
                (selected_entry.get("factor_breakdown") or {}).get("swing_entry_style", "PULLBACK_SUPPORT")
            )
            if fb_style == "BREAKOUT_CHASE":
                alloc_pct = alloc_pct * StrategyPolicy.SWING_US_SESSION_CHASE_ALLOC_RATIO
                reason = f"[🇺🇸미국장 추격 비중 {int(StrategyPolicy.SWING_US_SESSION_CHASE_ALLOC_RATIO * 100)}% 적용] {reason}"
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
        # 연구용 병행 평가에서 사후 재현·후보 분류를 할 수 있도록 공개 시장 특징과 판단 상태만 추가한다.
        # 잔고, 계좌/주문 식별자, API 키, 원본 운영 로그, 거래 메모리는 절대 포함하지 않는다.
        try:
            def _extract_public_candles(candles: list[dict[str, Any]] | None, limit: int) -> list[dict[str, Any]]:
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
            logger.debug("[%s] 병행 평가 감사 메타데이터 생성 생략: %s", market, audit_meta_exc)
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
            derived_agg = getattr(self, "_cycle_derived_agg", None)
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
                    decision_ts=time.time(),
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

    def process_cycle_stop_loss(self, market_inputs: MarketStopLossInputs) -> bool:
        """5분 사이클 손절 검사. True면 마켓 루프 continue."""
        buy_profile = self.buy_profile
        if not buy_profile.enable_cycle_stop_loss:
            return False

        ctx = self.context
        logger = ctx.logger
        min_order_krw = self.config.min_order_krw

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

    def process_buy_execution(self, market_inputs: MarketBuyInputs) -> bool:
        """신규 매수 실행. True면 마켓 루프 continue(차단 또는 완료 후 다음 종목)."""
        ctx = self.context
        buy_profile = self.buy_profile
        logger = ctx.logger
        min_order_krw = self.config.min_order_krw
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
        is_breakout_or_listing = (cand_type in ("MOMENTUM_BREAKOUT", "NEW_LISTING")) or (eff_cand_type in ("MOMENTUM_BREAKOUT", "NEW_LISTING"))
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
        planned_entry_cap = calculate_planned_entry_price_cap(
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
                    if spread_ratio <= 0.0050 and best_ask <= current_price * 1.005 and 0 < planned_entry_cap and best_ask <= planned_entry_cap:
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
            risk_based_budget = calculate_risk_position_size(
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
            calculated_size = calculate_risk_position_size(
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
        estimated_rr = estimate_cost_adjusted_reward_risk(
            order_price, market_inputs.target_price, stop_loss, 0.0005, StrategyPolicy.SLIPPAGE_RATE
        )
        if estimated_rr is not None:
            logger.info("[%s] 계획가 %.8f 주문가 %.8f 비용 가정 손익비 %.3f (편도 수수료 0.05%%, 청산 슬리피지 %.2f%%; 관측)",
                        market, entry_price, order_price, estimated_rr, StrategyPolicy.SLIPPAGE_RATE * 100)
        else:
            logger.info("[%s] 목표가·손절가 또는 비용 가정이 유효하지 않아 비용 가정 손익비를 산출하지 못했습니다.", market)

        if trade_budget <= 0:
            logger.info(
                f"[{korean_name} / {market}] 리스크 기반 포지션 사이징 한도 미달(0원) ➜ 신규 매수 차단"
            )
            audit_decision(market, "BLOCKED", "RISK_SIZING_ZERO", ["리스크 기반 포지션 사이징 한도 미달(최소 주문금액 미만)"], {})
            return True

        # 알트코인 포지션 사이징 균등화 (10% ~ 15% 균등 분할 & 심야 10% 캡)
        # 특정 종목 몰빵 및 극소액 푼돈 진입 쏠림을 원천 차단
        is_major = is_major_market(market)
        is_swing = (strategy_mode == "SWING")
        if is_swing and getattr(market_inputs, "candles_4h", None):
            buy_candles_1h = getattr(market_inputs, "candles_1h", None) or None
            swing_entry_ok, swing_fail_reason = evaluate_swing_entry_cached(
                self._swing_entry_cycle_cache,
                market,
                market_inputs.candles_4h,
                current_price,
                evaluate_swing_trend_entry,
                candles_1h=buy_candles_1h,
            )
            if not swing_entry_ok:
                logger.warning("[%s] 스윙 주문 실행 직전 4H 추세 미달 fail-closed 차단: %s", market, swing_fail_reason)
                audit_decision(market, "BLOCKED", "SWING_TREND_ENTRY_FAILED", [swing_fail_reason], {})
                return True

        if not is_major and current_total_equity > 0:
            is_risk_off = (getattr(market_inputs, "btc_regime", "") == "RISK_OFF")
            if is_risk_off:
                # 약세장 RISK_OFF 시: 알트코인(단타/스윙 포함) 비중 및 40만 원 상한 일관 적용
                max_alt_alloc = (
                    StrategyPolicy.get_risk_off_max_alt_alloc_pct()
                    if hasattr(StrategyPolicy, "get_risk_off_max_alt_alloc_pct")
                    else getattr(StrategyPolicy, "RISK_OFF_MAX_ALT_ALLOC_PCT", 0.12)
                )
                max_alt_budget = min(
                    current_total_equity * max_alt_alloc,
                    (
                        StrategyPolicy.get_risk_off_max_alt_budget_krw()
                        if hasattr(StrategyPolicy, "get_risk_off_max_alt_budget_krw")
                        else getattr(StrategyPolicy, "RISK_OFF_MAX_ALT_BUDGET_KRW", 200000.0)
                    ),
                )
            elif not is_swing:
                max_alt_alloc = (
                    getattr(StrategyPolicy, "NIGHT_SESSION_MAX_ALLOC_PCT", 0.10)
                    if is_night_session()
                    else getattr(StrategyPolicy, "MAX_ALT_ALLOC_PCT", 0.15)
                )
                max_alt_budget = current_total_equity * max_alt_alloc
            else:
                swing_adaptive_on = StrategyPolicy.is_swing_adaptive_session_filter_enabled(buy_profile.exchange_name)
                if swing_adaptive_on:
                    max_alt_alloc = StrategyPolicy.SWING_ALT_MAX_SINGLE_POS_PCT
                else:
                    max_alt_alloc = (
                        getattr(StrategyPolicy, "NIGHT_SESSION_MAX_ALLOC_PCT", 0.20)
                        if is_night_session()
                        else getattr(StrategyPolicy, "SWING_ALLOC_RATIO", 0.50)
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
                    f"상한: {max_alt_alloc*100:.0f}%, 최대 {int(max_alt_budget):,d}원)"
                )
            trade_budget = clamped_budget

        # 최소 주문금액을 맞추려고 리스크 기반 예산을 다시 늘리지 않는다.

        # 동적 슬롯 총 투자 비중(Total Exposure) 상한 사전 헤드룸 클램핑
        # (체결 직전 리스크 가드에서 총 비중 초과로 전면 차단되는 현상 방지)
        if current_total_equity > 0 and hasattr(ctx, "risk_guard") and getattr(ctx.risk_guard, "dynamic_slots_enabled", False):
            regime = getattr(market_inputs, "btc_regime", "NORMAL")
            guard_max_exp = getattr(ctx.risk_guard, "max_total_exposure_pct", 0.90)
            regime_max_exp = StrategyPolicy.get_regime_max_exposure(regime, guard_max_exp)
            effective_max_exp = min(guard_max_exp, regime_max_exp)
            max_headroom_order = max(0.0, krw_available - current_total_equity * (1.0 - effective_max_exp))
            if max_headroom_order < trade_budget:
                logger.info(
                    f"🛡️ [{market}] 레짐({regime}) 총 투자 비중 상한({effective_max_exp*100:.0f}%) 가용 헤드룸 클램핑: "
                    f"기존 {int(trade_budget):,d}원 ➜ 가용 {int(max_headroom_order):,d}원"
                )
                trade_budget = max_headroom_order

        # 시장 폭 BTC 독주(BTC_DOMINANCE) 구간에서는 알트 비중을 절제한다.
        breadth_info = getattr(market_inputs, "market_breadth", None)
        if (
            not is_major
            and isinstance(breadth_info, dict)
            and StrategyPolicy.is_market_breadth_enabled(buy_profile.exchange_name)
        ):
            b_mult = float(breadth_info.get("alt_alloc_multiplier", 1.0) or 1.0)
            if 0.0 < b_mult < 1.0 and str(breadth_info.get("breadth_regime", "")) == "BTC_DOMINANCE":
                scaled_budget = trade_budget * b_mult
                logger.info(
                    "🌐 [%s] 시장 폭 BTC 독주(BTC_DOMINANCE) 알트 비중 %.0f%% 조정: %s원 ➜ %s원",
                    market, b_mult * 100.0, f"{int(trade_budget):,d}", f"{int(scaled_budget):,d}",
                )
                trade_budget = scaled_budget

        # 포트폴리오 72H 유효 BTC 베타 상한 캡 (동시 피격·상관 손실 통제)
        beta_state = getattr(market_inputs, "portfolio_beta_state", None)
        if (
            current_total_equity > 0
            and isinstance(beta_state, dict)
            and StrategyPolicy.is_portfolio_beta_cap_enabled(buy_profile.exchange_name)
        ):
            headroom_beta = float(beta_state.get("headroom", StrategyPolicy.get_portfolio_max_btc_beta()))
            max_beta = float(beta_state.get("max_beta", StrategyPolicy.get_portfolio_max_btc_beta()))
            eff_beta = float(beta_state.get("effective_beta", 0.0) or 0.0)
            cand_beta = calculate_btc_beta_72h(
                getattr(market_inputs, "candles_4h", None),
                getattr(market_inputs, "btc_candles_4h", None),
                market=market,
            )
            max_budget_by_beta = current_total_equity * (headroom_beta / cand_beta) if cand_beta > 0 else trade_budget
            if max_budget_by_beta < safe_order_krw or (max_budget_by_beta * 0.995) < min_order_krw:
                logger.warning(
                    "🛡️ [%s] 포트폴리오 72H BTC 베타 상한 도달 차단 (현재 %.2fx / 상한 %.2fx, 후보 β=%.2f)",
                    market, eff_beta, max_beta, cand_beta,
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
                    market, eff_beta, max_beta, cand_beta, f"{int(trade_budget):,d}", f"{int(max_budget_by_beta):,d}",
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

        impact_ok, impact_reason, impact_details = evaluate_buy_orderbook_impact(
            orderbook=market_inputs.orderbook,
            order_krw=trade_budget,
            reference_price=current_price,
        )
        if not impact_ok:
            if self.config.orderbook_slippage_enforcement:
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
        position_id = f"{buy_profile.exchange_name}:{market}:{int(time.time() * 1000)}"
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

        # 업비트 전용 텔레메트리로부터 일일 쿼터 가드 상태 및 24시간 페이싱 예산을 도출한다.
        from gemini_telemetry import GeminiTelemetry
        quota_budget = GeminiTelemetry.get_daily_quota_budget()
        pacing_budget = GeminiTelemetry.get_pacing_budget() if hasattr(GeminiTelemetry, "get_pacing_budget") else {}

        if quota_budget.get("is_critical"):
            max_ai_candidates = 0
            logger.info("🛑 [AI 쿼터 가드] 일일 호출 임계선(90%) 도달 ➜ 신규 매수 AI 분석 차단 (100% 로컬 퀀트 엔진 가동)")
        elif quota_budget.get("is_tight"):
            max_ai_candidates = 1
            logger.info("⚠️ [AI 쿼터 가드] 일일 호출 주의선(70%) 도달 ➜ 사이클당 AI 심층 분석 상위 1개 종목으로 압축")
        else:
            default_max_ai = int(os.getenv("MAX_AI_CANDIDATES_PER_CYCLE", os.getenv("MAX_AI_CALLS_PER_CYCLE", "3")))
            # 유망 종목의 적극적 AI 검토를 위해 기본 3개 및 최대 4개까지 환경변수 허용
            max_ai_candidates = max(1, min(4, default_max_ai))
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
        krw_available_val = float(getattr(prefix, "krw_available", float("inf")) or 0.0)
        is_insufficient_cash = krw_available_val < StrategyPolicy.MIN_ORDER_KRW
        if is_bot_paused or is_kill_switch or is_btc_crashing or not is_entry_ready or is_insufficient_cash:
            ai_budget_remaining = 0
            if is_insufficient_cash and len(held_markets) == 0:
                logger.info(
                    "💤 [가용 예수금 Standby 가드] 가용 원화(%.0f원) < 최소 주문(%.0f원) ➜ 신규 매수 AI 분석 생략 및 Standby 유지",
                    krw_available_val,
                    StrategyPolicy.MIN_ORDER_KRW,
                )
        else:
            ai_budget_remaining = max_ai_candidates

        # [AI 분석 우선순위 큐 정렬]
        # 단순 스크리너 순위로 AI 예산이 조기 소진되는 현상을 방지하기 위해,
        # 로컬 퀀트 알파 점수 및 매수 적격성(allow_buy)이 우수한 종목이 최우선으로 AI 심층 분석을 받도록 정렬한다.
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
            macro_state = getattr(self, "_macro_regime_state", None)
        snapshot_cache_hits = 0
        snapshot_cache_misses = 0
        priority_load_4h = True
        if ai_budget_remaining > 0 and len(target_markets) > 1:
            def _load_snapshot_for_priority(market: str):
                prefetched = prefix.prefetched_market_inputs.get(market)
                return ctx.orchestrator.load_priority_eval_snapshot(
                    exchange,
                    market,
                    interval_minutes,
                    prefetched,
                    candle_cache=candle_prefetch_cache,
                    load_4h=priority_load_4h,
                )

            def _eval_ai_priority(market: str) -> tuple[int, int, int]:
                if market in held_markets:
                    return (0, 0, target_markets.index(market))
                try:
                    snap = snapshot_cache.get(market)
                    if snap is None:
                        snap = _load_snapshot_for_priority(market)
                        snapshot_cache[market] = snap
                    c_meta = screened_candidate_metadata.get(market, {})
                    c_rs = float(c_meta.get("relative_strength", 0.0) or 0.0)
                    listing_maturity = snap.listing_maturity
                    if (
                    listing_maturity == "NEW_LISTING"
                        and StrategyPolicy.is_new_listing_enabled(profile.exchange_key)
                    ):
                        c_5m = select_completed_candles(
                            snap.candles_5m,
                            minimum_count=StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED,
                        )
                        if not c_5m:
                            return (9, 0, target_markets.index(market))
                        c_type = "NEW_LISTING"
                        c_1h = None
                    else:
                        c_5m = select_completed_candles(snap.candles_5m, minimum_count=25)
                        c_1h = select_completed_candles(snap.candles_1h, minimum_count=20)
                        if not c_5m or not c_1h:
                            return (9, 0, target_markets.index(market))
                        c_type = str(c_meta.get("candidate_type", "CONFIRMED")).upper()
                    l_entry = entry_signal(
                        candles=c_5m,
                        candles_1h=c_1h,
                        btc_regime=btc_regime,
                        orderbook=snap.orderbook,
                        market=market,
                        exchange=profile.decision_exchange,
                        entry_type=c_type,
                        is_night=is_night_session(),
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
            target_markets = sorted(target_markets, key=_eval_ai_priority)
            if target_markets != original_order:
                logger.info(
                    "📊 [AI 분석 우선순위 큐 정렬] 로컬 퀀트 알파/적격성 기반 재정렬 완료: %s",
                    target_markets,
                )

        # 보유 포지션 72H 유효 BTC 베타 상태 (사이클당 1회 산출, 캐시 재사용)
        raw_breadth = getattr(ctx.orchestrator, "last_market_breadth", None)
        cycle_market_breadth = dict(raw_breadth) if isinstance(raw_breadth, dict) and raw_breadth else None
        cycle_beta_state: dict[str, Any] | None = None
        if current_total_equity > 0 and StrategyPolicy.is_portfolio_beta_cap_enabled(profile.exchange_key):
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
            cycle_beta_state = calculate_portfolio_effective_btc_beta(
                held_valuations=held_valuations,
                total_equity=current_total_equity,
                candles_4h_map=held_4h_map,
                btc_candles_4h=btc_candles_4h,
            )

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
        scope = self.profile.exchange_key.lower()
        try:
            # 1. Groq 정기 시장 분석기 가동 (15분 주기) 및 즉시 웜업 요청
            mi_service = MarketIntelligenceService.get_instance(exchange_scope=scope)
            if mi_service.is_available():
                def _fetch_data():
                    ex = self.context.create_exchange_client()
                    c1h = ex.get_candles(unit=60, count=50, market="KRW-BTC")
                    c4h = ex.get_candles(unit=240, count=30, market="KRW-BTC") if hasattr(ex, "get_candles") else None
                    fng_idx = get_fear_and_greed_index()
                    macro_regime_state = None
                    orchestrator = getattr(self.context, "orchestrator", None)
                    if orchestrator is not None and hasattr(orchestrator, "classify_macro_trend_regime"):
                        try:
                            macro_regime_state = orchestrator.classify_macro_trend_regime(ex)
                        except Exception as macro_exc:
                            self.context.logger.debug("Groq용 BTC 1D 거시 레짐 조회 예외 (무시): %s", macro_exc)
                    return c1h, c4h, fng_idx, macro_regime_state

                interval_sec = float(os.getenv("GROQ_MARKET_UPDATE_INTERVAL_SEC", "900.0"))
                mi_service.start_periodic_updater(interval_sec=interval_sec, data_fetcher=_fetch_data)

                # 첫 사이클 대비 선제 비동기 갱신 트리거
                c1h, c4h, fng_idx, macro_regime_state = _fetch_data()
                mi_service.update_intelligence(
                    c1h,
                    c4h,
                    fng_idx,
                    background=True,
                    macro_regime_state=macro_regime_state,
                )
                self.context.logger.info(f"⚡ [{scope.upper()}] Groq 시장 분석 백그라운드 웜업 및 정기 스레드 가동")
        except Exception as exc:
            self.context.logger.debug("Groq 시장 분석 웜업 예외 (무시): %s", exc)

        analyzer = self.analyzer
        if analyzer is None or not hasattr(analyzer, "diagnose_macro_regime"):
            return
        try:
            exchange = self.context.create_exchange_client()
            candles_1h = exchange.get_candles(unit=60, count=50, market="KRW-BTC")
            fng = get_fear_and_greed_index()
            if candles_1h:
                analyzer.diagnose_macro_regime(
                    btc_candles_1h=candles_1h,
                    fng_index=fng,
                    background=True,
                )
                self.context.logger.info("🚀 [거시 레짐 선제 웜업] 백그라운드 AI 거시 진단 비동기 요청 완료")
        except Exception as exc:
            self.context.logger.debug("거시 레짐 선제 웜업 예외 (무시): %s", exc)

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
