import logging
import os
import sys
import time
from logging.handlers import TimedRotatingFileHandler
from typing import Any

from dotenv import load_dotenv

from ai_provider import AIProviderTelemetry
from bithumb_ai import build_bithumb_analyzer, get_bithumb_ai_entry_block_reason
from bithumb_api import BithumbAPI
from bot_controller import BotController
from chart_renderer import ChartRenderer
from db_manager import get_db_manager, get_exchange_db_path
from exchange_adapter import BithumbAdapter, ExchangeAdapter
from market_screener import MarketScreener
from order_safety import (
    AckReconcileScheduler,
    CooldownManager,
    OrderFillProcessor,
    OrderJournal,
    RiskGuard,
    RiskOffLossReentryGuard,
    SafeOrderExecutor,
    get_dynamic_portfolio_tiers,
    write_json_atomically,
)
from paper_broker import PaperBroker
from private_websocket_manager import BithumbPrivateWebSocketClient
from realtime_engine import RealtimeRiskEngine
from risk_manager import (
    DailyRiskManager,
    StrategyCacheManager,
    TrailingStopTracker,
    calculate_total_equity,
    get_fear_and_greed_index,
    get_held_markets,
    get_kst_now_str,
)
from runtime_config import (
    get_exchange_env_setting,
    load_runtime_risk_settings,
    normalize_trading_mode,
)
from strategy_engine import StrategyPolicy
from telegram_alert import TelegramAlert
from trade_memory import TradeMemoryManager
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
from websocket_manager import BithumbWebSocketClient

# 윈도우 cp949 인코딩 에러 방지 (이모지 및 한글 UTF-8 표준화)
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        pass

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
# 빗썸 Gemini 계측은 업비트 파일과 분리해 재시작 뒤에도 신규 BUY 안전 상태를 복원한다.
AIProviderTelemetry.configure(data_dir=DATA_DIR, storage_filename="gemini_bithumb_telemetry.json")
os.makedirs(DATA_DIR, exist_ok=True)

# 1. 로깅(Logging) 환경 설정
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "trading.log")

file_handler = TimedRotatingFileHandler(
    filename=LOG_FILE, when="midnight", interval=1, backupCount=30, encoding="utf-8"
)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
)

handlers = [file_handler]
if sys.stderr is not None:
    stream_handler = logging.StreamHandler()
    # 포그라운드 콘솔은 운영 중 확인이 필요한 경고 이상만 출력한다.
    stream_handler.setLevel(logging.WARNING)
    stream_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )
    handlers.append(stream_handler)

logging.basicConfig(
    level=logging.INFO,
    handlers=handlers,
)
logger = logging.getLogger(__name__)

# 2. 환경 변수 계층 로드 (공통 .env -> 빗썸 .env.bithumb)
COMMON_ENV_FILE = os.path.join(PROJECT_ROOT, ".env")
BITHUMB_ENV_FILE = os.path.join(PROJECT_ROOT, ".env.bithumb")
if os.path.exists(COMMON_ENV_FILE):
    load_dotenv(COMMON_ENV_FILE, override=True)
if os.path.exists(BITHUMB_ENV_FILE):
    load_dotenv(BITHUMB_ENV_FILE, override=True)
elif not os.path.exists(COMMON_ENV_FILE):
    load_dotenv(override=True)

BITHUMB_ACCESS_KEY = os.getenv("BITHUMB_ACCESS_KEY", "")
BITHUMB_SECRET_KEY = os.getenv("BITHUMB_SECRET_KEY", "")
# 빗썸 AI는 전용 Gemini 키만 사용하며 공용·업비트 키를 절대 공유하지 않는다.
TELEGRAM_BOT_TOKEN = get_exchange_env_setting("bithumb", "TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = get_exchange_env_setting("bithumb", "TELEGRAM_CHAT_ID", "").strip()

WEB_PORT = int(get_exchange_env_setting("bithumb", "WEB_PORT", 7979, type_cast=int))

INTERVAL_MINUTES = int(os.getenv("INTERVAL_MINUTES", "5"))
# 타 거래소와의 동시 퀀트 사이클 호출 분산을 위한 오프셋 (기본값: 0초)
CYCLE_OFFSET_SECONDS = int(os.getenv("BITHUMB_CYCLE_OFFSET_SECONDS", os.getenv("CYCLE_OFFSET_SECONDS", "0")))
TARGET_MARKETS = os.getenv("TARGET_MARKETS", "KRW-BTC,KRW-ETH,KRW-XRP,KRW-SOL,KRW-DOGE")
MIN_ORDER_KRW = float(os.getenv("MIN_ORDER_KRW", "5000"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
MAX_POSITION_PCT = float(os.getenv("MAX_POSITION_PCT", "0.35"))
MAX_TOTAL_EXPOSURE_PCT = float(os.getenv("MAX_TOTAL_EXPOSURE_PCT", "0.90"))
MAX_ORDER_KRW = float(os.getenv("MAX_ORDER_KRW", "20000000"))
# 빗썸은 총 3개 중 스윙 1개만 예약하고 나머지 2개를 단타에 보장한다.
MAX_SWING_POSITIONS = min(
    MAX_OPEN_POSITIONS,
    max(0, int(os.getenv("BITHUMB_MAX_SWING_POSITIONS", os.getenv("MAX_SWING_POSITIONS", "1")))),
)
MAX_NEW_LISTING_POSITIONS = min(
    MAX_OPEN_POSITIONS,
    max(
        0,
        int(
            os.getenv(
                "BITHUMB_MAX_NEW_LISTING_POSITIONS",
                os.getenv("MAX_NEW_LISTING_POSITIONS", str(StrategyPolicy.NEW_LISTING_MAX_OPEN_POSITIONS)),
            )
        ),
    ),
)
# 관찰 기간에는 차단 후보만 기록하고, 검증 후 환경 변수로 신규 매수 차단을 활성화한다.
ORDERBOOK_SLIPPAGE_ENFORCEMENT = os.getenv("ORDERBOOK_SLIPPAGE_ENFORCEMENT", "false").strip().lower() in {"1", "true", "yes", "on"}
# 모멘텀 돌파는 확정봉·호가·주문 안전 검증을 모두 통과한 소수 후보만 직접 진입한다.
MOMENTUM_BREAKOUT_ENABLED = get_exchange_env_setting("bithumb", "MOMENTUM_BREAKOUT_ENABLED", default=True, type_cast=bool)
MOMENTUM_BREAKOUT_MIN_CHANGE_RATE = float(get_exchange_env_setting("bithumb", "MOMENTUM_BREAKOUT_MIN_CHANGE_RATE", 0.003, type_cast=float))
MOMENTUM_BREAKOUT_MAX_CANDIDATES = int(get_exchange_env_setting("bithumb", "MOMENTUM_BREAKOUT_MAX_CANDIDATES", 2, type_cast=int))
# 비율 설정은 소수(0.05)와 기존 퍼센트 표기(5, -5)를 모두 지원한다.
# 모든 실행 경로에서 동일한 정규화 함수를 사용해 200% 등의 오입력을 막는다.
_risk_settings = load_runtime_risk_settings()
MAX_DAILY_LOSS_PCT = _risk_settings.max_daily_loss_pct
TRAILING_START_PCT = _risk_settings.trailing_start_pct
TRAILING_STOP_PCT = _risk_settings.trailing_stop_pct
BTC_CRASH_THRESHOLD_PCT = _risk_settings.btc_crash_threshold_pct

TRADING_MODE = normalize_trading_mode(os.getenv("TRADING_MODE", "REAL"))
PAPER_INITIAL_KRW = float(os.getenv("PAPER_INITIAL_KRW", "1000000.0"))
PAPER_FEE_RATE = float(get_exchange_env_setting("bithumb", "PAPER_FEE_RATE", 0.0004, type_cast=float))

IS_BOT_PAUSED = False
LATEST_STRATEGIES: dict[str, dict[str, Any]] = {}


def get_is_bot_paused() -> bool:
    return IS_BOT_PAUSED


def set_is_bot_paused(val: bool) -> None:
    global IS_BOT_PAUSED
    IS_BOT_PAUSED = val


# 전역 인스턴스 초기화
chart_renderer = ChartRenderer()
# data/는 빗썸 전용 저장소이므로 구형 무표기 기록은 빗썸으로 한 번만 승격한다.
trade_memory = TradeMemoryManager(data_dir=DATA_DIR, exchange_scope="bithumb", legacy_exchange="bithumb")
order_journal = OrderJournal(data_dir=DATA_DIR, exchange_scope="bithumb")
logger.info(
    "주문 저널 초기화 완료: 거래소 범위=%s, JSON 경로=%s, SQLite 경로=%s",
    order_journal.exchange_scope,
    os.path.abspath(order_journal.path),
    os.path.abspath(getattr(order_journal.db, "db_path", get_exchange_db_path(DATA_DIR))),
)
ack_reconcile_scheduler = AckReconcileScheduler()
order_executor = SafeOrderExecutor(order_journal, ack_reconcile_scheduler=ack_reconcile_scheduler)
cooldown_manager = CooldownManager(
    default_sl_cooldown=StrategyPolicy.COOLDOWN_STOP_LOSS_SEC,
    default_tp_cooldown=StrategyPolicy.COOLDOWN_TP_SEC,
    default_time_stop_cooldown=StrategyPolicy.COOLDOWN_TIME_STOP_SEC,
    daily_loss_cooldown=StrategyPolicy.COOLDOWN_DAILY_LOSS_LIMIT_SEC,
    max_daily_losses_per_market=StrategyPolicy.MAX_DAILY_LOSSES_PER_MARKET,
    data_dir=DATA_DIR,
)
risk_guard = RiskGuard(
    min_order_krw=MIN_ORDER_KRW,
    max_open_positions=MAX_OPEN_POSITIONS,
    max_position_pct=MAX_POSITION_PCT,
    max_total_exposure_pct=MAX_TOTAL_EXPOSURE_PCT,
    max_order_krw=MAX_ORDER_KRW,
    max_swing_positions=MAX_SWING_POSITIONS,
    max_new_listing_positions=MAX_NEW_LISTING_POSITIONS,
    dynamic_slots_enabled=StrategyPolicy.is_dynamic_slots_enabled("bithumb"),
)
trailing_tracker = TrailingStopTracker(
    start_profit_pct=TRAILING_START_PCT, trailing_drop_pct=TRAILING_STOP_PCT
)
risk_manager = DailyRiskManager(max_loss_pct=MAX_DAILY_LOSS_PCT)
# 빗썸 판단 이력은 data/trading.db에만 기록해 업비트 DB와 분리한다.
decision_db = get_db_manager(get_exchange_db_path(DATA_DIR))
# 당일 손실 재진입 차단 및 2연패 소프트 블랙리스트 (빗썸 전용 상태 파일).
risk_off_loss_reentry_guard = RiskOffLossReentryGuard(data_dir=DATA_DIR, exchange="bithumb")
telegram = TelegramAlert(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
fill_processor = OrderFillProcessor(
    order_journal=order_journal,
    risk_manager=risk_manager,
    trade_memory=trade_memory,
    trailing_tracker=trailing_tracker,
    cooldown_manager=cooldown_manager,
    risk_off_loss_reentry_guard=risk_off_loss_reentry_guard,
    telegram=telegram,
)
order_executor.fill_processor = fill_processor

paper_broker: PaperBroker | None = None
cycle_orchestrator = TradingOrchestrator(logger)


def create_exchange_client() -> ExchangeAdapter:
    """Use public market data in PAPER mode while keeping all money virtual."""
    global paper_broker
    live_client = BithumbAPI(BITHUMB_ACCESS_KEY, BITHUMB_SECRET_KEY)

    if TRADING_MODE != "PAPER":
        return BithumbAdapter(live_client, data_dir=DATA_DIR, web_port=WEB_PORT)
    if paper_broker is None:
        paper_broker = PaperBroker(live_client, PAPER_INITIAL_KRW, PAPER_FEE_RATE)
        logger.warning("🧪 PAPER 모드: 실제 주문은 전송되지 않으며 data/paper_account.json만 갱신됩니다.")
    return BithumbAdapter(paper_broker, data_dir=DATA_DIR, web_port=WEB_PORT)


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
    # 지연 평가 람다로 웹소켓 생성 이후에도 최신 건강 상태를 대시보드에 제공한다.
    get_feed_health=lambda: ws_client.get_health_status(),
    # 해당 거래소 엔진에서 관측한 손절 검사 범위만 대시보드에 제공한다.
    get_position_check_observation=realtime_engine.get_position_check_observation,
    get_private_ws_health=lambda: private_ws.get_health_status() if private_ws is not None else {"status": "DISABLED", "is_connected": False, "is_running": False, "pending_order_events": 0},
    risk_guard=risk_guard,
)

strategy_cache_mgr = StrategyCacheManager(exchange_name="bithumb")

# 빗썸 실시간 웹소켓(WebSocket) 클라이언트 (0.1초 실시간 틱 스트리밍)
ws_client = BithumbWebSocketClient(
    initial_markets=["KRW-BTC"],
    on_price_callback=lambda m, p: realtime_engine.on_price_tick(m, p),
)

private_ws = BithumbPrivateWebSocketClient(
    BITHUMB_ACCESS_KEY,
    BITHUMB_SECRET_KEY,
    # Private 이벤트는 빠른 상태 알림만 제공하며 체결 확정은 REST 대사만 사용한다.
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
            category_key="private_ws_queue_full",
            text=(
                "⚠️ <b>[빗썸 Private WebSocket 주문 이벤트 큐 포화]</b>\n"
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
        exchange, order_journal, fill_processor, label="",
    )


def _create_bithumb_screener(exchange: ExchangeAdapter) -> MarketScreener:
    """사이클마다 최신 env를 반영한 빗썸 스크리너를 생성한다."""
    return create_exchange_screener_shared(
        exchange_name="bithumb",
        exchange=exchange,
        get_env_setting=get_exchange_env_setting,
        min_change_rate_early=MOMENTUM_BREAKOUT_MIN_CHANGE_RATE,
        max_candidates_early=MOMENTUM_BREAKOUT_MAX_CANDIDATES,
    )


def _get_bithumb_portfolio_tiers(total_equity: float) -> tuple[int, float, int]:
    """런타임 동적 설정(MAX_OPEN_POSITIONS, MAX_POSITION_PCT)을 최우선 존중하는 자산 티어 도출"""
    custom_positions = getattr(risk_guard, "max_open_positions", None)
    custom_pos_pct = getattr(risk_guard, "max_position_pct", None)
    return get_dynamic_portfolio_tiers(
        total_equity,
        custom_max_positions=custom_positions,
        custom_max_position_pct=custom_pos_pct,
    )


BITHUMB_CYCLE_PROFILE = ExchangeCycleProfile(
    exchange_key="bithumb",
    reconcile_label="",
    decision_exchange="bithumb",
    log_prefix="",
    extra_excluded_markets=frozenset(),
    create_screener=_create_bithumb_screener,
    cycle_start_label="5분 AI 퀀트 트레이딩",
    tier_label="스마트 자산 티어",
    tier_top_wording="스크리닝 상위",
    summary_label="자산 요약",
    btc_crash_label="비트코인 급락 위험 감지",
)

BITHUMB_EXIT_PROFILE = ExchangeExitProfile(
    partial_tp_log_prefix="",
    partial_tp_stage1_name="1차 50%",
    partial_tp_stage2_name="2차 50%",
    partial_tp_stage2_ratio=StrategyPolicy.PARTIAL_TP_2_RATIO,
    time_stop_recheck_active_exit=True,
    entry_time_missing_log_template=(
        "⏱️ [{market}] 빗썸 진입 시점 미등록 포지션 ➜ 현재 시간 보정 등록 ({now_str})"
    ),
)

BITHUMB_ENTRY_PROFILE = ExchangeEntryProfile(
    signal_exchange="bithumb",
    recovery_db_exchange="bithumb",
    ws_unhealthy_label="빗썸 웹소켓",
    hold_reason_fallback="조건 미충족",
    use_dynamic_default_alloc=True,
    enforce_pre_entry_safety_gates=True,
    block_on_reentry_denied=True,
    require_minimum_candles=True,
    continue_on_inactive_status=True,
    use_hold_price_fallbacks=True,
)


def _send_btc_crash_buy_block_alert(market: str, korean_name: str, btc_status_msg: str) -> None:
    """BTC 급락 시 알트코인 매수 차단 알림."""
    telegram.send_debounced_message(
        category_key=f"btc_crash_{market}",
        text=(
            f"⚠️ <b>[{korean_name}({market}) 매수 차단 - BTC 급락 방어]</b>\n"
            f"• 사유: <i>{btc_status_msg}</i>\n"
            f"• 대장주(BTC) 급락으로 인한 알트코인 동반 폭락 위험 방지"
        ),
        min_interval_sec=900.0,
    )


BITHUMB_BUY_PROFILE = ExchangeBuyProfile(
    exchange_name="bithumb",
    enable_cycle_stop_loss=True,
    enforce_pre_buy_safety_gates=True,
    block_unresolved_market=True,
    block_duplicate_position=True,
    block_alt_on_btc_crash=True,
    use_slot_based_budget=True,
    use_entry_price_guard=True,
    risk_guard_log_label="통합 리스크 검증",
    send_btc_crash_block_alert=_send_btc_crash_buy_block_alert,
)


def cancel_bot_open_orders(bithumb: BithumbAPI, market: str | None = None) -> int:
    """봇이 발행한 미체결 주문만 선별 취소하여 외부/수동 주문 보호"""
    return realtime_engine.cancel_bot_open_orders(market=market)


cycle_engine = TradingCycleEngine(
    TradingRuntimeConfig(
        profile=BITHUMB_CYCLE_PROFILE,
        exit_profile=BITHUMB_EXIT_PROFILE,
        entry_profile=BITHUMB_ENTRY_PROFILE,
        buy_profile=BITHUMB_BUY_PROFILE,
        env_file=BITHUMB_ENV_FILE,
        interval_minutes=INTERVAL_MINUTES,
        gemini_api_key="",
        is_bot_paused=get_is_bot_paused,
        min_order_krw=MIN_ORDER_KRW,
        common_env_file=COMMON_ENV_FILE,
        orderbook_slippage_enforcement=ORDERBOOK_SLIPPAGE_ENFORCEMENT,
        analyzer_factory=build_bithumb_analyzer,
        new_buy_block_reason=get_bithumb_ai_entry_block_reason,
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
        get_portfolio_tiers=_get_bithumb_portfolio_tiers,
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


def check_btc_market_crash(bithumb: BithumbAPI, threshold_pct: float = BTC_CRASH_THRESHOLD_PCT) -> tuple[bool, str, str]:
    return cycle_orchestrator.classify_market_regime(
        bithumb, interval_minutes=INTERVAL_MINUTES, crash_threshold_pct=threshold_pct,
    )


def send_daily_morning_report():
    """매일 아침 09:00 KST 일일 결산 모닝 리포트를 전송한다."""
    execute_daily_morning_report_shared(
        exchange_name="빗썸",
        create_exchange_client=create_exchange_client,
        risk_manager=risk_manager,
        telegram=telegram,
        build_analyzer=build_bithumb_analyzer,
        logger=logger,
        web_port=WEB_PORT,
    )


def run_cycle():
    """
    [MTF + 호가창 수급 + ATR 변동성 + 자가학습 메모리 + 차트 이미지 + 복리 자금관리] 5분 오케스트레이션 사이클
    """
    cycle_engine.run_cycle()


def update_heartbeat() -> None:
    """워치독 헬스체크 및 무응답(Hang) 방지를 위한 하트비트 파일 원자적 갱신"""
    hb_file = os.path.join(DATA_DIR, ".heartbeat")
    try:
        write_json_atomically(hb_file, {
            "timestamp": time.time(),
            "pid": os.getpid(),
            "datetime": get_kst_now_str(),
            "status": "RUNNING",
            "bot": "bithumb",
        })
    except Exception as e:
        logger.debug(f"하트비트 기록 예외: {e}")


def run_bithumb_24h_analysis_report() -> tuple[list[str], list[str]]:
    """매일 09:00 빗썸 수동 매수 종목 24시간 시세 분석 보고서 자동 생성."""
    try:
        from analysis_24h_generator import Analysis24hGenerator

        generator = Analysis24hGenerator(exchange_scope="bithumb")
        saved_files, failed_currencies = generator.run_with_failures()
        if saved_files:
            logger.info("⏰ [Bithumb 24h 분석] %d건 생성 완료: %s", len(saved_files), ", ".join(os.path.basename(p) for p in saved_files))
            if telegram:
                msg = (
                    f"⏱️ [빗썸 24h 수동 종목 분석 보고서 자동 생성]\n"
                    f"총 {len(saved_files)}개 종목 분석이 완료되어 24h 디렉터리 및 대시보드에 반영되었습니다.\n"
                    + "\n".join(f"• {os.path.basename(p)}" for p in saved_files)
                )
                if failed_currencies:
                    msg += f"\n\n⚠️ 생성 실패 종목({len(failed_currencies)}개: {', '.join(failed_currencies)})은 1시간 뒤 자동 재시도됩니다."
                telegram.send_message(msg)
        elif failed_currencies:
            logger.warning("⏰ [Bithumb 24h 분석] 모든 종목 생성 실패 (%s) -> 1시간 뒤 재시도 예정", ", ".join(failed_currencies))
            if telegram:
                telegram.send_message(f"⚠️ [빗썸 24h 분석 보고서] 대상 종목({', '.join(failed_currencies)}) 분석에 실패하여 1시간 뒤 재시도합니다.")
        return saved_files, failed_currencies
    except Exception as exc:
        logger.error("빗썸 24h 수동 종목 분석 보고서 생성 실패: %s", exc, exc_info=True)
        return [], ["ALL"]


BITHUMB_BOOTSTRAP_PROFILE = ExchangeBootstrapProfile(
    exchange_key="bithumb",
    migration_base_dir=DATA_DIR,
    data_dir=DATA_DIR,
    heartbeat_bot_name="bithumb",
    internal_port_env_key="BITHUMB_INTERNAL_PORT",
    internal_port_default=17979,
    internal_api_title="Bithumb Trading Core API",
    scheduler_cycle_job_id="run_trading_cycle",
    scheduler_morning_job_id="morning_daily_report",
    scheduler_24h_report_job_id="bithumb_24h_manual_analysis_report",
    startup_banner_lines=("  Bithumb AI Pro Quant Trading Bot v5.0 가동 시작",),
    shutdown_start_message="🛑 프로세스 종료 시그널 감지. 자원을 안전하게 해제합니다...",
    shutdown_complete_message="✅ 빗썸 봇 모든 자원 정상 해제 완료",
    catch_main_loop_exceptions=True,
)


def main():
    bootstrap = TradingBotBootstrap(
        BITHUMB_BOOTSTRAP_PROFILE,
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
            run_24h_analysis_report=run_bithumb_24h_analysis_report,
        ),
    )
    bootstrap.run()


if __name__ == "__main__":
    main()
