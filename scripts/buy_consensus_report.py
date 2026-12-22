#!/usr/bin/env python3
"""Gemini + Groq BUY 전용 2중 합의 검증(Shadow 모드) 사후 성과 비교 리포트 CLI.

- `data/upbit/buy_consensus_shadow.jsonl`을 읽기 전용으로 조회해 `AGREE_BUY` / `VETO_HOLD` / `FAILED` 그룹을 비교한다.
- `--with-outcomes` 옵션을 주면 업비트 공개 5분봉 REST 시세를 조회해 `parallel_entry_eval.outcomes.compute_candidate_outcome()`으로
  1시간·4시간 비용 공제 후 순수익률, MFE/MAE, 오거부(2% 이상 급등) 건수를 함께 계산한다.
- 실거래 주문·계좌·키에 일체 접근하지 않는다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(PROJECT_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from buy_consensus_shadow import (  # noqa: E402
    load_realized_trades_by_consensus_id,
    load_shadow_records,
    summarize_shadow_records,
)
from parallel_entry_eval.outcomes import compute_candidate_outcome  # noqa: E402
from parallel_entry_eval.selector import parse_utc_timestamp  # noqa: E402


def _fetch_public_5m_candles(market: str, count: int = 200, timeout: float = 10.0) -> list[dict[str, Any]]:
    """업비트 공개 5분봉 API에서 인증 없이 최근 확정봉을 조회한다."""
    resp = requests.get(
        "https://api.upbit.com/v1/candles/minutes/5",
        params={"market": market, "count": min(200, max(60, int(count)))},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


def _compute_outcomes_for_records(
    records: list[dict[str, Any]],
    *,
    fee_rate_per_side: float = 0.0005,
    slippage_rate_per_side: float = 0.0010,
) -> dict[str, dict[str, Any]]:
    """종목별로 1회씩 공개 5분봉을 조회해 각 관찰 기록의 1H/4H 사후 성과를 계산한다."""
    candles_by_market: dict[str, list[dict[str, Any]]] = {}
    outcomes: dict[str, dict[str, Any]] = {}
    now_ts = time.time()

    for rec in records:
        cid = str(rec.get("consensus_id") or "")
        market = str(rec.get("market") or "").upper()
        if not cid or not market:
            continue
        if market not in candles_by_market:
            try:
                candles_by_market[market] = _fetch_public_5m_candles(market)
            except Exception as exc:
                print(f"[경고] {market} 공개 5분봉 조회 실패: {exc}", file=sys.stderr)
                candles_by_market[market] = []
        bar_utc = str(rec.get("bar_5m_utc") or "")
        candidate = {
            "candidate_key": cid,
            "decision_ts": float(rec.get("decision_ts") or now_ts),
            "bar_5m_utc": bar_utc,
            "bar_5m_ts": parse_utc_timestamp(bar_utc),
        }
        outcomes[cid] = compute_candidate_outcome(
            candidate,
            candles_by_market[market],
            fee_rate_per_side=fee_rate_per_side,
            slippage_rate_per_side=slippage_rate_per_side,
            now_ts=now_ts,
        )
    return outcomes


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "-"
    return f"{val * 100.0:+.2f}%"


def _print_korean_report(summary: dict[str, Any], storage_path: str) -> None:
    print("=== Gemini + Groq BUY 2중 합의 관찰(Shadow) 리포트 ===")
    print(f"- 데이터 경로: {storage_path}")
    print(
        f"- 총 기록: {summary['total_records']}건 | Groq 검증 성공률: {summary['success_rate_pct']:.1f}% | "
        f"지연 p50={summary['latency_p50_ms']:.0f}ms, p95={summary['latency_p95_ms']:.0f}ms"
    )
    print(f"- 관측 레짐: {', '.join(summary['regimes_observed']) or '-'}")
    print()
    print("[그룹별 비교]")
    for label, key in (("합의 매수(AGREE_BUY)", "AGREE_BUY"), ("Groq 거부(VETO_HOLD)", "VETO_HOLD"), ("오류/미평가(FAILED)", "FAILED")):
        g = summary["groups"][key]
        win1 = f"{g['win_rate_1h_pct']:.1f}%" if g["win_rate_1h_pct"] is not None else "-"
        win4 = f"{g['win_rate_4h_pct']:.1f}%" if g["win_rate_4h_pct"] is not None else "-"
        print(
            f"  • {label}: {g['count']}건 (확정 사후성과 {g['complete_outcomes']}건) | "
            f"1H 승률={win1} 평균순수익={_fmt_pct(g['mean_return_1h_net'])} | "
            f"4H 승률={win4} 평균순수익={_fmt_pct(g['mean_return_4h_net'])} | "
            f"MFE={_fmt_pct(g['mean_mfe_4h_net'])} MAE={_fmt_pct(g['mean_mae_4h_net'])} | "
            f"+2%↑ 급등={g['surge_2pct_count']}건"
        )
    print()
    top_flags = summary.get("top_red_flags") or []
    print("[주요 반대 근거(red_flags) TOP 10]")
    if top_flags:
        for flag, cnt in top_flags:
            print(f"  • {flag}: {cnt}회")
    else:
        print("  • (기록 없음)")
    print()
    checks = summary["promotion_checks"]
    print(f"[Enforcement 승격 기준 점검] 준비 완료 여부: {'예' if summary['ready_for_enforcement'] else '아니오'}")
    labels = {
        "enough_agree_samples": "AGREE_BUY 표본 20건 이상",
        "enough_veto_samples": "VETO_HOLD 표본 10건 이상",
        "multi_regime_covered": "복수 레짐(2개 이상) 관측",
        "success_rate_ok": "Groq 검증 성공률 95% 이상",
        "p95_latency_ok": "Groq 응답 p95 3,500ms 이하",
        "veto_underperforms_agree": "VETO_HOLD 4H 평균 순수익 < AGREE_BUY",
    }
    for k, desc in labels.items():
        mark = "PASS" if checks.get(k) else "WAIT"
        print(f"  - [{mark}] {desc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="BUY 2중 합의 관찰(Shadow) 비교 리포트")
    parser.add_argument(
        "--path",
        default=os.path.join(PROJECT_ROOT, "data", "upbit", "buy_consensus_shadow.jsonl"),
        help="buy_consensus_shadow.jsonl 경로",
    )
    parser.add_argument(
        "--with-outcomes",
        action="store_true",
        help="업비트 공개 5분봉 API로 1H/4H 사후 성과를 함께 계산한다",
    )
    parser.add_argument(
        "--with-realized",
        action="store_true",
        help="SQLite trade_memory의 consensus_id 실체결 PnL을 함께 조인한다",
    )
    parser.add_argument(
        "--db-path",
        default=os.path.join(PROJECT_ROOT, "data", "upbit", "trading.db"),
        help="trade_memory SQLite DB 경로",
    )
    parser.add_argument("--json", action="store_true", help="JSON 형식으로 출력한다")
    args = parser.parse_args()

    records = load_shadow_records(args.path)
    outcomes = _compute_outcomes_for_records(records) if (args.with_outcomes and records) else None
    realized = load_realized_trades_by_consensus_id(args.db_path) if (args.with_realized and records) else None
    summary = summarize_shadow_records(records, outcomes_by_id=outcomes, realized_trades_by_consensus_id=realized)

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        _print_korean_report(summary, args.path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
