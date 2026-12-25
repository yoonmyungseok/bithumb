import logging
import os
import threading
import time
from typing import Any, Callable

from ai_provider import AIProviderTelemetry
from confirmed_fill_performance import build_confirmed_fill_report
from gemini_telemetry import GeminiTelemetry
from groq_telemetry import GroqTelemetry
from market_intelligence import MarketIntelligenceService
from operational_quality import build_slippage_enforcement_readiness
from order_safety import OrderJournal, SafeOrderExecutor
from position_guard import calculate_bot_equity
from risk_controls import RiskGuard
from risk_manager import (
    DailyRiskManager,
    TrailingStopTracker,
    _fetch_held_prices,
    build_candidates_data,
    build_positions_data,
    calculate_total_equity,
    filter_small_manual_holdings,
    get_excluded_manual_holdings,
    get_fear_and_greed_index,
    get_held_markets,
    get_kst_now_str,
)
from runtime_config import CommonConfigManager
from strategy_engine import StrategyPolicy, get_new_listing_alpha_threshold
from telegram_alert import TelegramAlert
from trade_memory import TradeMemoryManager

logger = logging.getLogger(__name__)


class BotController:
    """
    텔레그램 양방향 명령어(/status, /balance, /panic, /pause, /resume) 처리 및
    웹 대시보드 API 데이터 캐시 공급자
    """

    def __init__(
        self,
        exchange_factory: Callable[[], Any],
        order_executor: SafeOrderExecutor,
        order_journal: OrderJournal,
        risk_manager: DailyRiskManager,
        trailing_tracker: TrailingStopTracker,
        trade_memory: TradeMemoryManager,
        telegram: TelegramAlert,
        get_is_paused: Callable[[], bool],
        set_is_paused: Callable[[bool], None],
        latest_strategies: dict[str, dict[str, Any]] | None = None,
        exchange_name: str = "업비트",
        web_port: int = 7979,
        get_feed_health: Callable[[], dict[str, Any]] | None = None,
        risk_guard: RiskGuard | None = None,
        get_private_ws_health: Callable[[], dict[str, Any]] | None = None,
        get_position_check_observation: Callable[[set[str]], dict[str, Any]] | None = None,
        fill_processor: Any | None = None,
        realtime_engine: Any | None = None,
    ):
        self.get_exchange = exchange_factory
        self.order_executor = order_executor
        self.order_journal = order_journal
        self.risk_manager = risk_manager
        self.trailing_tracker = trailing_tracker
        self.trade_memory = trade_memory
        self.telegram = telegram
        self.get_is_paused = get_is_paused
        self.set_is_paused = set_is_paused
        self.latest_strategies = latest_strategies if latest_strategies is not None else {}
        self.exchange_name = exchange_name
        self.web_port = web_port
        # 웹소켓 구현에 직접 결합하지 않고, 호출자가 제공한 읽기 전용 상태만 사용한다.
        self.get_feed_health = get_feed_health
        self.get_private_ws_health = get_private_ws_health
        self.get_position_check_observation = get_position_check_observation
        self.risk_guard = risk_guard
        self.fill_processor = fill_processor
        self.realtime_engine = realtime_engine
        self.start_time = time.time()
        self._last_dashboard_fetch_ts: float = 0.0
        self._dashboard_cache_lock = threading.Lock()
        self.latest_dashboard_data: dict[str, Any] = {
            "status_snapshot_generated_at": None,
            "total_equity": 0,
            "krw_available": 0,
            "daily_start_equity": 0,
            "daily_pnl_krw": 0,
            "daily_pnl_pct": 0.0,
            "realized_pnl_krw": 0,
            "total_trades": 0,
            "win_trades": 0,
            "win_rate": 0.0,
            "position_win_rate": 0.0,
            "total_positions": 0,
            "kill_switch_active": False,
            "kill_switch_latched_date": "",
            "unknown_orders_count": 0,
            "safety": {
                "entry_ready": False,
                "entry_block_reasons": ["대시보드 상태 초기화 대기"],
                "entry_blocking_markets": [],
                "order_status_counts": {},
                "feed": {"is_healthy": False, "status": "DATA_UNAVAILABLE"},
                "private_ws": {"is_connected": False, "status": "UNAVAILABLE", "pending_order_events": 0},
            },
            "policy": {},
            "fear_and_greed": "50점 (중립)",
            "btc_regime": "NORMAL",
            "btc_regime_desc": "🟢 정상장",
            "bot_state": "🟢 정상 가동 중",
            "market_intelligence": {},
            "positions": [],
            "candidates": [],
            "recent_trades": [],
            "recent_orders": [],
            "recent_decisions": [],
            "decision_summary": {},
        }

    def _get_feed_health(self) -> dict[str, Any]:
        """시세 스트림 상태를 안전하게 읽고, 확인 불가 시 매수 불가로 반환한다."""
        if self.get_feed_health is None:
            return {"is_healthy": False, "status": "DATA_UNAVAILABLE", "message": "시세 상태 공급자 없음"}
        try:
            health = self.get_feed_health()
            if isinstance(health, dict):
                return dict(health)
        except Exception as exc:
            logger.debug("대시보드 시세 상태 조회 예외: %s", exc)
        return {"is_healthy": False, "status": "DATA_UNAVAILABLE", "message": "시세 상태 확인 실패"}

    def _get_private_ws_health(self) -> dict[str, Any]:
        """Private 주문·체결 스트림 상태를 읽기 전용으로 조회한다."""
        if self.get_private_ws_health is None:
            return {"is_connected": False, "is_running": False, "status": "UNAVAILABLE", "pending_order_events": 0}
        try:
            health = self.get_private_ws_health()
            if isinstance(health, dict):
                return dict(health)
        except Exception as exc:
            logger.debug("대시보드 Private WS 상태 조회 예외: %s", exc)
        return {"is_connected": False, "is_running": False, "status": "UNAVAILABLE", "pending_order_events": 0}

    def _build_safety_data(self, orders: list[dict[str, Any]]) -> dict[str, Any]:
        """신규 매수 안전 게이트와 사람이 읽을 수 있는 차단 사유를 함께 만든다."""
        status_counts: dict[str, int] = {}
        for order in orders:
            status = str(order.get("status", "UNKNOWN") or "UNKNOWN").upper()
            status_counts[status] = status_counts.get(status, 0) + 1

        feed = self._get_feed_health()
        private_ws = self._get_private_ws_health()
        block_reasons: list[str] = []
        if self.get_is_paused():
            block_reasons.append("봇이 일시정지 상태")
        if self.risk_manager.kill_switch_active:
            block_reasons.append("일일 손실 킬스위치 활성화")
        if not self.order_journal.is_entry_ready():
            suspend_reason = str(
                getattr(self.order_journal, "reconciliation_metrics", {}).get("last_suspend_reason", "")
            )
            if suspend_reason == "private_ws_queue_full":
                block_reasons.append("Private WebSocket 이벤트 큐 포화")
            else:
                block_reasons.append("초기 주문 체결 대사 미완료")
        valuation_check = getattr(self.order_journal, "is_valuation_ready", None)
        if callable(valuation_check) and not valuation_check():
            block_reasons.append("잔고 또는 보유 종목 시세 평가 불완전")
        if status_counts.get("RECONCILIATION_PENDING", 0) > 0:
            block_reasons.append(f"체결 대사 진행 주문 {status_counts['RECONCILIATION_PENDING']}건")
        if status_counts.get("UNKNOWN", 0) > 0:
            block_reasons.append(f"확인 불가 주문 {status_counts['UNKNOWN']}건")
        if not bool(feed.get("is_healthy", False)):
            block_reasons.append(f"시세 스트림 비정상 ({feed.get('status', 'DATA_UNAVAILABLE')})")

        blocking_markets: list[str] = []
        if hasattr(self.order_journal, "get_entry_blocking_markets"):
            try:
                blocking_markets = list(self.order_journal.get_entry_blocking_markets())
            except Exception as exc:
                logger.debug("대사 차단 마켓 조회 예외: %s", exc)

        return {
            # 화면의 매수 가능 표시는 엔진의 대사 상태와 운영 안전 조건을 모두 만족할 때만 켠다.
            "entry_ready": len(block_reasons) == 0,
            "entry_block_reasons": block_reasons,
            "entry_blocking_markets": blocking_markets,
            # 구형 테스트 더블과의 호환을 위해 상태 필드가 없으면 보수적으로 PENDING으로 처리한다.
            "reconciliation_state": getattr(self.order_journal, "reconciliation_state", "PENDING"),
            "order_status_counts": status_counts,
            "unknown_orders_count": status_counts.get("UNKNOWN", 0),
            "reconciliation_pending_count": status_counts.get("RECONCILIATION_PENDING", 0),
            # REST 백필의 최근 성공·실패 결과를 화면/API 소비자에게 그대로 전달한다.
            "reconciliation_metrics": dict(getattr(self.order_journal, "reconciliation_metrics", {})),
            "feed": feed,
            "private_ws": private_ws,
        }

    @staticmethod
    def _build_policy_data() -> dict[str, Any]:
        """화면 안내가 코드 정책과 어긋나지 않도록 SSOT 값을 전달한다."""
        return {
            "partial_tp_1_pct": StrategyPolicy.PARTIAL_TP_1_PCT,
            "partial_tp_1_ratio": StrategyPolicy.PARTIAL_TP_1_RATIO,
            "partial_tp_2_pct": StrategyPolicy.PARTIAL_TP_2_PCT,
            "partial_tp_2_ratio": StrategyPolicy.PARTIAL_TP_2_RATIO,
            "breakeven_stop_pct": StrategyPolicy.BREAKEVEN_STOP_PCT,
            "trailing_start_pct": StrategyPolicy.TRAILING_START_PCT,
            "trailing_drop_pct": StrategyPolicy.TRAILING_DROP_PCT,
            "min_profit_buffer_pct": StrategyPolicy.MIN_PROFIT_BUFFER_PCT,
            "time_stop_seconds_normal": StrategyPolicy.TIME_STOP_SECONDS_NORMAL,
            "time_stop_seconds_risk_off": StrategyPolicy.TIME_STOP_SECONDS_RISK_OFF,
            "stop_loss_pct": StrategyPolicy.STOP_LOSS_PCT,
            "alpha_buy_threshold_normal": StrategyPolicy.ALPHA_BUY_THRESHOLD_NORMAL,
            "alpha_buy_threshold_risk_off": StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF,
            "new_listing_alloc_ratio": StrategyPolicy.NEW_LISTING_ALLOC_RATIO,
            "new_listing_stop_loss_pct": StrategyPolicy.NEW_LISTING_STOP_LOSS_PCT,
            "new_listing_hard_stop_pct": StrategyPolicy.NEW_LISTING_HARD_STOP_PCT,
            "new_listing_time_stop_seconds": StrategyPolicy.NEW_LISTING_TIME_STOP_SECONDS,
            "new_listing_early_exit_seconds": StrategyPolicy.NEW_LISTING_EARLY_EXIT_SECONDS,
            "new_listing_alpha_threshold_normal": get_new_listing_alpha_threshold("NORMAL", is_night=False),
            "new_listing_alpha_threshold_night": get_new_listing_alpha_threshold("NORMAL", is_night=True),
            "new_listing_reentry_cooldown_sec": StrategyPolicy.NEW_LISTING_REENTRY_COOLDOWN_SEC,
            "new_listing_max_open_positions": StrategyPolicy.NEW_LISTING_MAX_OPEN_POSITIONS,
        }

    def cancel_bot_open_orders(self, market: str | None = None) -> int:
        # 실시간 엔진이 연결되어 있으면 단일 구현에 위임해 체결 대사(fill_processor) 누락을 방지한다.
        if self.realtime_engine is not None and callable(getattr(self.realtime_engine, "cancel_bot_open_orders", None)):
            return int(self.realtime_engine.cancel_bot_open_orders(market))
        canceled = 0
        try:
            exchange = self.get_exchange()
            open_orders = exchange.get_open_orders(market=market)
            for order in open_orders:
                o_id = order.get("uuid") or order.get("order_id", "")
                if o_id and self.order_journal.is_managed_order(o_id):
                    exchange.cancel_order(o_id)
                    # 취소 직전 부분 체결 유실을 막기 위해 즉시 CANCELED로 확정하지 않고 REST 단건 대사로 확정한다.
                    self.order_journal.mark_by_uuid(o_id, "RECONCILIATION_PENDING")
                    reconcile_fn = getattr(self.order_journal, "reconcile_client_order", None)
                    get_order = getattr(exchange, "get_order", None)
                    ord_obj = self.order_journal.get_order_by_uuid(o_id)
                    cid = (ord_obj or {}).get("client_order_id", "")
                    if callable(reconcile_fn) and callable(get_order) and cid:
                        try:
                            reconcile_fn(
                                cid,
                                get_order,
                                getattr(exchange, "get_order_by_client_id", None),
                                fill_processor=self.fill_processor,
                            )
                        except TypeError:
                            reconcile_fn(
                                cid,
                                get_order,
                                getattr(exchange, "get_order_by_client_id", None),
                            )
                        except Exception as rec_exc:
                            logger.warning(f"취소 주문 단건 REST 대사 실패 ({o_id}): {rec_exc}")
                    canceled += 1
        except Exception as e:
            logger.warning(f"미체결 주문 취소 중 오류 ({market}): {e}")
        return canceled

    def get_status_message(self) -> str:
        now_str = get_kst_now_str()
        try:
            exchange = self.get_exchange()
            fng = get_fear_and_greed_index()
            balances = exchange.get_balances()
            held_price_map = _fetch_held_prices(filter_small_manual_holdings(balances, self.order_journal, self.trailing_tracker), exchange)
            bot_equity = calculate_bot_equity(
                balances,
                held_price_map,
                order_journal=self.order_journal,
                trailing_tracker=self.trailing_tracker,
            )
            krw_avail = balances.get("KRW", {}).get("balance", 0.0)
            daily_pnl_krw = bot_equity - self.risk_manager.daily_start_equity
            daily_pnl_pct = (
                (daily_pnl_krw / self.risk_manager.daily_start_equity * 100)
                if self.risk_manager.daily_start_equity > 0
                else 0.0
            )
            held = get_held_markets(
                balances,
                exchange,
                price_map=held_price_map,
                order_journal=self.order_journal,
                trailing_tracker=self.trailing_tracker,
            )
            held_str = ", ".join(held) if held else "없음 (100% 현금)"

            state_badge = "⏸️ 일시정지 중 (관망)" if self.get_is_paused() else "🟢 정상 가동 중"

            return (
                f"📊 <b>[{self.exchange_name} AI 퀀트 봇 실시간 종합 대시보드]</b>\n\n"
                f"• <b>봇 상태:</b> {state_badge}\n"
                f"• <b>총 평가 자산:</b> {bot_equity:,.0f} KRW\n"
                f"• <b>가용 원화 잔고:</b> {krw_avail:,.0f} KRW\n"
                f"• <b>금일 자산 변동:</b> {daily_pnl_krw:+,.0f} KRW ({daily_pnl_pct:+.2f}%)\n"
                f"• <b>금일 확정 실현 손익:</b> {self.risk_manager.realized_pnl_krw:+,.0f} KRW (거래 {self.risk_manager.total_trades_today}회, 자정 리셋)\n"
                f"• <b>현재 보유 종목:</b> {held_str}\n"
                f"• <b>크립토 공포/탐욕 지수:</b> {fng['desc']}\n"
                f"• <b>웹소켓 스트리밍:</b> ⚡ 0.1초 실시간 체결 감시 가동 중\n"
                f"• <b>웹 대시보드:</b> <code>http://localhost:{self.web_port}</code>\n"
                f"• <b>조회 일시:</b> {now_str}"
            )
        except Exception as e:
            return f"❌ 상태 조회 실패: {e}"

    def get_balance_message(self) -> str:
        now_str = get_kst_now_str()
        try:
            exchange = self.get_exchange()
            balances = exchange.get_balances()
            lines = [f"💰 <b>[{self.exchange_name} 실시간 계좌 잔고 상세 내역]</b>\n"]
            krw = balances.get("KRW", {})
            lines.append(f"• <b>KRW (원화):</b> {krw.get('balance', 0.0):,.0f}원 (주문중: {krw.get('locked', 0.0):,.0f}원)")

            excluded = get_excluded_manual_holdings()
            for cur, info in balances.items():
                if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
                    continue
                bal = info.get("balance", 0.0) + info.get("locked", 0.0)
                if bal > 0:
                    avg_p = info.get("avg_buy_price", 0.0)
                    try:
                        cur_p = exchange.get_current_price(f"KRW-{cur}")
                        val = bal * cur_p
                        pnl = ((cur_p - avg_p) / avg_p * 100) if avg_p > 0 else 0.0
                        k_name = exchange.get_korean_name(f"KRW-{cur}")
                        lines.append(f"• <b>{k_name}({cur}):</b> {bal:.6f}개 (평가: {val:,.0f}원 / 수익률: {pnl:+.2f}%)")
                    except Exception:
                        lines.append(f"• <b>{cur}:</b> {bal:.6f}개")
            lines.append(f"\n• 기준 일시: {now_str}")
            return "\n".join(lines)
        except Exception as e:
            return f"❌ 잔고 조회 실패: {e}"

    def execute_panic_sell(self) -> str:
        from position_guard import is_exit_allowed

        now_str = get_kst_now_str()
        logger.warning(f"🚨 [{self.exchange_name} 긴급 매도 명령 수신!] 봇 관리 보유 종목 전량 시장가 매도 진행 (수동 종목 완전 격리)")
        self.set_is_paused(True)

        try:
            exchange = self.get_exchange()
            balances = exchange.get_balances()
            sold_list = []
            excluded = get_excluded_manual_holdings()

            for cur, info in list(balances.items()):
                if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
                    continue
                if not isinstance(info, dict):
                    continue
                avail = float(info.get("balance", 0.0) or 0.0)
                locked = float(info.get("locked", 0.0) or 0.0)
                if avail + locked <= 0.0:
                    continue
                market = f"KRW-{cur}"
                # 수동 매수 종목은 긴급 매도 경로에서도 절대 매도하지 않는다.
                if not is_exit_allowed(market, self.order_journal, self.trailing_tracker):
                    logger.info(f"🛡️ [{market}] 수동 관리 종목으로 긴급 매도 대상에서 제외합니다.")
                    continue
                if not self.trailing_tracker.acquire_exit_lock(market):
                    logger.info(f"⏳ [{market}] 다른 경로에서 청산 진행 중이므로 긴급 매도를 건너뜁니다.")
                    continue
                try:
                    canceled_cnt = self.cancel_bot_open_orders(market)
                    sell_vol = avail
                    avg_buy_p = float(info.get("avg_buy_price", 0.0) or 0.0)
                    # 미체결 취소로 잠금이 풀린 잔고를 반영하기 위해 잔고를 재조회한다.
                    if canceled_cnt > 0:
                        refreshed = exchange.get_balances() or {}
                        ref_info = refreshed.get(cur) if isinstance(refreshed, dict) else None
                        if isinstance(ref_info, dict):
                            sell_vol = float(ref_info.get("balance", sell_vol) or 0.0)
                            avg_buy_p = float(ref_info.get("avg_buy_price", avg_buy_p) or avg_buy_p)
                    # 혼합 보유 종목은 주문 저널의 봇 순보유 수량을 초과 매도하지 않는다.
                    get_bot_vol = getattr(self.order_journal, "get_bot_position_volume", None)
                    if callable(get_bot_vol):
                        try:
                            bot_vol = float(get_bot_vol(market) or 0.0)
                            if bot_vol > 0.0:
                                sell_vol = min(sell_vol, bot_vol)
                        except (TypeError, ValueError):
                            pass
                    if hasattr(exchange, "round_volume") and callable(getattr(exchange, "round_volume")):
                        sell_vol = float(exchange.round_volume(market, sell_vol))
                    if sell_vol <= 0.0:
                        continue
                    price = float(exchange.get_current_price(market) or 0.0)
                    if price > 0.0 and sell_vol * price >= 4000.0:
                        get_pos_id = getattr(self.order_journal, "get_active_position_id", None)
                        pos_id = (get_pos_id(market) if callable(get_pos_id) else None) or market
                        self.order_executor.submit(
                            exchange,
                            market=market,
                            side="ask",
                            volume=sell_vol,
                            ord_type="market",
                            position_id=pos_id,
                            expected_price=price,
                            exit_reason="PANIC_SELL",
                            avg_buy_price=avg_buy_p if avg_buy_p > 0.0 else None,
                            exchange_name=self.exchange_name,
                        )
                        k_name = exchange.get_korean_name(market)
                        sold_list.append(f"{k_name}({cur}) {sell_vol:.4f}개")
                        # 긴급 매도도 접수 성공만으로 포지션 상태를 지우지 않는다.
                        # 후속 REST/Private WebSocket 체결 대사가 정리 경계를 결정한다.
                except Exception as e:
                    logger.error(f"긴급 매도 실패 ({cur}): {e}")
                finally:
                    self.trailing_tracker.release_exit_lock(market)

            sold_str = ", ".join(sold_list) if sold_list else "매도 대상 없음 (이미 현금 100%)"
            return (
                f"🚨 <b>[{self.exchange_name} 긴급 전량 매도 및 100% 현금화 완료]</b>\n\n"
                f"• <b>매도 내역:</b> {sold_str}\n"
                f"• <b>봇 상태:</b> ⏸️ 자동매매 일시정지됨\n"
                f"• <b>일시:</b> {now_str}\n\n"
                f"💡 <i>매매를 다시 시작하려면 <code>/resume</code> 또는 [재개] 버튼을 누르세요.</i>"
            )
        except Exception as e:
            return f"❌ 긴급 매도 실패: {e}"

    def pause_bot(self) -> str:
        self.set_is_paused(True)
        now_str = get_kst_now_str()
        logger.info("⏸️ [원격 제어] 봇 일시정지 (신규 매수 중단)")
        return (
            f"⏸️ <b>[자동매매 일시정지 완료]</b>\n\n"
            f"• 신규 매수가 중단되고 관망 모드로 전환되었습니다.\n"
            f"• 기존 보유 중인 코인의 손절/트레일링 익절은 정상 가동됩니다.\n"
            f"• <b>일시:</b> {now_str}"
        )

    def resume_bot(self) -> str:
        self.set_is_paused(False)
        now_str = get_kst_now_str()
        logger.info("▶️ [원격 제어] 봇 자동매매 정상 재개")
        return (
            f"▶️ <b>[자동매매 정상 재개 완료]</b>\n\n"
            f"• 5분 주기 AI 퀀트 분석 및 신규 급등주 매매가 재개되었습니다.\n"
            f"• <b>일시:</b> {now_str}"
        )

    def restore_missing_position_strategies(self, held_markets: list[str]) -> int:
        """재시작 직후 보유 중이나 latest_strategies가 없는 종목을 주문 저널 스냅샷으로 복원"""
        restored = 0
        for market in held_markets:
            if market in self.latest_strategies:
                continue
            entry_snapshot = None
            if hasattr(self.order_journal, "get_last_entry_strategy"):
                try:
                    entry_snapshot = self.order_journal.get_last_entry_strategy(market)
                except Exception:
                    pass
            if not entry_snapshot and hasattr(self.order_journal, "orders"):
                try:
                    for o in reversed(self.order_journal.orders):
                        if o.get("market") == market and str(o.get("side", "")).lower() in ("bid", "buy", "매수") and o.get("status") in ("FILLED", "DONE"):
                            entry_snapshot = o.get("entry_strategy_snapshot")
                            if entry_snapshot:
                                break
                except Exception:
                    pass
            # 진입 전략 스냅샷이 없더라도 트레일링 추적기의 모드 또는 메이저 여부로 전략 복원
            strat_mode = ""
            if entry_snapshot:
                strat_mode = entry_snapshot.get("strategy_mode", "")
            if not strat_mode and hasattr(self, "trailing_tracker"):
                strat_mode = getattr(self.trailing_tracker, "get_strategy_mode", lambda m: "")(market)
            if not strat_mode:
                strat_mode = "SWING" if market.upper() in ("KRW-BTC", "KRW-ETH", "KRW-SOL") else "SCALP"

            target_p = float(entry_snapshot.get("target_price", 0.0) or 0.0) if entry_snapshot else 0.0
            stop_l = float(entry_snapshot.get("stop_loss", 0.0) or 0.0) if entry_snapshot else 0.0
            reason_txt = entry_snapshot.get("entry_reason", "기보유 포지션 퀀트 감시") if entry_snapshot else f"[{strat_mode}] 보유 포지션 실시간 퀀트 감시"

            self.latest_strategies[market] = {
                "action": "HOLD",
                "target_price": target_p,
                "stop_loss": stop_l,
                "reason": reason_txt,
                "alpha_score": int(entry_snapshot.get("alpha_score", 70) or 70) if entry_snapshot else 70,
                "indicators": entry_snapshot.get("indicators", {}) if entry_snapshot else {},
                "strategy_mode": strat_mode,
                "allow_buy": False,
                "restored_from_order_journal": True,
            }
            restored += 1
            logger.info("[%s] 재시작 후 주문 저널의 진입 전략(%s)을 대시보드에 복원했습니다.", market, strat_mode)
        return restored

    def get_dashboard_data(self) -> dict[str, Any]:
        """웹 대시보드 프론트엔드 실시간 API 데이터 반환 (3.0초 캐싱으로 거래소 Rate Limit 및 지연 방지)"""
        now = time.time()
        # 0원 스냅샷도 유효하다. 캐시 만료와 화면 표시 시각에 서로 다른 시계를 사용한다.
        if self._last_dashboard_fetch_ts > 0.0 and time.monotonic() - self._last_dashboard_fetch_ts < 3.0:
            return self.latest_dashboard_data

        if not self._dashboard_cache_lock.acquire(blocking=True, timeout=0.5):
            return self.latest_dashboard_data

        try:
            exchange = self.get_exchange()
            fng = get_fear_and_greed_index()
            balances = exchange.get_balances()
            held_price_map = _fetch_held_prices(filter_small_manual_holdings(balances, self.order_journal, self.trailing_tracker), exchange)
            total_equity = calculate_total_equity(balances, exchange, price_map=held_price_map)
            krw_avail = balances.get("KRW", {}).get("balance", 0.0)
            bot_equity = calculate_bot_equity(
                balances,
                held_price_map,
                order_journal=self.order_journal,
                trailing_tracker=self.trailing_tracker,
            )
            manual_isolated_equity = max(0.0, total_equity - bot_equity)

            # 장중 입출금 및 초기 입금 기준자산 실시간 보정 (수동 격리 종목 완전 배제)
            # 화면 조회의 별도 시세가 불완전할 수 있으므로 기준 자산은 거래 사이클에서만 갱신한다.

            daily_pnl_krw = bot_equity - self.risk_manager.daily_start_equity
            daily_pnl_pct = (
                (daily_pnl_krw / self.risk_manager.daily_start_equity * 100)
                if self.risk_manager.daily_start_equity > 0
                else 0.0
            )

            total_t = self.risk_manager.total_trades_today
            win_t = self.risk_manager.win_trades_today
            win_rate = (win_t / total_t * 100) if total_t > 0 else 0.0

            state_badge = "⏸️ 일시정지 중" if self.get_is_paused() else "🟢 정상 가동 중"

            # 1. 포지션 및 후보군 데이터 (수동 격리 종목 완전 배제)
            held_markets = get_held_markets(
                balances,
                exchange,
                price_map=held_price_map,
                order_journal=self.order_journal,
                trailing_tracker=self.trailing_tracker,
            )
            if hasattr(self.trailing_tracker, "_load_state"):
                try:
                    self.trailing_tracker._load_state()
                except Exception:
                    pass
            self.restore_missing_position_strategies(held_markets)
            positions_data = build_positions_data(
                balances,
                exchange,
                self.latest_strategies,
                price_map=held_price_map,
                order_journal=self.order_journal,
                trailing_tracker=self.trailing_tracker,
            )
            # 확정 체결 기반 보유 시간과 익절 단계를 덧붙인다. 수동 보유분에는 시간을 추정하지 않는다.
            for position in positions_data:
                market_key = str(position.get("market", "") or "")
                position["risk_state"] = self.trailing_tracker.get_position_dashboard_state(market_key, now=now)
                risk_state = position.get("risk_state") or {}
                # 전략 모드 결정 우선순위: trailing_tracker -> latest_strategies -> 메이저 여부(SWING) -> 기본값 SCALP
                mode_from_tracker = risk_state.get("strategy_mode")
                mode_from_strat = self.latest_strategies.get(market_key, {}).get("strategy_mode")
                if mode_from_tracker and mode_from_tracker != "SCALP":
                    eff_mode = mode_from_tracker
                elif mode_from_strat:
                    eff_mode = mode_from_strat
                elif market_key.upper() in ("KRW-BTC", "KRW-ETH", "KRW-SOL"):
                    eff_mode = "SWING"
                else:
                    eff_mode = mode_from_tracker or "SCALP"
                position["strategy_mode"] = eff_mode
                if isinstance(position.get("risk_state"), dict):
                    position["risk_state"]["strategy_mode"] = eff_mode
            candidates_data = build_candidates_data(balances, exchange, self.latest_strategies)

            tracker = self.trailing_tracker
            new_listing_fn = getattr(tracker, "get_new_listing_markets", None)
            new_listing_markets = new_listing_fn() if callable(new_listing_fn) else []
            risk_guard = getattr(self, "risk_guard", None)
            new_listing_slot_max = (
                risk_guard.max_new_listing_positions
                if risk_guard is not None and hasattr(risk_guard, "max_new_listing_positions")
                else StrategyPolicy.NEW_LISTING_MAX_OPEN_POSITIONS
            )

            # 2. 최근 완료 거래 내역
            recent_trades_data = []
            try:
                raw_trades = self.trade_memory.get_recent_trades(limit=10)
                for t in raw_trades:
                    t_copy = dict(t)
                    m = t.get("market", "")
                    t_copy["korean_name"] = exchange.get_korean_name(m) if m else ""
                    raw_review = t.get("lesson_review") if isinstance(t.get("lesson_review"), dict) else {}
                    lesson_source = str(t.get("lesson_source") or "template").strip().lower() or "template"
                    root_cause_tag = str(raw_review.get("root_cause_tag") or t.get("root_cause_tag") or "").strip().upper()
                    actionable_rule = str(raw_review.get("actionable_rule") or t.get("actionable_rule") or "").strip()
                    review_confidence = str(raw_review.get("confidence") or "").strip().upper()
                    reviewed_at = str(raw_review.get("reviewed_at") or "").strip()
                    t_copy["lesson_source"] = lesson_source
                    t_copy["lesson"] = str(t.get("lesson") or "").strip()
                    t_copy["root_cause_tag"] = root_cause_tag
                    t_copy["actionable_rule"] = actionable_rule
                    if raw_review:
                        t_copy["lesson_review"] = {
                            "root_cause_tag": root_cause_tag,
                            "actionable_rule": actionable_rule,
                            "confidence": review_confidence,
                            "provider": str(raw_review.get("provider") or lesson_source).strip().lower(),
                            "model": str(raw_review.get("model") or "").strip(),
                            "reviewed_at": reviewed_at,
                        }
                    recent_trades_data.append(t_copy)
            except Exception as e:
                logger.debug(f"대시보드 최근 거래 로드 예외: {e}")

            # 3. 주문 저널
            recent_orders_data = []
            try:
                raw_orders = self.order_journal.get_recent_orders(limit=10)
                for o in raw_orders:
                    m = o.get("market", "")
                    recent_orders_data.append({
                        "client_order_id": o.get("client_order_id", ""),
                        "market": m,
                        "korean_name": exchange.get_korean_name(m) if m else "",
                        "side": o.get("side", ""),
                        "status": o.get("status", ""),
                        "price": float(o.get("price", 0.0) or 0.0),
                        "avg_price": float(o.get("avg_price", 0.0) or 0.0),
                        "executed_volume": float(o.get("executed_volume", 0.0) or 0.0),
                        "volume": float(o.get("volume", 0.0) or 0.0),
                        "remaining_volume": float(o.get("remaining_volume", 0.0) or 0.0),
                        "fee": float(o.get("fee", 0.0) or 0.0),
                        "slippage_bps": float(o.get("slippage_bps", 0.0) or 0.0),
                        "ord_type": o.get("ord_type", "market"),
                        "timestamp": o.get("updated_at") or o.get("created_at", ""),
                        "created_at": o.get("created_at", ""),
                        "updated_at": o.get("updated_at", ""),
                    })
            except Exception as e:
                logger.debug(f"대시보드 주문 저널 로드 예외: {e}")

            # 4. 일일 자산 변동 및 성과 이력 (Daily Stats History)
            daily_history_data: list[dict[str, Any]] = []
            try:
                db_history = self.risk_manager.db.get_daily_stats_history(self.risk_manager.exchange, limit=14)
                today_str = self.risk_manager.current_date_str or get_kst_now_str()[:10]
                found_today = False
                for row in db_history:
                    item = dict(row)
                    # 오늘 날짜는 실시간 최신 값으로 동기화
                    if item.get("date") == today_str:
                        item["start_equity"] = int(self.risk_manager.daily_start_equity)
                        item["realized_pnl_krw"] = int(self.risk_manager.realized_pnl_krw)
                        item["total_trades"] = total_t
                        item["win_trades"] = win_t
                        item["win_rate"] = round(win_rate, 1)
                        item["pnl_pct"] = round(daily_pnl_pct, 2)
                        item["kill_switch_active"] = bool(self.risk_manager.kill_switch_active)
                        found_today = True
                    daily_history_data.append(item)

                if not found_today and self.risk_manager.daily_start_equity > 0:
                    daily_history_data.insert(0, {
                        "exchange": self.risk_manager.exchange,
                        "date": today_str,
                        "start_equity": int(self.risk_manager.daily_start_equity),
                        "realized_pnl_krw": int(self.risk_manager.realized_pnl_krw),
                        "total_trades": total_t,
                        "win_trades": win_t,
                        "win_rate": round(win_rate, 1),
                        "pnl_pct": round(daily_pnl_pct, 2),
                        "kill_switch_active": bool(self.risk_manager.kill_switch_active),
                    })
            except Exception as e:
                logger.debug(f"대시보드 일일 통계 이력 로드 예외: {e}")

            # 5. 포지션 단위 통합 통계 및 UNKNOWN 주문 수
            pos_stats = self.trade_memory.get_position_level_stats() if hasattr(self.trade_memory, "get_position_level_stats") else {}
            unknown_count = sum(1 for o in self.order_journal.orders if o.get("status") == "UNKNOWN")
            safety_data = self._build_safety_data(self.order_journal.orders)
            safety_data["new_listing_slot_used"] = len(new_listing_markets)
            safety_data["new_listing_slot_max"] = new_listing_slot_max
            safety_data["new_listing_markets"] = new_listing_markets
            safety_data["new_listing_enabled"] = StrategyPolicy.is_new_listing_enabled()
            safety_data["new_listing_enforcement"] = StrategyPolicy.is_new_listing_enforcement_enabled()

            # 6. BTC 시장 레짐 정보 (트래커의 실제 최신 판정값을 반영하고 미설정 시 NORMAL 폴백)
            raw_regime = str(getattr(self.trailing_tracker, "current_btc_regime", "NORMAL") or "NORMAL").upper()
            btc_regime = raw_regime if raw_regime in ("BULL_TREND", "NORMAL", "SIDEWAYS", "RISK_OFF", "CRASH", "BEAR_VOLATILE") else "NORMAL"
            if btc_regime == "BULL_TREND":
                btc_threshold = StrategyPolicy.ALPHA_BUY_THRESHOLD_BULL
                btc_regime_desc = f"🚀 강세장 (진입 {btc_threshold}점+)"
                btc_reason = "BTC 강세 추세 유지"
            elif btc_regime == "CRASH":
                btc_threshold = StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF
                btc_regime_desc = "🚨 급락장 (신규 진입 전면 차단)"
                btc_reason = "BTC 급락/위기 국면"
            elif btc_regime in ("RISK_OFF", "BEAR_VOLATILE"):
                btc_threshold = StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF
                btc_regime_desc = f"🛡️ 약세/방어장 (진입 {btc_threshold}점+)"
                btc_reason = "BTC 약세/조정 국면"
            else:
                btc_threshold = StrategyPolicy.ALPHA_BUY_THRESHOLD_NORMAL
                btc_regime_desc = f"🟢 정상장 (진입 {btc_threshold}점+)"
                btc_reason = "BTC 정상 안정세"

            # 7. API 일일 사용량 및 텔레메트리
            exchange_telemetry = exchange.get_telemetry() if hasattr(exchange, "get_telemetry") else {}
            ai_telemetry = self._get_ai_telemetry()
            groq_telemetry = self._get_groq_telemetry()

            # 8. 거시 시장 인텔리전스 (Groq AI) 실시간 캐시 (15분 주기 유효 데이터)
            scope = (
                getattr(self, "exchange_key", None)
                or getattr(exchange, "exchange_name", None)
                or getattr(getattr(self, "exchange", None), "exchange_name", None)
                or getattr(getattr(self, "order_journal", None), "exchange_scope", None)
                or "upbit"
            )
            scope = str(scope).lower()
            market_intel = MarketIntelligenceService.get_instance(
                exchange_scope=scope
            ).get_latest_intelligence(max_age_sec=3600.0) or {}

            confirmed_fill_report: dict[str, Any] = {}
            try:
                report_exchange = "upbit"
                confirmed_fill_report = build_confirmed_fill_report(
                    data_dir=os.path.dirname(self.order_journal.path),
                    exchange=report_exchange,
                )
            except Exception as report_exc:
                logger.debug("확정 체결 성과 리포트 생성 예외: %s", report_exc)

            # 9. 최근 전략/AI 진입 및 필터 탈락 의사결정 피드 (거래소별 격리 DB 조회)
            recent_decisions_data: list[dict[str, Any]] = []
            decision_summary_data: dict[str, Any] = {}
            try:
                db_mgr = getattr(self.risk_manager, "db", None)
                decision_ex = getattr(self.risk_manager, "exchange", None) or scope
                if db_mgr is not None and hasattr(db_mgr, "get_recent_strategy_decisions"):
                    raw_decisions = db_mgr.get_recent_strategy_decisions(str(decision_ex), limit=30)
                    for dec in raw_decisions:
                        m = str(dec.get("market", "") or "")
                        payload = dec.get("payload") if isinstance(dec.get("payload"), dict) else {}
                        ts_val = float(dec.get("decision_ts", 0.0) or 0.0)
                        recent_decisions_data.append({
                            "decision_ts": ts_val,
                            "time_str": time.strftime("%H:%M:%S", time.localtime(ts_val)) if ts_val > 0 else "-",
                            "market": m,
                            "korean_name": exchange.get_korean_name(m) if m else "",
                            "action": dec.get("action", ""),
                            "policy_mode": dec.get("policy_mode", ""),
                            "block_reasons": dec.get("block_reasons", []),
                            "btc_regime": payload.get("btc_regime", ""),
                        })
                if db_mgr is not None and hasattr(db_mgr, "get_strategy_decision_summary"):
                    decision_summary_data = db_mgr.get_strategy_decision_summary(
                        str(decision_ex),
                        since_ts=now - 3600.0,
                    )
            except Exception as dec_exc:
                logger.debug("대시보드 전략 의사결정 피드 로드 예외: %s", dec_exc)

            position_check = None
            if self.get_position_check_observation is not None:
                try:
                    markets = {position["market"] for position in positions_data if position.get("market")}
                    position_check = self.get_position_check_observation(markets)
                except Exception:
                    # 관측 오류와 상태 스냅샷 갱신 실패를 구분한다.
                    logger.debug("실시간 손절 검사 관측값 확인 불가")
            generated_at = time.time()
            self.latest_dashboard_data = {
                "status_snapshot_generated_at": generated_at,
                "position_check_observation": position_check,
                "total_equity": int(bot_equity),
                "account_total_equity": int(total_equity),
                "bot_equity": int(bot_equity),
                "manual_isolated_equity": int(manual_isolated_equity),
                "krw_available": int(krw_avail),
                "daily_start_equity": int(self.risk_manager.daily_start_equity),
                "daily_pnl_krw": int(daily_pnl_krw),
                "daily_pnl_pct": round(daily_pnl_pct, 2),
                "realized_pnl_krw": int(self.risk_manager.realized_pnl_krw),
                "total_trades": total_t,
                "win_trades": win_t,
                "win_rate": round(win_rate, 1),
                "position_win_rate": pos_stats.get("position_win_rate_pct", round(win_rate, 1)),
                "total_positions": pos_stats.get("total_positions", total_t),
                "kill_switch_active": self.risk_manager.kill_switch_active,
                "kill_switch_latched_date": getattr(self.risk_manager, "kill_switch_latched_date", ""),
                "unknown_orders_count": unknown_count,
                "safety": safety_data,
                "policy": self._build_policy_data(),
                "new_listing_markets": new_listing_markets,
                "new_listing_slot_used": len(new_listing_markets),
                "new_listing_slot_max": new_listing_slot_max,
                "new_listing_enabled": StrategyPolicy.is_new_listing_enabled(),
                "new_listing_enforcement": StrategyPolicy.is_new_listing_enforcement_enabled(),
                "fear_and_greed": fng.get("desc", str(fng)) if isinstance(fng, dict) else str(fng),
                "btc_regime": btc_regime,
                "btc_regime_desc": btc_regime_desc,
                "btc_regime_reason": btc_reason,
                "btc_regime_threshold": btc_threshold,
                "bot_state": state_badge,
                "market_intelligence": market_intel,
                "positions": positions_data,
                "candidates": candidates_data,
                "recent_trades": recent_trades_data,
                "recent_orders": recent_orders_data,
                "recent_decisions": recent_decisions_data,
                "decision_summary": decision_summary_data,
                "daily_stats_history": daily_history_data,
                "confirmed_fill_performance": confirmed_fill_report,
                "api_usage": {
                    "exchange": exchange_telemetry,
                    # 기존 API 키와 응답 구조를 유지하면서 거래소별 Gemini 계측을 각자 노출한다.
                    "gemini": ai_telemetry,
                    "ai_provider": ai_telemetry,
                    "groq": groq_telemetry,
                },
            }
            self._last_dashboard_fetch_ts = time.monotonic()
        except Exception as e:
            logger.debug(f"대시보드 데이터 갱신 예외: {e}")
        finally:
            self._dashboard_cache_lock.release()

        return self.latest_dashboard_data

    def handle_web_action(self, action: str) -> str:
        """웹 대시보드 원격 버튼 액션 핸들러"""
        if action == "panic":
            return self.execute_panic_sell()
        elif action in ("pause", "pause_buy"):
            return self.pause_bot()
        elif action in ("resume", "resume_buy"):
            return self.resume_bot()
        return "알 수 없는 작업"

    def get_runtime_config(self) -> dict[str, Any]:
        """현재 코어가 참조 중인 런타임 공통 설정값 반환"""
        manager = CommonConfigManager()
        settings = manager.get_all_settings()

        # 인메모리 실시간 객체 상태 오버라이드
        if self.trailing_tracker:
            if "TRAILING_START_PCT" in settings:
                val = getattr(self.trailing_tracker, "start_profit_pct", None)
                if val is not None:
                    settings["TRAILING_START_PCT"]["value"] = val
                    settings["TRAILING_START_PCT"]["display_value"] = round(val * 100.0, 2)
            if "TRAILING_STOP_PCT" in settings:
                val = getattr(self.trailing_tracker, "trailing_drop_pct", None)
                if val is not None:
                    settings["TRAILING_STOP_PCT"]["value"] = val
                    settings["TRAILING_STOP_PCT"]["display_value"] = round(val * 100.0, 2)

        if self.risk_manager:
            if "MAX_DAILY_LOSS_PCT" in settings:
                val = getattr(self.risk_manager, "max_loss_pct", None)
                if val is not None:
                    settings["MAX_DAILY_LOSS_PCT"]["value"] = val
                    settings["MAX_DAILY_LOSS_PCT"]["display_value"] = round(val * 100.0, 2)

        if self.risk_guard:
            if "MAX_OPEN_POSITIONS" in settings and hasattr(self.risk_guard, "max_open_positions"):
                settings["MAX_OPEN_POSITIONS"]["value"] = self.risk_guard.max_open_positions
                settings["MAX_OPEN_POSITIONS"]["display_value"] = self.risk_guard.max_open_positions
            if "MAX_POSITION_PCT" in settings and hasattr(self.risk_guard, "max_position_pct"):
                settings["MAX_POSITION_PCT"]["value"] = self.risk_guard.max_position_pct
                settings["MAX_POSITION_PCT"]["display_value"] = round(self.risk_guard.max_position_pct * 100.0, 2)
            if "MAX_TOTAL_EXPOSURE_PCT" in settings and hasattr(self.risk_guard, "max_total_exposure_pct"):
                settings["MAX_TOTAL_EXPOSURE_PCT"]["value"] = self.risk_guard.max_total_exposure_pct
                settings["MAX_TOTAL_EXPOSURE_PCT"]["display_value"] = round(self.risk_guard.max_total_exposure_pct * 100.0, 2)
            if "MAX_ORDER_KRW" in settings and hasattr(self.risk_guard, "max_order_krw"):
                settings["MAX_ORDER_KRW"]["value"] = self.risk_guard.max_order_krw
                settings["MAX_ORDER_KRW"]["display_value"] = self.risk_guard.max_order_krw
            if "MAX_SCALP_POSITIONS" in settings and hasattr(self.risk_guard, "max_scalp_positions"):
                settings["MAX_SCALP_POSITIONS"]["value"] = self.risk_guard.max_scalp_positions
                settings["MAX_SCALP_POSITIONS"]["display_value"] = self.risk_guard.max_scalp_positions
            if "MAX_SWING_POSITIONS" in settings and hasattr(self.risk_guard, "max_swing_positions"):
                settings["MAX_SWING_POSITIONS"]["value"] = self.risk_guard.max_swing_positions
                settings["MAX_SWING_POSITIONS"]["display_value"] = self.risk_guard.max_swing_positions
            if "MAX_NEW_LISTING_POSITIONS" in settings and hasattr(self.risk_guard, "max_new_listing_positions"):
                settings["MAX_NEW_LISTING_POSITIONS"]["value"] = self.risk_guard.max_new_listing_positions
                settings["MAX_NEW_LISTING_POSITIONS"]["display_value"] = self.risk_guard.max_new_listing_positions
            if "DYNAMIC_SLOTS_ENABLED" in settings and hasattr(self.risk_guard, "dynamic_slots_enabled"):
                settings["DYNAMIC_SLOTS_ENABLED"]["value"] = self.risk_guard.dynamic_slots_enabled
                settings["DYNAMIC_SLOTS_ENABLED"]["display_value"] = "활성" if self.risk_guard.dynamic_slots_enabled else "비활성"

        return {
            "success": True,
            "exchange": self.exchange_name,
            "settings": settings,
        }

    def update_runtime_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        """런타임 공통 설정 동적 반영 (Hot-Reload)"""
        manager = CommonConfigManager()
        normalized_updates = {}
        errors = []

        # 1. 유효성 검증
        for key, raw_val in updates.items():
            ok, val, err = manager.validate_and_normalize(key, raw_val)
            if not ok:
                errors.append(err)
            else:
                normalized_updates[key] = val

        if errors:
            return {"success": False, "exchange": self.exchange_name, "errors": errors, "applied": {}}

        # 3대 슬롯 입력 시 MAX_OPEN_POSITIONS 자동 합산 동기화
        if (
            "MAX_SCALP_POSITIONS" in normalized_updates
            or "MAX_SWING_POSITIONS" in normalized_updates
            or "MAX_NEW_LISTING_POSITIONS" in normalized_updates
        ):
            scalp = normalized_updates.get(
                "MAX_SCALP_POSITIONS",
                getattr(self.risk_guard, "max_scalp_positions", 1) if self.risk_guard else 1,
            )
            swing = normalized_updates.get(
                "MAX_SWING_POSITIONS",
                getattr(self.risk_guard, "max_swing_positions", 1) if self.risk_guard else 1,
            )
            new_listing = normalized_updates.get(
                "MAX_NEW_LISTING_POSITIONS",
                getattr(self.risk_guard, "max_new_listing_positions", 1) if self.risk_guard else 1,
            )
            auto_total = max(1, int(scalp) + int(swing) + int(new_listing))
            normalized_updates["MAX_OPEN_POSITIONS"] = auto_total

        # 2. os.environ 동기화
        for key, val in normalized_updates.items():
            if isinstance(val, bool):
                os.environ[key] = "true" if val else "false"
            else:
                os.environ[key] = str(val)

        # 3. 인메모리 컴포넌트 실시간 주입
        if "MAX_ALT_ALLOC_PCT" in normalized_updates:
            StrategyPolicy.MAX_ALT_ALLOC_PCT = normalized_updates["MAX_ALT_ALLOC_PCT"]
        if "MIN_ALT_ALLOC_PCT" in normalized_updates:
            StrategyPolicy.MIN_ALT_ALLOC_PCT = normalized_updates["MIN_ALT_ALLOC_PCT"]
        if "ENABLE_AI_DIRECT_ENTRY" in normalized_updates:
            StrategyPolicy.ENABLE_AI_DIRECT_ENTRY = bool(normalized_updates["ENABLE_AI_DIRECT_ENTRY"])
        if "AI_DIRECT_ENTRY_MIN_ALPHA" in normalized_updates:
            StrategyPolicy.AI_DIRECT_ENTRY_MIN_ALPHA = int(normalized_updates["AI_DIRECT_ENTRY_MIN_ALPHA"])

        if self.trailing_tracker:
            if "TRAILING_START_PCT" in normalized_updates:
                self.trailing_tracker.start_profit_pct = normalized_updates["TRAILING_START_PCT"]
            if "TRAILING_STOP_PCT" in normalized_updates:
                self.trailing_tracker.trailing_drop_pct = normalized_updates["TRAILING_STOP_PCT"]

        if self.risk_manager:
            if "MAX_DAILY_LOSS_PCT" in normalized_updates:
                self.risk_manager.max_loss_pct = normalized_updates["MAX_DAILY_LOSS_PCT"]

        if self.risk_guard:
            guard_updates = {}
            if "MAX_OPEN_POSITIONS" in normalized_updates:
                guard_updates["max_open_positions"] = normalized_updates["MAX_OPEN_POSITIONS"]
            if "MAX_SCALP_POSITIONS" in normalized_updates:
                guard_updates["max_scalp_positions"] = normalized_updates["MAX_SCALP_POSITIONS"]
            if "MAX_POSITION_PCT" in normalized_updates:
                guard_updates["max_position_pct"] = normalized_updates["MAX_POSITION_PCT"]
            if "MAX_TOTAL_EXPOSURE_PCT" in normalized_updates:
                guard_updates["max_total_exposure_pct"] = normalized_updates["MAX_TOTAL_EXPOSURE_PCT"]
            if "MAX_ORDER_KRW" in normalized_updates:
                guard_updates["max_order_krw"] = normalized_updates["MAX_ORDER_KRW"]
            if "MAX_SWING_POSITIONS" in normalized_updates:
                guard_updates["max_swing_positions"] = normalized_updates["MAX_SWING_POSITIONS"]
            if "MAX_NEW_LISTING_POSITIONS" in normalized_updates:
                guard_updates["max_new_listing_positions"] = normalized_updates["MAX_NEW_LISTING_POSITIONS"]
            if "DYNAMIC_SLOTS_ENABLED" in normalized_updates:
                guard_updates["dynamic_slots_enabled"] = bool(normalized_updates["DYNAMIC_SLOTS_ENABLED"])
                StrategyPolicy.DYNAMIC_SLOTS_ENABLED = bool(normalized_updates["DYNAMIC_SLOTS_ENABLED"])
            if guard_updates:
                self.risk_guard.update_limits(**guard_updates)

        # 4. 5분 사이클 .env 재로드에 덮어써지지 않도록 핫 리로드 오버라이드를 영속 저장
        try:
            from runtime_config import save_runtime_overrides
            exchange_key = (getattr(self.order_journal, "exchange_scope", "") or "upbit").lower()
            if "업비트" in self.exchange_name:
                exchange_key = "upbit"
            save_runtime_overrides(exchange_key, normalized_updates)
        except Exception as ov_exc:
            logger.debug(f"핫 리로드 오버라이드 영속 저장 실패(무시): {ov_exc}")

        logger.info(f"⚙️ [{self.exchange_name}] 런타임 설정 동적 갱신 완료: {list(normalized_updates.keys())}")
        return {
            "success": True,
            "exchange": self.exchange_name,
            "applied": normalized_updates,
            "message": f"[{self.exchange_name}] 런타임 설정이 성공적으로 반영되었습니다.",
        }

    def get_diagnostics_data(self) -> dict[str, Any]:
        """실시간 원격 시스템 진단 텔레메트리 데이터 반환"""
        now = time.time()
        uptime_sec = int(now - self.start_time)
        hours, rem = divmod(uptime_sec, 3600)
        minutes, seconds = divmod(rem, 60)
        uptime_str = f"{hours}시간 {minutes}분 {seconds}초"

        # 최근 완료 거래 슬리피지 통계
        recent_trades = self.trade_memory.get_recent_trades(limit=20) if hasattr(self.trade_memory, "get_recent_trades") else []
        slippages = [abs(float(t.get("slippage", 0.0))) * 10000.0 for t in recent_trades if "slippage" in t]
        avg_slip_bps = round(sum(slippages) / len(slippages), 1) if slippages else 0.0

        excluded = get_excluded_manual_holdings()
        active_threads = threading.active_count()
        unknown_orders = sum(1 for o in self.order_journal.orders if o.get("status") == "UNKNOWN")
        exchange_key = (getattr(self.order_journal, "exchange_scope", "") or "upbit").lower()
        if "업비트" in self.exchange_name:
            exchange_key = "upbit"
        data_dir = os.path.dirname(self.order_journal.path)
        slippage_readiness = build_slippage_enforcement_readiness(
            self.order_journal.db,
            exchange=exchange_key,
            data_dir=data_dir,
        )
        ai_stats = self._get_ai_telemetry()
        groq_stats = self._get_groq_telemetry()
        exchange_obj = self.get_exchange() if hasattr(self, "get_exchange") else None
        exchange_stats = exchange_obj.get_telemetry() if hasattr(exchange_obj, "get_telemetry") else {}

        new_listing_markets = self.trailing_tracker.get_new_listing_markets()
        new_listing_slot_max = (
            self.risk_guard.max_new_listing_positions
            if self.risk_guard is not None
            else StrategyPolicy.NEW_LISTING_MAX_OPEN_POSITIONS
        )

        return {
            "exchange": self.exchange_name,
            "pid": os.getpid(),
            "uptime_seconds": uptime_sec,
            "uptime_str": uptime_str,
            "active_threads": active_threads,
            "bot_paused": self.get_is_paused(),
            "kill_switch_active": self.risk_manager.kill_switch_active,
            "kill_switch_latched_date": getattr(self.risk_manager, "kill_switch_latched_date", ""),
            "consecutive_losses": self.risk_manager.consecutive_losses,
            "risk_scale_factor": self.risk_manager.get_risk_scale_factor(),
            "total_trades_today": self.risk_manager.total_trades_today,
            "realized_pnl_krw": self.risk_manager.realized_pnl_krw,
            "avg_slippage_bps": avg_slip_bps,
            "unknown_orders_count": unknown_orders,
            "excluded_holdings": sorted(list(excluded)),
            "web_port": self.web_port,
            "exchange_telemetry": exchange_stats,
            "gemini_telemetry": ai_stats,
            "ai_provider_telemetry": ai_stats,
            "groq_telemetry": groq_stats,
            "api_usage": {
                "exchange": exchange_stats,
                "gemini": ai_stats,
                "ai_provider": ai_stats,
                "groq": groq_stats,
            },
            "slippage_enforcement": slippage_readiness.to_dict(),
            "new_listing_markets": new_listing_markets,
            "new_listing_slot_used": len(new_listing_markets),
            "new_listing_slot_max": new_listing_slot_max,
            "new_listing_enabled": StrategyPolicy.is_new_listing_enabled(),
            "new_listing_enforcement": StrategyPolicy.is_new_listing_enforcement_enabled(),
            "market_intelligence": MarketIntelligenceService.get_instance(
                exchange_scope=str(getattr(getattr(self, "exchange", None), "exchange_name", exchange_key) or "upbit").lower()
            ).get_latest_intelligence(max_age_sec=3600.0) or {},
        }

    def get_diagnostics_message(self) -> str:
        """텔레그램 /diag, /health 회신용 상세 시스템 진단 메시지"""
        diag = self.get_diagnostics_data()
        now_str = get_kst_now_str()
        state_icon = "⏸️ 일시정지" if diag["bot_paused"] else "🟢 정상 가동"
        ks_icon = "🛑 활성화 (매수 차단)" if diag["kill_switch_active"] else "🟢 비활성 (안전)"

        excl_str = ", ".join(diag["excluded_holdings"]) if diag["excluded_holdings"] else "없음"
        ex_stats = diag.get("exchange_telemetry", {})
        ex_calls = ex_stats.get("total_calls", 0)
        ex_429 = ex_stats.get("rate_limited_429", 0)
        ex_rem_sec = ex_stats.get("remaining_sec")
        ex_rem_str = f" / 잔여초당 {ex_rem_sec}" if ex_rem_sec is not None else ""

        nl_used = diag.get("new_listing_slot_used", 0)
        nl_max = diag.get("new_listing_slot_max", 0)
        nl_mode = "차단 활성" if diag.get("new_listing_enforcement") else "관찰 모드"
        nl_line = (
            f"• <b>신규상장 슬롯:</b> {nl_used}/{nl_max} "
            f"({'비활성' if not diag.get('new_listing_enabled') else nl_mode})"
        )
        if diag.get("new_listing_markets"):
            nl_line += f" · 보유: {', '.join(diag['new_listing_markets'])}"

        return (
            f"🩺 <b>[{self.exchange_name} AI 트레이딩 시스템 정밀 진단 리포트]</b>\n\n"
            f"• <b>운영 상태:</b> {state_icon}\n"
            f"• <b>시스템 Uptime:</b> {diag['uptime_str']} (PID: {diag['pid']})\n"
            f"• <b>활성 스레드:</b> {diag['active_threads']}개 스레드\n"
            f"• <b>일일 킬스위치:</b> {ks_icon}\n"
            f"{nl_line}\n"
            f"• <b>연속 손실 횟수:</b> {diag['consecutive_losses']}회 (자본 배율: {diag['risk_scale_factor']*100:.0f}%)\n"
            f"• <b>최근 평균 슬리피지:</b> {diag['avg_slippage_bps']:.1f} bps\n"
            f"• <b>거래소 API 호출:</b> {ex_calls}회 (429 {ex_429}회{ex_rem_str})\n"
            f"• <b>AI Provider 호출:</b> {diag['gemini_telemetry'].get('api_calls', 0)}회 "
            f"(성공 {diag['gemini_telemetry'].get('api_success', 0)} / 429 {diag['gemini_telemetry'].get('rate_limited', 0)} / "
            f"오류 {diag['gemini_telemetry'].get('http_errors', 0)} / 평균 {diag['gemini_telemetry'].get('avg_latency_ms', 0)}ms)\n"
            f"• <b>호가 슬리피지 관찰:</b> {diag['slippage_enforcement']['trading_days_observed']}"
            f"/{diag['slippage_enforcement']['min_trading_days_required']}거래일, "
            f"관찰 {diag['slippage_enforcement']['observed_count']}건, "
            f"차단 {diag['slippage_enforcement']['blocked_count']}건\n"
            f"• <b>슬리피지 차단 모드:</b> "
            f"{'활성' if diag['slippage_enforcement']['enforcement_enabled'] else '관찰 전용'}\n"
            f"• <b>미해결(UNKNOWN) 주문:</b> {diag['unknown_orders_count']}건\n"
            f"• <b>수동 격리 보호 종목:</b> {excl_str}\n"
            f"• <b>웹 대시보드 포트:</b> <code>http://localhost:{diag['web_port']}</code>\n"
            f"• <b>진단 일시:</b> {now_str}"
        )

    def get_trades_summary_message(self) -> str:
        """텔레그램 /trades 회신용 당일 매매 내역 및 슬리피지 요약 메시지"""
        now_str = get_kst_now_str()
        recent = self.trade_memory.get_recent_trades(limit=10) if hasattr(self.trade_memory, "get_recent_trades") else []
        if not recent:
            return f"📋 <b>[{self.exchange_name} 최근 매매 내역]</b>\n\n금일 완료된 청산 거래 내역이 없습니다.\n• 조회 일시: {now_str}"

        lines = [f"📋 <b>[{self.exchange_name} 최근 매매 및 체결 품질 내역]</b>\n"]
        for idx, t in enumerate(recent[:8], start=1):
            m = t.get("market", "")
            reason = t.get("reason", t.get("side", ""))
            pnl_krw = float(t.get("pnl_krw", 0.0))
            pnl_pct = float(t.get("pnl_pct", 0.0))
            slip = float(t.get("slippage", 0.0)) * 10000.0
            icon = "🟢" if pnl_krw > 0 else "🔴"
            lines.append(f"{idx}. {icon} <b>{m}</b> [{reason}]: {pnl_krw:+,.0f}원 ({pnl_pct:+.2f}%) | 슬리피지: {slip:+.1f}bps")

        lines.append(f"\n• <b>금일 누적 실현손익:</b> {self.risk_manager.realized_pnl_krw:+,.0f}원 (총 {self.risk_manager.total_trades_today}회, 자정 리셋)")
        lines.append(f"• <b>조회 일시:</b> {now_str}")
        return "\n".join(lines)

    def _get_ai_telemetry(self) -> dict[str, Any]:
        """업비트 Gemini 계측 스냅샷을 반환합니다."""
        return GeminiTelemetry.snapshot().to_dict()

    def _get_groq_telemetry(self) -> dict[str, Any]:
        """업비트 Groq 일일 텔레메트리 스냅샷을 반환합니다."""
        return GroqTelemetry.snapshot("upbit")
