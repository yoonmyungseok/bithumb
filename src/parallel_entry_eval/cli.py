"""진입 후보 병행 평가 독립 실행 CLI.

주문·잔고·Private WebSocket 클라이언트를 초기화하지 않으며,
기본적으로 비활성화(PARALLEL_EVAL_ENABLED=false) 상태로 동작한다.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import requests

from .config import ParallelEvalConfig
from .evaluator import evaluate_pending_candidates
from .outcomes import build_comparison_summary, compute_candidate_outcome
from .selector import read_strategy_decisions_readonly, select_candidates_and_controls
from .store import ParallelEvalStore


def _fetch_public_upbit_candles_5m(market: str, count: int = 200) -> list[dict[str, Any]]:
    """인증 없이 공개 업비트 5분봉 시세만 조회한다."""
    resp = requests.get(
        "https://api.upbit.com/v1/candles/minutes/5",
        params={"market": market, "count": max(1, min(200, int(count)))},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="업비트 진입 후보 병행 평가 독립 실행 도구")
    sub = parser.add_subparsers(dest="command", required=True)

    p_select = sub.add_parser("select", help="읽기 전용 strategy_decisions에서 A/B 후보와 대조군을 선정한다.")
    p_select.add_argument("--since-ts", type=float, default=None)
    p_select.add_argument("--limit", type=int, default=5000)
    p_select.add_argument("--max-eval-per-group", type=int, default=10)

    p_eval = sub.add_parser("evaluate", help="선정된 EVAL 후보를 단일 모델 Gemini로 평가한다.")
    p_eval.add_argument("--max-items", type=int, default=20)

    p_out = sub.add_parser("outcomes", help="공개 5분봉으로 사후 성과를 계산한다.")
    p_out.add_argument("--candles-json", type=str, default=None, help="로컬 테스트용 {market: [candles]} JSON 파일 경로")
    p_out.add_argument("--limit", type=int, default=500)

    sub.add_parser("report", help="저장된 기록 및 그룹별 비교 결과를 JSON으로 출력한다.")
    sub.add_parser("status", help="PT 날짜 쿼터 상태와 저장 건수를 출력한다.")

    args = parser.parse_args(argv)
    config = ParallelEvalConfig.from_env()
    store = ParallelEvalStore(config.eval_db_path)

    if args.command == "status":
        print(json.dumps({
            "enabled": config.enabled,
            "quota": store.get_quota_status(),
            "counts": store.get_summary_counts(),
            "gemini_config_check": config.validate_gemini_config()[1],
        }, ensure_ascii=False, indent=2))
        return 0

    if args.command == "report":
        records = store.fetch_joined_records()
        print(json.dumps({
            "counts": store.get_summary_counts(),
            "comparison": build_comparison_summary(records),
            "records": records,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.command == "select":
        rows = read_strategy_decisions_readonly(
            config.decision_db_path,
            exchange=config.exchange,
            since_ts=args.since_ts,
            limit=args.limit,
        )
        selected, run_summary = select_candidates_and_controls(
            rows,
            existing_keys=store.existing_candidate_keys(),
            max_eval_per_group=args.max_eval_per_group,
        )
        inserted = store.insert_candidates(selected)
        store.record_run(run_summary)
        print(json.dumps({"inserted": inserted, "run_summary": run_summary}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "evaluate":
        res = evaluate_pending_candidates(config=config, store=store, max_items=args.max_items)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 2

    if args.command == "outcomes":
        candidates = store.get_candidates_for_outcomes(only_incomplete=True, limit=args.limit)
        candle_cache: dict[str, list[dict[str, Any]]] = {}
        if args.candles_json:
            with open(args.candles_json, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    candle_cache = {str(k).upper(): v for k, v in loaded.items() if isinstance(v, list)}
        updated = 0
        for cand in candidates:
            market = cand["market"]
            if market not in candle_cache:
                if args.candles_json:
                    candle_cache[market] = []
                else:
                    candle_cache[market] = _fetch_public_upbit_candles_5m(market)
            outcome = compute_candidate_outcome(
                cand,
                candle_cache[market],
                fee_rate_per_side=config.fee_rate_per_side,
                slippage_rate_per_side=config.slippage_rate_per_side,
            )
            store.record_outcome(outcome)
            updated += 1
        print(json.dumps({"updated": updated}, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
