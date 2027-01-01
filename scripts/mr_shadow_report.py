"""1H 과매도 평균회귀 관찰(SHADOW_MR_BUY) 기록 사후 성과 조회 CLI (읽기 전용).

사용 예:
  PYTHONPATH=src venv/bin/python scripts/mr_shadow_report.py --db data/upbit/trading.db
  PYTHONPATH=src venv/bin/python scripts/mr_shadow_report.py --db data/upbit/trading.db --fetch-outcomes
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import requests

# scripts/ 내 형제 모듈(recovery_shadow_report.py)의 UTC 파싱·요청 간격 유틸을 재사용한다.
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from recovery_shadow_report import (  # noqa: E402
    DEFAULT_CANDLE_CACHE_COUNT,
    DEFAULT_REQUEST_INTERVAL_SEC,
    _parse_entry_dt_utc,
    _throttle_request,
)

MAX_FORWARD_1H_BARS = 30  # 최대 30시간


def _request_1h_candles(
    market: str,
    *,
    count: int,
    to_utc: str | None = None,
    request_interval_sec: float = DEFAULT_REQUEST_INTERVAL_SEC,
) -> list[dict[str, Any]]:
    """업비트 공개 1H 캔들을 오름차순(과거 -> 최신)으로 조회한다."""
    _throttle_request(request_interval_sec)
    params: dict[str, Any] = {"market": market, "count": count}
    if to_utc:
        params["to"] = to_utc
    resp = requests.get(
        "https://api.upbit.com/v1/candles/minutes/60",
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


def load_shadow_events(db_path: Path, limit: int = 200) -> list[dict[str, Any]]:
    """strategy_decisions 테이블에서 SHADOW_MR_BUY 이벤트를 읽기 전용으로 로드한다."""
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
            WHERE action = 'SHADOW_MR_BUY'
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    events: list[dict[str, Any]] = []
    for r in rows:
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        events.append({
            "id": r["id"],
            "decision_ts": r["decision_ts"],
            "market": r["market"],
            "macro_regime": payload.get("macro_regime"),
            "entry_price": float(payload.get("current_price") or 0.0),
            "mr_signal": payload.get("mr_signal") or {},
        })
    return list(reversed(events))


def fetch_forward_outcome(
    market: str,
    entry_ts_str: Any,
    entry_price: float,
    stop_loss: float,
    target_price: float,
    *,
    candle_cache: dict[str, list[dict[str, Any]]] | None = None,
    request_interval_sec: float = DEFAULT_REQUEST_INTERVAL_SEC,
) -> dict[str, Any] | None:
    """업비트 공개 1H 캔들로 SHADOW_MR_BUY 이후 최대 30시간 결과(TP/SL/TIME_STOP, MFE/MAE)를 계산한다.

    candle_cache가 주어지면 종목당 최신 200봉(약 8.3일)을 1회만 조회해 재사용하고,
    캐시 범위보다 오래된 시점이 필요한 경우에만 to 파라미터로 추가 조회한다.
    """
    dt_utc = _parse_entry_dt_utc(entry_ts_str)
    if entry_price <= 0 or dt_utc is None:
        return None
    market_key = str(market or "").upper()
    candles: list[dict[str, Any]] = []
    if candle_cache is not None:
        cached = candle_cache.get(market_key)
        if cached is None:
            cached = _request_1h_candles(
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
        to_utc = (dt_utc + timedelta(hours=32)).strftime("%Y-%m-%dT%H:%M:%SZ")
        candles = _request_1h_candles(
            market,
            count=40,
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
    forward = forward[:MAX_FORWARD_1H_BARS]
    if not forward:
        return None
    mfe = max((float(c["high_price"]) - entry_price) / entry_price * 100.0 for c in forward)
    mae = min((float(c["low_price"]) - entry_price) / entry_price * 100.0 for c in forward)
    outcome = "OPEN"
    ret_pct = (float(forward[-1]["trade_price"]) - entry_price) / entry_price * 100.0
    for c in forward:
        lo = float(c["low_price"])
        hi = float(c["high_price"])
        if stop_loss > 0 and lo <= stop_loss:
            outcome = "SL"
            ret_pct = (stop_loss - entry_price) / entry_price * 100.0
            break
        if target_price > 0 and hi >= target_price:
            outcome = "TP"
            ret_pct = (target_price - entry_price) / entry_price * 100.0
            break
    if outcome == "OPEN" and len(forward) >= MAX_FORWARD_1H_BARS:
        outcome = "TIME_STOP_30H"
    return {
        "bars_forward": len(forward),
        "outcome": outcome,
        "ret_pct": round(ret_pct, 2),
        "mfe_pct": round(mfe, 2),
        "mae_pct": round(mae, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="1H 과매도 평균회귀 관찰(SHADOW_MR_BUY) 사후 성과 리포트")
    parser.add_argument("--db", default="data/upbit/trading.db", help="조회할 SQLite DB 경로")
    parser.add_argument("--limit", type=int, default=200, help="최대 조회 건수")
    parser.add_argument("--fetch-outcomes", action="store_true", help="업비트 공개 1H API로 사후 TP/SL/MFE/MAE 계산")
    parser.add_argument(
        "--request-interval-sec",
        type=float,
        default=DEFAULT_REQUEST_INTERVAL_SEC,
        help="업비트 공개 API 요청 간 최소 대기 시간(초, 429 방지)",
    )
    args = parser.parse_args()

    events = load_shadow_events(Path(args.db), limit=args.limit)
    if not events:
        print("SHADOW_MR_BUY 관찰 기록이 없습니다.")
        return 0

    print(f"총 SHADOW_MR_BUY 관찰 건수: {len(events)}건")
    candle_cache: dict[str, list[dict[str, Any]]] = {}
    outcomes: list[dict[str, Any]] = []
    for ev in events:
        sig = ev["mr_signal"]
        line = (
            f"- {ev['decision_ts']} | {ev['market']:10s} | macro={ev['macro_regime']} | "
            f"entry={ev['entry_price']:,.2f} | RSI={sig.get('rsi_wilder')} | BB_Z={sig.get('bb_z')} | "
            f"SL={sig.get('stop_loss')} | TP={sig.get('target_price')}"
        )
        if args.fetch_outcomes:
            try:
                out = fetch_forward_outcome(
                    ev["market"],
                    ev["decision_ts"],
                    float(ev["entry_price"] or 0.0),
                    float(sig.get("stop_loss") or 0.0),
                    float(sig.get("target_price") or 0.0),
                    candle_cache=candle_cache,
                    request_interval_sec=args.request_interval_sec,
                )
                if out:
                    outcomes.append(out)
                    line += f" | outcome={out['outcome']} ({out['ret_pct']:+.2f}%, MFE={out['mfe_pct']:+.2f}%, MAE={out['mae_pct']:+.2f}%)"
            except Exception as exc:
                line += f" | outcome_error={exc}"
        print(line)

    if outcomes:
        closed = [o for o in outcomes if o["outcome"] != "OPEN"]
        if closed:
            wins = [o["ret_pct"] for o in closed if o["ret_pct"] > 0]
            losses = [abs(o["ret_pct"]) for o in closed if o["ret_pct"] <= 0]
            pf = (sum(wins) / sum(losses)) if losses and sum(losses) > 0 else (99.9 if wins else 0.0)
            avg_ret = sum(o["ret_pct"] for o in closed) / len(closed)
            print(
                f"\n[종료 표본 요약] n={len(closed)} | 승률={len(wins)/len(closed)*100:.1f}% | "
                f"평균수익={avg_ret:+.2f}% | PF={pf:.2f}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
