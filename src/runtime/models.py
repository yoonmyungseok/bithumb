"""트레이딩 런타임 공용 프로필·설정·컨텍스트·입출력 DTO 모델.

`src/trading_runtime.py`에서 전역 상태·외부 I/O가 없는 순수 데이터 모델과
소액 KRW 표시 포맷터를 분리한 모듈이다. 기존 호출자 및 테스트 호환성을 위해
`trading_runtime` 모듈에서 동일 심볼을 그대로 re-export한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from exchange_adapter import ExchangeAdapter
    from gemini_analyzer import GeminiAnalyzer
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


__all__ = [
    "CyclePrefixResult",
    "EntryGatingResult",
    "ExchangeBuyProfile",
    "ExchangeCycleProfile",
    "ExchangeEntryProfile",
    "ExchangeExitProfile",
    "MarketBuyInputs",
    "MarketEntryInputs",
    "MarketExitInputs",
    "MarketStopLossInputs",
    "TradingRuntimeConfig",
    "TradingRuntimeContext",
    "format_krw_display",
]
