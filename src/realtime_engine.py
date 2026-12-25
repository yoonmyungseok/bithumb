import datetime
import logging
import math
import os
import queue
import threading
import time
from typing import Any

from order_safety import (
    CooldownManager,
    OrderFillProcessor,
    OrderJournal,
    OrderStatus,
    SafeOrderExecutor,
    calculate_partial_take_profit_volume,
)
from order_safety.orderbook import evaluate_buy_orderbook_impact
from order_safety.pre_buy_gate import evaluate_pre_buy_submit_gate
from position_guard import is_exit_allowed
from risk_manager import DailyRiskManager, TrailingStopTracker, get_kst_now_str
from strategy_engine import (
    StrategyPolicy,
    calculate_partial_tp_limit_price,
    calculate_position_stop,
    calculate_realtime_severe_drop_threshold,
    is_major_market,
)
from telegram_alert import TelegramAlert
from trade_memory import TradeMemoryManager

logger = logging.getLogger(__name__)


class RealtimeRiskEngine:
    """
    0.1초 실시간 웹소켓 체결가 수신 시 즉시 트레일링 스탑, 50% 분할 익절, 칼손절 감시 및 자동 청산 엔진
    """

    def __init__(
        self,
        exchange_factory,
        order_executor: SafeOrderExecutor,
        order_journal: OrderJournal,
        risk_manager: DailyRiskManager,
        cooldown_manager: CooldownManager,
        trade_memory: TradeMemoryManager,
        trailing_tracker: TrailingStopTracker,
        telegram: TelegramAlert,
        min_order_krw: float = 5000.0,
        latest_strategies: dict[str, dict[str, Any]] | None = None,
        fill_processor: OrderFillProcessor | None = None,
        async_exit_enabled: bool | None = None,
    ):
        self.get_exchange = exchange_factory
        self.order_executor = order_executor
        self.order_journal = order_journal
        self.risk_manager = risk_manager
        self.cooldown_manager = cooldown_manager
        self.trade_memory = trade_memory
        self.trailing_tracker = trailing_tracker
        self.telegram = telegram
        self.min_order_krw = min_order_krw
        # 시세 상태를 주입받기 전에는 재정정 매수를 허용하지 않는다.
        self.ws_client = None
        self.latest_strategies = latest_strategies if latest_strategies is not None else {}
        # 공용 fill_processor를 주입받아 risk_off_loss_reentry_guard 등 체결 후속 가드를 일관 적용한다.
        self.fill_processor = fill_processor or OrderFillProcessor(
            order_journal=self.order_journal,
            risk_manager=self.risk_manager,
            trade_memory=self.trade_memory,
            trailing_tracker=self.trailing_tracker,
            # 실시간 청산도 확인 체결 뒤에만 쿨다운을 기록한다.
            cooldown_manager=self.cooldown_manager,
            telegram=self.telegram,
        )
        self._lock = threading.Lock()
        self._last_trigger: dict[str, float] = {}
        self._position_check_at: dict[str, tuple[float, float]] = {}
        self._sl_hit_count: dict[str, int] = {}
        self._sl_first_hit_time: dict[str, float] = {}
        self._cached_balances: dict[str, Any] = {}
        self._last_balance_ts: float = 0.0
        self._balance_invalidation_epoch: int = 0
        self._balance_lock = threading.Lock()
        self._active_held_currencies: set[str] = set()
        self._active_held_initialized: bool = False
        # 실시간 청산 REST I/O 비동기 오프로딩 워커 (기본은 환경변수 REALTIME_ASYNC_EXIT_ENABLED 제어)
        if async_exit_enabled is None:
            env_flag = os.getenv("REALTIME_ASYNC_EXIT_ENABLED", "false").strip().lower()
            self._async_exit_enabled = env_flag in {"1", "true", "yes", "on"}
        else:
            self._async_exit_enabled = bool(async_exit_enabled)
        self._exit_queue: queue.Queue[Any] = queue.Queue(maxsize=64)
        self._exit_worker_lock = threading.Lock()
        self._exit_worker: threading.Thread | None = None
        self._exit_worker_stop = threading.Event()

    def _ensure_exit_worker(self) -> None:
        """비동기 청산 REST I/O 워커 스레드를 필요 시 1회 기동한다."""
        with self._exit_worker_lock:
            if self._exit_worker is not None and self._exit_worker.is_alive():
                return
            self._exit_worker_stop.clear()
            self._exit_worker = threading.Thread(
                target=self._exit_worker_loop,
                daemon=True,
                name="RealtimeExitWorker",
            )
            self._exit_worker.start()

    def _exit_worker_loop(self) -> None:
        while not self._exit_worker_stop.is_set():
            try:
                task = self._exit_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                self._exit_queue.task_done()
                break
            try:
                task()
            except Exception as exc:
                logger.warning("실시간 비동기 청산 워커 예외: %s", exc)
            finally:
                self._exit_queue.task_done()

    def _dispatch_exit_task(self, task) -> None:
        """비동기 모드에서는 워커 큐로 오프로딩하고, 동기 모드·큐 포화 시 즉시 실행한다."""
        if not self._async_exit_enabled:
            task()
            return
        self._ensure_exit_worker()
        try:
            self._exit_queue.put_nowait(task)
        except queue.Full:
            logger.warning("실시간 청산 큐 포화 -> 안전을 위해 현재 스레드에서 즉시 실행")
            task()

    def stop_exit_worker(self, timeout: float = 2.0) -> None:
        """비동기 청산 워커를 안전하게 종료한다."""
        self._exit_worker_stop.set()
        try:
            self._exit_queue.put_nowait(None)
        except queue.Full:
            pass
        worker = self._exit_worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=max(0.1, float(timeout)))

    def _update_active_held(self, balances: dict[str, Any]) -> None:
        """잔고 스냅샷 및 트래커에서 유의미하게 보유 중인 코인 심볼 세트를 갱신한다."""
        new_held: set[str] = set()
        for curr, info in balances.items():
            if curr == "KRW" or not isinstance(info, dict):
                continue
            balance = float(info.get("balance", 0.0) or 0.0)
            locked = float(info.get("locked", 0.0) or 0.0)
            total_qty = balance + locked
            avg_price = float(info.get("avg_buy_price", 0.0) or 0.0)
            if total_qty > 0 and (total_qty * avg_price >= self.min_order_krw or avg_price > 0):
                new_held.add(curr)
        # 트레일링 트래커에 활성 등록된 포지션도 함께 포함하여 감시 누락을 원천 방지한다 (fail-safe)
        try:
            get_active = getattr(self.trailing_tracker, "get_active_positions", None)
            if callable(get_active):
                for m in get_active():
                    if "-" in m:
                        new_held.add(m.split("-")[-1])
        except Exception:
            pass
        self._active_held_currencies = new_held
        self._active_held_initialized = True

    def _get_cached_balances(self, ttl: float = 1.5) -> dict[str, Any]:
        """REST API Rate Limit 방어를 위해 1.5초간 계좌 잔고를 캐싱하되 REST I/O는 락 밖에서 수행한다."""
        now_ts = time.time()
        with self._balance_lock:
            if self._cached_balances and (now_ts - self._last_balance_ts < ttl):
                return self._cached_balances
            start_epoch = self._balance_invalidation_epoch
            fallback_balances = self._cached_balances

        try:
            exchange = self.get_exchange()
            fresh = exchange.get_balances()
        except Exception as e:
            logger.debug(f"실시간 잔고 조회 예외: {e}")
            return fallback_balances

        if not fresh:
            return fallback_balances

        with self._balance_lock:
            # 조회 도중 주문 체결로 캐시가 무효화됐다면 오래된 응답으로 덮어쓰지 않는다.
            if self._balance_invalidation_epoch == start_epoch:
                self._cached_balances = fresh
                self._last_balance_ts = time.time()
                self._update_active_held(fresh)
                return self._cached_balances
            return fresh

    def _invalidate_balance_cache(self) -> None:
        """주문 체결 직후 잔고 캐시 즉시 무효화"""
        with self._balance_lock:
            self._last_balance_ts = 0.0
            self._balance_invalidation_epoch += 1
            self._active_held_initialized = False

    def _refresh_sellable_volume_after_cancel(
        self,
        market: str,
        currency: str,
        fallback_volume: float,
    ) -> float:
        """미체결 주문 취소 직후 잔고 캐시를 무효화해 잠금 해제된 가용 수량을 재조회한다."""
        self._invalidate_balance_cache()
        refreshed = self._get_cached_balances(ttl=0.0)
        coin_info = refreshed.get(currency, {}) if isinstance(refreshed, dict) else {}
        if not isinstance(coin_info, dict):
            return fallback_volume
        avail = float(coin_info.get("balance", 0.0) or 0.0)
        if avail <= 0.0:
            return fallback_volume
        get_bot_vol = getattr(self.order_journal, "get_bot_position_volume", None)
        if callable(get_bot_vol):
            try:
                bot_vol = float(get_bot_vol(market) or 0.0)
                if bot_vol > 0.0:
                    avail = min(avail, bot_vol)
            except (TypeError, ValueError):
                pass
        return avail

    def _resolve_exchange_name(self, exchange: Any) -> str:
        """어댑터 또는 API 클라이언트에서 명시적 거래소 식별자를 반환한다."""
        key = getattr(exchange, "key", None)
        if key:
            return str(key).lower()
        profile = getattr(exchange, "profile", None)
        if profile and hasattr(profile, "key"):
            return str(profile.key).lower()
        journal_scope = getattr(self.order_journal, "exchange_scope", None)
        if journal_scope:
            return str(journal_scope).lower()
        client = getattr(exchange, "client", exchange)
        ex_name = getattr(client, "exchange_name", None) or getattr(exchange, "exchange_name", None)
        if ex_name:
            return str(ex_name).lower()
        if hasattr(client, "get_candlestick"):
            return "upbit"
        return "upbit"

    def _reconcile_canceled_order(self, exchange: Any, order_uuid: str) -> None:
        """취소 요청 직후 즉시 CANCELED로 단정하지 않고 REST 단건 대사로 직전 부분체결 여부를 확정한다."""
        self.order_journal.mark_by_uuid(order_uuid, OrderStatus.RECONCILIATION_PENDING)
        get_order = getattr(exchange, "get_order", None)
        reconcile_fn = getattr(self.order_journal, "reconcile_client_order", None)
        if not callable(get_order) or not callable(reconcile_fn):
            return
        client_order_id = ""
        orders = getattr(self.order_journal, "orders", None)
        if isinstance(orders, list):
            for entry in reversed(orders):
                if isinstance(entry, dict) and (
                    entry.get("exchange_uuid") == order_uuid or entry.get("exchange_order_id") == order_uuid
                ):
                    client_order_id = str(entry.get("client_order_id", "") or "")
                    if client_order_id:
                        break
        if client_order_id:
            try:
                reconcile_fn(
                    client_order_id,
                    get_order,
                    getattr(exchange, "get_order_by_client_id", None) or getattr(exchange, "get_order_by_identifier", None),
                    fill_processor=self.fill_processor,
                )
            except Exception as exc:
                logger.warning("취소 주문 단건 REST 대사 실패(%s): %s", order_uuid, exc)

    def cancel_bot_open_orders(self, market: str | None = None) -> int:
        """봇이 발행한 미체결 주문만 선별 취소하여 외부/수동 주문 보호"""
        canceled = 0
        try:
            exchange = self.get_exchange()
            open_orders = exchange.get_open_orders(market=market)
            for order in open_orders:
                o_id = order.get("uuid") or order.get("order_id", "")
                if o_id and self.order_journal.is_managed_order(o_id):
                    exchange.cancel_order(o_id)
                    self._reconcile_canceled_order(exchange, o_id)
                    canceled += 1
        except Exception as e:
            logger.warning(f"미체결 주문 취소 중 오류 ({market}): {e}")
        return canceled

    def clean_stale_orders(self, max_age_seconds: int = 180) -> int:
        """3분(180초) 이상 미체결 봇 주문만 자동 취소 및 예수금 즉시 회수"""
        canceled_count = 0
        try:
            exchange = self.get_exchange()
            open_orders = exchange.get_open_orders()
            now_ts = time.time()
            for order in open_orders:
                order_uuid = order.get("uuid") or order.get("order_id", "")
                if not order_uuid or not self.order_journal.is_managed_order(order_uuid):
                    continue

                market = order.get("market", "")
                side = "매수" if order.get("side") == "bid" else "매도"
                created_at_str = order.get("created_at", "")

                try:
                    dt = datetime.datetime.fromisoformat(str(created_at_str).replace("Z", "+00:00"))
                    order_age = now_ts - dt.timestamp()
                except (ValueError, TypeError):
                    # 파싱 실패 시 즉시 1000초로 취급해 신규 주문을 오취소하지 않도록 저널 생성시각 폴백 후 0으로 안전 처리
                    order_age = 0.0
                    orders = getattr(self.order_journal, "orders", None)
                    if isinstance(orders, list):
                        for entry in reversed(orders):
                            if isinstance(entry, dict) and (
                                entry.get("exchange_uuid") == order_uuid or entry.get("exchange_order_id") == order_uuid
                            ):
                                created_ts = entry.get("created_at") or entry.get("created_at_ts")
                                if isinstance(created_ts, (int, float)) and created_ts > 0:
                                    order_age = now_ts - float(created_ts)
                                break

                orig_order = self.order_journal.get_order_by_uuid(order_uuid) or {}
                orig_exit_reason = str(orig_order.get("exit_reason") or "")
                ord_type_str = str(order.get("ord_type") or orig_order.get("ord_type") or "").lower()
                is_partial_tp_limit = (
                    order.get("side") == "ask"
                    and ord_type_str == "limit"
                    and "PARTIAL_TP" in orig_exit_reason.upper()
                )
                tp_ttl_sec = int(getattr(StrategyPolicy, "PARTIAL_TP_LIMIT_TTL_SEC", 30))

                if is_partial_tp_limit and order_age >= tp_ttl_sec:
                    logger.info(
                        "⏱️ [분할익절 지정가 TTL 만료 폴백] %s %s 주문 (경과: %.1f초 >= %d초) 취소·대사 후 잔여분 시장가 폴백 진행",
                        market, side, order_age, tp_ttl_sec,
                    )
                    exchange.cancel_order(order_uuid)
                    self._reconcile_canceled_order(exchange, order_uuid)
                    canceled_count += 1
                    reconciled_order = self.order_journal.get_order_by_uuid(order_uuid)
                    if not reconciled_order or reconciled_order.get("status") != OrderStatus.CANCELED:
                        logger.info(
                            "[%s] 분할익절 취소 후 상태(%s)가 CANCELED가 아니므로 시장가 폴백을 생략합니다.",
                            market, (reconciled_order or {}).get("status"),
                        )
                        continue
                    orig_vol = float(reconciled_order.get("requested_volume", 0.0) or order.get("volume", 0.0) or 0.0)
                    filled_vol = float(reconciled_order.get("processed_executed_volume", 0.0) or 0.0)
                    remain_vol = max(0.0, orig_vol - filled_vol)
                    if hasattr(exchange, "round_volume") and callable(getattr(exchange, "round_volume")):
                        remain_vol = float(exchange.round_volume(market, remain_vol))
                    ref_price = float(exchange.get_current_price(market) or order.get("price", 0.0) or 0.0)
                    if remain_vol <= 0.0 or (ref_price > 0 and remain_vol * ref_price < self.min_order_krw):
                        continue
                    if self.order_journal.has_active_exit_order(market):
                        continue
                    if not self.trailing_tracker.acquire_exit_lock(market):
                        continue
                    try:
                        avg_buy_p = float(reconciled_order.get("avg_buy_price") or 0.0)
                        fallback_reason = f"{orig_exit_reason} (지정가 TTL 만료 시장가 폴백)"
                        self.order_executor.submit(
                            exchange,
                            market=market,
                            side="ask",
                            volume=remain_vol,
                            ord_type="market",
                            position_id=market,
                            expected_price=ref_price if ref_price > 0 else None,
                            exit_reason=fallback_reason,
                            avg_buy_price=avg_buy_p if avg_buy_p > 0 else None,
                            exchange_name=self._resolve_exchange_name(exchange),
                        )
                        self._invalidate_balance_cache()
                    finally:
                        self.trailing_tracker.release_exit_lock(market)
                    continue

                if order_age >= max_age_seconds:
                    logger.info(f"🧹 [장기 미체결 봇 주문 청소] {market} {side} 주문 (경과: {order_age/60:.1f}분) 취소 진행")
                    exchange.cancel_order(order_uuid)
                    self._reconcile_canceled_order(exchange, order_uuid)
                    canceled_count += 1

        except Exception as e:
            logger.warning(f"미체결 주문 청소 중 오류: {e}")

        return canceled_count

    def clean_expired_partial_tp_orders(self) -> int:
        """활성 PARTIAL_TP 지정가 주문이 있을 때만 TTL(기본 30초) 만료 여부를 즉시 점검·정리한다."""
        has_ptp = getattr(self.order_journal, "has_active_partial_tp_limit_order", None)
        if callable(has_ptp) and not has_ptp():
            return 0
        # 5분 사이클을 기다리지 않고 분할익절 지정가 TTL만 즉시 처리한다.
        return self.clean_stale_orders(max_age_seconds=10**9)

    def requote_pending_orders(self) -> int:
        """[스마트 최우선 호가 재정정 (Smart Re-quoter)] 봇 발행 지정가 매수 주문만 선별 재정정"""
        requoted_count = 0
        try:
            exchange = self.get_exchange()
            open_orders = exchange.get_open_orders()
            now_ts = time.time()
            for order in open_orders:
                if order.get("side") != "bid":
                    continue

                order_uuid = order.get("uuid") or order.get("order_id", "")
                if not order_uuid or not self.order_journal.is_managed_order(order_uuid):
                    continue

                market = order.get("market", "")
                order_price = float(order.get("price", 0.0))
                order_vol = float(order.get("volume", 0.0))
                created_at_str = order.get("created_at", "")

                try:
                    dt = datetime.datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                    order_age = now_ts - dt.timestamp()
                except (ValueError, TypeError):
                    order_age = 0

                # 5분 주기 지연을 허용하되 오래된 판단을 반복 연장하지 않는다.
                if 60 <= order_age <= 360:
                    # 원래 계획가가 없는 과거 주문은 상한을 알 수 없어 자동 정정하지 않는다.
                    original = self.order_journal.get_order_by_uuid(order_uuid)
                    snapshot = (original or {}).get("entry_strategy_snapshot") or {}
                    if snapshot.get("requote_attempted"):
                        continue
                    planned_price = float(snapshot.get("planned_entry_price") or 0.0)
                    if planned_price <= 0:
                        continue
                    current_price = float(exchange.get_current_price(market))
                    if current_price > order_price and current_price <= order_price * 1.008:
                        if hasattr(exchange, "adjust_price_to_tick") and callable(getattr(exchange, "adjust_price_to_tick")):
                            try:
                                adj = exchange.adjust_price_to_tick(current_price, side="bid")
                                new_price = float(adj)
                            except (TypeError, ValueError):
                                new_price = float(exchange.round_price_to_tick(current_price)) if hasattr(exchange, "round_price_to_tick") else current_price
                        elif hasattr(exchange, "round_price_to_tick") and callable(getattr(exchange, "round_price_to_tick")):
                            new_price = float(exchange.round_price_to_tick(current_price))
                        else:
                            new_price = current_price
                        # 호가 단위 보정 결과가 유효하게 상승하지 않거나 계획가를 넘으면 취소하지 않는다.
                        if not math.isfinite(new_price) or new_price <= order_price:
                            continue
                        if new_price > planned_price:
                            logger.info("[%s] 계획 진입가 초과로 매수 호가 정정을 보류합니다.", market)
                            continue
                        # 취소 전 1차 안전 검증: 재주문이 명백히 불가능한 상태면 기존 주문을 취소하지 않는다.
                        if self.ws_client is None or not callable(getattr(self.ws_client, "get_health_status", None)):
                            logger.warning("[%s] 시세 상태를 확인할 수 없어 호가 재정정 취소를 보류합니다.", market)
                            continue
                        if self.cooldown_manager is not None and callable(getattr(self.cooldown_manager, "is_blocked", None)):
                            cd_res = self.cooldown_manager.is_blocked(market, current_price=current_price)
                            if isinstance(cd_res, tuple) and len(cd_res) >= 2 and cd_res[0] is True:
                                logger.warning("[%s] 쿨다운 차단(%s) 상태이므로 호가 재정정 취소를 보류합니다.", market, cd_res[1])
                                continue
                        est_vol = min(order_vol, order_vol * order_price / new_price) if new_price > 0 else 0.0
                        pre_impact_ok, pre_reason, _ = evaluate_buy_orderbook_impact(
                            exchange.get_orderbook(market), est_vol * new_price, current_price,
                        )
                        if not pre_impact_ok:
                            logger.warning("[%s] 취소 전 호가 검증 실패(%s)로 기존 주문을 유지합니다.", market, pre_reason)
                            continue
                        logger.info(
                            f"🎛️ [스마트 호가 재정정] {market} 봇 지정가({order_price:,.2f}원) ➜ 최신 체결가({new_price:,.2f}원)로 자동 정정"
                        )
                        exchange.cancel_order(order_uuid)
                        self._reconcile_canceled_order(exchange, order_uuid)
                        # 취소 직전 부분 체결이 발생했을 수 있으므로 확정된 미체결 잔여 수량만 재주문한다.
                        reconciled_order = self.order_journal.get_order_by_uuid(order_uuid)
                        if not reconciled_order or reconciled_order.get("status") != OrderStatus.CANCELED:
                            logger.info("🎛️ [%s] 취소 후 상태(%s)가 CANCELED가 아니므로 호가 재정정 재주문을 건너뜁니다.", market, (reconciled_order or {}).get("status"))
                            continue
                        orig_vol = float(reconciled_order.get("requested_volume", 0.0) or order_vol)
                        filled_vol = float(reconciled_order.get("processed_executed_volume", 0.0) or 0.0)
                        requote_vol = max(0.0, orig_vol - filled_vol)
                        # 가격 상승으로 원래 남은 주문 예산을 초과하지 않도록 수량을 줄인다.
                        requote_vol = min(requote_vol, requote_vol * order_price / new_price)
                        if hasattr(exchange, "round_volume") and callable(getattr(exchange, "round_volume")):
                            requote_vol = float(exchange.round_volume(market, requote_vol))
                        if requote_vol <= 0.0 or (requote_vol * new_price) < self.min_order_krw:
                            logger.info("🎛️ [%s] 취소 후 잔여 수량(%.8f)이 최소 주문 금액 미만이므로 호가 재정정을 종료합니다.", market, requote_vol)
                            continue
                        if self.ws_client is None or not callable(getattr(self.ws_client, "get_health_status", None)):
                            logger.warning("[%s] 시세 상태를 확인할 수 없어 재정정 매수를 차단합니다.", market)
                            continue
                        allowed, _, reason, _ = evaluate_pre_buy_submit_gate(
                            market=market, exchange_name=self._resolve_exchange_name(exchange),
                            order_journal=self.order_journal, current_price=current_price,
                            ws_client=self.ws_client, cooldown_manager=self.cooldown_manager,
                        )
                        if not allowed:
                            logger.warning("[%s] 재정정 매수 차단: %s", market, reason)
                            continue
                        impact_ok, reason, _ = evaluate_buy_orderbook_impact(
                            exchange.get_orderbook(market), requote_vol * new_price, current_price,
                        )
                        if not impact_ok:
                            logger.warning("[%s] 재정정 호가 검증 실패: %s", market, reason)
                            continue
                        self.order_executor.submit(
                            exchange,
                            market=market,
                            side="bid",
                            price=new_price,
                            volume=requote_vol,
                            ord_type="limit",
                            # 재호가도 제출 직전 최신가 확인 경계를 통과하게 한다.
                            expected_price=new_price,
                            entry_strategy_snapshot={**snapshot, "requote_attempted": True},
                            position_id=(original or {}).get("position_id"),
                            exchange_name=self._resolve_exchange_name(exchange),
                        )
                        requoted_count += 1
        except Exception as e:
            logger.warning(f"스마트 호가 재정정 중 오류: {e}")

        return requoted_count

    def _confirm_and_record_exit(
        self,
        exchange: Any,
        market: str,
        korean_name: str,
        side_label: str,
        order_res: dict[str, Any],
        avg_buy_price: float,
        fallback_price: float,
        fallback_vol: float,
        exit_reason: str,
        now_str: str,
    ) -> dict[str, Any]:
        """주문 접수 후 거래소 체결 조회를 통해 실제 체결가/수수료 기반으로만 손익 확정 (가상 체결/손익 완전 제거, P0-1)"""
        order_uuid = order_res.get("uuid") or order_res.get("order_id") if isinstance(order_res, dict) else None
        client_order_id = order_res.get("client_order_id") if isinstance(order_res, dict) else None
        if not client_order_id and order_uuid:
            ord_obj = self.order_journal.get_order_by_uuid(order_uuid)
            client_order_id = ord_obj.get("client_order_id") if ord_obj else None

        identifier = client_order_id or order_uuid
        if not identifier:
            return {"confirmed": False, "status": OrderStatus.UNKNOWN, "filled_delta": 0.0, "pnl_krw": 0.0, "message": "주문 식별자 부재"}

        exec_price = 0.0
        exec_vol = 0.0
        rem_vol = 0.0
        paid_fee = 0.0
        raw_state = "wait"

        # 1. 거래소 체결 내역 조회 시도
        if order_uuid:
            for attempt in range(2):
                try:
                    time.sleep(0.05 * (attempt + 1))
                    remote = exchange.get_order(order_uuid)
                    if isinstance(remote, dict):
                        # 즉시 조회와 주기 대사는 동일한 REST 체결 증빙을 사용한다.
                        local = dict(self.order_journal.get_order_by_client_id(identifier)
                                     or self.order_journal.get_order_by_uuid(identifier) or {})
                        local.setdefault("exchange", self._resolve_exchange_name(exchange))
                        valid, parsed = OrderJournal._parse_and_validate_remote_order(local, remote, {})
                        if valid:
                            raw_state = parsed["raw_state"]
                            exec_price = parsed["avg_p"]
                            exec_vol = parsed["exec_vol"]
                            paid_fee = parsed["paid_fee"]
                            rem_vol = parsed["rem_vol"]
                            if exec_vol > 0:
                                break
                except Exception as e:
                    logger.debug(f"[{market}] 청산 주문 즉시 조회 예외: {e}")

        # 2. 미체결 또는 조회 실패 시: 절대로 가상 손익을 기록하지 않음 (P0-1)
        if exec_vol <= 0:
            logger.info("⏳ [%s] 주문 접수 완료 (ACK/OPEN). 실제 체결 대기 중 (가상 손익 미생성)", market)
            return {
                "confirmed": False,
                "status": OrderStatus.OPEN if raw_state in ("wait", "watch") else OrderStatus.ACKNOWLEDGED,
                "filled_delta": 0.0,
                "pnl_krw": 0.0,
                "message": "체결 확인 대기",
            }

        # 3. 실제 체결 확인된 경우에만 공통 체결 처리기 호출
        order_status = OrderStatus.FILLED if rem_vol == 0.0 or raw_state == "done" else OrderStatus.PARTIALLY_FILLED
        fill_res = self.fill_processor.process_order_fill(
            order_identifier=identifier,
            status=order_status,
            executed_volume=exec_vol,
            avg_price=exec_price,
            fee=paid_fee,
            remaining_volume=rem_vol,
            exchange_uuid=order_uuid,
            exchange_state=raw_state,
            exit_reason=exit_reason,
            avg_buy_price=avg_buy_price,
            korean_name=korean_name,
            timestamp_str=now_str,
            expected_price=fallback_price,
            rest_confirmed=True,
        )

        pnl_krw = float(fill_res.get("pnl_krw", 0.0) or 0.0)
        pnl_pct = float(fill_res.get("pnl_pct", 0.0) or 0.0)

        return {
            "exec_price": exec_price,
            "exec_vol": exec_vol,
            "pnl_krw": pnl_krw,
            "pnl_pct": pnl_pct,
            "paid_fee": paid_fee,
        }

    def get_position_check_observation(self, markets: set[str]) -> dict[str, Any]:
        """화면 대상 중 최근 15초 안에 실시간 손절 검사에 도달한 범위를 반환한다."""
        now = time.monotonic()
        with self._lock:
            # 오래된 관측을 정리하고 대상 목록이나 주문 정보를 API로 노출하지 않는다.
            self._position_check_at = {
                market: entry for market, entry in self._position_check_at.items() if now - entry[0] < 15.0
            }
            observed = [self._position_check_at[market][1] for market in markets if market in self._position_check_at]
        return {
            "position_count": len(markets),
            "observed_count": len(observed),
            "last_check_at": max(observed, default=None),
            "valid_until": min(observed) + 15.0 if observed else None,
        }

    def on_price_tick(self, market: str, current_price: float) -> None:
        """0.1초 실시간 웹소켓 체결가 수신 시 즉시 트레일링 스탑 / 손절 감시 및 자동 청산 (P0-2 동시성 락 적용)"""
        if current_price <= 0 or not market.startswith("KRW-"):
            return

        currency = market.split("-")[-1]
        # 메모리 세트를 통해 미보유 코인은 락 경합 및 잔고 조회 없이 즉각 O(1) 반환
        with self._balance_lock:
            initialized = self._active_held_initialized
            is_held = currency in self._active_held_currencies
        if initialized and not is_held:
            return

        now_ts = time.time()
        with self._lock:
            if now_ts - self._last_trigger.get(market, 0.0) < 5.0:
                return

        # P0-2: 이미 진행 중인 청산 주문이 있거나 다른 스레드에서 청산 중인 경우 중복 청산 차단.
        # 단, 활성 청산 주문이 PARTIAL_TP 지정가뿐이면 급락 손절·하드스탑 감시는 계속 허용한다.
        if self.trailing_tracker.is_exiting(market):
            return
        only_partial_tp_active = False
        if self.order_journal.has_active_exit_order(market):
            check_only_ptp = getattr(self.order_journal, "has_only_partial_tp_exit_order", None)
            if callable(check_only_ptp) and check_only_ptp(market):
                only_partial_tp_active = True
            else:
                return

        # 수동·격리 종목은 5분 사이클과 동일하게 실시간 자동 청산을 차단한다.
        if not is_exit_allowed(market, self.order_journal, self.trailing_tracker):
            return

        try:
            exchange = self.get_exchange()
            currency = market.split("-")[-1]
            balances = self._get_cached_balances(ttl=1.5)
            coin_info = balances.get(currency, {"balance": 0.0, "locked": 0.0, "avg_buy_price": 0.0})
            coin_available = float(coin_info.get("balance", 0.0) or 0.0)
            coin_locked = float(coin_info.get("locked", 0.0) or 0.0)
            # PARTIAL_TP 지정가에 잠긴 수량도 급락 손절 시 취소 후 매도 대상이므로 총 보유량으로 감시한다.
            coin_total = coin_available + (coin_locked if only_partial_tp_active else 0.0)
            # 동일 종목에 수동 보유분이 혼합되어 있어도 저널에 기록된 봇 순보유 수량을 초과 매도하지 않는다.
            get_bot_vol = getattr(self.order_journal, "get_bot_position_volume", None)
            if callable(get_bot_vol):
                try:
                    bot_vol = float(get_bot_vol(market) or 0.0)
                    if bot_vol > 0.0:
                        coin_available = min(coin_available, bot_vol)
                        coin_total = min(coin_total, bot_vol)
                except (TypeError, ValueError):
                    pass
            avg_buy_price = float(coin_info.get("avg_buy_price", 0.0) or 0.0)
            coin_value = coin_total * current_price

            if coin_value < self.min_order_krw or avg_buy_price <= 0:
                return

            korean_name = exchange.get_korean_name(market)
            strat = self.latest_strategies.get(market, {})
            strat_snapshot = strat.get("entry_strategy_snapshot") or {}
            curr_regime = (
                strat_snapshot.get("entry_btc_regime")
                or getattr(self.trailing_tracker, "current_btc_regime", "NORMAL")
            ).upper()
            is_bull_regime = (curr_regime == "BULL_TREND")
            is_swing = getattr(self.trailing_tracker, "is_swing_position", lambda m: False)(market)
            is_new_listing = getattr(self.trailing_tracker, "is_new_listing_position", lambda m: False)(market)
            is_mr = getattr(self.trailing_tracker, "is_mean_reversion_position", lambda m: False)(market) is True
            is_major = is_major_market(market)

            # 진입 직후 털림 방지: 손절선은 평단가 대비 레짐/전략별 기본 손절 이하로 안전 마진 보장
            is_ai_tightened_sl_hit = False
            get_swing_prof = getattr(self.trailing_tracker, "get_position_risk_profile", None)
            swing_profile = get_swing_prof(market) if (is_swing and callable(get_swing_prof)) else None
            if is_mr:
                get_dyn_sl = getattr(self.trailing_tracker, "get_dynamic_stop_loss", None)
                mr_sl = float(get_dyn_sl(market) or 0.0) if callable(get_dyn_sl) else 0.0
                if mr_sl <= 0:
                    mr_sl = float(strat_snapshot.get("stop_loss") or 0.0)
                base_stop_loss = mr_sl if (0 < mr_sl < avg_buy_price) else (avg_buy_price * (1.0 - StrategyPolicy.MR_MAX_SL_PCT))
                effective_stop_loss = base_stop_loss
            else:
                if is_swing and isinstance(swing_profile, dict) and float(swing_profile.get("stop_dist_pct", 0.0) or 0.0) > 0:
                    base_stop_loss = avg_buy_price * (1.0 - float(swing_profile["stop_dist_pct"]))
                else:
                    base_stop_loss = calculate_position_stop(avg_buy_price, is_swing, is_new_listing, is_bull_regime)
                # 신규 진입 분석의 임시 가격을 기존 포지션 손절선으로 재사용하지 않는다.
                effective_stop_loss = base_stop_loss
                # AI TIGHTEN_STOP 동적 상향 손절선은 실시간 틱에서도 즉시 반영해 5분 사이클 지연을 해소한다.
                get_dyn_sl = getattr(self.trailing_tracker, "get_dynamic_stop_loss", None)
                raw_dyn_sl = get_dyn_sl(market) if callable(get_dyn_sl) else None
                if isinstance(raw_dyn_sl, (int, float)) and not isinstance(raw_dyn_sl, bool):
                    dyn_sl_val = float(raw_dyn_sl)
                    if math.isfinite(dyn_sl_val) and dyn_sl_val > effective_stop_loss:
                        effective_stop_loss = dyn_sl_val
                        is_ai_tightened_sl_hit = True

            # 🛡️ [수익 보존 브레이크이븐]: MEAN_REVERSION은 전용 목표/손절을 유지하므로 건너뛴다.
            # 스윙 동적 프로필 존재 시 R-배수 본전선(pre/post TP1)을 우선 사용한다.
            if (not is_mr) and self.trailing_tracker.is_breakeven_active(market, avg_buy_price=avg_buy_price):
                get_tp_stage = getattr(self.trailing_tracker, "get_tp_stage", None)
                tp_stage = int(get_tp_stage(market) or 0) if callable(get_tp_stage) else 0
                if is_swing and isinstance(swing_profile, dict):
                    be_pct = float(
                        swing_profile.get("breakeven_stop_post_tp1_pct", 0.0)
                        if tp_stage >= 1
                        else swing_profile.get("breakeven_stop_pre_tp1_pct", 0.0)
                    )
                    if be_pct <= 0:
                        be_pct = StrategyPolicy.get_breakeven_stop_pct(is_swing, is_major, tp_stage=tp_stage)
                else:
                    be_pct = StrategyPolicy.get_breakeven_stop_pct(is_swing, is_major, tp_stage=tp_stage)
                breakeven_sl = avg_buy_price * (1.0 + be_pct)
                if breakeven_sl > effective_stop_loss:
                    effective_stop_loss = breakeven_sl
                    is_ai_tightened_sl_hit = False
            now_str = get_kst_now_str()

            # 0. 단일 종목 절대 손실 하드 스탑 (동적 스윙 프로필 우선, 미존재 시 전략 기본 하드스탑)
            if is_swing:
                if isinstance(swing_profile, dict) and float(swing_profile.get("hard_stop_pct", 0.0) or 0.0) > 0:
                    hard_stop_pct = float(swing_profile["hard_stop_pct"])
                else:
                    hard_stop_pct = StrategyPolicy.SWING_HARD_STOP_PCT
            elif is_mr:
                hard_stop_pct = StrategyPolicy.MR_HARD_STOP_PCT
            elif is_new_listing:
                hard_stop_pct = StrategyPolicy.NEW_LISTING_HARD_STOP_PCT
            else:
                hard_stop_pct = 0.045
            hard_stop_price = avg_buy_price * (1.0 - hard_stop_pct)
            is_hard_stop = current_price <= hard_stop_price

            # 유효 시세·잔고·자동 청산 대상 검사를 통과해 손절 조건을 평가한 시각만 기록한다.
            # 이 관측은 주문 제출이나 체결 여부에 영향을 주지 않는다.
            if all(math.isfinite(value) for value in (current_price, coin_value, effective_stop_loss, hard_stop_price)):
                with self._lock:
                    self._position_check_at[market] = (time.monotonic(), time.time())

            # 1. 실시간 손절 검사 (단일 틱 휩소 및 호가 긁힘 순간 털림 방지)
            if (effective_stop_loss > 0 and current_price <= effective_stop_loss) or is_hard_stop:
                with self._lock:
                    first_hit = self._sl_first_hit_time.setdefault(market, now_ts)
                    self._sl_hit_count[market] = self._sl_hit_count.get(market, 0) + 1
                    if is_swing and isinstance(swing_profile, dict) and float(swing_profile.get("severe_drop_pct", 0.0) or 0.0) > 0:
                        severe_drop_threshold = 1.0 - float(swing_profile["severe_drop_pct"])
                    else:
                        severe_drop_threshold = calculate_realtime_severe_drop_threshold(is_swing, is_bull_regime)
                    is_severe_drop = current_price <= (avg_buy_price * severe_drop_threshold)
                    hit_duration = now_ts - first_hit

                    # 급락/하드스탑이 아닌 일반 손절선 터치: 3초 지속 또는 5회 이상 틱 누적 시에만 통과
                    if not is_hard_stop and not is_severe_drop:
                        if hit_duration < 3.0 and self._sl_hit_count[market] < 5:
                            logger.debug(
                                f"⚠️ [{market}] 손절선 터치 ({current_price:,.2f}원 <= {effective_stop_loss:,.2f}원, "
                                f"{self._sl_hit_count[market]}회, {hit_duration:.1f}초) - 순간 틱 휩소 방어 대기 중"
                            )
                            return

                    if now_ts - self._last_trigger.get(market, 0.0) < 5.0:
                        return
                    self._last_trigger[market] = now_ts
                    self._sl_hit_count[market] = 0
                    self._sl_first_hit_time.pop(market, None)

                # P0-2: 원자적 청산 락 획득
                if not self.trailing_tracker.acquire_exit_lock(market):
                    return

                try:
                    stop_type = "절대 하드스탑(Hard-Stop)" if is_hard_stop else "손절"
                    logger.warning(
                        f"⚡ [실시간 웹소켓 {stop_type} 발동] {korean_name}({market}) 현재가({current_price:,.8f}원) <= 기준선({hard_stop_price if is_hard_stop else effective_stop_loss:,.8f}원). 즉시 시장가 매도!"
                    )
                    canceled_cnt = self.cancel_bot_open_orders(market)
                    sell_volume = (
                        self._refresh_sellable_volume_after_cancel(market, currency, coin_available)
                        if canceled_cnt > 0
                        else coin_available
                    )

                    ex_name = self._resolve_exchange_name(exchange)
                    sl_prefix = "HARD_STOP" if is_hard_stop else ("AI_TIGHTENED_STOP" if is_ai_tightened_sl_hit else "STOP_LOSS")
                    sl_exit_reason = f"{sl_prefix}: 0.1초 실시간 웹소켓 {stop_type} 실행"
                    get_pos_id = getattr(self.order_journal, "get_active_position_id", None)
                    pos_id = (get_pos_id(market) if callable(get_pos_id) else None) or market
                    order_res = self.order_executor.submit(
                        exchange,
                        market=market,
                        side="ask",
                        volume=sell_volume,
                        ord_type="market",
                        position_id=pos_id,
                        expected_price=current_price,
                        exit_reason=sl_exit_reason,
                        avg_buy_price=avg_buy_price,
                        exchange_name=ex_name,
                    )
                    self._invalidate_balance_cache()

                    self._confirm_and_record_exit(
                        exchange=exchange,
                        market=market,
                        korean_name=korean_name,
                        side_label="STOP_LOSS",
                        order_res=order_res,
                        avg_buy_price=avg_buy_price,
                        fallback_price=current_price,
                        fallback_vol=sell_volume,
                        exit_reason=f"0.1초 실시간 웹소켓 손절 실행 (손절선 {effective_stop_loss:,.2f}원 터치)",
                        now_str=now_str,
                    )

                    # [알림 최적화] 거래소 앱 자체 알림 활용을 위해 텔레그램 실시간 손절 알림 비활성화
                    pass
                finally:
                    self.trailing_tracker.release_exit_lock(market)
                return
            else:
                # 손절선 위로 복귀 시 틱 카운터 및 터치 시각 리셋
                with self._lock:
                    if market in self._sl_hit_count:
                        self._sl_hit_count[market] = 0
                    if market in self._sl_first_hit_time:
                        self._sl_first_hit_time.pop(market, None)

            # 활성 PARTIAL_TP 지정가가 걸려 있는 동안은 손절·하드스탑만 우선 우회하고 일반 익절·트레일링 중복 제출은 차단한다.
            if only_partial_tp_active:
                return

            # 2. 실시간 3단계 분할 익절 & 가속 트레일링 스탑 검사
            action_type, peak_p, _trigger_p, peak_profit_pct, realized_profit_pct = (
                self.trailing_tracker.check_position(
                    market, current_price, avg_buy_price, btc_regime=curr_regime
                )
            )

            if action_type in ("PARTIAL_TP", "PARTIAL_TP_1", "PARTIAL_TP_2"):
                is_stage2 = (action_type == "PARTIAL_TP_2")
                stage = 2 if is_stage2 else 1
                original_filled = self.order_journal.get_latest_confirmed_entry_volume(market) if is_swing else 0.0
                if is_new_listing:
                    scalp_ratio = StrategyPolicy.NEW_LISTING_PARTIAL_TP_RATIO
                elif is_stage2:
                    scalp_ratio = 0.50
                else:
                    scalp_ratio = StrategyPolicy.PARTIAL_TP_1_RATIO
                sell_vol = calculate_partial_take_profit_volume(
                    is_swing=is_swing,
                    stage=stage,
                    available_volume=coin_available,
                    original_filled_volume=original_filled,
                    scalp_stage_ratio=scalp_ratio,
                    current_price=current_price,
                    min_order_krw=self.min_order_krw,
                )
                sell_val = sell_vol * current_price
                if is_swing and sell_vol <= 0.0:
                    logger.warning("[%s] 스윙 원보유 확정 수량을 찾지 못해 분할익절 주문을 보류합니다.", market)
                    return
                if sell_val >= self.min_order_krw:
                    with self._lock:
                        if now_ts - self._last_trigger.get(market, 0.0) < 5.0:
                            return
                        self._last_trigger[market] = now_ts

                    if not self.trailing_tracker.acquire_exit_lock(market):
                        return

                    try:
                        if is_swing:
                            if is_major:
                                stage_target_pct = (
                                    getattr(StrategyPolicy, "SWING_MAJOR_PARTIAL_TP_2_PCT", 0.050)
                                    if is_stage2
                                    else getattr(StrategyPolicy, "SWING_MAJOR_PARTIAL_TP_1_PCT", 0.025)
                                )
                                stage_ratio_pct = int(
                                    (
                                        getattr(StrategyPolicy, "SWING_MAJOR_PARTIAL_TP_2_RATIO", 0.30)
                                        if is_stage2
                                        else getattr(StrategyPolicy, "SWING_MAJOR_PARTIAL_TP_1_RATIO", 0.40)
                                    )
                                    * 100
                                )
                            else:
                                stage_target_pct = (
                                    StrategyPolicy.SWING_PARTIAL_TP_2_PCT
                                    if is_stage2
                                    else StrategyPolicy.SWING_PARTIAL_TP_1_PCT
                                )
                                stage_ratio_pct = int(
                                    (
                                        StrategyPolicy.SWING_PARTIAL_TP_2_RATIO
                                        if is_stage2
                                        else StrategyPolicy.SWING_PARTIAL_TP_1_RATIO
                                    )
                                    * 100
                                )
                            stage_label = f"{'2차' if is_stage2 else '1차'} +{stage_target_pct*100:.1f}%({stage_ratio_pct}%)"
                        else:
                            stage_label = (
                                f"2차 +{StrategyPolicy.PARTIAL_TP_2_PCT*100:.1f}%(25%)"
                                if is_stage2
                                else f"1차 +{StrategyPolicy.PARTIAL_TP_1_PCT*100:.1f}%({int(StrategyPolicy.PARTIAL_TP_1_RATIO*100)}%)"
                            )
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
                            f"⚡ [실시간 {stage_label} 분할익절] {korean_name}({market}) 현재가 {current_price:,.2f}원(+{realized_profit_pct:.2f}%). {tp_mode_label} 분할 익절!"
                        )
                        self.cancel_bot_open_orders(market)

                        ex_name = self._resolve_exchange_name(exchange)
                        submit_kwargs: dict[str, Any] = {
                            "market": market,
                            "side": "ask",
                            "volume": sell_vol,
                            "ord_type": tp_ord_type,
                            "position_id": market,
                            "expected_price": tp_limit_price if tp_limit_price is not None else current_price,
                            # OrderFillProcessor가 확인 체결에서 단계 전진을 식별할 수 있도록
                            # 표시 문구와 별개로 안정적인 익절 단계 코드를 저널에 남긴다.
                            "exit_reason": f"PARTIAL_TP_{stage}: 0.1초 실시간 {stage_label} 도달 분할 익절",
                            "avg_buy_price": avg_buy_price,
                            "exchange_name": ex_name,
                        }
                        if tp_limit_price is not None:
                            submit_kwargs["price"] = tp_limit_price
                        order_res = self.order_executor.submit(exchange, **submit_kwargs)
                        self._invalidate_balance_cache()

                        self._confirm_and_record_exit(
                            exchange=exchange,
                            market=market,
                            korean_name=korean_name,
                            side_label=f"PARTIAL_TP_{2 if is_stage2 else 1}",
                            order_res=order_res,
                            avg_buy_price=avg_buy_price,
                            fallback_price=current_price,
                            fallback_vol=sell_vol,
                            exit_reason=f"PARTIAL_TP_{stage}: 0.1초 실시간 {stage_label} 도달 분할 익절",
                            now_str=now_str,
                        )

                        # [알림 최적화] 거래소 앱 자체 알림 활용을 위해 텔레그램 실시간 분할익절 알림 비활성화
                        pass
                    finally:
                        self.trailing_tracker.release_exit_lock(market)

            elif action_type == "TRAILING_STOP":
                with self._lock:
                    if now_ts - self._last_trigger.get(market, 0.0) < 5.0:
                        return
                    self._last_trigger[market] = now_ts

                if not self.trailing_tracker.acquire_exit_lock(market):
                    return

                try:
                    logger.info(
                        f"⚡ [실시간 트레일링 스탑 최고점 익절] {korean_name}({market}) 최고 {peak_p:,.2f}원(+{peak_profit_pct:.2f}%) ➜ 현재 {current_price:,.2f}원(+{realized_profit_pct:.2f}%). 즉시 전량 시장가 익절!"
                    )
                    self.cancel_bot_open_orders(market)

                    ex_name = self._resolve_exchange_name(exchange)
                    order_res = self.order_executor.submit(
                        exchange,
                        market=market,
                        side="ask",
                        volume=coin_available,
                        ord_type="market",
                        position_id=market,
                        expected_price=current_price,
                        exit_reason="0.1초 실시간 최고점 대비 트레일링 스탑 익절",
                        avg_buy_price=avg_buy_price,
                        exchange_name=ex_name,
                    )
                    self._invalidate_balance_cache()

                    self._confirm_and_record_exit(
                        exchange=exchange,
                        market=market,
                        korean_name=korean_name,
                        side_label="TRAILING_STOP",
                        order_res=order_res,
                        avg_buy_price=avg_buy_price,
                        fallback_price=current_price,
                        fallback_vol=coin_available,
                        exit_reason="0.1초 실시간 최고점 대비 트레일링 스탑 익절",
                        now_str=now_str,
                    )

                    # [알림 최적화] 거래소 앱 자체 알림 활용을 위해 텔레그램 실시간 트레일링 익절 알림 비활성화
                    pass
                finally:
                    self.trailing_tracker.release_exit_lock(market)

            elif action_type == "MR_TP":
                with self._lock:
                    if now_ts - self._last_trigger.get(market, 0.0) < 5.0:
                        return
                    self._last_trigger[market] = now_ts

                if not self.trailing_tracker.acquire_exit_lock(market):
                    return

                try:
                    logger.info(
                        f"🎯 [실시간 평균회귀 목표 익절] {korean_name}({market}) 현재가 {current_price:,.2f}원(+{realized_profit_pct:.2f}%). 즉시 전량 시장가 익절!"
                    )
                    canceled_cnt = self.cancel_bot_open_orders(market)
                    sell_volume = (
                        self._refresh_sellable_volume_after_cancel(market, currency, coin_available)
                        if canceled_cnt > 0
                        else coin_available
                    )
                    if sell_volume <= 0.0:
                        return
                    ex_name = self._resolve_exchange_name(exchange)
                    get_pos_id = getattr(self.order_journal, "get_active_position_id", None)
                    pos_id = (get_pos_id(market) if callable(get_pos_id) else None) or market
                    order_res = self.order_executor.submit(
                        exchange,
                        market=market,
                        side="ask",
                        volume=sell_volume,
                        ord_type="market",
                        position_id=pos_id,
                        expected_price=current_price,
                        exit_reason="MR_TP: 0.1초 실시간 평균회귀 목표 익절",
                        avg_buy_price=avg_buy_price,
                        exchange_name=ex_name,
                    )
                    self._invalidate_balance_cache()
                    self._confirm_and_record_exit(
                        exchange=exchange,
                        market=market,
                        korean_name=korean_name,
                        side_label="MR_TP",
                        order_res=order_res,
                        avg_buy_price=avg_buy_price,
                        fallback_price=current_price,
                        fallback_vol=sell_volume,
                        exit_reason="MR_TP: 0.1초 실시간 평균회귀 목표 익절",
                        now_str=now_str,
                    )
                finally:
                    self.trailing_tracker.release_exit_lock(market)
        except Exception as e:
            logger.debug(f"실시간 시세 콜백 처리 예외 ({market}): {e}")
