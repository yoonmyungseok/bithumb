"""
Upbit AI Pro Quant Trading Bot
- 업비트(Upbit) API 기반 5분 주기 AI 퀀트 자동매매 오케스트레이터
- REST API + 0.1초 실시간 WebSocket 스트리밍 + Google Gemini AI 분석
- data/upbit/* 및 logs/trading_upbit.log를 통한 완벽한 데이터/로그 물리적 격리
- KRW-HOLO 수동 매매 보호 종목 7중 차단망 적용
- 웹 대시보드 (기본 포트: 7980) 및 텔레그램 양방향 원격 제어
"""

import logging
import os
import sys
import time
from logging.handlers import TimedRotatingFileHandler
from typing import Any

from dotenv import load_dotenv

from ai_provider import AIProviderTelemetry
from bot_controller import BotController
from exchange_adapter import ExchangeAdapter, UpbitAdapter
from gemini_telemetry import GeminiTelemetry
from market_screener import MarketScreener
from order_safety import (
    get_dynamic_portfolio_tiers,
    write_json_atomically,
)
from paper_broker import PaperBroker
from realtime_engine import RealtimeRiskEngine
from risk_manager import (
    StrategyCacheManager,
    calculate_total_equity,
    get_held_markets,
    get_kst_now_str,
)
from runtime_config import (
    get_exchange_env_setting,
    load_runtime_risk_settings,
    normalize_trading_mode,
)
from strategy_engine import StrategyPolicy
from trading_bot_bootstrap import (
    ExchangeBootstrapProfile,
    TradingBootstrapContext,
    TradingBotBootstrap,
    create_exchange_screener_shared,
    execute_daily_morning_report_shared,
)
from trading_orchestrator import TradingOrchestrator
from trading_runtime import (
    ExchangeBuyProfile,
    ExchangeCycleProfile,
    ExchangeEntryProfile,
    ExchangeExitProfile,
    TradingCycleEngine,
    TradingRuntimeConfig,
    TradingRuntimeContext,
)
from upbit_ai import (
    build_upbit_analyzer,
    get_upbit_ai_entry_block_reason,
    retry_upbit_gemini_entry_safety,
)
from upbit_api import UpbitAPI, get_upbit_excluded_markets
from upbit_private_websocket import UpbitPrivateWebSocketClient
from upbit_websocket import UpbitWebSocketClient

# 윈도우 cp949 인코딩 에러 방지 (이모지 및 한글 UTF-8 표준화)
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        pass

# 1. 로깅 환경 설정 (logs/trading_upbit.log)
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "trading_upbit.log")

file_handler = TimedRotatingFileHandler(
    LOG_FILE, when="midnight", interval=1, backupCount=30, encoding="utf-8"
)
file_handler.suffix = "%Y-%m-%d"
formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
file_handler.setFormatter(formatter)

handlers = [file_handler]
if sys.stderr is not None:
    console_handler = logging.StreamHandler(sys.stderr)
    # 포그라운드 콘솔은 운영 중 확인이 필요한 경고 이상만 출력한다.
    console_handler.setLevel(logging.WARNING)
    console_handler.setFormatter(formatter)
    handlers.append(console_handler)

logging.basicConfig(level=logging.INFO, handlers=handlers)
logger = logging.getLogger(__name__)

# 2. 환경 변수 계층 로드 (공통 .env -> 업비트 .env.upbit)
COMMON_ENV_FILE = os.path.join(PROJECT_ROOT, ".env")
UPBIT_ENV_FILE = os.path.join(PROJECT_ROOT, ".env.upbit")
if os.path.exists(COMMON_ENV_FILE):
    load_dotenv(COMMON_ENV_FILE, override=True)
if os.path.exists(UPBIT_ENV_FILE):
    load_dotenv(UPBIT_ENV_FILE, override=True)
elif not os.path.exists(COMMON_ENV_FILE):
    load_dotenv(override=True)

UPBIT_ACCESS_KEY = os.getenv("UPBIT_ACCESS_KEY", "").strip()
UPBIT_SECRET_KEY = os.getenv("UPBIT_SECRET_KEY", "").strip()
UPBIT_API_BASE_URL = os.getenv("UPBIT_API_BASE_URL", "https://api.upbit.com/v1").strip()
UPBIT_WEBSOCKET_URL = os.getenv("UPBIT_WEBSOCKET_URL", "wss://api.upbit.com/websocket/v1").strip()
UPBIT_PRIVATE_WEBSOCKET_URL = os.getenv("UPBIT_PRIVATE_WEBSOCKET_URL", "wss://api.upbit.com/websocket/v1/private").strip()

# 수동 격리 종목 설정 (KRW-HOLO 강제 포함)
UPBIT_EXCLUDED_MARKETS = os.getenv("UPBIT_EXCLUDED_MARKETS", "KRW-HOLO,HOLO").strip()
os.environ["UPBIT_EXCLUDED_MARKETS"] = UPBIT_EXCLUDED_MARKETS

# 업비트 전용 텔레그램·웹포트 설정 (공용 키/포트 폴백 금지)
TELEGRAM_BOT_TOKEN = os.getenv("UPBIT_TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("UPBIT_TELEGRAM_CHAT_ID", "").strip()

WEB_PORT = int(os.getenv("UPBIT_WEB_PORT", "7980").strip() or "7980")

TOP_COUNT = int(os.getenv("TOP_COUNT", "3"))
MIN_TRADE_VALUE = float(os.getenv("MIN_TRADE_VALUE", "1000000000"))  # 최소 10억 원
MIN_CHANGE_RATE = float(os.getenv("MIN_CHANGE_RATE", "0.005"))        # 최소 +0.5%
MAX_CHANGE_RATE = float(os.getenv("MAX_CHANGE_RATE", "0.06"))        # 최대 +6.0%
# 업비트 확정봉 모멘텀 돌파 정책을 사용하되, 기존 환경 변수는 호환한다.
MOMENTUM_BREAKOUT_ENABLED = os.getenv("UPBIT_MOMENTUM_BREAKOUT_ENABLED", os.getenv("MOMENTUM_BREAKOUT_ENABLED", os.getenv("EARLY_BREAKOUT_ENABLED", "true"))).strip().lower() in {"1", "true", "yes", "on"}
MOMENTUM_BREAKOUT_MIN_CHANGE_RATE = float(os.getenv("UPBIT_MOMENTUM_BREAKOUT_MIN_CHANGE_RATE", os.getenv("MOMENTUM_BREAKOUT_MIN_CHANGE_RATE", os.getenv("EARLY_BREAKOUT_MIN_CHANGE_RATE", "0.003"))))
MOMENTUM_BREAKOUT_MAX_CANDIDATES = int(os.getenv("UPBIT_MOMENTUM_BREAKOUT_MAX_CANDIDATES", os.getenv("MOMENTUM_BREAKOUT_MAX_CANDIDATES", os.getenv("EARLY_BREAKOUT_MAX_CANDIDATES", "2"))))

INTERVAL_MINUTES = int(os.getenv("INTERVAL_MINUTES", "5"))
# 타 거래소와의 동시 퀀트 사이클 호출 분산을 위한 오프셋 (기본값: 0초, 독립 계정 운영 시 동시 즉시 가동)
CYCLE_OFFSET_SECONDS = int(os.getenv("UPBIT_CYCLE_OFFSET_SECONDS", os.getenv("CYCLE_OFFSET_SECONDS", "0")))
# 한 사이클 런타임 분석 종목 수 상한 (기본값은 None/0으로 제한 해제, 환경 변수로 양수 지정 시에만 제한)
_upbit_max_markets_raw = os.getenv("UPBIT_MAX_CYCLE_MARKETS", "0").strip()
UPBIT_MAX_CYCLE_MARKETS: int | None = (
    int(_upbit_max_markets_raw) if _upbit_max_markets_raw.isdigit() and int(_upbit_max_markets_raw) > 0 else None
)

_risk_settings = load_runtime_risk_settings()
BTC_CRASH_THRESHOLD_PCT = _risk_settings.btc_crash_threshold_pct
MAX_DAILY_LOSS_PCT = _risk_settings.max_daily_loss_pct
TRAILING_START_PCT = _risk_settings.trailing_start_pct
TRAILING_STOP_PCT = _risk_settings.trailing_stop_pct

MIN_ORDER_KRW = float(os.getenv("MIN_ORDER_KRW", "5000"))  # 업비트 KRW 마켓 최소 주문 금액
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
MAX_POSITION_PCT = float(os.getenv("MAX_POSITION_PCT", "0.35"))
MAX_TOTAL_EXPOSURE_PCT = float(os.getenv("MAX_TOTAL_EXPOSURE_PCT", "0.90"))
MAX_ORDER_KRW = float(os.getenv("MAX_ORDER_KRW", "20000000"))
# 업비트는 총 2개 중 스윙 1개와 단타 1개를 서로 침범하지 않게 예약한다.
MAX_SWING_POSITIONS = min(
    MAX_OPEN_POSITIONS,
    max(0, int(os.getenv("UPBIT_MAX_SWING_POSITIONS", os.getenv("MAX_SWING_POSITIONS", "1")))),
)
MAX_NEW_LISTING_POSITIONS = min(
    MAX_OPEN_POSITIONS,
    max(
        0,
        int(
            os.getenv(
                "UPBIT_MAX_NEW_LISTING_POSITIONS",
                os.getenv("MAX_NEW_LISTING_POSITIONS", str(StrategyPolicy.NEW_LISTING_MAX_OPEN_POSITIONS)),
            )
        ),
    ),
)
# 관찰 기간에는 차단 후보만 기록하고, 검증 후 환경 변수로 신규 매수 차단을 활성화한다.
ORDERBOOK_SLIPPAGE_ENFORCEMENT = os.getenv("ORDERBOOK_SLIPPAGE_ENFORCEMENT", "false").strip().lower() in {"1", "true", "yes", "on"}
TRADING_MODE = normalize_trading_mode(os.getenv("TRADING_MODE", "LIVE"))
PAPER_INITIAL_KRW = float(os.getenv("PAPER_INITIAL_KRW", "1000000"))
PAPER_FEE_RATE = float(get_exchange_env_setting("upbit", "PAPER_FEE_RATE", 0.0005, type_cast=float))

# 3. 데이터 저장 디렉토리 분리 (data/upbit/)
DATA_DIR = os.path.join(PROJECT_ROOT, "data", "upbit")
os.makedirs(DATA_DIR, exist_ok=True)
GeminiTelemetry.configure(data_dir=DATA_DIR)
# 업비트의 마지막 AI 분석 실패를 별도 파일로 보관해 모든 신규 진입 경로를 공통 차단한다.
AIProviderTelemetry.configure(data_dir=DATA_DIR, storage_filename="gemini_entry_safety.json")

# 봇 일시정지 상태 플래그
IS_BOT_PAUSED = False
LATEST_STRATEGIES: dict[str, dict[str, Any]] = {}


def get_is_bot_paused() -> bool:
    return IS_BOT_PAUSED


def set_is_bot_paused(val: bool) -> None:
    global IS_BOT_PAUSED
    IS_BOT_PAUSED = val


# 전역 인스턴스 초기화 (공통 안전 컴포넌트 팩토리 + 업비트 독립 데이터 디렉토리 적용)
from exchange_runtime_factory import build_core_safety_components

_core = build_core_safety_components(
    exchange_scope="upbit",
    data_dir=DATA_DIR,
    min_order_krw=MIN_ORDER_KRW,
    max_open_positions=MAX_OPEN_POSITIONS,
    max_position_pct=MAX_POSITION_PCT,
    max_total_exposure_pct=MAX_TOTAL_EXPOSURE_PCT,
    max_order_krw=MAX_ORDER_KRW,
    max_swing_positions=MAX_SWING_POSITIONS,
    max_new_listing_positions=MAX_NEW_LISTING_POSITIONS,
    trailing_start_pct=TRAILING_START_PCT,
    trailing_stop_pct=TRAILING_STOP_PCT,
    max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
    telegram_bot_token=TELEGRAM_BOT_TOKEN,
    telegram_chat_id=TELEGRAM_CHAT_ID,
    reentry_guard_kwargs={"data_dir": DATA_DIR},
)
chart_renderer = _core.chart_renderer
trade_memory = _core.trade_memory
order_journal = _core.order_journal
ack_reconcile_scheduler = _core.ack_reconcile_scheduler
order_executor = _core.order_executor
cooldown_manager = _core.cooldown_manager
risk_off_loss_reentry_guard = _core.risk_off_loss_reentry_guard
risk_guard = _core.risk_guard
trailing_tracker = _core.trailing_tracker
risk_manager = _core.risk_manager
decision_db = _core.decision_db
telegram = _core.telegram
fill_processor = _core.fill_processor

paper_broker: PaperBroker | None = None
cycle_orchestrator = TradingOrchestrator(logger)


def create_exchange_client() -> ExchangeAdapter:
    """업비트 거래소 클라이언트 생성 (PAPER 모드인 경우 모의투자 어댑터 반환)"""
    global paper_broker
    live_client = UpbitAPI(UPBIT_ACCESS_KEY, UPBIT_SECRET_KEY)

    if TRADING_MODE != "PAPER":
        return UpbitAdapter(
            live_client,
            data_dir=DATA_DIR,
            web_port=WEB_PORT,
            excluded_markets=frozenset(get_upbit_excluded_markets()),
        )
    if paper_broker is None:
        paper_broker = PaperBroker(
            live_client,
            PAPER_INITIAL_KRW,
            PAPER_FEE_RATE,
            data_dir=DATA_DIR,
        )
        logger.warning(f"🧪 [업비트 PAPER 모드] 가상 주문 모드로 구동되며 {DATA_DIR}/paper_account.json이 사용됩니다.")
    return UpbitAdapter(
        paper_broker,
        data_dir=DATA_DIR,
        web_port=WEB_PORT,
        excluded_markets=frozenset(get_upbit_excluded_markets()),
    )


# 실시간 리스크 엔진 및 봇 제어기 초기화
realtime_engine = RealtimeRiskEngine(
    exchange_factory=create_exchange_client,
    order_executor=order_executor,
    order_journal=order_journal,
    risk_manager=risk_manager,
    cooldown_manager=cooldown_manager,
    trade_memory=trade_memory,
    trailing_tracker=trailing_tracker,
    telegram=telegram,
    min_order_krw=MIN_ORDER_KRW,
    latest_strategies=LATEST_STRATEGIES,
    fill_processor=fill_processor,
)

bot_controller = BotController(
    exchange_factory=create_exchange_client,
    order_executor=order_executor,
    order_journal=order_journal,
    risk_manager=risk_manager,
    trailing_tracker=trailing_tracker,
    trade_memory=trade_memory,
    telegram=telegram,
    get_is_paused=get_is_bot_paused,
    set_is_paused=set_is_bot_paused,
    latest_strategies=LATEST_STRATEGIES,
    exchange_name="업비트",
    web_port=WEB_PORT,
    # 지연 평가 람다로 웹소켓 생성 이후에도 최신 건강 상태를 대시보드에 제공한다.
    get_feed_health=lambda: ws_client.get_health_status(),
    # 해당 거래소 엔진에서 관측한 손절 검사 범위만 대시보드에 제공한다.
    get_position_check_observation=realtime_engine.get_position_check_observation,
    get_private_ws_health=lambda: private_ws.get_health_status() if private_ws is not None else {"status": "DISABLED", "is_connected": False, "is_running": False, "pending_order_events": 0},
    risk_guard=risk_guard,
    fill_processor=fill_processor,
    realtime_engine=realtime_engine,
)

strategy_cache_mgr = StrategyCacheManager(exchange_name="upbit")

# 업비트 실시간 Public / Private WebSocket 클라이언트
ws_client = UpbitWebSocketClient(
    initial_markets=["KRW-BTC"],
    on_price_callback=lambda m, p: realtime_engine.on_price_tick(m, p),
)
# 재정정 매수도 동일한 시세 스트림의 건강 상태를 확인한다.
realtime_engine.ws_client = ws_client

private_ws: UpbitPrivateWebSocketClient | None = None
if UPBIT_ACCESS_KEY and UPBIT_SECRET_KEY:
    private_ws = UpbitPrivateWebSocketClient(
        UPBIT_ACCESS_KEY,
        UPBIT_SECRET_KEY,
        # Private 이벤트는 알림만 반영하고 손익 확정은 REST 대사에서만 수행한다.
        on_order=lambda event: (
            order_journal.apply_private_order_event(
                event, fill_processor=fill_processor, require_rest_confirmation=True,
            ),
            ack_reconcile_scheduler.trigger_async(
                str(event.get("client_order_id") or event.get("coid") or event.get("identifier") or "").strip(),
                journal=order_journal,
                exchange=create_exchange_client(),
                fill_processor=fill_processor,
                delay_sec=0.5,
            ) if ack_reconcile_scheduler is not None and str(event.get("state") or event.get("s") or event.get("status") or "").lower() in ("trade", "done", "cancel") else None,
        ),
        on_queue_overflow=lambda: (
            order_journal.suspend_entry_for_reconciliation("private_ws_queue_full"),
            telegram.send_debounced_message(
                category_key="upbit_private_ws_queue_full",
                text=(
                    "⚠️ <b>[업비트 Private WebSocket 주문 이벤트 큐 포화]</b>\n"
                    "신규 BUY를 차단하고 REST 대사 완료 후 재개합니다."
                ),
                min_interval_sec=300.0,
            ),
        ),
    )

_last_private_ws_reconcile_attempt = 0.0


def _reconcile_after_private_ws_drain() -> None:
    """큐 포화로 차단된 경우 backlog 정상화 후 REST 대사로 READY 복귀를 시도한다."""
    global _last_private_ws_reconcile_attempt
    if private_ws is None:
        return
    metrics = order_journal.reconciliation_metrics
    if str(metrics.get("last_suspend_reason", "")) != "private_ws_queue_full":
        return
    if order_journal.reconciliation_state != "PENDING":
        return
    if private_ws.pending_order_event_count() > 0:
        return
    now_ts = time.time()
    if now_ts - _last_private_ws_reconcile_attempt < 10.0:
        return
    _last_private_ws_reconcile_attempt = now_ts
    exchange = create_exchange_client()
    cycle_orchestrator.reconcile_orders(
        exchange, order_journal, fill_processor, label="업비트 ",
    )


def _create_upbit_screener(exchange: ExchangeAdapter) -> MarketScreener:
    """사이클마다 최신 env를 반영한 업비트 스크리너를 생성한다."""
    return create_exchange_screener_shared(
        exchange_name="upbit",
        exchange=exchange,
        get_env_setting=get_exchange_env_setting,
        min_change_rate_early=MOMENTUM_BREAKOUT_MIN_CHANGE_RATE,
        max_candidates_early=MOMENTUM_BREAKOUT_MAX_CANDIDATES,
    )


def _get_upbit_portfolio_tiers(total_equity: float) -> tuple[int, float, int]:
    """런타임 동적 설정(MAX_OPEN_POSITIONS, MAX_POSITION_PCT)과 스윙 전용 티어를 반영하는 업비트 자산 티어 도출"""
    custom_positions = getattr(risk_guard, "max_open_positions", None)
    custom_pos_pct = getattr(risk_guard, "max_position_pct", None)
    return get_dynamic_portfolio_tiers(
        total_equity,
        custom_max_positions=custom_positions,
        custom_max_position_pct=custom_pos_pct,
        swing_only=StrategyPolicy.is_swing_only_mode("upbit"),
    )


def _get_cycle_excluded_markets() -> frozenset[str]:
    return frozenset(get_upbit_excluded_markets())


UPBIT_CYCLE_PROFILE = ExchangeCycleProfile(
    exchange_key="upbit",
    reconcile_label="업비트 ",
    decision_exchange="upbit",
    log_prefix="업비트 ",
    extra_excluded_markets=_get_cycle_excluded_markets,
    create_screener=_create_upbit_screener,
    cycle_start_label="업비트 5분 AI 퀀트 트레이딩",
    tier_label="업비트 스마트 자산 티어",
    tier_top_wording="상위",
    summary_label="업비트 자산 요약",
    btc_crash_label="업비트 비트코인 급락 위험 감지",
    markets_log_prefix="업비트 ",
    stale_orders_log_prefix="업비트 ",
    market_analysis_log_label="업비트 AI 퀀트 분석 시작",
    skip_excluded_markets_in_loop=True,
    cycle_error_log_prefix="업비트 ",
    max_cycle_markets=UPBIT_MAX_CYCLE_MARKETS,
)

UPBIT_EXIT_PROFILE = ExchangeExitProfile(
    partial_tp_log_prefix="업비트 ",
    partial_tp_stage1_name="1차 50%",
    partial_tp_stage2_name="2차 50%",
    partial_tp_stage2_ratio=StrategyPolicy.PARTIAL_TP_2_RATIO,
    render_trailing_chart=False,
    time_stop_log_prefix="업비트 ",
    time_stop_close_suffix="시장가 전량 청산",
    time_stop_recheck_active_exit=True,
    entry_time_missing_log_template=(
        "⏱️ [{market}] 업비트 진입 시점 미등록 포지션 ➜ 현재 시간 보정 등록 ({now_str})"
    ),
)


UPBIT_ENTRY_PROFILE = ExchangeEntryProfile(
    signal_exchange="upbit",
    recovery_db_exchange="upbit",
    ws_unhealthy_label="업비트 웹소켓",
    hold_reason_fallback="조건 미충족",
    use_dynamic_default_alloc=True,
    enforce_pre_entry_safety_gates=True,
    block_on_reentry_denied=True,
    require_minimum_candles=True,
    include_candidate_metadata_in_latest=False,
    whale_flow_requires_capability=True,
    continue_on_inactive_status=True,
    use_hold_price_fallbacks=True,
)


def _send_btc_crash_buy_block_alert(market: str, korean_name: str, btc_status_msg: str) -> None:
    """BTC 급락 시 업비트 알트코인 매수 차단 알림."""
    telegram.send_debounced_message(
        category_key=f"btc_crash_{market}",
        text=(
            f"⚠️ <b>[업비트 {korean_name}({market}) 매수 차단 - BTC 급락 방어]</b>\n"
            f"• 사유: <i>{btc_status_msg}</i>\n"
            f"• 대장주(BTC) 급락으로 인한 알트코인 동반 폭락 위험 방지"
        ),
        min_interval_sec=900.0,
    )


UPBIT_BUY_PROFILE = ExchangeBuyProfile(
    exchange_name="upbit",
    enable_cycle_stop_loss=True,
    render_stop_loss_chart=False,
    render_buy_chart=True,
    enforce_pre_buy_safety_gates=True,
    block_unresolved_market=True,
    block_duplicate_position=True,
    block_alt_on_btc_crash=True,
    use_slot_based_budget=True,
    use_entry_price_guard=True,
    use_simple_buy_log=True,
    buy_log_prefix="업비트 ",
    risk_guard_log_label="통합 리스크 검증",
    send_btc_crash_block_alert=_send_btc_crash_buy_block_alert,
)


def cancel_bot_open_orders(upbit: UpbitAPI, market: str | None = None) -> int:
    """봇이 발행한 미체결 주문만 선별 취소하여 외부/수동 주문 보호"""
    return realtime_engine.cancel_bot_open_orders(market=market)


cycle_engine = TradingCycleEngine(
    TradingRuntimeConfig(
        profile=UPBIT_CYCLE_PROFILE,
        exit_profile=UPBIT_EXIT_PROFILE,
        entry_profile=UPBIT_ENTRY_PROFILE,
        buy_profile=UPBIT_BUY_PROFILE,
        env_file=UPBIT_ENV_FILE,
        common_env_file=COMMON_ENV_FILE,
        interval_minutes=INTERVAL_MINUTES,
        gemini_api_key="",
        analyzer_factory=build_upbit_analyzer,
        is_bot_paused=get_is_bot_paused,
        min_order_krw=MIN_ORDER_KRW,
        orderbook_slippage_enforcement=ORDERBOOK_SLIPPAGE_ENFORCEMENT,
        new_buy_block_reason=get_upbit_ai_entry_block_reason,
    ),
    TradingRuntimeContext(
        logger=logger,
        orchestrator=cycle_orchestrator,
        create_exchange_client=create_exchange_client,
        order_journal=order_journal,
        fill_processor=fill_processor,
        trailing_tracker=trailing_tracker,
        realtime_engine=realtime_engine,
        risk_manager=risk_manager,
        risk_guard=risk_guard,
        bot_controller=bot_controller,
        ws_client=ws_client,
        decision_db=decision_db,
        calculate_total_equity=calculate_total_equity,
        get_held_markets=get_held_markets,
        get_portfolio_tiers=_get_upbit_portfolio_tiers,
        order_executor=order_executor,
        chart_renderer=chart_renderer,
        cancel_bot_open_orders=cancel_bot_open_orders,
        cooldown_manager=cooldown_manager,
        trade_memory=trade_memory,
        latest_strategies=LATEST_STRATEGIES,
        strategy_cache_manager=strategy_cache_mgr,
        risk_off_loss_reentry_guard=risk_off_loss_reentry_guard,
        ack_reconcile_scheduler=ack_reconcile_scheduler,
        telegram=telegram,
    ),
)


def check_btc_market_crash(upbit: UpbitAPI, threshold_pct: float = BTC_CRASH_THRESHOLD_PCT) -> tuple[bool, str, str]:
    return cycle_orchestrator.classify_market_regime(
        upbit, interval_minutes=INTERVAL_MINUTES, crash_threshold_pct=threshold_pct,
    )


def send_daily_morning_report():
    """매일 아침 09:00 KST 업비트 일일 결산 모닝 리포트를 전송한다."""
    execute_daily_morning_report_shared(
        exchange_name="업비트",
        create_exchange_client=create_exchange_client,
        risk_manager=risk_manager,
        telegram=telegram,
        build_analyzer=build_upbit_analyzer,
        logger=logger,
        web_port=WEB_PORT,
    )


def run_cycle():
    """
    [업비트 5분 오케스트레이션 사이클]
    - 자산 티어 산출 -> 스크리닝 (HOLO 제외) -> 정량 지표 + AI 분석 -> 리스크 가드 -> 안전 주문 집행
    """
    cycle_engine.run_cycle()


def update_heartbeat() -> None:
    """워치독 헬스체크 및 무응답(Hang) 방지를 위한 업비트 하트비트 파일 원자적 갱신"""
    hb_file = os.path.join(DATA_DIR, ".heartbeat")
    try:
        write_json_atomically(hb_file, {
            "timestamp": time.time(),
            "pid": os.getpid(),
            "datetime": get_kst_now_str(),
            "status": "RUNNING",
            "bot": "upbit",
        })
    except Exception as e:
        logger.debug(f"업비트 하트비트 기록 예외: {e}")


def run_upbit_24h_analysis_report() -> tuple[list[str], list[str]]:
    """매일 09:00 업비트 수동 매수 종목 24시간 시세 분석 보고서 자동 생성."""
    try:
        from analysis_24h_generator import Analysis24hGenerator

        generator = Analysis24hGenerator(exchange_scope="upbit")
        saved_files, failed_currencies = generator.run_with_failures()
        if saved_files:
            logger.info("⏰ [Upbit 24h 분석] %d건 생성 완료: %s", len(saved_files), ", ".join(os.path.basename(p) for p in saved_files))
            if telegram:
                msg = (
                    f"⏱️ [업비트 24h 수동 종목 분석 보고서 자동 생성]\n"
                    f"총 {len(saved_files)}개 종목 분석이 완료되어 24h 디렉터리 및 대시보드에 반영되었습니다.\n"
                    + "\n".join(f"• {os.path.basename(p)}" for p in saved_files)
                )
                if failed_currencies:
                    msg += f"\n\n⚠️ 생성 실패 종목({len(failed_currencies)}개: {', '.join(failed_currencies)})은 1시간 뒤 자동 재시도됩니다."
                telegram.send_message(msg)
        elif failed_currencies:
            logger.warning("⏰ [Upbit 24h 분석] 모든 종목 생성 실패 (%s) -> 1시간 뒤 재시도 예정", ", ".join(failed_currencies))
            if telegram:
                telegram.send_message(f"⚠️ [업비트 24h 분석 보고서] 대상 종목({', '.join(failed_currencies)}) 분석에 실패하여 1시간 뒤 재시도합니다.")
        return saved_files, failed_currencies
    except Exception as exc:
        logger.error("업비트 24h 수동 종목 분석 보고서 생성 실패: %s", exc, exc_info=True)
        return [], ["ALL"]


def run_upbit_daily_quant_report() -> tuple[bool, bool, int]:
    """매일 09:00:30 업비트/양 거래소 통합 24시간 롤링 일일 퀀트 매매 성과 분석 보고서 자동 생성."""
    try:
        from daily_quant_reporter import DailyQuantReportGenerator

        generator = DailyQuantReportGenerator()
        outcome = generator.generate()
        if outcome.success:
            logger.info("📑 [일일 퀀트 보고서] 생성 완료: %s (제공자: %s, 모델: %s)",
                        outcome.report_filepath, outcome.used_provider, outcome.used_model)
            if telegram:
                msg = (
                    f"📑 [일일 퀀트 성과 분석 보고서 자동 발행]\n"
                    f"24시간 롤링 퀀트 성과 분석 보고서가 발행되어 대시보드에 반영되었습니다.\n"
                    f"• 생성 모델: {outcome.used_provider} ({outcome.used_model})\n"
                    f"• 파일명: {os.path.basename(outcome.report_filepath)}"
                )
                if outcome.needs_retry:
                    msg += f"\n\n⚠️ Gemini Flash/Groq 지연으로 임시 템플릿 발행됨 -> {outcome.retry_delay_minutes}분 뒤 AI 리포트로 자동 재시도됩니다."
                telegram.send_message(msg)
            return outcome.success, outcome.needs_retry, outcome.retry_delay_minutes
        else:
            logger.error("📑 [일일 퀀트 보고서] 생성 실패: %s", outcome.error_message)
            return False, True, 30
    except Exception as exc:
        logger.error("일일 퀀트 보고서 자동 생성 예외: %s", exc, exc_info=True)
        return False, True, 30


def run_upbit_market_context_report() -> tuple[bool, bool, int]:
    """매일 09:01:00 통합형 외부 시장 환경 + 봇 대응 복기 보고서 자동 생성."""
    try:
        from market_context_reporter import MarketContextReportGenerator

        generator = MarketContextReportGenerator()
        outcome = generator.generate()
        if outcome.success:
            needs_retry = bool(outcome.needs_retry or outcome.used_provider == "template")
            retry_delay = outcome.retry_delay_minutes if outcome.retry_delay_minutes > 0 else 30
            logger.info(
                "🌐 [시장 환경 복기 보고서] 생성 완료: %s (제공자: %s, 모델: %s)",
                outcome.report_filepath,
                outcome.used_provider,
                outcome.used_model,
            )
            if telegram:
                msg = (
                    f"🌐 [외부 시장 환경 + 봇 대응 복기 보고서 자동 발행]\n"
                    f"24시간 외부 시장 지표 및 봇 대응 복기 보고서가 발행되어 대시보드에 반영되었습니다.\n"
                    f"• 생성 모델: {outcome.used_provider} ({outcome.used_model})\n"
                    f"• 파일명: {os.path.basename(outcome.report_filepath)}"
                )
                if needs_retry:
                    msg += f"\n\n⚠️ AI 응답 지연으로 임시 템플릿 발행됨 -> {retry_delay}분 뒤 AI 리포트로 자동 재시도됩니다."
                telegram.send_message(msg)
            return outcome.success, needs_retry, retry_delay
        logger.error("🌐 [시장 환경 복기 보고서] 생성 실패: %s", outcome.error_message)
        return False, True, 30
    except Exception as exc:
        logger.error("시장 환경 복기 보고서 자동 생성 예외: %s", exc, exc_info=True)
        return False, True, 30


UPBIT_BOOTSTRAP_PROFILE = ExchangeBootstrapProfile(
    exchange_key="upbit",
    migration_base_dir=os.path.dirname(DATA_DIR),
    data_dir=DATA_DIR,
    heartbeat_bot_name="upbit",
    internal_port_env_key="UPBIT_INTERNAL_PORT",
    internal_port_default=17980,
    internal_api_title="Upbit Trading Core API",
    scheduler_cycle_job_id="run_upbit_trading_cycle",
    scheduler_morning_job_id="upbit_morning_daily_report",
    scheduler_24h_report_job_id="upbit_24h_manual_analysis_report",
    scheduler_daily_quant_report_job_id="upbit_daily_quant_report",
    scheduler_market_context_report_job_id="upbit_market_context_report",
    startup_banner_lines=(
        "  Upbit AI Pro Quant Trading Bot 가동 시작",
        f"  (데이터 경로: {DATA_DIR} | 웹 대시보드 포트: {WEB_PORT})",
    ),
    shutdown_start_message="🛑 프로세스 종료 시그널 감지. 업비트 자원을 안전하게 해제합니다...",
    shutdown_complete_message="✅ 업비트 봇 모든 자원 정상 해제 완료",
    log_prefix="업비트 ",
)


def main():
    bootstrap = TradingBotBootstrap(
        UPBIT_BOOTSTRAP_PROFILE,
        TradingBootstrapContext(
            logger=logger,
            telegram=telegram,
            bot_controller=bot_controller,
            ws_client=ws_client,
            private_ws=private_ws,
            strategy_cache_manager=strategy_cache_mgr,
            latest_strategies=LATEST_STRATEGIES,
            interval_minutes=INTERVAL_MINUTES,
            create_exchange_client=create_exchange_client,
            get_held_markets=get_held_markets,
            run_cycle=run_cycle,
            send_daily_morning_report=send_daily_morning_report,
            update_heartbeat=update_heartbeat,
            cycle_offset_seconds=CYCLE_OFFSET_SECONDS,
            reconcile_after_private_ws=_reconcile_after_private_ws_drain,
            warmup_callback=cycle_engine.warmup_macro_regime,
            run_24h_analysis_report=run_upbit_24h_analysis_report,
            run_daily_quant_report=run_upbit_daily_quant_report,
            run_market_context_report=run_upbit_market_context_report,
            retry_ai_entry_safety=retry_upbit_gemini_entry_safety,
        ),
    )
    bootstrap.run()


if __name__ == "__main__":
    main()
