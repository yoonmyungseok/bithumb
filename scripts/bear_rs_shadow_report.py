"""MACRO_BEAR 알트 RS 주도주 관찰(SHADOW_BEAR_RS_ALT) 사후 성과 조회 CLI (읽기 전용).

사용 예:
  PYTHONPATH=src venv/bin/python scripts/bear_rs_shadow_report.py --db data/upbit/trading.db
  PYTHONPATH=src venv/bin/python scripts/bear_rs_shadow_report.py --db data/upbit/trading.db --fetch-outcomes
  PYTHONPATH=src venv/bin/python scripts/bear_rs_shadow_report.py --db data/upbit/trading.db --fetch-outcomes --round-trip-fee-pct 0.20
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

# scripts/ 내 형제 모듈(recovery_shadow_report.py)을 안전하게 재사용한다.
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from recovery_shadow_report import (  # noqa: E402
    DEFAULT_REQUEST_INTERVAL_SEC,
    _resolve_month_key,
    fetch_forward_outcome,
    summarize_by_month,
    summarize_group,
)


def load_bear_rs_shadow_events(
    db_path: Path,
    limit: int = 500,
    *,
    dedup: bool = True,
) -> list[dict[str, Any]]:
    """strategy_decisions 테이블에서 SHADOW_BEAR_RS_ALT 이벤트를 읽기 전용으로 로드한다."""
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
            WHERE action = 'SHADOW_BEAR_RS_ALT'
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
        if dedup and completed_4h_utc:
            key = (market.upper(), completed_4h_utc)
            if key in seen_keys:
                continue
            seen_keys.add(key)
        events.append({
            "id": r["id"],
            "decision_ts": r["decision_ts"],
            "market": market,
            "macro_regime": payload.get("macro_regime"),
            "btc_regime": str(payload.get("btc_regime") or "UNKNOWN").upper(),
            "recovery_eligible": bool(payload.get("recovery_eligible", False)),
            "btc_1d_gap_pct": payload.get("btc_1d_gap_pct"),
            "completed_4h_utc": completed_4h_utc,
            "entry_price": float(payload.get("current_price") or 0.0),
            "change_rate_24h": float(payload.get("change_rate_24h") or 0.0),
            "ticker_rs_24h": float(payload.get("ticker_rs_24h") or 0.0),
            "rolling_rs_composite": float(payload.get("rolling_rs_composite") or 0.0),
            "rolling_rs_source": str(payload.get("rolling_rs_source") or "FALLBACK"),
            "swing_entry_ok": bool(payload.get("swing_entry_ok", False)),
            "exit_plan": payload.get("exit_plan") or {},
        })
    return events


def _gap_bucket(gap_pct: Any) -> str:
    """BTC 1D 종가 vs EMA60 괴리율 구간 버킷 라벨을 반환한다."""
    if gap_pct is None:
        return "UNKNOWN"
    try:
        val = float(gap_pct)
    except (TypeError, ValueError):
        return "UNKNOWN"
    if val >= -5.0:
        return "0% ~ -5%"
    if val >= -10.0:
        return "-5% ~ -10%"
    return "-10% 미만"


def _rs_bucket(rs_ratio: float) -> str:
    """상대강도(소수 비율) 구간 버킷 라벨을 반환한다."""
    pct = rs_ratio * 100.0
    if pct < 2.0:
        return "< +2%"
    if pct < 5.0:
        return "+2% ~ +5%"
    return ">= +5%"


def build_segment_summaries(
    events: list[dict[str, Any]],
    outcomes: list[dict[str, Any]],
) -> list[str]:
    """단기 레짐, RECOVERY 여부, 괴리율, ticker/rolling RS 기준별 요약 줄을 생성한다."""
    lines: list[str] = [summarize_group(outcomes, "전체")]
    by_btc_regime: dict[str, list[dict[str, Any]]] = {}
    by_recovery: dict[str, list[dict[str, Any]]] = {}
    by_gap: dict[str, list[dict[str, Any]]] = {}
    by_ticker_rs: dict[str, list[dict[str, Any]]] = {}
    by_rolling_rs: dict[str, list[dict[str, Any]]] = {}
    by_month: dict[str, list[dict[str, Any]]] = {}

    for ev, oc in zip(events, outcomes):
        by_btc_regime.setdefault(ev["btc_regime"], []).append(oc)
        by_recovery.setdefault("RECOVERY_TRUE" if ev["recovery_eligible"] else "RECOVERY_FALSE", []).append(oc)
        by_gap.setdefault(_gap_bucket(ev.get("btc_1d_gap_pct")), []).append(oc)
        by_ticker_rs.setdefault(_rs_bucket(ev["ticker_rs_24h"]), []).append(oc)
        by_rolling_rs.setdefault(_rs_bucket(ev["rolling_rs_composite"]), []).append(oc)
        by_month.setdefault(_resolve_month_key(ev), []).append(oc)

    for k in sorted(by_btc_regime):
        lines.append(summarize_group(by_btc_regime[k], f"btc_regime={k}"))
    for k in sorted(by_recovery):
        lines.append(summarize_group(by_recovery[k], k))
    for k in ("0% ~ -5%", "-5% ~ -10%", "-10% 미만", "UNKNOWN"):
        if k in by_gap:
            lines.append(summarize_group(by_gap[k], f"EMA60 괴리 {k}"))
    for k in ("< +2%", "+2% ~ +5%", ">= +5%"):
        if k in by_ticker_rs:
            lines.append(summarize_group(by_ticker_rs[k], f"ticker_rs {k}"))
    for k in ("< +2%", "+2% ~ +5%", ">= +5%"):
        if k in by_rolling_rs:
            lines.append(summarize_group(by_rolling_rs[k], f"rolling_rs {k}"))
    lines.extend(summarize_by_month(by_month))
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="MACRO_BEAR 알트 RS 주도주 관찰(SHADOW_BEAR_RS_ALT) 사후 성과 리포트")
    parser.add_argument("--db", default="data/upbit/trading.db", help="조회할 SQLite DB 경로")
    parser.add_argument("--limit", type=int, default=500, help="최대 조회 건수")
    parser.add_argument("--fetch-outcomes", action="store_true", help="업비트 공개 4H API로 사후 SL/TP/MFE/MAE 계산")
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

    events = load_bear_rs_shadow_events(Path(args.db), limit=args.limit, dedup=not args.no_dedup)
    unique_markets = {ev["market"].upper() for ev in events if ev.get("market")}
    unique_bars = {(ev["market"].upper(), ev["completed_4h_utc"]) for ev in events if ev.get("completed_4h_utc")}
    print(
        f"SHADOW_BEAR_RS_ALT 이벤트: {len(events)}건 "
        f"(고유 종목={len(unique_markets)}, 고유 4H 봉={len(unique_bars)}, DB={args.db})"
    )
    if not events:
        return 0

    # 상위 3개 종목 집중도 점검
    counts: dict[str, int] = {}
    for ev in events:
        m = ev["market"].upper()
        counts[m] = counts.get(m, 0) + 1
    top3 = sorted(counts.items(), key=lambda x: x[1], reverse=True)[:3]
    top3_sum = sum(c for _, c in top3)
    top3_desc = ", ".join(f"{m}:{c}" for m, c in top3)
    print(f"종목 집중도 상위 3개: {top3_desc} ({top3_sum}/{len(events)} = {top3_sum / len(events) * 100:.1f}%)")

    candle_cache: dict[str, list[dict[str, Any]]] = {}
    paired_events: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    for ev in events:
        ep = ev["exit_plan"]
        base = (
            f"- #{ev['id']} {ev['completed_4h_utc'] or ev['decision_ts']} "
            f"{ev['market']} [{ev['btc_regime']}] "
            f"entry={ev['entry_price']:,.2f} chg={ev['change_rate_24h'] * 100:+.1f}% "
            f"tRS={ev['ticker_rs_24h'] * 100:+.1f}% rRS={ev['rolling_rs_composite'] * 100:+.1f}% "
            f"SL={float(ep.get('stop_loss') or 0):,.2f} TP={float(ep.get('target_price') or 0):,.2f}"
        )
        if args.fetch_outcomes:
            try:
                outcome = fetch_forward_outcome(
                    market=ev["market"],
                    entry_ts_val=ev["completed_4h_utc"] or ev["decision_ts"],
                    entry_price=ev["entry_price"],
                    stop_loss=float(ep.get("stop_loss") or 0.0),
                    target_price=float(ep.get("target_price") or 0.0),
                    tp1_pct=float(ep.get("tp1_pct") or 0.0),
                    round_trip_fee_pct=args.round_trip_fee_pct,
                    candle_cache=candle_cache,
                    request_interval_sec=args.request_interval_sec,
                )
            except Exception as exc:
                print(f"{base} | 사후 조회 실패: {exc}")
                continue
            if outcome:
                paired_events.append(ev)
                outcomes.append(outcome)
                print(
                    f"{base} | {outcome['outcome']} ({outcome['bars_forward']}봉) "
                    f"ret={outcome['ret_pct']:+.2f}% MFE={outcome['mfe_pct']:+.2f}% MAE={outcome['mae_pct']:+.2f}%"
                )
                continue
        print(base)

    if outcomes:
        print("\n--- 세그먼트 요약 ---")
        for line in build_segment_summaries(paired_events, outcomes):
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
