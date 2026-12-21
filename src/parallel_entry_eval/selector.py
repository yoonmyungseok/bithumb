"""읽기 전용 strategy_decisions 기반 후보(A/B) 선정, 미래 데이터 배제 및 대조군 매칭."""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.parse
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from . import PROMPT_VERSION, SCHEMA_VERSION, SELECTION_RULE_VERSION

# 연구용 '근소한 미달' 규칙 v1.0 상수 (운영 전략 임계값은 건드리지 않는다)
NEAR_MISS_RULES_V1 = {
    "alpha_score_max_gap": 5.0,
    "orderbook_ratio_max_gap": 0.05,
    "pct_b_max_gap": 0.05,
    "rsi_max_gap": 3.0,
}

# Gemini 전송 및 연구 스냅샷에서 절대 제거해야 하는 민감/비공개 키 목록
FORBIDDEN_PRIVATE_KEYS = frozenset({
    "krw_available",
    "coin_available",
    "avg_buy_price",
    "account",
    "account_id",
    "uuid",
    "order_id",
    "identifier",
    "api_key",
    "access_key",
    "secret_key",
    "trade_memory_context",
    "raw_log",
    "log_line",
})


def parse_utc_timestamp(raw: str | None) -> float | None:
    """업비트 candle_date_time_utc 문자열을 UTC epoch 초로 변환한다."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def alpha_band(score: int) -> str:
    """대조군 매칭용 5점 단위 알파 점수 구간을 반환한다."""
    s = int(score)
    low = (s // 5) * 5
    return f"{low}-{low + 4}"


def read_strategy_decisions_readonly(
    decision_db_path: str,
    *,
    exchange: str = "upbit",
    since_ts: float | None = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    """실거래 SQLite DB를 읽기 전용(mode=ro) URI로만 열어 판단 이력을 조회한다."""
    encoded = urllib.parse.quote(decision_db_path, safe="/")
    uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        params: list[Any] = [exchange.strip().lower()]
        where = "WHERE exchange = ?"
        if since_ts is not None:
            where += " AND decision_ts >= ?"
            params.append(float(since_ts))
        params.append(max(1, int(limit)))
        rows = conn.execute(
            f"""
            SELECT id, decision_ts, exchange, cycle_id, market, action, policy_mode,
                   block_reasons_json, payload_json
            FROM strategy_decisions
            {where}
            ORDER BY decision_ts ASC, id ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                block_reasons = json.loads(r["block_reasons_json"] or "[]")
            except json.JSONDecodeError:
                block_reasons = []
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            out.append({
                "id": int(r["id"]),
                "decision_ts": float(r["decision_ts"]),
                "exchange": str(r["exchange"]).lower(),
                "cycle_id": str(r["cycle_id"] or ""),
                "market": str(r["market"] or "").upper(),
                "action": str(r["action"] or "").upper(),
                "policy_mode": str(r["policy_mode"] or "").upper(),
                "block_reasons": block_reasons if isinstance(block_reasons, list) else [],
                "payload": payload if isinstance(payload, dict) else {},
            })
        return out
    finally:
        conn.close()


def _filter_confirmed_past_candles(
    candles: Any,
    *,
    decision_ts: float,
    bar_seconds: int,
) -> list[dict[str, Any]]:
    """판단 시각 이하로 완전히 종료된 공개 캔들만 남긴다(미래 데이터 배제)."""
    if not isinstance(candles, list):
        return []
    out: list[dict[str, Any]] = []
    for c in candles:
        if not isinstance(c, dict):
            continue
        ts = parse_utc_timestamp(c.get("candle_date_time_utc"))
        if ts is None:
            continue
        # 봉 시작 시각 + 봉 길이 <= decision_ts 인 확정봉만 허용
        if ts + bar_seconds > decision_ts:
            continue
        out.append({
            "candle_date_time_utc": str(c.get("candle_date_time_utc")),
            "opening_price": c.get("opening_price"),
            "high_price": c.get("high_price"),
            "low_price": c.get("low_price"),
            "trade_price": c.get("trade_price"),
            "candle_acc_trade_price": c.get("candle_acc_trade_price"),
            "candle_acc_trade_volume": c.get("candle_acc_trade_volume"),
        })
    return out


def build_sanitized_eval_input(row: dict[str, Any]) -> dict[str, Any]:
    """공개 시장 데이터와 판단 당시 확정봉 지표만 담은 안전한 연구 입력을 생성한다."""
    payload = row.get("payload", {})
    pub = payload.get("public_market_features", {}) if isinstance(payload.get("public_market_features"), dict) else {}
    decision_ts = float(row["decision_ts"])

    clean_indicators: dict[str, Any] = {}
    for k in (
        "current_price",
        "rsi",
        "pct_b",
        "pct_b_cap",
        "atr_pct",
        "orderbook_ratio",
        "min_orderbook_ratio",
        "rebound_confirmed",
        "macd_slope",
        "macd_is_accelerating",
        "relative_strength",
        "acc_trade_price_24h",
        "change_rate_24h",
        "spread_pct",
    ):
        if k in pub and k not in FORBIDDEN_PRIVATE_KEYS:
            clean_indicators[k] = pub[k]

    return {
        "market": row["market"],
        "cycle_id": row["cycle_id"],
        "decision_ts": decision_ts,
        "bar_5m_utc": str(pub.get("bar_5m_utc", "")),
        "bar_1h_utc": str(pub.get("bar_1h_utc", "")),
        "bar_4h_utc": str(pub.get("bar_4h_utc", "")),
        "btc_regime": str(payload.get("btc_regime", "")),
        "candidate_group": str(payload.get("candidate_group_hint") or payload.get("candidate", {}).get("candidate_type") or ""),
        "strategy_path": str(payload.get("strategy_path") or row.get("policy_mode") or ""),
        "alpha_score": int(payload.get("alpha_score", 0) or 0),
        "momentum_phase": str(payload.get("momentum_phase", "")),
        "listing_maturity": str(payload.get("listing_maturity", "")),
        "indicators": clean_indicators,
        "candles_5m": _filter_confirmed_past_candles(pub.get("candles_5m_recent"), decision_ts=decision_ts, bar_seconds=300),
        "candles_1h": _filter_confirmed_past_candles(pub.get("candles_1h_recent"), decision_ts=decision_ts, bar_seconds=3600),
        "candles_4h": _filter_confirmed_past_candles(pub.get("candles_4h_recent"), decision_ts=decision_ts, bar_seconds=14400),
    }


def _evaluate_near_miss_group_a(payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """버전 v1.0 연구 규칙에 따라 소프트 기준 한 가지 근소 미달 여부를 판별한다."""
    local_checklist = payload.get("local_checklist", {}) if isinstance(payload.get("local_checklist"), dict) else {}
    gating_checks = payload.get("gating_checks", {}) if isinstance(payload.get("gating_checks"), dict) else {}
    pub = payload.get("public_market_features", {}) if isinstance(payload.get("public_market_features"), dict) else {}

    hard_passed = bool(
        gating_checks.get("hard_gates_passed")
        if "hard_gates_passed" in gating_checks
        else local_checklist.get("hard_gates", {}).get("all_passed", False)
    )
    if not hard_passed:
        return False, {"reason": "HARD_GATE_NOT_PASSED"}

    misses: list[dict[str, Any]] = []

    # 1. 알파 점수 기준 미달 검사
    alpha_actual = payload.get("alpha_score", local_checklist.get("alpha_score"))
    alpha_thr = local_checklist.get("alpha_threshold")
    if alpha_actual is not None and alpha_thr is not None:
        gap = float(alpha_thr) - float(alpha_actual)
        if gap > 0:
            misses.append({
                "criterion": "alpha_score",
                "threshold": float(alpha_thr),
                "actual": float(alpha_actual),
                "gap": round(gap, 4),
                "near_miss": gap <= NEAR_MISS_RULES_V1["alpha_score_max_gap"],
            })

    # 2. 호가 잔량비 기준 미달 검사
    ob_actual = pub.get("orderbook_ratio")
    ob_thr = pub.get("min_orderbook_ratio")
    if ob_actual is not None and ob_thr is not None:
        gap = float(ob_thr) - float(ob_actual)
        if gap > 0:
            misses.append({
                "criterion": "orderbook_ratio",
                "threshold": float(ob_thr),
                "actual": float(ob_actual),
                "gap": round(gap, 4),
                "near_miss": gap <= NEAR_MISS_RULES_V1["orderbook_ratio_max_gap"],
            })

    # 3. 볼린저 %B 상한 초과 검사
    pct_b_actual = pub.get("pct_b")
    pct_b_cap = pub.get("pct_b_cap")
    if pct_b_actual is not None and pct_b_cap is not None:
        gap = float(pct_b_actual) - float(pct_b_cap)
        if gap > 0:
            misses.append({
                "criterion": "pct_b",
                "threshold": float(pct_b_cap),
                "actual": float(pct_b_actual),
                "gap": round(gap, 4),
                "near_miss": gap <= NEAR_MISS_RULES_V1["pct_b_max_gap"],
            })

    # 4. RSI 범위 미달/초과 검사
    rsi_range = local_checklist.get("rsi_range", {}) if isinstance(local_checklist.get("rsi_range"), dict) else {}
    rsi_actual = rsi_range.get("value", pub.get("rsi"))
    rsi_min = rsi_range.get("min")
    rsi_max = rsi_range.get("max")
    if rsi_actual is not None and rsi_max is not None and float(rsi_actual) > float(rsi_max):
        gap = float(rsi_actual) - float(rsi_max)
        misses.append({
            "criterion": "rsi_high",
            "threshold": float(rsi_max),
            "actual": float(rsi_actual),
            "gap": round(gap, 4),
            "near_miss": gap <= NEAR_MISS_RULES_V1["rsi_max_gap"],
        })
    elif rsi_actual is not None and rsi_min is not None and float(rsi_actual) < float(rsi_min):
        gap = float(rsi_min) - float(rsi_actual)
        misses.append({
            "criterion": "rsi_low",
            "threshold": float(rsi_min),
            "actual": float(rsi_actual),
            "gap": round(gap, 4),
            "near_miss": gap <= NEAR_MISS_RULES_V1["rsi_max_gap"],
        })

    if len(misses) == 1 and misses[0]["near_miss"]:
        return True, {
            "rule_version": SELECTION_RULE_VERSION,
            "missed_count": 1,
            "detail": misses[0],
        }
    return False, {
        "rule_version": SELECTION_RULE_VERSION,
        "missed_count": len(misses),
        "reason": "NO_SINGLE_NEAR_MISS" if len(misses) != 1 else "GAP_TOO_LARGE",
    }


def _check_safety_clarity(payload: dict[str, Any]) -> tuple[bool, str]:
    """안전 상태가 명확하고 진입 차단 사유가 없는지 검증한다."""
    safety = payload.get("safety_state")
    if not isinstance(safety, dict) or not safety:
        return False, "MISSING_SAFETY_STATE"
    required = (
        "base_safety_passed",
        "is_holding",
        "reentry_allowed",
        "ws_healthy",
        "is_entry_ready",
        "is_bot_paused",
        "is_kill_switch",
        "is_btc_crashing",
        "is_macro_shock",
    )
    for key in required:
        if key not in safety or not isinstance(safety[key], bool):
            return False, "MISSING_SAFETY_STATE"
    if (
        not safety["base_safety_passed"]
        or safety["is_holding"]
        or not safety["reentry_allowed"]
        or not safety["ws_healthy"]
        or not safety["is_entry_ready"]
        or safety["is_bot_paused"]
        or safety["is_kill_switch"]
        or safety["is_btc_crashing"]
        or safety["is_macro_shock"]
        or bool(safety.get("provider_blocked", False))
    ):
        return False, "SAFETY_BLOCKED"
    return True, "OK"


def select_candidates_and_controls(
    rows: list[dict[str, Any]],
    *,
    existing_keys: set[str] | None = None,
    max_eval_per_group: int = 10,
    run_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """판단 이력에서 그룹 A/B 후보와 미호출 대조군을 Gemini 결과 없이 결정론적으로 선정한다."""
    rid = run_id or f"run-{uuid.uuid4().hex[:12]}"
    seen_keys = set(existing_keys or set())
    exclusions: Counter[str] = Counter()
    eligible_a: list[dict[str, Any]] = []
    eligible_b: list[dict[str, Any]] = []
    now_ts = time.time()

    for row in rows:
        payload = row.get("payload", {})
        if row.get("policy_mode") in ("ORDERBOOK_SLIPPAGE", "SAFETY", "INSUFFICIENT_CASH", "MARKET_COOLDOWN", "INSUFFICIENT_CANDLES", "NEW_LISTING_INELIGIBLE", "AI_PROVIDER"):
            exclusions["NON_CANDIDATE_POLICY_MODE"] += 1
            continue

        safety_ok, safety_reason = _check_safety_clarity(payload)
        if not safety_ok:
            exclusions[safety_reason] += 1
            continue

        pub = payload.get("public_market_features")
        if not isinstance(pub, dict) or not pub:
            exclusions["MISSING_PUBLIC_FEATURES"] += 1
            continue

        bar_5m_utc = str(pub.get("bar_5m_utc", "") or "").strip()
        if not bar_5m_utc or parse_utc_timestamp(bar_5m_utc) is None:
            exclusions["MISSING_BAR_5M_UTC"] += 1
            continue

        if payload.get("called_ai") is True:
            exclusions["ALREADY_CALLED_AI"] += 1
            continue

        candidate_key = f"{row['exchange']}:{row['market']}:{bar_5m_utc}"
        if candidate_key in seen_keys:
            exclusions["DUPLICATE_MARKET_5M_BAR"] += 1
            continue

        local_allow_buy = bool(payload.get("local_allow_buy", False))
        # B그룹은 AI 예산 소진이 명시적 플래그로 확인된 경우에만 분류한다.
        ai_budget_exhausted = payload.get("ai_budget_exhausted") is True
        group_code = ""
        near_miss_info: dict[str, Any] = {}

        if local_allow_buy and ai_budget_exhausted:
            group_code = "B"
        elif row.get("action") != "HOLD":
            exclusions["NOT_HOLD_ACTION"] += 1
            continue
        elif not local_allow_buy:
            if not row.get("block_reasons"):
                exclusions["AMBIGUOUS_BLOCK_REASONS"] += 1
                continue
            is_nm, nm_info = _evaluate_near_miss_group_a(payload)
            if not is_nm:
                exclusions[str(nm_info.get("reason", "NOT_NEAR_MISS"))] += 1
                continue
            group_code = "A"
            near_miss_info = nm_info
        else:
            exclusions["LOCAL_ELIGIBLE_NOT_BUDGET_EXHAUSTED"] += 1
            continue

        seen_keys.add(candidate_key)
        alpha_val = int(payload.get("alpha_score", 0) or 0)
        input_snap = build_sanitized_eval_input(row)
        record = {
            "candidate_key": candidate_key,
            "run_id": rid,
            "exchange": row["exchange"],
            "group_code": group_code,
            "role": "UNASSIGNED",
            "matched_to_key": None,
            "control_match_status": "",
            "cycle_id": row["cycle_id"],
            "decision_ts": float(row["decision_ts"]),
            "bar_5m_utc": bar_5m_utc,
            "bar_5m_ts": parse_utc_timestamp(bar_5m_utc),
            "market": row["market"],
            "candidate_group": str(input_snap["candidate_group"]),
            "btc_regime": str(input_snap["btc_regime"]),
            "strategy_path": str(input_snap["strategy_path"]),
            "local_allow_buy": local_allow_buy,
            "alpha_score": alpha_val,
            "alpha_band": alpha_band(alpha_val),
            "block_reasons": [str(r) for r in row.get("block_reasons", [])],
            "near_miss": near_miss_info,
            "safety_state": dict(payload.get("safety_state", {})),
            "input_snapshot": input_snap,
            "selection_rule_version": SELECTION_RULE_VERSION,
            "created_at": now_ts,
        }
        if group_code == "A":
            eligible_a.append(record)
        else:
            eligible_b.append(record)

    selected: list[dict[str, Any]] = []
    stats = {
        "selected_eval_a": 0,
        "selected_eval_b": 0,
        "selected_control_a": 0,
        "selected_control_b": 0,
    }

    for group_code, pool in (("A", eligible_a), ("B", eligible_b)):
        # 결정론적 순서: 후보 키 정렬 후 짝수 인덱스 또는 상위 N개를 평가군으로 선정하고,
        # 같은 (btc_regime, strategy_path, alpha_band) 미호출 후보를 대조군으로 1:1 매칭한다.
        ordered = sorted(pool, key=lambda x: (x["decision_ts"], x["candidate_key"]))
        eval_list: list[dict[str, Any]] = []
        used_keys: set[str] = set()

        for cand in ordered:
            if len(eval_list) >= max_eval_per_group:
                break
            if cand["candidate_key"] in used_keys:
                continue
            cand["role"] = "EVAL"
            used_keys.add(cand["candidate_key"])
            eval_list.append(cand)

            # 매칭 후보 검색 (Gemini 결과 보기 전)
            match_key = (cand["btc_regime"], cand["strategy_path"], cand["alpha_band"])
            matched_ctrl = None
            for other in ordered:
                if other["candidate_key"] in used_keys:
                    continue
                other_key = (other["btc_regime"], other["strategy_path"], other["alpha_band"])
                if other_key == match_key:
                    matched_ctrl = other
                    break
            if matched_ctrl is not None:
                matched_ctrl["role"] = "CONTROL"
                matched_ctrl["matched_to_key"] = cand["candidate_key"]
                matched_ctrl["control_match_status"] = "MATCHED"
                cand["matched_to_key"] = matched_ctrl["candidate_key"]
                cand["control_match_status"] = "MATCHED"
                used_keys.add(matched_ctrl["candidate_key"])
                selected.append(cand)
                selected.append(matched_ctrl)
                stats[f"selected_control_{group_code.lower()}"] += 1
            else:
                cand["control_match_status"] = "UNMATCHED"
                selected.append(cand)
            stats[f"selected_eval_{group_code.lower()}"] += 1

    run_summary = {
        "run_id": rid,
        "selection_rule_version": SELECTION_RULE_VERSION,
        "prompt_version": PROMPT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "total_rows_scanned": len(rows),
        "eligible_group_a": len(eligible_a),
        "eligible_group_b": len(eligible_b),
        **stats,
        "exclusions": dict(exclusions),
        "created_at": now_ts,
    }
    return selected, run_summary
