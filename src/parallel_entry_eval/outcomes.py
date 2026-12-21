"""공개 5분봉 시세 기반 사후 성과 계산 및 그룹별 비교 집계 모듈."""

from __future__ import annotations

import statistics
import time
from typing import Any

from .selector import parse_utc_timestamp

BAR_5M_SECONDS = 300
HORIZON_1H_BARS = 12
HORIZON_4H_BARS = 48


def _apply_round_trip_cost(gross_return: float, fee_rate_per_side: float, slippage_rate_per_side: float) -> float:
    """매수·매도 왕복 수수료 및 슬리피지를 동일 가정으로 공제한 수익률을 반환한다."""
    round_trip = max(0.0, float(fee_rate_per_side)) * 2.0 + max(0.0, float(slippage_rate_per_side)) * 2.0
    return (1.0 + gross_return) * (1.0 - round_trip) - 1.0


def compute_candidate_outcome(
    candidate: dict[str, Any],
    candles_5m: list[dict[str, Any]],
    *,
    fee_rate_per_side: float = 0.0005,
    slippage_rate_per_side: float = 0.0010,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """판단 이후 첫 확정 5분봉 시가 기준 1시간·4시간 성과(비용 공제 전/후, MFE/MAE)를 계산한다."""
    ref_now = float(time.time() if now_ts is None else now_ts)
    decision_ts = float(candidate["decision_ts"])
    bar_5m_ts = candidate.get("bar_5m_ts")
    if bar_5m_ts is None:
        bar_5m_ts = parse_utc_timestamp(candidate.get("bar_5m_utc"))
    cutoff_ts = max(decision_ts, float(bar_5m_ts) + BAR_5M_SECONDS if bar_5m_ts is not None else decision_ts)

    # 봉 시작 시각 오름차순으로 정렬하고 중복 제거, 아직 확정되지 않은 진행 중 봉은 제외한다.
    by_ts: dict[int, dict[str, Any]] = {}
    for c in candles_5m:
        if not isinstance(c, dict):
            continue
        ts = parse_utc_timestamp(c.get("candle_date_time_utc"))
        if ts is None:
            continue
        ts_int = int(ts)
        if ts_int + BAR_5M_SECONDS > ref_now:
            continue
        if ts_int >= int(cutoff_ts):
            by_ts[ts_int] = c

    base = {
        "candidate_key": candidate["candidate_key"],
        "fee_rate_per_side": float(fee_rate_per_side),
        "slippage_rate_per_side": float(slippage_rate_per_side),
        "evaluated_at": ref_now,
    }
    if not by_ts:
        return {**base, "outcome_status": "PENDING", "entry_bar_5m_utc": "", "entry_open_price": None, "missing_reason": "NO_ENTRY_BAR_AFTER_DECISION"}

    sorted_ts = sorted(by_ts.keys())
    entry_ts = sorted_ts[0]
    entry_bar = by_ts[entry_ts]
    entry_open = float(entry_bar.get("opening_price") or 0.0)
    if entry_open <= 0:
        return {**base, "outcome_status": "MISSING_DATA", "entry_bar_5m_utc": str(entry_bar.get("candle_date_time_utc", "")), "entry_open_price": None, "missing_reason": "INVALID_ENTRY_OPEN_PRICE"}

    def _window_stats(bar_count: int) -> tuple[dict[str, float | None], str]:
        expected_ts = [entry_ts + i * BAR_5M_SECONDS for i in range(bar_count)]
        missing = [t for t in expected_ts if t not in by_ts]
        if missing:
            status_hint = "PENDING" if missing[0] + BAR_5M_SECONDS > ref_now else "MISSING_DATA"
            return {}, f"{status_hint}_{bar_count}BARS"
        window = [by_ts[t] for t in expected_ts]
        highs = [float(b.get("high_price") or 0.0) for b in window]
        lows = [float(b.get("low_price") or 0.0) for b in window]
        last_close = float(window[-1].get("trade_price") or 0.0)
        if last_close <= 0 or min(lows) <= 0:
            return {}, f"INVALID_OHLC_{bar_count}BARS"
        ret_g = (last_close - entry_open) / entry_open
        mfe_g = (max(highs) - entry_open) / entry_open
        mae_g = (min(lows) - entry_open) / entry_open
        return {
            "gross": round(ret_g, 6),
            "net": round(_apply_round_trip_cost(ret_g, fee_rate_per_side, slippage_rate_per_side), 6),
            "mfe_gross": round(mfe_g, 6),
            "mae_gross": round(mae_g, 6),
            "mfe_net": round(_apply_round_trip_cost(mfe_g, fee_rate_per_side, slippage_rate_per_side), 6),
            "mae_net": round(_apply_round_trip_cost(mae_g, fee_rate_per_side, slippage_rate_per_side), 6),
        }, ""

    s1, err1 = _window_stats(HORIZON_1H_BARS)
    s4, err4 = _window_stats(HORIZON_4H_BARS)

    if not err1 and not err4:
        status = "COMPLETE"
        missing_reason = ""
    elif (err1.startswith("MISSING_DATA") or err4.startswith("MISSING_DATA") or err1.startswith("INVALID") or err4.startswith("INVALID")):
        status = "MISSING_DATA"
        missing_reason = ",".join(x for x in (err1, err4) if x)
    else:
        status = "PENDING"
        missing_reason = ",".join(x for x in (err1, err4) if x)

    return {
        **base,
        "outcome_status": status,
        "entry_bar_5m_utc": str(entry_bar.get("candle_date_time_utc", "")),
        "entry_open_price": entry_open,
        "return_1h_gross": s1.get("gross"),
        "return_1h_net": s1.get("net"),
        "mfe_1h_gross": s1.get("mfe_gross"),
        "mae_1h_gross": s1.get("mae_gross"),
        "mfe_1h_net": s1.get("mfe_net"),
        "mae_1h_net": s1.get("mae_net"),
        "return_4h_gross": s4.get("gross"),
        "return_4h_net": s4.get("net"),
        "mfe_4h_gross": s4.get("mfe_gross"),
        "mae_4h_gross": s4.get("mae_gross"),
        "mfe_4h_net": s4.get("mfe_net"),
        "mae_4h_net": s4.get("mae_net"),
        "missing_reason": missing_reason,
    }


def _summarize_bucket(records: list[dict[str, Any]]) -> dict[str, Any]:
    r1 = [float(r["outcome"]["return_1h_net"]) for r in records if r.get("outcome") and r["outcome"].get("return_1h_net") is not None]
    r4 = [float(r["outcome"]["return_4h_net"]) for r in records if r.get("outcome") and r["outcome"].get("return_4h_net") is not None]
    mae1 = [float(r["outcome"]["mae_1h_net"]) for r in records if r.get("outcome") and r["outcome"].get("mae_1h_net") is not None]
    mae4 = [float(r["outcome"]["mae_4h_net"]) for r in records if r.get("outcome") and r["outcome"].get("mae_4h_net") is not None]
    return {
        "count_total": len(records),
        "count_1h": len(r1),
        "median_return_1h_net": round(statistics.median(r1), 6) if r1 else None,
        "positive_ratio_1h_net": round(sum(1 for x in r1 if x > 0) / len(r1), 4) if r1 else None,
        "median_mae_1h_net": round(statistics.median(mae1), 6) if mae1 else None,
        "worst_mae_1h_net": round(min(mae1), 6) if mae1 else None,
        "count_4h": len(r4),
        "median_return_4h_net": round(statistics.median(r4), 6) if r4 else None,
        "positive_ratio_4h_net": round(sum(1 for x in r4 if x > 0) / len(r4), 4) if r4 else None,
        "median_mae_4h_net": round(statistics.median(mae4), 6) if mae4 else None,
        "worst_mae_4h_net": round(min(mae4), 6) if mae4 else None,
    }


def build_comparison_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    """후보군(A/B)별로 Gemini 판단('진입 우호', '관망', '정보 부족')과 대조군 성과를 비교 집계한다."""
    summary: dict[str, Any] = {}
    for group_code in ("A", "B"):
        g_recs = [r for r in records if r.get("group_code") == group_code]
        summary[group_code] = {
            "진입 우호": _summarize_bucket([
                r for r in g_recs if r.get("role") == "EVAL" and r.get("judgment") and r["judgment"].get("verdict") == "진입 우호"
            ]),
            "관망": _summarize_bucket([
                r for r in g_recs if r.get("role") == "EVAL" and r.get("judgment") and r["judgment"].get("verdict") == "관망"
            ]),
            "정보 부족": _summarize_bucket([
                r for r in g_recs if r.get("role") == "EVAL" and r.get("judgment") and r["judgment"].get("verdict") == "정보 부족"
            ]),
            "대조군": _summarize_bucket([
                r for r in g_recs if r.get("role") == "CONTROL"
            ]),
        }
    return summary
