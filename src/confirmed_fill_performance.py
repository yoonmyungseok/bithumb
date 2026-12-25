"""확정 체결(processed_executed_volume) 기준 성과 집계 및 운영 리포트.

주문 저널과 daily_stats.json을 읽기 전용으로 조회하며, 저널 원본은 수정하지 않는다.
ACK·미체결·취소(체결량 0) 주문은 실현 성과에 포함하지 않는다.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
from decimal import Decimal
from typing import Any

from order_safety.fee_allocation import apply_confirmed_fill
from order_safety.types import OrderStatus
from risk_manager import get_kst_now_str
from state_store import load_json_with_backup_recovery

KST = datetime.timezone(datetime.timedelta(hours=9))
REPORT_SCHEMA_VERSION = 1

_MONITOR_ORDER_STATUSES = (
    OrderStatus.RECONCILIATION_PENDING,
    OrderStatus.OPEN,
    OrderStatus.CANCELED,
    OrderStatus.UNKNOWN,
)


def _is_buy_side(side: str) -> bool:
    return str(side or "").lower() in {"bid", "buy"}


def _is_sell_side(side: str) -> bool:
    return str(side or "").lower() in {"ask", "sell"}


def kst_date_from_ts(ts: float) -> str:
    """Unix epoch 초를 KST 거래일(YYYY-MM-DD)로 변환한다."""
    if ts <= 0:
        return ""
    return datetime.datetime.fromtimestamp(ts, tz=KST).strftime("%Y-%m-%d")


def kst_datetime_from_ts(ts: float) -> str:
    if ts <= 0:
        return ""
    return datetime.datetime.fromtimestamp(ts, tz=KST).strftime("%Y-%m-%d %H:%M:%S")


def load_order_journal_orders(journal_path: str) -> tuple[list[dict[str, Any]], str]:
    """order_journal.json을 읽기 전용으로 로드한다. 파일이 없으면 빈 목록."""
    data = load_json_with_backup_recovery(journal_path, default=[], allow_repair=False)
    exchange_scope = ""
    if isinstance(data, dict):
        exchange_scope = str(data.get("exchange_scope", "")).lower()
        orders = data.get("orders", [])
    elif isinstance(data, list):
        orders = data
    else:
        orders = []
    if not isinstance(orders, list):
        return [], exchange_scope
    return [dict(o) for o in orders if isinstance(o, dict)], exchange_scope


def load_daily_stats_snapshot(stats_path: str) -> dict[str, Any]:
    """daily_stats.json을 읽기 전용으로 로드한다."""
    data = load_json_with_backup_recovery(stats_path, default={}, allow_repair=False)
    return dict(data) if isinstance(data, dict) else {}


def recover_recent_completed_trades(
    journal_path: str, recent_trades: list[dict[str, Any]], recent_orders: list[dict[str, Any]], *, now: float,
) -> list[dict[str, Any]]:
    """회계 연결이 막힌 전량 청산을 업비트 대시보드에서만 읽기 전용으로 보완한다."""
    try:
        with open(journal_path, encoding="utf-8") as file:
            journal = json.load(file)
    except (OSError, ValueError):
        return recent_trades
    if not isinstance(journal, dict) or journal.get("exchange_scope") != "upbit":
        return recent_trades
    orders = journal.get("orders")
    if not isinstance(orders, list):
        return recent_trades

    names = {o.get("market"): o.get("korean_name") for o in recent_orders if isinstance(o, dict)}
    if not all(isinstance(t, dict) for t in recent_trades):
        return recent_trades
    existing = {str(t.get("trade_id") or "") for t in recent_trades}
    existing_times = {(str(t.get("market") or ""), str(t.get("timestamp") or "")) for t in recent_trades}
    last_order: dict[str, dict[str, Any]] = {}
    cost_states: dict[str, dict[str, dict[str, Any]]] = {}
    recovered = []
    for order in orders:
        if not isinstance(order, dict) or order.get("exchange") not in (None, "", "upbit"):
            continue
        market = order.get("market")
        if not isinstance(market, str) or not market.startswith("KRW-"):
            continue
        entry = last_order.get(market)
        last_order[market] = order
        position = order.get("position_id")
        checkpoints = cost_states.setdefault(market, {})
        state = order.get("fill_cost_state")
        if isinstance(position, str) and isinstance(state, dict):
            checkpoints[position] = state
        if (
            not entry or order.get("accounting_blocked") is not True
            or position != market or order.get("side") not in ("ask", "sell")
            or entry.get("side") not in ("bid", "buy")
            or entry.get("accounting_blocked") is not False
            or "PARTIAL_TP" in str(order.get("exit_reason", "")).upper()
        ):
            continue
        # 직전 동일 종목 매수가 유일한 활성 원가 장부여야 한다. 이전 구형 저널의
        # 순수량은 보유 증빙으로 사용하지 않고, 수량·계좌 평단가·양쪽 REST 체결을 교차 검증한다.
        try:
            ts = float(order["confirmed_event_ts"])
            entry_position = entry["position_id"]
            if not (
                entry_position and entry_position != market
                and 0 < float(entry["confirmed_event_ts"]) <= float(order["created_at"]) <= ts
                and now - 86400 <= ts <= now
                and all(
                    leg.get("status") == OrderStatus.FILLED and leg.get("exchange_state") == "done"
                    and not leg.get("pending_confirmed_fill") and Decimal(str(leg["remaining_volume"])) == 0
                    for leg in (entry, order)
                )
                and {pid for pid, cp in checkpoints.items() if Decimal(cp["volume"]) != 0} == {entry_position}
            ):
                continue
            volume = Decimal(str(order["processed_executed_volume"]))
            entry_price = Decimal(str(entry["confirmed_cumulative_average"]))
            exit_price = Decimal(str(order["confirmed_cumulative_average"]))
            buy_fee = Decimal(str(entry["processed_fee"]))
            sell_fee = Decimal(str(order["processed_fee"]))
            account_price = Decimal(str(order["avg_buy_price"]))
            cost_state = checkpoints[entry_position]
            if not (
                volume == Decimal(str(entry["processed_executed_volume"])) == Decimal(cost_state["volume"])
                and buy_fee == Decimal(cost_state["entry_fee"])
                and entry_price > 0 and account_price > 0
                and math.isclose(float(entry_price), float(account_price), rel_tol=0, abs_tol=1e-8)
                and math.isclose(float(Decimal(cost_state["cost"]) / volume), float(entry_price), rel_tol=0, abs_tol=1e-8)
                and order["client_order_id"]
            ):
                continue
            timestamp = kst_datetime_from_ts(ts)
            event_key = hashlib.sha256(f'{order["client_order_id"]}:{float(volume):.8f}'.encode()).hexdigest()
            if f"fill-{event_key}" in existing or (market, timestamp) in existing_times:
                continue
            _, outcome = apply_confirmed_fill(cost_state, {
                "event_key": event_key, "side": "sell", "volume": volume, "price": exit_price, "fee": sell_fee,
            })
            pnl = Decimal(outcome["net_pnl"])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            continue
        exit_reason = str(order.get("exit_reason") or "매도")
        recovered.append({
            "market": market, "exchange": "upbit", "korean_name": names.get(market) or market,
            "timestamp": timestamp, "side": exit_reason, "reason": f"{exit_reason} (저널 대사)",
            "entry_price": float(entry_price), "exit_price": float(exit_price), "pnl_krw": float(pnl),
        })
        existing_times.add((market, timestamp))
    if not recovered:
        return recent_trades
    return sorted([*recent_trades, *recovered], key=lambda trade: str(trade.get("timestamp") or ""), reverse=True)[:10]


def _order_event_ts(order: dict[str, Any]) -> float:
    for key in ("last_event_at", "updated_at", "created_at"):
        val = order.get(key)
        if val is None:
            continue
        try:
            ts = float(val)
        except (TypeError, ValueError):
            continue
        if ts > 0:
            return ts
    return 0.0


def _confirmed_volume(order: dict[str, Any]) -> float:
    """REST/체결 처리기가 반영한 확정 체결 누적량만 사용한다(ACK executed_volume 제외)."""
    return max(0.0, float(order.get("processed_executed_volume", 0.0) or 0.0))


def _confirmed_fee(order: dict[str, Any]) -> float:
    return max(0.0, float(order.get("processed_fee", 0.0) or 0.0))


def _find_entry_order(
    orders: list[dict[str, Any]],
    exit_order: dict[str, Any],
    available_volumes: dict[str, float] | None = None,
) -> dict[str, Any] | None:
    position_id = exit_order.get("position_id")
    market = exit_order.get("market")
    exit_ts = _order_event_ts(exit_order)

    # 1단계: position_id가 명시적이고 유효한 경우 우선 매칭 (단, 청산 시각 이전 및 가용 수량 존재)
    if position_id:
        for candidate in reversed(orders):
            if not _is_buy_side(str(candidate.get("side", ""))):
                continue
            if _order_event_ts(candidate) > exit_ts:
                continue
            cand_id = candidate.get("client_order_id", "")
            if available_volumes is not None and available_volumes.get(cand_id, 0.0) <= 1e-8:
                continue
            if candidate.get("position_id") == position_id or cand_id == position_id:
                if _confirmed_volume(candidate) > 0:
                    return candidate

    # 2단계: 동일 market에서 청산 시각 이전이면서 가용 체결 수량이 남아있는 가장 최근 매수 주문 매칭
    for candidate in reversed(orders):
        if not _is_buy_side(str(candidate.get("side", ""))):
            continue
        if _order_event_ts(candidate) > exit_ts:
            continue
        cand_id = candidate.get("client_order_id", "")
        if available_volumes is not None and available_volumes.get(cand_id, 0.0) <= 1e-8:
            continue
        if candidate.get("market") == market and _confirmed_volume(candidate) > 0:
            return candidate

    return None


def _strategy_path_from_snapshot(snapshot: dict[str, Any]) -> str:
    if not snapshot:
        return "UNKNOWN"
    reason = str(snapshot.get("entry_reason", "") or "").strip()
    if reason:
        return reason
    phase = str(snapshot.get("momentum_phase", "") or "").strip()
    if phase:
        return f"MOMENTUM:{phase}"
    mode = str(snapshot.get("strategy_mode", "") or "").strip()
    return mode or "STANDARD"


def _entry_type_from_snapshot(snapshot: dict[str, Any]) -> str:
    if not snapshot:
        return "UNKNOWN"
    mode = str(snapshot.get("strategy_mode", "") or "").strip()
    if mode:
        return mode.upper()
    return str(snapshot.get("ord_type", "limit")).upper()


def count_non_performance_orders(orders: list[dict[str, Any]]) -> dict[str, int]:
    """리포트 필수: 미확정·비체결 주문 상태별 건수."""
    counts = {status: 0 for status in _MONITOR_ORDER_STATUSES}
    for order in orders:
        status = str(order.get("status", OrderStatus.UNKNOWN) or OrderStatus.UNKNOWN).upper()
        if status in counts:
            counts[status] += 1
    return counts


def build_trade_legs_from_journal(
    orders: list[dict[str, Any]],
    *,
    exchange: str,
) -> list[dict[str, Any]]:
    """확정 매도 체결(processed_executed_volume>0)마다 1개의 실현 손익 레그를 생성한다."""
    legs: list[dict[str, Any]] = []
    # KST 거래일·종목별 이전 청산 횟수 → 재진입 여부
    closed_count_by_day_market: dict[tuple[str, str], int] = {}

    # 매수 주문 가용 체결 수량 추적 (이미 이전 청산에 매칭되어 소진된 매수 주문의 중복 매칭 방지)
    buy_available_vol: dict[str, float] = {}
    for o in orders:
        if _is_buy_side(str(o.get("side", ""))) and _confirmed_volume(o) > 0:
            cid = str(o.get("client_order_id") or "")
            if cid:
                buy_available_vol[cid] = _confirmed_volume(o)

    sell_orders = [
        o for o in orders
        if _is_sell_side(str(o.get("side", ""))) and _confirmed_volume(o) > 0
    ]
    sell_orders.sort(key=_order_event_ts)

    for exit_order in sell_orders:
        exit_vol = _confirmed_volume(exit_order)
        exit_price = float(exit_order.get("avg_price", 0.0) or 0.0)
        if exit_price <= 0:
            continue

        entry_order = _find_entry_order(orders, exit_order, available_volumes=buy_available_vol)
        entry_price = float(exit_order.get("avg_buy_price", 0.0) or 0.0)
        entry_vol = 0.0
        entry_fee_total = 0.0
        entry_slippage_bps = 0.0
        snapshot: dict[str, Any] = {}
        entry_ts = 0.0

        if entry_order:
            entry_price = float(entry_order.get("avg_price", 0.0) or 0.0) or entry_price
            entry_vol = _confirmed_volume(entry_order)
            entry_fee_total = _confirmed_fee(entry_order)
            entry_slippage_bps = float(entry_order.get("slippage_bps", 0.0) or 0.0)
            snapshot = dict(entry_order.get("entry_strategy_snapshot") or {})
            entry_ts = _order_event_ts(entry_order)

            # 매칭된 매수 주문의 가용 수량 차감
            cand_id = str(entry_order.get("client_order_id") or "")
            if cand_id in buy_available_vol:
                buy_available_vol[cand_id] = max(0.0, buy_available_vol[cand_id] - exit_vol)

        if entry_price <= 0:
            continue

        exit_ts = _order_event_ts(exit_order)
        kst_date = kst_date_from_ts(exit_ts)
        market = str(exit_order.get("market", "") or "")

        exit_fee = _confirmed_fee(exit_order)
        entry_fee_alloc = (entry_fee_total * (exit_vol / entry_vol)) if entry_vol > 0 else 0.0

        # fill_processor와 동일: 매도 수수료만 proceeds에서 차감한 총손익
        proceeds = (exit_price * exit_vol) - exit_fee
        cost_basis = entry_price * exit_vol
        gross_pnl_krw = proceeds - cost_basis
        net_pnl_krw = gross_pnl_krw - entry_fee_alloc

        pnl_pct = ((exit_price - entry_price) / entry_price * 100.0) if entry_price > 0 else 0.0
        exit_slippage_bps = float(exit_order.get("slippage_bps", 0.0) or 0.0)
        hold_sec = max(0.0, exit_ts - entry_ts) if entry_ts > 0 and exit_ts > 0 else 0.0

        day_market_key = (kst_date, market)
        is_reentry = closed_count_by_day_market.get(day_market_key, 0) > 0
        closed_count_by_day_market[day_market_key] = closed_count_by_day_market.get(day_market_key, 0) + 1

        legs.append({
            "kst_trading_date": kst_date,
            "exchange": exchange,
            "market": market,
            "strategy_path": _strategy_path_from_snapshot(snapshot),
            "regime": str(snapshot.get("entry_btc_regime") or snapshot.get("btc_regime") or "UNKNOWN"),
            "entry_type": _entry_type_from_snapshot(snapshot),
            "entry_price": round(entry_price, 8),
            "entry_volume": round(exit_vol, 8),
            "exit_price": round(exit_price, 8),
            "exit_volume": round(exit_vol, 8),
            "entry_fee_krw": round(entry_fee_alloc, 4),
            "exit_fee_krw": round(exit_fee, 4),
            "total_fee_krw": round(entry_fee_alloc + exit_fee, 4),
            "entry_slippage_bps": round(entry_slippage_bps, 2),
            "exit_slippage_bps": round(exit_slippage_bps, 2),
            "hold_duration_sec": int(hold_sec),
            "hold_duration_min": round(hold_sec / 60.0, 2),
            "exit_reason": str(exit_order.get("exit_reason") or "MANUAL_EXIT"),
            "gross_pnl_krw": round(gross_pnl_krw, 2),
            "net_pnl_krw": round(net_pnl_krw, 2),
            "pnl_pct": round(pnl_pct, 4),
            "is_win": net_pnl_krw > 0,
            "is_same_market_reentry": is_reentry,
            "exit_client_order_id": exit_order.get("client_order_id", ""),
            "position_id": exit_order.get("position_id", ""),
            "exit_at_kst": kst_datetime_from_ts(exit_ts),
        })

    return legs


def summarize_trade_legs(legs: list[dict[str, Any]]) -> dict[str, Any]:
    """확정 체결 레그 기준 승률·Profit Factor·순손익·슬리피지 요약."""
    if not legs:
        return {
            "confirmed_fill_count": 0,
            "win_count": 0,
            "loss_count": 0,
            "win_rate_pct": 0.0,
            "profit_factor": None,
            "gross_win_krw": 0.0,
            "gross_loss_krw": 0.0,
            "total_gross_pnl_krw": 0.0,
            "total_net_pnl_krw": 0.0,
            "total_fee_krw": 0.0,
            "avg_entry_slippage_bps": 0.0,
            "avg_exit_slippage_bps": 0.0,
            "max_slippage_bps": 0.0,
        }

    wins = [leg for leg in legs if float(leg.get("net_pnl_krw", 0.0)) > 0]
    losses = [leg for leg in legs if float(leg.get("net_pnl_krw", 0.0)) <= 0]
    gross_win = sum(float(leg.get("net_pnl_krw", 0.0)) for leg in wins)
    gross_loss = abs(sum(float(leg.get("net_pnl_krw", 0.0)) for leg in losses))
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else None

    entry_slips = [float(leg.get("entry_slippage_bps", 0.0) or 0.0) for leg in legs]
    exit_slips = [float(leg.get("exit_slippage_bps", 0.0) or 0.0) for leg in legs]
    all_slips = entry_slips + exit_slips

    return {
        "confirmed_fill_count": len(legs),
        "win_count": len(wins),
        "loss_count": len(losses),
        "win_rate_pct": round(len(wins) / len(legs) * 100.0, 2),
        "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
        "gross_win_krw": round(gross_win, 2),
        "gross_loss_krw": round(gross_loss, 2),
        "total_gross_pnl_krw": round(sum(float(leg.get("gross_pnl_krw", 0.0)) for leg in legs), 2),
        "total_net_pnl_krw": round(sum(float(leg.get("net_pnl_krw", 0.0)) for leg in legs), 2),
        "total_fee_krw": round(sum(float(leg.get("total_fee_krw", 0.0)) for leg in legs), 2),
        "avg_entry_slippage_bps": round(sum(entry_slips) / len(entry_slips), 2) if entry_slips else 0.0,
        "avg_exit_slippage_bps": round(sum(exit_slips) / len(exit_slips), 2) if exit_slips else 0.0,
        "max_slippage_bps": round(max(all_slips), 2) if all_slips else 0.0,
    }


def _extract_kst_hour(exit_at_kst: str) -> str:
    """'YYYY-MM-DD HH:MM:SS' 형식의 KST 청산 시각에서 시(HH)를 추출한다."""
    text = str(exit_at_kst or "").strip()
    if len(text) >= 13 and text[10] in (" ", "T"):
        hour = text[11:13]
        if hour.isdigit():
            return hour
    return ""


def aggregate_by_hour_kst(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """KST 시간대(00~23시)별 확정 체결 건수·승률·순손익·평균 슬리피지 집계."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for leg in legs:
        hour = _extract_kst_hour(str(leg.get("exit_at_kst", "") or ""))
        if not hour:
            continue
        buckets.setdefault(hour, []).append(leg)

    rows: list[dict[str, Any]] = []
    for hour in sorted(buckets.keys()):
        hour_legs = buckets[hour]
        summary = summarize_trade_legs(hour_legs)
        rows.append({
            "hour_kst": f"{hour}:00",
            "count": summary["confirmed_fill_count"],
            "win_count": summary["win_count"],
            "win_rate_pct": summary["win_rate_pct"],
            "net_pnl_krw": summary["total_net_pnl_krw"],
            "total_fee_krw": summary["total_fee_krw"],
            "avg_exit_slippage_bps": summary["avg_exit_slippage_bps"],
        })
    return rows


def aggregate_by_regime(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """시장 레짐(NORMAL, BULL_TREND, RISK_OFF 등)별 확정 체결 성과 집계."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for leg in legs:
        regime = str(leg.get("regime") or "UNKNOWN").upper()
        buckets.setdefault(regime, []).append(leg)

    rows: list[dict[str, Any]] = []
    for regime, reg_legs in sorted(buckets.items(), key=lambda x: len(x[1]), reverse=True):
        summary = summarize_trade_legs(reg_legs)
        rows.append({
            "regime": regime,
            "count": summary["confirmed_fill_count"],
            "win_count": summary["win_count"],
            "win_rate_pct": summary["win_rate_pct"],
            "net_pnl_krw": summary["total_net_pnl_krw"],
            "total_fee_krw": summary["total_fee_krw"],
            "avg_entry_slippage_bps": summary["avg_entry_slippage_bps"],
            "avg_exit_slippage_bps": summary["avg_exit_slippage_bps"],
        })
    return rows


def aggregate_daily_kst(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """KST 거래일별 확정 체결 성과 롤업."""
    by_date: dict[str, list[dict[str, Any]]] = {}
    for leg in legs:
        d = str(leg.get("kst_trading_date", "") or "")
        if not d:
            continue
        by_date.setdefault(d, []).append(leg)

    rows: list[dict[str, Any]] = []
    for date_str in sorted(by_date.keys(), reverse=True):
        day_legs = by_date[date_str]
        summary = summarize_trade_legs(day_legs)
        rows.append({
            "kst_trading_date": date_str,
            "confirmed_fill_count": summary["confirmed_fill_count"],
            "win_rate_pct": summary["win_rate_pct"],
            "profit_factor": summary["profit_factor"],
            "net_pnl_krw": summary["total_net_pnl_krw"],
            "gross_pnl_krw": summary["total_gross_pnl_krw"],
            "total_fee_krw": summary["total_fee_krw"],
        })
    return rows


def compare_with_daily_stats(
    *,
    kst_date: str,
    legs: list[dict[str, Any]],
    daily_stats: dict[str, Any],
) -> dict[str, Any]:
    """daily_stats.json(자정 경계·누적)과 확정 체결 리포트 차이를 설명 가능하게 반환."""
    day_legs = [leg for leg in legs if leg.get("kst_trading_date") == kst_date]
    day_summary = summarize_trade_legs(day_legs)

    stats_date = str(daily_stats.get("date", "") or "")
    stats_pnl = float(daily_stats.get("realized_pnl_krw", 0.0) or 0.0)
    stats_trades = int(daily_stats.get("total_trades", 0) or 0)
    stats_wins = int(daily_stats.get("win_trades", 0) or 0)

    confirmed_net = float(day_summary["total_net_pnl_krw"])
    delta_pnl = round(confirmed_net - stats_pnl, 2)

    explanations: list[str] = [
        "일일 통계 파일은 확정 매도 체결 시점에 메모리·자정(KST) 경계로 누적된다.",
        "확정 체결 리포트는 주문 저널의 확정 체결량·수수료만 재집계하며 주문 접수·미체결 주문은 제외한다.",
    ]
    if stats_date and stats_date != kst_date:
        explanations.append(
            f"일일 통계 기록일({stats_date})과 비교 KST일({kst_date})이 다르면 당일 수치가 어긋날 수 있다.",
        )
    if delta_pnl != 0:
        explanations.append(
            "순손익 차이는 매수 수수료 배분·분할익절 레그 수·자정 전후 청산일 분류 또는 일일 통계 미동기화 때문일 수 있다.",
        )
    if stats_trades != day_summary["confirmed_fill_count"]:
        explanations.append(
            "체결 횟수 차이는 일일 통계가 청산 이벤트 건수를 세고, 리포트는 저널 매도 확정 레그 건수를 센다.",
        )

    return {
        "kst_date": kst_date,
        "daily_stats_date": stats_date,
        "daily_stats_realized_pnl_krw": round(stats_pnl, 2),
        "daily_stats_total_trades": stats_trades,
        "daily_stats_win_trades": stats_wins,
        "confirmed_fill_net_pnl_krw": confirmed_net,
        "confirmed_fill_count": day_summary["confirmed_fill_count"],
        "delta_pnl_krw": delta_pnl,
        "delta_trade_count": day_summary["confirmed_fill_count"] - stats_trades,
        "explanations": explanations,
    }


def build_confirmed_fill_report(
    *,
    data_dir: str,
    exchange: str,
    journal_path: str | None = None,
    daily_stats_path: str | None = None,
    recent_leg_limit: int = 30,
    daily_rollup_limit: int = 14,
) -> dict[str, Any]:
    """거래소 data_dir 기준 확정 체결 운영 리포트(읽기 전용)."""
    ex = exchange.strip().lower()
    j_path = journal_path or os.path.join(data_dir, "order_journal.json")
    s_path = daily_stats_path or os.path.join(data_dir, "daily_stats.json")

    orders, stored_scope = load_order_journal_orders(j_path)
    if stored_scope and stored_scope != ex:
        # 다른 거래소 저널이 섞이면 성과를 계산하지 않는다.
        orders = []

    daily_stats = load_daily_stats_snapshot(s_path)
    status_counts = count_non_performance_orders(orders)
    legs = build_trade_legs_from_journal(orders, exchange=ex)
    summary = summarize_trade_legs(legs)
    summary["order_status_excluded_counts"] = status_counts

    today_kst = get_kst_now_str()[:10]
    comparison = compare_with_daily_stats(
        kst_date=today_kst,
        legs=legs,
        daily_stats=daily_stats,
    )

    daily_rows = aggregate_daily_kst(legs)[:daily_rollup_limit]
    hourly_rows = aggregate_by_hour_kst(legs)
    regime_rows = aggregate_by_regime(legs)
    recent_legs = list(reversed(legs))[:recent_leg_limit]

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "exchange": ex,
        "generated_at_kst": get_kst_now_str(),
        "timezone": "Asia/Seoul",
        "data_sources": {
            "order_journal": os.path.abspath(j_path),
            "daily_stats": os.path.abspath(s_path),
            "read_only": True,
        },
        "summary": summary,
        "daily_kst_rollup": daily_rows,
        "hourly_kst_breakdown": hourly_rows,
        "regime_breakdown": regime_rows,
        "recent_trade_legs": recent_legs,
        "daily_stats_comparison": comparison,
    }


def _merge_performance_summaries(
    left: dict[str, Any],
    right: dict[str, Any],
) -> dict[str, Any]:
    """두 거래소 요약을 통합 탭 카드용으로 합산한다."""
    win_count = int(left.get("win_count", 0) or 0) + int(right.get("win_count", 0) or 0)
    loss_count = int(left.get("loss_count", 0) or 0) + int(right.get("loss_count", 0) or 0)
    fill_count = int(left.get("confirmed_fill_count", 0) or 0) + int(
        right.get("confirmed_fill_count", 0) or 0
    )
    gross_win = float(left.get("gross_win_krw", 0.0) or 0.0) + float(
        right.get("gross_win_krw", 0.0) or 0.0
    )
    gross_loss = float(left.get("gross_loss_krw", 0.0) or 0.0) + float(
        right.get("gross_loss_krw", 0.0) or 0.0
    )
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else None

    excluded: dict[str, int] = {}
    for summary in (left, right):
        for status, count in (summary.get("order_status_excluded_counts") or {}).items():
            excluded[status] = excluded.get(status, 0) + int(count or 0)

    left_cnt = int(left.get("confirmed_fill_count", 0) or 0)
    right_cnt = int(right.get("confirmed_fill_count", 0) or 0)
    avg_entry_slip = (
        (float(left.get("avg_entry_slippage_bps", 0.0) or 0.0) * left_cnt
         + float(right.get("avg_entry_slippage_bps", 0.0) or 0.0) * right_cnt)
        / fill_count
    ) if fill_count > 0 else 0.0
    avg_exit_slip = (
        (float(left.get("avg_exit_slippage_bps", 0.0) or 0.0) * left_cnt
         + float(right.get("avg_exit_slippage_bps", 0.0) or 0.0) * right_cnt)
        / fill_count
    ) if fill_count > 0 else 0.0
    max_slip = max(
        float(left.get("max_slippage_bps", 0.0) or 0.0),
        float(right.get("max_slippage_bps", 0.0) or 0.0),
    )

    return {
        "confirmed_fill_count": fill_count,
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate_pct": round(win_count / fill_count * 100.0, 2) if fill_count > 0 else 0.0,
        "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
        "gross_win_krw": round(gross_win, 2),
        "gross_loss_krw": round(gross_loss, 2),
        "total_gross_pnl_krw": round(
            float(left.get("total_gross_pnl_krw", 0.0) or 0.0)
            + float(right.get("total_gross_pnl_krw", 0.0) or 0.0),
            2,
        ),
        "total_net_pnl_krw": round(
            float(left.get("total_net_pnl_krw", 0.0) or 0.0)
            + float(right.get("total_net_pnl_krw", 0.0) or 0.0),
            2,
        ),
        "total_fee_krw": round(
            float(left.get("total_fee_krw", 0.0) or 0.0) + float(right.get("total_fee_krw", 0.0) or 0.0),
            2,
        ),
        "avg_entry_slippage_bps": round(avg_entry_slip, 2),
        "avg_exit_slippage_bps": round(avg_exit_slip, 2),
        "max_slippage_bps": round(max_slip, 2),
        "order_status_excluded_counts": excluded,
    }


def _merge_recent_trade_legs(
    bithumb_report: dict[str, Any],
    upbit_report: dict[str, Any],
    *,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """최근 레그를 청산 시각 기준으로 합친 뒤 상한만 반환한다(거래소 라벨 보존)."""
    merged: list[dict[str, Any]] = []
    for exchange_key, report in (("bithumb", bithumb_report), ("upbit", upbit_report)):
        for leg in report.get("recent_trade_legs") or []:
            if not isinstance(leg, dict):
                continue
            row = dict(leg)
            row["exchange"] = str(row.get("exchange") or exchange_key).lower()
            merged.append(row)

    merged.sort(
        key=lambda leg: (
            str(leg.get("exit_at_kst") or ""),
            str(leg.get("kst_trading_date") or ""),
            str(leg.get("exit_client_order_id") or ""),
        ),
        reverse=True,
    )
    return merged[:limit]


def _merge_breakdown_rows(
    left_rows: list[dict[str, Any]],
    right_rows: list[dict[str, Any]],
    key_name: str,
) -> list[dict[str, Any]]:
    """시간대·레짐별 성과 행을 키 기준으로 합산한다."""
    merged: dict[str, dict[str, Any]] = {}
    for rows in (left_rows or [], right_rows or []):
        for row in rows:
            if not isinstance(row, dict) or not row.get(key_name):
                continue
            k = str(row[key_name])
            cur = merged.setdefault(k, {
                key_name: k,
                "count": 0,
                "win_count": 0,
                "net_pnl_krw": 0.0,
                "total_fee_krw": 0.0,
            })
            cur["count"] += int(row.get("count", 0) or 0)
            cur["win_count"] += int(row.get("win_count", 0) or 0)
            cur["net_pnl_krw"] += float(row.get("net_pnl_krw", 0.0) or 0.0)
            cur["total_fee_krw"] += float(row.get("total_fee_krw", 0.0) or 0.0)

    out: list[dict[str, Any]] = []
    for k in sorted(merged.keys()):
        item = merged[k]
        cnt = item["count"]
        out.append({
            key_name: k,
            "count": cnt,
            "win_count": item["win_count"],
            "win_rate_pct": round(item["win_count"] / cnt * 100.0, 2) if cnt > 0 else 0.0,
            "net_pnl_krw": round(item["net_pnl_krw"], 2),
            "total_fee_krw": round(item["total_fee_krw"], 2),
        })
    return out


def merge_exchange_reports(
    bithumb_report: dict[str, Any],
    upbit_report: dict[str, Any],
    *,
    recent_leg_limit: int = 30,
) -> dict[str, Any]:
    """통합 대시보드용 — 거래소별 리포트를 보존하고 통합 요약·최근 레그를 함께 제공한다."""
    bt_summary = dict(bithumb_report.get("summary") or {})
    up_summary = dict(upbit_report.get("summary") or {})
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at_kst": get_kst_now_str(),
        "timezone": "Asia/Seoul",
        "summary": _merge_performance_summaries(bt_summary, up_summary),
        "hourly_kst_breakdown": _merge_breakdown_rows(
            bithumb_report.get("hourly_kst_breakdown") or [],
            upbit_report.get("hourly_kst_breakdown") or [],
            "hour_kst",
        ),
        "regime_breakdown": _merge_breakdown_rows(
            bithumb_report.get("regime_breakdown") or [],
            upbit_report.get("regime_breakdown") or [],
            "regime",
        ),
        "recent_trade_legs": _merge_recent_trade_legs(
            bithumb_report,
            upbit_report,
            limit=recent_leg_limit,
        ),
        "exchanges": {
            "bithumb": bithumb_report,
            "upbit": upbit_report,
        },
    }


def get_24h_quant_summary(
    exchange_name: str,
    end_dt: datetime.datetime | None = None,
) -> dict[str, Any]:
    """직전 24시간 롤링 확정 체결 퀀트 성과(승률, 손익, 수수료, 수수료 잠식률, MDD, 휩소) 산출.

    거래소 격리를 준수하여 지정된 거래소의 DB만 조회하며, DB 예외 발생 시 안전한 기본값을 반환한다.
    """
    import json
    import sqlite3
    from pathlib import Path

    ex_key = str(exchange_name or "").lower().strip()
    root_dir = Path(__file__).resolve().parent.parent
    if ex_key == "upbit":
        db_path = root_dir / "data" / "upbit" / "trading.db"
    else:
        db_path = root_dir / "data" / "trading.db"

    default_res: dict[str, Any] = {
        "exchange": ex_key,
        "total_trades": 0,
        "win_trades": 0,
        "loss_trades": 0,
        "win_rate_pct": 0.0,
        "realized_pnl_krw": 0.0,
        "pnl_pct": 0.0,
        "total_fee_krw": 0.0,
        "fee_erosion_pct": 0.0,
        "fee_erosion_warning": False,
        "fee_eroded_markets": [],
        "mdd_pct": 0.0,
        "mdd_krw": 0.0,
        "whipsaw_count": 0,
        "whipsaw_markets": [],
        "start_time_str": "",
        "end_time_str": "",
        "available": False,
    }

    if not db_path.exists():
        return default_res

    try:
        now = end_dt if end_dt is not None else datetime.datetime.now(KST)
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        # 09:00 정기 결산 시점이면 당일 08:59:59까지, 그 외는 현재 시점 기준 직전 24시간
        end_time = now
        start_time = end_time - datetime.timedelta(hours=24)

        start_str = start_time.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_time.strftime("%Y-%m-%d %H:%M:%S")
        default_res["start_time_str"] = start_str
        default_res["end_time_str"] = end_str

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM trade_memory
            WHERE exit_time >= ? AND exit_time <= ?
            ORDER BY exit_time ASC
            """,
            (start_str, end_str),
        )
        trades = [dict(r) for r in cur.fetchall()]

        # 시작 자산 조회 (하드코딩 1,200,000원 폴백을 제거해 미확보 시 None으로 명시)
        date_part = start_str.split()[0]
        cur.execute("SELECT start_equity FROM daily_stats WHERE date = ?", (date_part,))
        row_eq = cur.fetchone()
        start_equity = float(row_eq[0]) if (row_eq and row_eq[0] and float(row_eq[0]) > 0) else None

        conn.close()

        if not trades:
            default_res["available"] = True
            return default_res

        win_trades = [t for t in trades if (t.get("pnl_krw") or 0.0) > 0.0]
        loss_trades = [t for t in trades if (t.get("pnl_krw") or 0.0) < 0.0]
        even_trades = [t for t in trades if (t.get("pnl_krw") or 0.0) == 0.0]

        total_pnl = sum(float(t.get("pnl_krw") or 0.0) for t in trades)
        win_rate = (len(win_trades) / len(trades) * 100.0) if trades else 0.0
        pnl_pct_equity = (total_pnl / start_equity * 100.0) if (start_equity and start_equity > 0) else None

        # MDD 계산
        cum_pnl = 0.0
        peak_pnl = 0.0
        max_dd_krw = 0.0
        for t in trades:
            cum_pnl += float(t.get("pnl_krw") or 0.0)
            if cum_pnl > peak_pnl:
                peak_pnl = cum_pnl
            dd = peak_pnl - cum_pnl
            if dd > max_dd_krw:
                max_dd_krw = dd
        mdd_pct = (max_dd_krw / start_equity * 100.0) if (start_equity and start_equity > 0) else None

        # 수수료 및 수수료 잠식 분석
        total_fee = 0.0
        fee_eroded_mkts = []
        whipsaw_mkts = []
        gross_pnl_sum = 0.0

        for t in trades:
            raw_str = t.get("raw_data")
            raw = json.loads(raw_str) if raw_str else {}
            trade_fee = float(raw.get("fee", 0.0) or 0.0)
            total_fee += trade_fee
            pnl_krw = float(t.get("pnl_krw") or 0.0)
            gross_pnl = pnl_krw + trade_fee
            gross_pnl_sum += gross_pnl

            # 수수료 잠식: 매매차익은 0 이상인데 수수료로 인해 실현손익이 적자가 된 경우
            if gross_pnl > 0.0 and pnl_krw < 0.0:
                mkt_clean = str(t.get("market", "")).replace("KRW-", "").strip()
                if mkt_clean:
                    fee_eroded_mkts.append(mkt_clean)

            # 휩소 손절 감지
            reason = str(t.get("exit_reason") or "")
            if pnl_krw < 0.0 and any(k in reason for k in ("추세이탈", "횡보", "손절")):
                mkt_clean = str(t.get("market", "")).replace("KRW-", "").strip()
                if mkt_clean:
                    whipsaw_mkts.append(mkt_clean)

        fee_erosion_pct = 0.0
        if gross_pnl_sum > 0:
            fee_erosion_pct = round((total_fee / gross_pnl_sum) * 100.0, 1)
        elif total_pnl < 0 and total_fee > 0:
            fee_erosion_pct = 100.0

        fee_erosion_warning = (len(fee_eroded_mkts) > 0) or (fee_erosion_pct > 50.0)

        return {
            "exchange": ex_key,
            "total_trades": len(trades),
            "win_trades": len(win_trades),
            "loss_trades": len(loss_trades),
            "even_trades": len(even_trades),
            "win_rate_pct": round(win_rate, 1),
            "realized_pnl_krw": round(total_pnl, 1),
            "pnl_pct": round(pnl_pct_equity, 2) if pnl_pct_equity is not None else None,
            "total_fee_krw": round(total_fee, 1),
            "fee_erosion_pct": fee_erosion_pct,
            "fee_erosion_warning": fee_erosion_warning,
            "fee_eroded_markets": fee_eroded_mkts,
            "mdd_pct": round(mdd_pct, 2) if mdd_pct is not None else None,
            "mdd_krw": round(max_dd_krw, 1),
            "whipsaw_count": len(whipsaw_mkts),
            "whipsaw_markets": whipsaw_mkts,
            "start_time_str": start_str,
            "end_time_str": end_str,
            "available": True,
        }
    except Exception:
        return default_res


def format_24h_quant_telegram_block(summary: dict[str, Any]) -> str:
    """모닝 리포트에 삽입할 직전 24시간 퀀트 성과 분석 HTML 블록을 포맷팅한다."""
    if not summary or not summary.get("available") or summary.get("total_trades", 0) == 0:
        return "\n📈 <b>[직전 24시간 퀀트 성과]</b> 체결 내역 없음 (관망 유지)"

    total = summary["total_trades"]
    wins = summary["win_trades"]
    losses = summary["loss_trades"]
    wr = summary["win_rate_pct"]
    pnl = summary["realized_pnl_krw"]
    pct = summary["pnl_pct"]
    fee = summary["total_fee_krw"]
    erosion = summary["fee_erosion_pct"]
    mdd = summary["mdd_pct"]

    pnl_sign = "+" if pnl > 0 else ""
    pnl_color = "🟢" if pnl > 0 else ("🔴" if pnl < 0 else "⚪")
    pct_str = f"{pct:+.2f}%" if pct is not None else "기준 자산 미확보"
    mdd_str = f"{mdd:.2f}%" if mdd is not None else "기준 자산 미확보"

    lines = [
        "\n📊 <b>[직전 24시간 롤링 퀀트 성과 결산]</b>",
        f"• <b>실현 손익:</b> {pnl_color} <b>{pnl_sign}{pnl:,.0f} KRW</b> ({pct_str})",
        f"• <b>체결 전적:</b> {total}전 {wins}승 {losses}패 (승률 <b>{wr:.1f}%</b>)",
        f"• <b>차감 수수료:</b> {fee:,.0f} KRW (잠식률: {erosion:.1f}%)",
        f"• <b>최대 낙폭(MDD):</b> {mdd_str}",
    ]

    # 경고 섹션
    warnings = []
    eroded_mkts = [m for m in summary.get("fee_eroded_markets", []) if m]
    if summary.get("fee_erosion_warning") and eroded_mkts:
        eroded_str = ", ".join(eroded_mkts[:3])
        warnings.append(f"⚠️ 수수료 잠식 적자: {eroded_str} (매매차익 대비 수수료 초과)")
    elif summary.get("fee_erosion_warning") and erosion > 50.0:
        warnings.append(f"⚠️ 수수료 과다 잠식: {erosion:.1f}%")

    whipsaw_mkts = [m for m in summary.get("whipsaw_markets", []) if m]
    if whipsaw_mkts:
        whip_str = ", ".join(whipsaw_mkts[:3])
        warnings.append(f"⚠️ 휩소 손절 발생: {whip_str}")

    if warnings:
        lines.append("• <b>리스크 감지:</b> " + " / ".join(warnings))

    return "\n".join(lines)
