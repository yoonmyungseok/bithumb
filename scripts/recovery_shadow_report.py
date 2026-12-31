"""MACRO_RECOVERY 관찰(SHADOW_RECOVERY_SWING) 기록 사후 성과 조회 CLI (읽기 전용).

사용 예:
  PYTHONPATH=src venv/bin/python scripts/recovery_shadow_report.py --db data/upbit/trading.db
  PYTHONPATH=src venv/bin/python scripts/recovery_shadow_report.py --db data/upbit/trading.db --fetch-outcomes
  PYTHONPATH=src venv/bin/python scripts/recovery_shadow_report.py --db data/upbit/trading.db --fetch-outcomes --majors-only
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

MAX_FORWARD_4H_BARS = 90  # 최대 15일 (4H * 90)
DEFAULT_CANDLE_CACHE_COUNT = 200  # 업비트 4H 캔들 단일 요청 상한 (약 33일)
DEFAULT_REQUEST_INTERVAL_SEC = 0.15  # 업비트 공개 REST API 초당 호출 제한(429) 완화 간격
_LAST_REQUEST_MONO = 0.0


def _throttle_request(request_interval_sec: float) -> None:
    """연속 공개 API 호출 사이에 최소 간격을 두어 429 오류를 예방한다."""
    global _LAST_REQUEST_MONO
    interval = max(0.0, float(request_interval_sec or 0.0))
    if interval <= 0.0:
        return
    now = time.monotonic()
    elapsed = now - _LAST_REQUEST_MONO
    if _LAST_REQUEST_MONO > 0.0 and elapsed < interval:
        time.sleep(interval - elapsed)
    _LAST_REQUEST_MONO = time.monotonic()


def _parse_entry_dt_utc(entry_ts_val: Any) -> datetime | None:
    """epoch float/int 또는 ISO 문자열을 UTC datetime으로 변환한다.

    타임존 표기가 없는 naive ISO 문자열은 업비트 UTC 봉 시각(예: completed_4h_utc)
    기준에 맞춰 UTC로 해석한다.
    """
    if entry_ts_val is None or entry_ts_val == "":
        return None
    if isinstance(entry_ts_val, (int, float)):
        return datetime.fromtimestamp(float(entry_ts_val), tz=timezone.utc)
    raw_ts = str(entry_ts_val).strip()
    try:
        return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
    except ValueError:
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None


def load_shadow_events(
    db_path: Path,
    limit: int = 500,
    *,
    majors_only: bool = False,
    dedup: bool = True,
) -> list[dict[str, Any]]:
    """strategy_decisions 테이블에서 SHADOW_RECOVERY_SWING 이벤트를 읽기 전용으로 로드한다."""
    if not db_path.exists():
        return []
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, decision_ts, exchange, market, action, policy_mode, payload_json
            FROM strategy_decisions
            WHERE action = 'SHADOW_RECOVERY_SWING'
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    # 오래된 순으로 정렬해 중복 제거 시 최초 기록 1건을 유지한다.
    ordered = list(reversed(rows))
    seen_keys: set[tuple[str, str]] = set()
    events: list[dict[str, Any]] = []
    for r in ordered:
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        market = str(r["market"] or "")
        completed_4h_utc = str(payload.get("completed_4h_utc") or "")
        is_major = bool(payload.get("is_major", False))
        if majors_only and not is_major:
            continue
        if dedup and completed_4h_utc:
            key = (market.upper(), completed_4h_utc)
            if key in seen_keys:
                continue
            seen_keys.add(key)
        exit_plan = payload.get("exit_plan") or {}
        events.append({
            "id": r["id"],
            "decision_ts": r["decision_ts"],
            "market": market,
            "macro_regime": payload.get("macro_regime"),
            "is_major": is_major,
            "completed_4h_utc": completed_4h_utc,
            "entry_price": float(payload.get("current_price") or 0.0),
            "btc_1d_ema20": payload.get("btc_1d_ema20"),
            "btc_7d_change_pct": payload.get("btc_7d_change_pct"),
            "exit_plan": exit_plan,
        })
    return events


def evaluate_forward_candles(
    forward: list[dict[str, Any]],
    entry_price: float,
    stop_loss: float,
    target_price: float,
    *,
    tp1_pct: float = 0.0,
    max_bars: int = MAX_FORWARD_4H_BARS,
    round_trip_fee_pct: float = 0.0,
) -> dict[str, Any] | None:
    """오름차순 4H 사후 캔들로 SL/TP/TIME_STOP 및 MFE/MAE를 계산한다 (동시 터치 시 SL 우선)."""
    if entry_price <= 0 or not forward:
        return None
    sliced = forward[:max_bars]
    mfe = max((float(c["high_price"]) - entry_price) / entry_price * 100.0 for c in sliced)
    mae = min((float(c["low_price"]) - entry_price) / entry_price * 100.0 for c in sliced)
    tp1_price = entry_price * (1.0 + tp1_pct) if tp1_pct > 0 else 0.0
    tp1_hit = False
    outcome = "OPEN"
    ret_pct = (float(sliced[-1]["trade_price"]) - entry_price) / entry_price * 100.0
    for c in sliced:
        lo = float(c["low_price"])
        hi = float(c["high_price"])
        if stop_loss > 0 and lo <= stop_loss:
            outcome = "SL"
            ret_pct = (stop_loss - entry_price) / entry_price * 100.0
            break
        if tp1_price > 0 and hi >= tp1_price:
            tp1_hit = True
        if target_price > 0 and hi >= target_price:
            outcome = "TP"
            ret_pct = (target_price - entry_price) / entry_price * 100.0
            break
    if outcome == "OPEN" and len(sliced) >= max_bars:
        outcome = "TIME_STOP_15D"
    # 왕복 수수료/슬리피지 옵션이 주어지면 수익률에서 차감한다(기본 0.0%).
    net_ret_pct = ret_pct - max(0.0, float(round_trip_fee_pct or 0.0))
    return {
        "bars_forward": len(sliced),
        "outcome": outcome,
        "tp1_hit": tp1_hit,
        "ret_pct": round(net_ret_pct, 2),
        "mfe_pct": round(mfe, 2),
        "mae_pct": round(mae, 2),
    }


def _request_4h_candles(
    market: str,
    *,
    count: int,
    to_utc: str | None = None,
    request_interval_sec: float = DEFAULT_REQUEST_INTERVAL_SEC,
) -> list[dict[str, Any]]:
    """업비트 공개 4H 캔들을 오름차순(과거 -> 최신)으로 조회한다."""
    _throttle_request(request_interval_sec)
    params: dict[str, Any] = {"market": market, "count": count}
    if to_utc:
        params["to"] = to_utc
    resp = requests.get(
        "https://api.upbit.com/v1/candles/minutes/240",
        params=params,
        timeout=10,
    )
    resp.raise_for_status()
    candles = resp.json()
    if not isinstance(candles, list) or not candles:
        return []
    ordered = list(reversed(candles))
    ordered.sort(key=lambda c: str(c.get("candle_date_time_utc") or ""))
    return ordered


def fetch_forward_outcome(
    market: str,
    entry_ts_val: Any,
    entry_price: float,
    stop_loss: float,
    target_price: float,
    *,
    tp1_pct: float = 0.0,
    round_trip_fee_pct: float = 0.0,
    candle_cache: dict[str, list[dict[str, Any]]] | None = None,
    request_interval_sec: float = DEFAULT_REQUEST_INTERVAL_SEC,
) -> dict[str, Any] | None:
    """업비트 공개 4H 캔들로 SHADOW_RECOVERY_SWING 이후 최대 15일 결과를 계산한다.

    candle_cache가 주어지면 종목당 최신 200봉(약 33일)을 1회만 조회해 재사용하고,
    캐시 범위보다 오래된 시점이 필요한 경우에만 to 파라미터로 추가 조회한다.
    """
    dt_utc = _parse_entry_dt_utc(entry_ts_val)
    if entry_price <= 0 or dt_utc is None:
        return None
    market_key = str(market or "").upper()
    candles: list[dict[str, Any]] = []
    if candle_cache is not None:
        cached = candle_cache.get(market_key)
        if cached is None:
            cached = _request_4h_candles(
                market,
                count=DEFAULT_CANDLE_CACHE_COUNT,
                request_interval_sec=request_interval_sec,
            )
            candle_cache[market_key] = cached
        if cached:
            oldest_ts = _parse_entry_dt_utc(cached[0].get("candle_date_time_utc"))
            if oldest_ts is not None and dt_utc >= oldest_ts:
                candles = cached
    if not candles:
        to_utc = (dt_utc + timedelta(hours=(MAX_FORWARD_4H_BARS + 2) * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        candles = _request_4h_candles(
            market,
            count=MAX_FORWARD_4H_BARS + 10,
            to_utc=to_utc,
            request_interval_sec=request_interval_sec,
        )
    if not candles:
        return None
    forward = []
    for c in candles:
        c_ts = _parse_entry_dt_utc(c.get("candle_date_time_utc"))
        if c_ts is not None and c_ts > dt_utc:
            forward.append(c)
    return evaluate_forward_candles(
        forward,
        entry_price,
        stop_loss,
        target_price,
        tp1_pct=tp1_pct,
        max_bars=MAX_FORWARD_4H_BARS,
        round_trip_fee_pct=round_trip_fee_pct,
    )


def summarize_group(items: list[dict[str, Any]], label: str) -> str:
    """종료 표본(outcome != OPEN) 기준 성과 요약 문자열을 생성한다."""
    closed = [o for o in items if o["outcome"] != "OPEN"]
    if not closed:
        return f"[{label}] 종료 표본 없음 (OPEN {len(items)}건)"
    wins = [o["ret_pct"] for o in closed if o["ret_pct"] > 0]
    losses = [abs(o["ret_pct"]) for o in closed if o["ret_pct"] <= 0]
    pf = (sum(wins) / sum(losses)) if losses and sum(losses) > 0 else (99.9 if wins else 0.0)
    avg_ret = sum(o["ret_pct"] for o in closed) / len(closed)
    avg_mfe = sum(o["mfe_pct"] for o in closed) / len(closed)
    avg_mae = sum(o["mae_pct"] for o in closed) / len(closed)
    return (
        f"[{label}] n={len(closed)} | 승률={len(wins)/len(closed)*100:.1f}% | "
        f"평균수익={avg_ret:+.2f}% | PF={pf:.2f} | 평균MFE={avg_mfe:+.2f}% | 평균MAE={avg_mae:+.2f}%"
    )


def _resolve_month_key(event: dict[str, Any]) -> str:
    """관찰 이벤트의 UTC 기준 월 키(YYYY-MM)를 반환한다."""
    completed = str(event.get("completed_4h_utc") or "").strip()
    if len(completed) >= 7 and completed[4] == "-":
        return completed[:7]
    dt_utc = _parse_entry_dt_utc(event.get("decision_ts"))
    return dt_utc.strftime("%Y-%m") if dt_utc is not None else "UNKNOWN"


def summarize_by_month(monthly_outcomes: dict[str, list[dict[str, Any]]]) -> list[str]:
    """월별(YYYY-MM) 종료 표본 성과 요약 줄 목록을 생성한다."""
    lines: list[str] = []
    for ym in sorted(monthly_outcomes.keys()):
        lines.append(summarize_group(monthly_outcomes[ym], f"월별 {ym}"))
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="MACRO_RECOVERY 관찰(SHADOW_RECOVERY_SWING) 사후 성과 리포트")
    parser.add_argument("--db", default="data/upbit/trading.db", help="조회할 SQLite DB 경로")
    parser.add_argument("--limit", type=int, default=500, help="최대 조회 건수")
    parser.add_argument("--fetch-outcomes", action="store_true", help="업비트 공개 4H API로 사후 SL/TP/MFE/MAE 계산")
    parser.add_argument("--majors-only", action="store_true", help="메이저(is_major=True) 관찰 건만 표시")
    parser.add_argument("--no-dedup", action="store_true", help="(market, completed_4h_utc) 중복 제거 비활성화")
    parser.add_argument(
        "--round-trip-fee-pct",
        type=float,
        default=0.0,
        help="사후 수익률에서 차감할 왕복 수수료·슬리피지(%%p, 예: 0.20)",
    )
    parser.add_argument(
        "--request-interval-sec",
        type=float,
        default=DEFAULT_REQUEST_INTERVAL_SEC,
        help="업비트 공개 API 요청 간 최소 대기 시간(초, 429 방지)",
    )
    args = parser.parse_args()

    events = load_shadow_events(
        Path(args.db),
        limit=args.limit,
        majors_only=args.majors_only,
        dedup=not args.no_dedup,
    )
    if not events:
        print("SHADOW_RECOVERY_SWING 관찰 기록이 없습니다.")
        return 0

    print(f"총 SHADOW_RECOVERY_SWING 관찰 건수: {len(events)}건")
    if args.fetch_outcomes and args.round_trip_fee_pct > 0:
        print(f"적용 왕복 비용 차감: -{args.round_trip_fee_pct:.2f}%p")
    candle_cache: dict[str, list[dict[str, Any]]] = {}
    all_outcomes: list[dict[str, Any]] = []
    major_outcomes: list[dict[str, Any]] = []
    alt_outcomes: list[dict[str, Any]] = []
    monthly_outcomes: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        plan = ev["exit_plan"]
        group_tag = "MAJOR" if ev["is_major"] else "ALT"
        line = (
            f"- {ev['decision_ts']} | {ev['market']:10s} | {group_tag:5s} | "
            f"4h={ev['completed_4h_utc']} | entry={ev['entry_price']:,.2f} | "
            f"SL={plan.get('stop_loss')} | TP={plan.get('target_price')}"
        )
        if args.fetch_outcomes:
            try:
                out = fetch_forward_outcome(
                    ev["market"],
                    ev["decision_ts"],
                    float(ev["entry_price"] or 0.0),
                    float(plan.get("stop_loss") or 0.0),
                    float(plan.get("target_price") or 0.0),
                    tp1_pct=float(plan.get("tp1_pct") or 0.0),
                    round_trip_fee_pct=args.round_trip_fee_pct,
                    candle_cache=candle_cache,
                    request_interval_sec=args.request_interval_sec,
                )
                if out:
                    all_outcomes.append(out)
                    (major_outcomes if ev["is_major"] else alt_outcomes).append(out)
                    ym = _resolve_month_key(ev)
                    monthly_outcomes.setdefault(ym, []).append(out)
                    tp1_mark = " TP1✓" if out["tp1_hit"] else ""
                    line += (
                        f" | outcome={out['outcome']}{tp1_mark} ({out['ret_pct']:+.2f}%, "
                        f"MFE={out['mfe_pct']:+.2f}%, MAE={out['mae_pct']:+.2f}%)"
                    )
            except Exception as exc:
                line += f" | outcome_error={exc}"
        print(line)

    if all_outcomes:
        print()
        print(summarize_group(all_outcomes, "전체 종료 표본"))
        if major_outcomes:
            print(summarize_group(major_outcomes, "메이저 종료 표본"))
        if alt_outcomes:
            print(summarize_group(alt_outcomes, "알트 종료 표본"))
        month_lines = summarize_by_month(monthly_outcomes)
        if month_lines:
            print()
            for mline in month_lines:
                print(mline)
    return 0


if __name__ == "__main__":
    sys.exit(main())
