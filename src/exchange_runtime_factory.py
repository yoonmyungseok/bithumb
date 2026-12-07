"""거래소별 독립 데이터 경로와 스코프를 강제해 핵심 안전 컴포넌트를 조립하는 공통 팩토리."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from chart_renderer import ChartRenderer
from db_manager import DatabaseManager, get_db_manager, get_exchange_db_path
from order_safety import (
    AckReconcileScheduler,
    CooldownManager,
    OrderFillProcessor,
    OrderJournal,
    RiskGuard,
    RiskOffLossReentryGuard,
    SafeOrderExecutor,
)
from risk_manager import DailyRiskManager, TrailingStopTracker
from strategy_engine import StrategyPolicy
from telegram_alert import TelegramAlert
from trade_memory import TradeMemoryManager


@dataclass
class CoreSafetyComponents:
    """거래소 단일 인스턴스가 소유하는 격리된 안전·저장 컴포넌트 묶음."""

    chart_renderer: ChartRenderer
    trade_memory: TradeMemoryManager
    order_journal: OrderJournal
    ack_reconcile_scheduler: AckReconcileScheduler
    order_executor: SafeOrderExecutor
    cooldown_manager: CooldownManager
    risk_guard: RiskGuard
    trailing_tracker: TrailingStopTracker
    risk_manager: DailyRiskManager
    decision_db: DatabaseManager
    risk_off_loss_reentry_guard: RiskOffLossReentryGuard
    telegram: TelegramAlert
    fill_processor: OrderFillProcessor


def build_core_safety_components(
    *,
    exchange_scope: str,
    data_dir: str,
    min_order_krw: float,
    max_open_positions: int,
    max_position_pct: float,
    max_total_exposure_pct: float,
    max_order_krw: float,
    max_swing_positions: int,
    max_new_listing_positions: int,
    trailing_start_pct: float,
    trailing_stop_pct: float,
    max_daily_loss_pct: float,
    telegram_bot_token: str,
    telegram_chat_id: str,
    legacy_exchange: str | None = None,
    reentry_guard_kwargs: dict[str, Any] | None = None,
) -> CoreSafetyComponents:
    """지정한 exchange_scope와 data_dir로 격리된 핵심 트레이딩 안전 컴포넌트를 생성한다."""
    scope = str(exchange_scope).strip().lower()
    chart_renderer = ChartRenderer()
    tm_kwargs: dict[str, Any] = {"data_dir": data_dir, "exchange_scope": scope}
    if legacy_exchange is not None:
        tm_kwargs["legacy_exchange"] = legacy_exchange
    trade_memory = TradeMemoryManager(**tm_kwargs)
    order_journal = OrderJournal(data_dir=data_dir, exchange_scope=scope)
    ack_reconcile_scheduler = AckReconcileScheduler()
    order_executor = SafeOrderExecutor(order_journal, ack_reconcile_scheduler=ack_reconcile_scheduler)
    cooldown_manager = CooldownManager(
        default_sl_cooldown=StrategyPolicy.COOLDOWN_STOP_LOSS_SEC,
        default_tp_cooldown=StrategyPolicy.COOLDOWN_TP_SEC,
        default_time_stop_cooldown=StrategyPolicy.COOLDOWN_TIME_STOP_SEC,
        daily_loss_cooldown=StrategyPolicy.COOLDOWN_DAILY_LOSS_LIMIT_SEC,
        max_daily_losses_per_market=StrategyPolicy.MAX_DAILY_LOSSES_PER_MARKET,
        data_dir=data_dir,
    )
    risk_guard = RiskGuard(
        min_order_krw=min_order_krw,
        max_open_positions=max_open_positions,
        max_position_pct=max_position_pct,
        max_total_exposure_pct=max_total_exposure_pct,
        max_order_krw=max_order_krw,
        max_swing_positions=max_swing_positions,
        max_new_listing_positions=max_new_listing_positions,
        dynamic_slots_enabled=StrategyPolicy.is_dynamic_slots_enabled(scope),
    )
    trailing_tracker = TrailingStopTracker(
        start_profit_pct=trailing_start_pct,
        trailing_drop_pct=trailing_stop_pct,
        data_dir=data_dir,
        exchange=scope,
    )
    risk_manager = DailyRiskManager(max_loss_pct=max_daily_loss_pct, data_dir=data_dir, exchange=scope)
    decision_db = get_db_manager(get_exchange_db_path(data_dir))
    guard_opts = dict(reentry_guard_kwargs or {"data_dir": data_dir, "exchange": scope})
    risk_off_loss_reentry_guard = RiskOffLossReentryGuard(**guard_opts)
    telegram = TelegramAlert(telegram_bot_token, telegram_chat_id)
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
    return CoreSafetyComponents(
        chart_renderer=chart_renderer,
        trade_memory=trade_memory,
        order_journal=order_journal,
        ack_reconcile_scheduler=ack_reconcile_scheduler,
        order_executor=order_executor,
        cooldown_manager=cooldown_manager,
        risk_guard=risk_guard,
        trailing_tracker=trailing_tracker,
        risk_manager=risk_manager,
        decision_db=decision_db,
        risk_off_loss_reentry_guard=risk_off_loss_reentry_guard,
        telegram=telegram,
        fill_processor=fill_processor,
    )
