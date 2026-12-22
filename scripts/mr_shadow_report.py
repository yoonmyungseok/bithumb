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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests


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


def fetch_forward_outcome(market: str, entry_ts_str: str, entry_price: float, stop_loss: float, target_price: float) -> dict[str, Any] | None:
    """업비트 공개 1H 캔들로 SHADOW_MR_BUY 이후 최대 30시간 결과(TP/SL/TIME_STOP, MFE/MAE)를 계산한다."""
    if entry_price <= 0 or not entry_ts_str:
        return None
    if isinstance(entry_ts_str, (int, float)):
        dt_utc = datetime.fromtimestamp(float(entry_ts_str), tz=timezone.utc)
    else:
        raw_ts = str(entry_ts_str).strip()
        try:
            dt_utc = datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
        except ValueError:
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone(timedelta(hours=9)))
                dt_utc = dt.astimezone(timezone.utc)
            except ValueError:
                return None
    to_utc = (dt_utc + timedelta(hours=32)).strftime("%Y-%m-%dT%H:%M:%SZ")
    resp = requests.get(
        "https://api.upbit.com/v1/candles/minutes/60",
        params={"market": market, "count": 40, "to": to_utc},
        timeout=10,
    )
    resp.raise_for_status()
    candles = resp.json()
    if not isinstance(candles, list) or not candles:
        return None
    forward = []
    for c in reversed(candles):
        c_ts = datetime.fromisoformat(c["candle_date_time_utc"]).replace(tzinfo=timezone.utc)
        if c_ts > dt_utc:
            forward.append(c)
    forward = forward[:30]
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
    if outcome == "OPEN" and len(forward) >= 30:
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
    args = parser.parse_args()

    events = load_shadow_events(Path(args.db), limit=args.limit)
    if not events:
        print("SHADOW_MR_BUY 관찰 기록이 없습니다.")
        return 0

    print(f"총 SHADOW_MR_BUY 관찰 건수: {len(events)}건")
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
                    str(ev["decision_ts"] or ""),
                    float(ev["entry_price"] or 0.0),
                    float(sig.get("stop_loss") or 0.0),
                    float(sig.get("target_price") or 0.0),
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
