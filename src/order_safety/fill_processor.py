"""Idempotent fill reconciliation shared across runtime paths."""

from __future__ import annotations

import logging
import hashlib
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

_KST = timezone(timedelta(hours=9))


def _parse_entry_timestamp(value: Any) -> float:
    """epoch(초) 또는 ISO/KST 문자열을 안전하게 epoch(초)로 변환한다."""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if math.isfinite(ts) and ts > 0 else 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        numeric = float(text)
        return numeric if math.isfinite(numeric) and numeric > 0 else 0.0
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_KST)
        return float(dt.timestamp())
    except ValueError:
        return 0.0

from order_safety.cooldown import CooldownManager
from order_safety.fee_allocation import apply_confirmed_fill, confirmed_fill_delta
from order_safety.journal import OrderJournal
from order_safety.risk_off_loss_reentry import RiskOffLossReentryGuard
from order_safety.types import OrderStatus

logger = logging.getLogger(__name__)

class OrderFillProcessor:
    """
    공통 체결 처리기 (Execution Reconciler / OrderFillProcessor)
    - “거래소의 주문 접수 ACK는 체결이 아니다. 실제 체결이 확인된 수량(fill_delta)만 포지션과 손익에 반영한다.”
    - Private WebSocket, REST reconcile, 실시간 리스크 엔진, 5분 루프 공통 단일 진입점
    """

    def __init__(
        self,
        order_journal: OrderJournal,
        risk_manager: Any = None,
        trade_memory: Any = None,
        trailing_tracker: Any = None,
        telegram: Any = None,
        send_fill_alerts: bool = False,
        cooldown_manager: Any = None,
        risk_off_loss_reentry_guard: Any = None,
    ):
        self.order_journal = order_journal
        self.risk_manager = risk_manager
        self.trade_memory = trade_memory
        self.trailing_tracker = trailing_tracker
        # 청산 쿨다운은 주문 접수 시점이 아닌 확인 체결 증가분에만 기록한다.
        self.cooldown_manager = cooldown_manager
        # 업비트 RISK_OFF 모멘텀 돌파 당일 재진입 차단 (확정 매도 손실만 기록).
        self.risk_off_loss_reentry_guard = risk_off_loss_reentry_guard
        self.telegram = telegram
        self.send_fill_alerts = send_fill_alerts

    def process_order_fill(
        self,
        order_identifier: str,
        status: str,
        executed_volume: float,
        avg_price: float = 0.0,
        fee: float = 0.0,
        remaining_volume: float = 0.0,
        exchange_uuid: str | None = None,
        exchange_state: str | None = None,
        exit_reason: str | None = None,
        avg_buy_price: float | None = None,
        korean_name: str | None = None,
        timestamp_str: str | None = None,
        expected_price: float | None = None,
        chart_img: bytes | None = None,
        rest_confirmed: bool = False,
    ) -> dict[str, Any]:
        """
        체결 내역을 멱등(Idempotent)하고 단조적(Monotonic)으로 반영하며 슬리피지를 추적하는 단일 체결 처리기 (P0-1, P0-3)
        """
        pending_telegram_caption: str | None = None
        with self.order_journal._lock:
            order = None
            for o in self.order_journal.orders:
                if (
                    o.get("client_order_id") == order_identifier
                    or (exchange_uuid and o.get("exchange_uuid") == exchange_uuid)
                    or o.get("exchange_order_id") == order_identifier
                ):
                    order = o
                    break

            if not order:
                logger.debug("체결 처리 대상 주문 미발견: %s", order_identifier)
                return {"processed": False, "fill_delta": 0.0, "pnl_krw": 0.0, "status": status}

            managed = rest_confirmed and isinstance(self.order_journal, OrderJournal)
            pending = order.get("pending_confirmed_fill") if managed else None
            if pending and (pending["executed_volume"], pending["avg_price"], pending["fee"]) != (executed_volume, avg_price, fee):
                # 먼저 영속된 REST 증빙을 적용해야 이후 누적 응답의 증분이 어긋나지 않는다.
                self.process_order_fill(order_identifier=order["client_order_id"], rest_confirmed=True, **pending)

            client_order_id = order["client_order_id"]
            market = order["market"]
            side = str(order.get("side", "")).lower()
            is_buy = side in ("bid", "buy")
            position_id = order.get("position_id") or market
            stored_exit_reason = order.get("exit_reason") or exit_reason or "MANUAL_EXIT"

            prev_processed_vol = float(order.get("processed_executed_volume", 0.0) or 0.0)
            prev_processed_fee = float(order.get("processed_fee", 0.0) or 0.0)

            if managed and (executed_volume < prev_processed_vol or fee < prev_processed_fee or (
                prev_processed_vol > 0 and executed_volume == prev_processed_vol and (
                    fee != prev_processed_fee or (
                        order.get("confirmed_cumulative_average") is not None and
                        avg_price != order["confirmed_cumulative_average"]
                    )
                )
            )):
                # 단조성을 잃은 REST 응답으로 과거에 확정한 기준점을 덮어쓰지 않는다.
                self.order_journal.suspend_entry_for_reconciliation("rest_fill_watermark_conflict")
                return {"processed": False, "fill_delta": 0.0, "pnl_krw": 0.0,
                        "status": OrderStatus.RECONCILIATION_PENDING}

            fill_delta = max(0.0, float(executed_volume) - prev_processed_vol)
            fee_delta = max(0.0, float(fee) - prev_processed_fee)

            # ACK·OPEN·대사 대기는 체결 증빙이 아니다. 체결량 증가 없이 FILLED로 승격하지 않는다.
            non_fill_statuses = {
                OrderStatus.ACKNOWLEDGED,
                OrderStatus.OPEN,
                OrderStatus.RECONCILIATION_PENDING,
                OrderStatus.UNKNOWN,
                OrderStatus.PENDING_SUBMISSION,
            }
            if fill_delta <= 0.0 and status == OrderStatus.FILLED:
                if str(order.get("status")) == OrderStatus.FILLED:
                    logger.debug(
                        "[%s] 이미 FILLED 완료된 주문의 후속 대사 확인 (client_order_id=%s)",
                        market, client_order_id,
                    )
                    status = OrderStatus.FILLED
                else:
                    logger.warning(
                        "[%s] 체결 증가분 없이 FILLED 상태를 거부했습니다 (client_order_id=%s)",
                        market, client_order_id,
                    )
                    status = str(order.get("status") or OrderStatus.RECONCILIATION_PENDING)
            elif fill_delta <= 0.0 and status in non_fill_statuses:
                status = str(status)

            pnl_krw = 0.0
            pnl_pct = 0.0
            effective_price = avg_price if avg_price > 0 else float(order.get("price", 0.0) or 0.0)
            cumulative_average = effective_price
            prior_average = order.get("confirmed_cumulative_average")
            if fill_delta > 0 and prior_average is not None:
                # 누적 평균을 증분 단가로 쓰면 두 번째 부분 체결부터 금액이 왜곡된다.
                try:
                    delta = confirmed_fill_delta(
                        {"volume": prev_processed_vol, "average": prior_average, "fee": prev_processed_fee},
                        {"volume": executed_volume, "average": avg_price, "fee": fee},
                    )
                except ValueError:
                    self.order_journal.mark(
                        client_order_id, OrderStatus.RECONCILIATION_PENDING,
                        reconciliation_reason="누적 확정 체결 정보의 증가분을 검증할 수 없음",
                    )
                    return {"processed": False, "fill_delta": 0.0, "pnl_krw": 0.0,
                            "status": OrderStatus.RECONCILIATION_PENDING}
                effective_price = float(delta["price"])
                fill_delta = float(delta["volume"])
                fee_delta = float(delta["fee"])
            now_str = timestamp_str or time.strftime("%Y-%m-%d %H:%M:%S")

            event_ts = time.time()
            accounting_fields: dict[str, Any] = {}
            allocated_fee = 0.0
            net_pnl = None
            net_cost = None
            if managed and fill_delta > 0:
                pending = order.get("pending_confirmed_fill")
                # 영속화된 최초 확인 시각을 재처리에서도 사용한다.
                if pending is None:
                    pending = {
                        "status": status, "executed_volume": executed_volume, "avg_price": avg_price,
                        "fee": fee, "remaining_volume": remaining_volume, "exchange_uuid": exchange_uuid,
                        "exchange_state": exchange_state, "exit_reason": stored_exit_reason,
                        "avg_buy_price": avg_buy_price, "timestamp_str": now_str, "expected_price": expected_price,
                    }
                    self.order_journal.mark(client_order_id, order["status"],
                                            pending_confirmed_fill=pending, confirmed_event_ts=event_ts)
                event_ts = order["confirmed_event_ts"]
                now_str = pending["timestamp_str"]
                # 최초 체크포인트는 신규 매수의 첫 증분으로만 만들고 기존 원가를 추정하지 않는다.
                prior = self.order_journal.get_fill_cost_checkpoint(market, position_id)
                if any(o is not order and o.get("pending_confirmed_fill") and
                       o.get("market") == market and o.get("position_id") == position_id and
                       o.get("confirmed_event_ts", 0) < event_ts for o in self.order_journal.orders):
                    raise RuntimeError("같은 포지션의 먼저 확인된 체결을 대사해야 합니다")
                blocked = bool(order.get("accounting_blocked"))
                if (not is_buy and (prior is None or position_id == market)) or (
                    prev_processed_vol > 0 and prior_average is None
                ):
                    blocked = True
                if not blocked and avg_price > 0:
                    try:
                        basis_key = f"{client_order_id}:{executed_volume}"
                        state, outcome = apply_confirmed_fill(
                            prior["fill_cost_state"] if prior else None,
                            {"event_key": basis_key, "side": "buy" if is_buy else "sell",
                             "volume": fill_delta, "price": effective_price, "fee": fee_delta},
                        )
                    except ValueError:
                        blocked = True
                    else:
                        # 주문 저널 누적량이 이미 중복을 막으므로 원가 체크포인트에 개별 키를 남기지 않는다.
                        state["events"] = {}
                        accounting_fields.update(fill_cost_state=state,
                                                 fill_cost_revision=(prior["fill_cost_revision"] + 1 if prior else 1))
                        if not is_buy:
                            allocated_fee = float(outcome["entry_fee"])
                            net_pnl = float(outcome["net_pnl"])
                            net_cost = effective_price * fill_delta - fee_delta - net_pnl
                else:
                    blocked = True
                accounting_fields["accounting_blocked"] = blocked
                if blocked:
                    self.order_journal.suspend_entry_for_reconciliation("confirmed_fill_cost_unavailable")
            accounting_blocked = bool(accounting_fields.get("accounting_blocked"))

            # 실시간 체결 슬리피지(Slippage Bps) 연산
            exp_p = expected_price or float(order.get("expected_price", 0.0) or order.get("price", 0.0) or 0.0)
            slippage_bps = 0.0
            # 체결 증가가 없는 주문가 대체값은 실제 체결 슬리피지가 아니다.
            if fill_delta > 0 and exp_p > 0 and effective_price > 0:
                if is_buy:
                    slippage_bps = ((effective_price - exp_p) / exp_p) * 10000.0
                else:
                    slippage_bps = ((exp_p - effective_price) / exp_p) * 10000.0

            if fill_delta > 0 and abs(slippage_bps) >= 30.0:
                logger.warning(
                    f"⚠️ [{market}] 슬리피지 편차 감지: {slippage_bps:+.1f} bps (체결단가: {effective_price:,.2f} vs 목표단가: {exp_p:,.2f})"
                )

            # 1. 체결 증가분(fill_delta > 0)에 대해서만 포지션 및 손익 반영
            if fill_delta > 0:
                if is_buy:
                    # 매수 첫 체결 시점에만 진입시간 생성 (P0-1)
                    if prev_processed_vol == 0.0 and self.trailing_tracker:
                        if managed:
                            self.trailing_tracker.set_entry_time(market, ts=event_ts, strict=True)
                        else:
                            self.trailing_tracker.set_entry_time(market)
                        # 주문 ACK/거절에는 전략 슬롯 상태를 남기지 않는다. 실제 첫 매수
                        # 체결만 해당 포지션의 스윙/신규상장/평균회귀/단타 모드를 확정한다.
                        buy_snap = order.get("entry_strategy_snapshot") or {}
                        entry_mode = str(buy_snap.get("strategy_mode") or "SCALP")
                        self.trailing_tracker.set_strategy_mode(market, entry_mode, **({"strict": True} if managed else {}))
                        if entry_mode.upper() == "SWING":
                            set_prof = getattr(self.trailing_tracker, "set_position_risk_profile", None)
                            swing_prof = buy_snap.get("swing_risk_profile")
                            if callable(set_prof) and isinstance(swing_prof, dict):
                                set_prof(market, swing_prof, **({"strict": True} if managed else {}))
                        elif entry_mode.upper() == "MEAN_REVERSION":
                            update_dyn = getattr(self.trailing_tracker, "update_dynamic_exit", None)
                            if callable(update_dyn):
                                mr_sl = float(buy_snap.get("stop_loss") or 0.0)
                                mr_tp = float(buy_snap.get("target_price") or 0.0)
                                update_dyn(
                                    market,
                                    target_price=mr_tp if mr_tp > 0 else None,
                                    stop_loss=mr_sl if mr_sl > 0 else None,
                                    runner_mode=False,
                                )
                    logger.info(
                    "🛒 [%s] 실제 매수 체결 확인: 증가분=%.6f, 체결단가=%.8f, 수수료=%.2f, 슬리피지=%+.1fbps",
                        market, fill_delta, effective_price, fee_delta, slippage_bps,
                    )

                    # 텔레그램 매수 체결 알림 발송 (체결 기반 실시간 알림)
                    entry_snapshot = dict(order.get("entry_strategy_snapshot") or {})
                    k_name = korean_name or entry_snapshot.get("korean_name") or order.get("korean_name") or market.replace("KRW-", "")
                    tp = entry_snapshot.get("target_price") or order.get("target_price")
                    sl = entry_snapshot.get("stop_loss") or order.get("stop_loss")
                    alpha = entry_snapshot.get("alpha_score")
                    raw_exchange = str(
                        entry_snapshot.get("exchange")
                        or order.get("exchange")
                        or order.get("exchange_name")
                        or getattr(self.order_journal, "exchange_scope", "")
                        or ""
                    ).upper()
                    exchange_tag = "업비트"
                    entry_reason = entry_snapshot.get("entry_reason") or order.get("entry_reason") or ""
                    currency = market.replace("KRW-", "")
                    total_fill_krw = int(fill_delta * effective_price)

                    is_fully_filled = (status == OrderStatus.FILLED) or (remaining_volume <= 1e-8)
                    status_label = "체결 완료" if is_fully_filled else f"부분 체결 (누적 {prev_processed_vol + fill_delta:.6f})"

                    tp_str = f"• 목표가: {float(tp):,.2f} KRW | 손절가: {float(sl):,.2f} KRW\n" if tp and sl else ""
                    alpha_str = f"• AI 알파 스코어: <b>{alpha}점</b>\n" if alpha is not None else ""
                    reason_str = f"• 진입 사유: <i>{entry_reason}</i>\n" if entry_reason else ""
                    slip_str = f" ({slippage_bps:+.1f} bps)" if abs(slippage_bps) >= 0.1 else ""

                    caption = (
                        f"🛒 <b>[{exchange_tag} {k_name}({market}) 매수 {status_label}!]</b>\n"
                        f"• 실체결 단가: <b>{effective_price:,.2f} KRW</b>{slip_str}\n"
                        f"• 체결 수량: {fill_delta:.6f} {currency}\n"
                        f"• 체결 금액: <b>{total_fill_krw:,d} KRW</b>\n"
                        f"• 지불 수수료: {fee_delta:,.2f} KRW\n"
                        f"{tp_str}"
                        f"{alpha_str}"
                        f"{reason_str}"
                        f"• 주문 ID: <code>{order.get('exchange_uuid') or order.get('exchange_order_id') or exchange_uuid or client_order_id}</code>\n"
                        f"• 체결 일시: {now_str}"
                    )

                    if self.send_fill_alerts and self.telegram:
                        pending_telegram_caption = caption


                elif not accounting_blocked:
                    stored_upper = str(stored_exit_reason).upper()
                    if self.trailing_tracker and "PARTIAL_TP_" in stored_upper:
                        # 부분 체결도 실제 수량 감소이므로 해당 단계의 본전 보호를 즉시
                        # 활성화하되, 주문 ACK/OPEN/UNKNOWN에는 절대로 전진하지 않는다.
                        stage = 2 if "PARTIAL_TP_2" in stored_upper else 1
                        self.trailing_tracker.mark_partial_take_profit_filled(
                            market, stage, fill_delta, **({"strict": True} if managed else {}),
                        )
                    # 매도 체결: 실제 체결 증가분만 실현 손익 계산 (P0-1, P0-3)
                    effective_avg_buy_price = avg_buy_price or float(order.get("avg_buy_price", 0.0) or 0.0)
                    if net_cost is not None:
                        effective_avg_buy_price = (net_cost - allocated_fee) / fill_delta
                    if effective_price <= 0 or effective_avg_buy_price <= 0:
                        # 0원 체결/진입가는 손익·쿨다운·학습 데이터에 절대 기록하지 않는다.
                        self.order_journal.mark(
                            client_order_id,
                            OrderStatus.RECONCILIATION_PENDING,
                            reconciliation_reason="매도 체결가 또는 진입가가 0 이하",
                            last_event_at=time.time(),
                        )
                        logger.error("🛑 [%s] 0원 체결 데이터로 매도 손익 반영을 차단했습니다.", market)
                        return {"processed": False, "fill_delta": 0.0, "pnl_krw": 0.0, "status": OrderStatus.RECONCILIATION_PENDING}
                    proceeds = (effective_price * fill_delta) - fee_delta
                    cost_basis = effective_avg_buy_price * fill_delta
                    pnl_krw = proceeds - cost_basis
                    pnl_pct = ((effective_price - effective_avg_buy_price) / effective_avg_buy_price * 100.0) if effective_avg_buy_price > 0 else 0.0
                    if net_pnl is not None and net_cost:
                        pnl_krw = net_pnl
                        pnl_pct = net_pnl / net_cost * 100.0
                    # 실현 손익 기반 청산 사유 레이블 직관화
                    refined_exit_reason = stored_exit_reason
                    is_win = pnl_krw > 0
                    stored_upper = str(stored_exit_reason).upper()
                    if "TRAILING" in stored_upper or "트레일링" in str(stored_exit_reason):
                        if pnl_krw > 0:
                            refined_exit_reason = "트레일링 익절"
                        elif pnl_pct >= -0.5:
                            refined_exit_reason = "트레일링 본전방어"
                        else:
                            refined_exit_reason = "트레일링 방어매도"
                    elif "MOMENTUM_EARLY_EXIT" in stored_upper or "모멘텀" in str(stored_exit_reason):
                        if pnl_krw >= 0:
                            refined_exit_reason = "모멘텀 조기 본전탈출"
                        else:
                            refined_exit_reason = "모멘텀 소멸 방어탈출"
                    elif "TIME_STOP" in stored_upper or "타임스탑" in str(stored_exit_reason):
                        if pnl_pct >= 1.5:
                            refined_exit_reason = "타임스탑 고수익익절 (PROFIT_TIMESTOP)"
                        elif pnl_pct >= 0.2:
                            refined_exit_reason = "타임스탑 본전익절 (BREAKEVEN_TIMESTOP)"
                        elif pnl_pct >= -0.5:
                            refined_exit_reason = "타임스탑 횡보청산"
                        else:
                            refined_exit_reason = "타임스탑 추세이탈청산"
                    elif "PARTIAL_TP" in stored_upper or "분할익절" in str(stored_exit_reason):
                        refined_exit_reason = "2차 분할익절" if "PARTIAL_TP_2" in stored_upper else "1차 분할익절"
                    elif "STOP_LOSS" in stored_upper or "HARD_STOP" in stored_upper or "손절" in str(stored_exit_reason):
                        if pnl_krw > 0:
                            refined_exit_reason = "본전 보장 익절"
                        elif pnl_pct >= -0.5:
                            refined_exit_reason = "본전 방어"
                        else:
                            refined_exit_reason = "손절 방어"
                    elif "MR_TP" in stored_upper:
                        refined_exit_reason = "평균회귀 익절"
                    elif "MR_TIME_STOP" in stored_upper:
                        refined_exit_reason = "평균회귀 타임스탑익절" if pnl_krw > 0 else "평균회귀 타임스탑"
                    elif "MR_STOP_LOSS" in stored_upper:
                        refined_exit_reason = "평균회귀 본전방어" if pnl_krw >= 0 else "평균회귀 손절"
                    elif "SWING_TREND" in stored_upper or "스윙" in str(stored_exit_reason):
                        if pnl_krw > 0:
                            refined_exit_reason = "스윙 추세 익절"
                        elif pnl_pct >= -0.5:
                            refined_exit_reason = "스윙 추세 본전방어"
                        else:
                            refined_exit_reason = "스윙 추세 이탈"
                    elif "AI_EMERGENCY" in stored_upper or "EMERGENCY_EXIT" in stored_upper:
                        if pnl_krw > 0:
                            refined_exit_reason = "AI 긴급 익절탈출"
                        elif pnl_pct >= -0.5:
                            refined_exit_reason = "AI 긴급 본전탈출"
                        else:
                            refined_exit_reason = "AI 긴급 비상탈출"
                    elif "AI_TIGHTENED" in stored_upper or "TIGHTENED_STOP" in stored_upper:
                        if pnl_krw > 0:
                            refined_exit_reason = "AI 손절선 상향 익절"
                        else:
                            refined_exit_reason = "AI 손절선 상향 방어"
                    elif "PANIC" in stored_upper:
                        refined_exit_reason = "긴급 전량매도"
                    elif "MANUAL" in stored_upper:
                        refined_exit_reason = "수동 청산"

                    # 사용자가 수동 매수한 종목 또는 수동 청산("MANUAL") 건은 봇의 실현 손익에 합산하지 않음
                    is_manual_trade = (
                        "MANUAL" in stored_upper
                        or bool(order.get("is_manual"))
                        or bool(order.get("is_manual_position"))
                    )
                    if not is_manual_trade:
                        try:
                            from position_guard import is_protected_market
                            if is_protected_market(market):
                                is_manual_trade = True
                        except Exception:
                            pass

                    # 일일 통계에 이미 저장된 지문 형식을 보존하여 업그레이드 후 재적용을 막는다.
                    event_key = hashlib.sha256(f"{client_order_id}:{float(executed_volume):.8f}".encode()).hexdigest()
                    if self.risk_manager and not is_manual_trade:
                        # 일일 통계와 체결 지문은 같은 파일에서 갱신한다.
                        risk_kwargs = {"event_ts": event_ts} if managed else {}
                        self.risk_manager.add_realized_trade(pnl_krw, is_win=is_win, event_key=event_key, **risk_kwargs)

                    if self.cooldown_manager:
                        # 쿨다운은 원본 청산 사유 코드를 사용하되, 실현 손익이 양수인 익절 건은
                        # 손절 누적 카운트나 손절 쿨다운이 걸리지 않도록 익절 사유 코드로 매핑하여 전달한다.
                        cooldown_exit_reason = stored_exit_reason
                        if is_win:
                            if "STOP_LOSS" in stored_upper or "HARD_STOP" in stored_upper or "손절" in str(stored_exit_reason):
                                cooldown_exit_reason = "BREAKEVEN_PROFIT_STOP"
                            elif "AI_TIGHTENED" in stored_upper or "TIGHTENED_STOP" in stored_upper:
                                cooldown_exit_reason = "AI_TIGHTENED_PROFIT"
                            elif "MR_TP" in stored_upper or ("MR_TIME_STOP" in stored_upper):
                                cooldown_exit_reason = "MR_PROFIT_EXIT"
                            elif "MR_STOP_LOSS" in stored_upper:
                                cooldown_exit_reason = "MR_BREAKEVEN_STOP"
                            elif "SWING_TREND" in stored_upper:
                                cooldown_exit_reason = "SWING_TREND_PROFIT"
                            elif "TIME_STOP" in stored_upper or "타임스탑" in str(stored_exit_reason):
                                if pnl_pct >= 1.5:
                                    cooldown_exit_reason = "PROFIT_TIMESTOP"
                                elif pnl_pct >= 0.2:
                                    cooldown_exit_reason = "BREAKEVEN_TIMESTOP"
                        cooldown_kwargs = {"event_key": event_key, "event_ts": event_ts} if (
                            managed and isinstance(self.cooldown_manager, CooldownManager)
                        ) else {}
                        self.cooldown_manager.record_exit(
                            market, cooldown_exit_reason, exit_price=effective_price, **cooldown_kwargs,
                        )

                    if self.risk_off_loss_reentry_guard:
                        loss_exchange = (
                            str(order.get("exchange") or getattr(self.order_journal, "exchange_scope", "") or "")
                            .strip()
                            .lower()
                        )
                        self.risk_off_loss_reentry_guard.record_confirmed_loss_exit(
                            exchange=loss_exchange,
                            market=market,
                            exit_reason=stored_exit_reason,
                            net_pnl_krw=pnl_krw,
                            **({"event_key": event_key, "exit_ts": event_ts} if
                               managed and isinstance(self.risk_off_loss_reentry_guard, RiskOffLossReentryGuard) else {}),
                        )

                    entry_order = self.order_journal.get_entry_order_for_exit(
                        order, **({"exact": True} if managed else {}),
                    )
                    entry_snapshot = dict((entry_order or {}).get("entry_strategy_snapshot") or {})
                    # 매도 주문이 구 position_id를 쓰더라도 진입 주문의 고유 ID로 포지션 관계를 보존한다.
                    position_id = (entry_order or {}).get("position_id") or position_id
                    if self.trade_memory:
                        raw_tags = [
                            str(entry_snapshot.get("strategy_mode") or "").strip(),
                            str(entry_snapshot.get("candidate_type") or "").strip(),
                            str(entry_snapshot.get("policy_mode") or "").strip(),
                        ]
                        strategy_tags = list(dict.fromkeys(t for t in raw_tags if t))
                        # trailing_tracker.clear(market) 호출 전에 진입 시각과 청산 시점 BTC 레짐을 확보한다.
                        entry_ts_val = 0.0
                        if self.trailing_tracker:
                            get_entry_time = getattr(self.trailing_tracker, "get_entry_time", None)
                            if callable(get_entry_time):
                                entry_ts_val = _parse_entry_timestamp(get_entry_time(market))
                            if entry_ts_val <= 0:
                                entry_times_map = getattr(self.trailing_tracker, "entry_times", None)
                                if isinstance(entry_times_map, dict):
                                    entry_ts_val = _parse_entry_timestamp(
                                        entry_times_map.get(market) or entry_times_map.get(market.upper())
                                    )
                        if entry_ts_val <= 0 and entry_order:
                            entry_ts_val = _parse_entry_timestamp(entry_order.get("filled_at"))
                        if entry_ts_val <= 0 and entry_order:
                            entry_ts_val = _parse_entry_timestamp(entry_order.get("created_at"))
                        if entry_ts_val <= 0:
                            entry_ts_val = _parse_entry_timestamp(entry_snapshot.get("entry_decision_at"))

                        trade_memory_extras: dict[str, Any] = {}
                        bars_held_val: int | None = None
                        if 0 < entry_ts_val <= event_ts:
                            elapsed_sec = event_ts - entry_ts_val
                            trade_memory_extras["hold_duration_min"] = round(elapsed_sec / 60.0, 2)
                            trade_memory_extras["entry_time"] = datetime.fromtimestamp(
                                entry_ts_val, tz=_KST
                            ).strftime("%Y-%m-%d %H:%M:%S")
                            bars_held_val = max(0, int(elapsed_sec // 300))
                            if str(entry_snapshot.get("strategy_mode") or "").upper() == "SWING":
                                trade_memory_extras["bars_held_4h"] = max(0, int(elapsed_sec // 14400))

                        consensus_id_val = str(entry_snapshot.get("consensus_id") or "").strip()
                        if consensus_id_val:
                            trade_memory_extras["consensus_id"] = consensus_id_val

                        tracker_btc_regime = (
                            str(getattr(self.trailing_tracker, "current_btc_regime", "") or "").strip()
                            if self.trailing_tracker
                            else ""
                        )
                        resolved_exit_btc_regime = (
                            tracker_btc_regime
                            if tracker_btc_regime and tracker_btc_regime.upper() != "UNKNOWN"
                            else str(entry_snapshot.get("exit_btc_regime") or "UNKNOWN")
                        )

                        self.trade_memory.record_completed_trade(
                            market=market,
                            side=refined_exit_reason,
                            trade_id=f"fill-{event_key}",
                            entry_price=effective_avg_buy_price,
                            exit_price=effective_price,
                            filled_volume=fill_delta,
                            fee=fee_delta + allocated_fee,
                            slippage=slippage_bps / 10000.0,
                            pnl_pct=pnl_pct,
                            pnl_krw=pnl_krw,
                            reason=refined_exit_reason,
                            timestamp=now_str,
                            position_id=position_id,
                            order_status=status,
                            exchange=(
                                entry_snapshot.get("exchange")
                                or (entry_order or {}).get("exchange")
                                or getattr(self.trade_memory, "exchange_scope", "")
                                or getattr(self.order_journal, "exchange_scope", "")
                                or "upbit"
                            ),
                            btc_regime=entry_snapshot.get("entry_btc_regime", "UNKNOWN"),
                            alpha_score=entry_snapshot.get("alpha_score"),
                            indicators=entry_snapshot.get("indicators", {}),
                            bars_held=bars_held_val,
                            entry_btc_regime=entry_snapshot.get("entry_btc_regime", "UNKNOWN"),
                            exit_btc_regime=resolved_exit_btc_regime,
                            entry_reason=entry_snapshot.get("entry_reason", ""),
                            entry_decision_at=entry_snapshot.get("entry_decision_at", ""),
                            target_price=entry_snapshot.get("target_price"),
                            stop_loss=entry_snapshot.get("stop_loss"),
                            strategy_mode=entry_snapshot.get("strategy_mode", "SCALP"),
                            candidate_type=entry_snapshot.get("candidate_type", ""),
                            policy_mode=entry_snapshot.get("policy_mode", ""),
                            strategy_tags=strategy_tags,
                            **trade_memory_extras,
                        )
                    logger.info(
                        "🎉 [%s] 실제 매도 체결 확인 (%s): 증가분=%.6f, 체결단가=%.2f, 손익=%+.0f원(%.2f%%), 슬리피지=%+.1fbps",
                        market, refined_exit_reason, fill_delta, effective_price, pnl_krw, pnl_pct, slippage_bps,
                    )

                    # [알림 최적화] 거래소 앱 자체 알림 활용을 위해 텔레그램 매도 체결 알림 비활성화
                    pass

            # 2. 부분익절 주문 완료는 포지션 전체 완료가 아니다. 확정 전량 청산 주문의
            # REST/Private-WS FILLED 결과에서만 트레일링·전략 상태를 정리한다.
            is_partial_take_profit = "PARTIAL_TP_" in str(stored_exit_reason).upper()
            cost_state = accounting_fields.get("fill_cost_state")
            if managed and not accounting_blocked:
                # 업비트 수량 정밀도(1e-8) 이하 미세 잔차는 전량 청산 완료로 간주해 포지션 잔류를 방지한다.
                is_full_exit = cost_state is not None and float(cost_state["volume"]) <= 1e-8
            else:
                is_full_exit = not is_partial_take_profit and status == OrderStatus.FILLED and remaining_volume <= 1e-8
            if not is_buy and is_full_exit and self.trailing_tracker:
                self.trailing_tracker.clear(market, **({"strict": True} if managed else {}))

            # 3. 저널 상태 영속 업데이트
            update_fields: dict[str, Any] = {
                "executed_volume": executed_volume,
                "processed_executed_volume": executed_volume,
                "remaining_volume": remaining_volume,
                "avg_price": cumulative_average,
                "fee": fee,
                "processed_fee": fee,
                "last_event_at": time.time(),
            }
            # REST 원본 상태를 내부 상태와 함께 저장해 취소 후 오래된 wait가 남지 않게 한다.
            if rest_confirmed and exchange_state is not None:
                update_fields["exchange_state"] = exchange_state
            if fill_delta > 0:
                update_fields["slippage_bps"] = round(slippage_bps, 1)
            # 검증된 첫 확정 평균부터 추적한다. 기존 부분 체결의 평균 출처는 추정하지 않는다.
            if fill_delta > 0 and avg_price > 0 and (prev_processed_vol == 0 or prior_average is not None):
                update_fields["confirmed_cumulative_average"] = cumulative_average
            if exchange_uuid:
                update_fields["exchange_uuid"] = exchange_uuid
            if managed and fill_delta > 0:
                update_fields.update(accounting_fields, pending_confirmed_fill=None)
            self.order_journal.mark(client_order_id, status, **update_fields)

            result = {
                "processed": (fill_delta > 0),
                "fill_delta": fill_delta,
                "fee_delta": fee_delta,
                "pnl_krw": pnl_krw,
                "pnl_pct": pnl_pct,
                "slippage_bps": round(slippage_bps, 1),
                "status": status,
                "order": order,
            }

        # 네트워크 I/O(텔레그램 발송)는 저널 락 해제 후 실행해 실시간 손절 조회를 블로킹하지 않는다.
        if pending_telegram_caption and self.telegram:
            try:
                if chart_img:
                    self.telegram.send_photo(chart_img, caption=pending_telegram_caption)
                else:
                    self.telegram.send_message(pending_telegram_caption)
            except Exception as te:
                logger.warning("매수 체결 텔레그램 알림 발송 실패: %s", te)

        return result
