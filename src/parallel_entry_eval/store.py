"""병행 평가 전용 SQLite 영속 저장소 및 PT 일자 기준 원자적 예산 가드."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import MAX_DAILY_REQUEST_LIMIT

PT_ZONE = ZoneInfo("America/Los_Angeles")


def pt_date_for_timestamp(ts: float) -> str:
    """epoch 시각을 America/Los_Angeles 날짜(YYYY-MM-DD)로 변환한다."""
    return datetime.fromtimestamp(float(ts), PT_ZONE).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class QuotaReservation:
    """요청 직전 원자적 예산 차감 결과."""

    allowed: bool
    reason: str
    pt_date: str
    attempt_id: str = ""
    attempts_used: int = 0
    daily_limit: int = MAX_DAILY_REQUEST_LIMIT


class ParallelEvalStore:
    """실거래 DB와 물리적으로 분리된 병행 평가 연구 기록 저장소."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(os.path.normpath(db_path))
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        """동시 실행 직렬화를 위해 충분한 busy_timeout과 autocommit 모드를 사용한다."""
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS eval_quota_daily (
                    pt_date TEXT PRIMARY KEY,
                    attempts_used INTEGER NOT NULL DEFAULT 0,
                    blocked_429 INTEGER NOT NULL DEFAULT 0,
                    blocked_reason TEXT NOT NULL DEFAULT '',
                    last_attempt_ts REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS eval_quota_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    pt_date TEXT NOT NULL,
                    candidate_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    http_status INTEGER,
                    error_code TEXT NOT NULL DEFAULT '',
                    reserved_at REAL NOT NULL,
                    completed_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_eqa_pt_date ON eval_quota_attempts(pt_date, reserved_at DESC);

                CREATE TABLE IF NOT EXISTS eval_runs (
                    run_id TEXT PRIMARY KEY,
                    selection_rule_version TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    total_rows_scanned INTEGER NOT NULL DEFAULT 0,
                    eligible_group_a INTEGER NOT NULL DEFAULT 0,
                    eligible_group_b INTEGER NOT NULL DEFAULT 0,
                    selected_eval_a INTEGER NOT NULL DEFAULT 0,
                    selected_eval_b INTEGER NOT NULL DEFAULT 0,
                    selected_control_a INTEGER NOT NULL DEFAULT 0,
                    selected_control_b INTEGER NOT NULL DEFAULT 0,
                    exclusions_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS eval_candidates (
                    candidate_key TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    group_code TEXT NOT NULL,
                    role TEXT NOT NULL,
                    matched_to_key TEXT,
                    control_match_status TEXT NOT NULL DEFAULT '',
                    cycle_id TEXT NOT NULL,
                    decision_ts REAL NOT NULL,
                    bar_5m_utc TEXT NOT NULL,
                    bar_5m_ts REAL,
                    market TEXT NOT NULL,
                    candidate_group TEXT NOT NULL,
                    btc_regime TEXT NOT NULL,
                    strategy_path TEXT NOT NULL,
                    local_allow_buy INTEGER NOT NULL,
                    alpha_score INTEGER NOT NULL,
                    alpha_band TEXT NOT NULL,
                    block_reasons_json TEXT NOT NULL DEFAULT '[]',
                    near_miss_json TEXT NOT NULL DEFAULT '{}',
                    safety_state_json TEXT NOT NULL DEFAULT '{}',
                    input_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    selection_rule_version TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ec_group_role ON eval_candidates(group_code, role, decision_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_ec_market_bar ON eval_candidates(market, bar_5m_utc);

                CREATE TABLE IF NOT EXISTS eval_judgments (
                    candidate_key TEXT PRIMARY KEY,
                    attempt_id TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '',
                    prompt_version TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verdict TEXT,
                    reason_codes_json TEXT NOT NULL DEFAULT '[]',
                    evidence_values_json TEXT NOT NULL DEFAULT '{}',
                    raw_schema_valid INTEGER NOT NULL DEFAULT 0,
                    http_status INTEGER,
                    latency_ms REAL,
                    error_code TEXT NOT NULL DEFAULT '',
                    judged_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS eval_outcomes (
                    candidate_key TEXT PRIMARY KEY,
                    outcome_status TEXT NOT NULL,
                    entry_bar_5m_utc TEXT NOT NULL DEFAULT '',
                    entry_open_price REAL,
                    fee_rate_per_side REAL NOT NULL,
                    slippage_rate_per_side REAL NOT NULL,
                    return_1h_gross REAL,
                    return_1h_net REAL,
                    mfe_1h_gross REAL,
                    mae_1h_gross REAL,
                    mfe_1h_net REAL,
                    mae_1h_net REAL,
                    return_4h_gross REAL,
                    return_4h_net REAL,
                    mfe_4h_gross REAL,
                    mae_4h_gross REAL,
                    mfe_4h_net REAL,
                    mae_4h_net REAL,
                    missing_reason TEXT NOT NULL DEFAULT '',
                    evaluated_at REAL NOT NULL
                );
            """)
        finally:
            conn.close()

    def reserve_request_slot(
        self,
        *,
        candidate_key: str,
        now_ts: float | None = None,
        daily_limit: int = MAX_DAILY_REQUEST_LIMIT,
        min_interval_seconds: float = 0.0,
    ) -> QuotaReservation:
        """Gemini HTTP 호출 직전에 PT 날짜 예산을 원자적으로 1회 차감한다.

        BEGIN IMMEDIATE 트랜잭션으로 동시 실행 프로세스 간 중복 초과를 차단하며,
        차감 이후 전송 성공·실패·타임아웃 여부와 관계없이 차감은 되돌리지 않는다.
        """
        ts = float(time.time() if now_ts is None else now_ts)
        pt_date = pt_date_for_timestamp(ts)
        effective_limit = max(0, min(MAX_DAILY_REQUEST_LIMIT, int(daily_limit)))

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT attempts_used, blocked_429, blocked_reason, last_attempt_ts
                FROM eval_quota_daily
                WHERE pt_date = ?
                """,
                (pt_date,),
            ).fetchone()

            if row is None:
                attempts_used = 0
                blocked_429 = 0
                last_attempt_ts = 0.0
                conn.execute(
                    """
                    INSERT INTO eval_quota_daily (pt_date, attempts_used, blocked_429, blocked_reason, last_attempt_ts, updated_at)
                    VALUES (?, 0, 0, '', 0.0, ?)
                    """,
                    (pt_date, ts),
                )
            else:
                attempts_used = int(row["attempts_used"])
                blocked_429 = int(row["blocked_429"])
                last_attempt_ts = float(row["last_attempt_ts"])

            if blocked_429:
                conn.execute("COMMIT;")
                return QuotaReservation(
                    allowed=False,
                    reason="QUOTA_BLOCKED_429",
                    pt_date=pt_date,
                    attempts_used=attempts_used,
                    daily_limit=effective_limit,
                )

            if attempts_used >= effective_limit:
                conn.execute("COMMIT;")
                return QuotaReservation(
                    allowed=False,
                    reason="QUOTA_EXHAUSTED",
                    pt_date=pt_date,
                    attempts_used=attempts_used,
                    daily_limit=effective_limit,
                )

            if min_interval_seconds > 0 and last_attempt_ts > 0 and (ts - last_attempt_ts) < min_interval_seconds:
                conn.execute("COMMIT;")
                return QuotaReservation(
                    allowed=False,
                    reason="QUOTA_MIN_INTERVAL",
                    pt_date=pt_date,
                    attempts_used=attempts_used,
                    daily_limit=effective_limit,
                )

            attempt_id = str(uuid.uuid4())
            new_used = attempts_used + 1
            conn.execute(
                """
                UPDATE eval_quota_daily
                SET attempts_used = ?, last_attempt_ts = ?, updated_at = ?
                WHERE pt_date = ?
                """,
                (new_used, ts, ts, pt_date),
            )
            conn.execute(
                """
                INSERT INTO eval_quota_attempts (attempt_id, pt_date, candidate_key, status, reserved_at)
                VALUES (?, ?, ?, 'RESERVED', ?)
                """,
                (attempt_id, pt_date, candidate_key, ts),
            )
            conn.execute("COMMIT;")
            return QuotaReservation(
                allowed=True,
                reason="RESERVED",
                pt_date=pt_date,
                attempt_id=attempt_id,
                attempts_used=new_used,
                daily_limit=effective_limit,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def finalize_attempt(
        self,
        *,
        attempt_id: str,
        status: str,
        http_status: int | None = None,
        error_code: str = "",
        completed_at: float | None = None,
    ) -> None:
        """예약된 시도의 최종 상태만 갱신한다. 차감된 attempts_used는 절대 줄이지 않는다."""
        if not attempt_id:
            return
        ts = float(time.time() if completed_at is None else completed_at)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE eval_quota_attempts
                SET status = ?, http_status = ?, error_code = ?, completed_at = ?
                WHERE attempt_id = ?
                """,
                (str(status), http_status, str(error_code)[:80], ts, attempt_id),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def mark_429_blocked(self, *, pt_date: str, reason: str, now_ts: float | None = None) -> None:
        """429 발생 시 해당 PT 날짜의 추가 호출을 즉시 영구 차단한다."""
        ts = float(time.time() if now_ts is None else now_ts)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO eval_quota_daily (pt_date, attempts_used, blocked_429, blocked_reason, last_attempt_ts, updated_at)
                VALUES (?, 0, 1, ?, 0.0, ?)
                ON CONFLICT(pt_date) DO UPDATE SET
                    blocked_429 = 1,
                    blocked_reason = excluded.blocked_reason,
                    updated_at = excluded.updated_at
                """,
                (pt_date, str(reason)[:160], ts),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_quota_status(self, now_ts: float | None = None) -> dict[str, Any]:
        """현재 PT 날짜 기준 쿼터 사용 현황을 반환한다."""
        ts = float(time.time() if now_ts is None else now_ts)
        pt_date = pt_date_for_timestamp(ts)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT pt_date, attempts_used, blocked_429, blocked_reason, last_attempt_ts, updated_at
                FROM eval_quota_daily
                WHERE pt_date = ?
                """,
                (pt_date,),
            ).fetchone()
            if row is None:
                return {
                    "pt_date": pt_date,
                    "attempts_used": 0,
                    "daily_limit": MAX_DAILY_REQUEST_LIMIT,
                    "remaining": MAX_DAILY_REQUEST_LIMIT,
                    "blocked_429": False,
                    "blocked_reason": "",
                    "last_attempt_ts": 0.0,
                }
            used = int(row["attempts_used"])
            return {
                "pt_date": str(row["pt_date"]),
                "attempts_used": used,
                "daily_limit": MAX_DAILY_REQUEST_LIMIT,
                "remaining": max(0, MAX_DAILY_REQUEST_LIMIT - used),
                "blocked_429": bool(row["blocked_429"]),
                "blocked_reason": str(row["blocked_reason"] or ""),
                "last_attempt_ts": float(row["last_attempt_ts"] or 0.0),
            }
        finally:
            conn.close()

    def existing_candidate_keys(self) -> set[str]:
        """이미 기록된 (exchange:market:bar_5m_utc) 중복 키 집합을 조회한다."""
        conn = self._connect()
        try:
            rows = conn.execute("SELECT candidate_key FROM eval_candidates").fetchall()
            return {str(r["candidate_key"]) for r in rows}
        finally:
            conn.close()

    def record_run(self, run_summary: dict[str, Any]) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO eval_runs (
                    run_id, selection_rule_version, prompt_version, schema_version,
                    total_rows_scanned, eligible_group_a, eligible_group_b,
                    selected_eval_a, selected_eval_b, selected_control_a, selected_control_b,
                    exclusions_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_summary["run_id"],
                    run_summary["selection_rule_version"],
                    run_summary["prompt_version"],
                    run_summary["schema_version"],
                    int(run_summary.get("total_rows_scanned", 0)),
                    int(run_summary.get("eligible_group_a", 0)),
                    int(run_summary.get("eligible_group_b", 0)),
                    int(run_summary.get("selected_eval_a", 0)),
                    int(run_summary.get("selected_eval_b", 0)),
                    int(run_summary.get("selected_control_a", 0)),
                    int(run_summary.get("selected_control_b", 0)),
                    json.dumps(run_summary.get("exclusions", {}), ensure_ascii=False),
                    float(run_summary.get("created_at", time.time())),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def insert_candidates(self, candidates: list[dict[str, Any]]) -> int:
        """후보를 중복 무시(INSERT OR IGNORE) 방식으로 저장한다."""
        if not candidates:
            return 0
        inserted = 0
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            for item in candidates:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO eval_candidates (
                        candidate_key, run_id, exchange, group_code, role,
                        matched_to_key, control_match_status, cycle_id, decision_ts,
                        bar_5m_utc, bar_5m_ts, market, candidate_group, btc_regime,
                        strategy_path, local_allow_buy, alpha_score, alpha_band,
                        block_reasons_json, near_miss_json, safety_state_json,
                        input_snapshot_json, selection_rule_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["candidate_key"],
                        item["run_id"],
                        item["exchange"],
                        item["group_code"],
                        item["role"],
                        item.get("matched_to_key"),
                        str(item.get("control_match_status", "")),
                        str(item.get("cycle_id", "")),
                        float(item["decision_ts"]),
                        str(item["bar_5m_utc"]),
                        item.get("bar_5m_ts"),
                        str(item["market"]),
                        str(item.get("candidate_group", "")),
                        str(item.get("btc_regime", "")),
                        str(item.get("strategy_path", "")),
                        1 if item.get("local_allow_buy") else 0,
                        int(item.get("alpha_score", 0)),
                        str(item.get("alpha_band", "")),
                        json.dumps(item.get("block_reasons", []), ensure_ascii=False),
                        json.dumps(item.get("near_miss", {}), ensure_ascii=False),
                        json.dumps(item.get("safety_state", {}), ensure_ascii=False),
                        json.dumps(item.get("input_snapshot", {}), ensure_ascii=False),
                        str(item.get("selection_rule_version", "")),
                        float(item.get("created_at", time.time())),
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
            conn.execute("COMMIT;")
            return inserted
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_pending_eval_candidates(self, limit: int = 20) -> list[dict[str, Any]]:
        """아직 Gemini 판단 기록이 없는 EVAL 역할 후보를 오래된 순으로 조회한다."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT c.*
                FROM eval_candidates c
                LEFT JOIN eval_judgments j ON j.candidate_key = c.candidate_key
                WHERE c.role = 'EVAL' AND j.candidate_key IS NULL
                ORDER BY c.decision_ts ASC, c.candidate_key ASC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_candidate(r) for r in rows]
        finally:
            conn.close()

    def record_judgment(self, judgment: dict[str, Any]) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR REPLACE INTO eval_judgments (
                    candidate_key, attempt_id, model_id, prompt_version, schema_version,
                    status, verdict, reason_codes_json, evidence_values_json,
                    raw_schema_valid, http_status, latency_ms, error_code, judged_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    judgment["candidate_key"],
                    str(judgment.get("attempt_id", "")),
                    str(judgment.get("model_id", "")),
                    str(judgment.get("prompt_version", "")),
                    str(judgment.get("schema_version", "")),
                    str(judgment["status"]),
                    judgment.get("verdict"),
                    json.dumps(judgment.get("reason_codes", []), ensure_ascii=False),
                    json.dumps(judgment.get("evidence_values", {}), ensure_ascii=False),
                    1 if judgment.get("raw_schema_valid") else 0,
                    judgment.get("http_status"),
                    judgment.get("latency_ms"),
                    str(judgment.get("error_code", ""))[:80],
                    float(judgment.get("judged_at", time.time())),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_candidates_for_outcomes(self, *, only_incomplete: bool = True, limit: int = 500) -> list[dict[str, Any]]:
        """사후 성과 계산 대상 후보(EVAL 및 CONTROL)를 조회한다."""
        conn = self._connect()
        try:
            where = "WHERE o.candidate_key IS NULL OR o.outcome_status != 'COMPLETE'" if only_incomplete else ""
            rows = conn.execute(
                f"""
                SELECT c.*
                FROM eval_candidates c
                LEFT JOIN eval_outcomes o ON o.candidate_key = c.candidate_key
                {where}
                ORDER BY c.decision_ts ASC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_candidate(r) for r in rows]
        finally:
            conn.close()

    def record_outcome(self, outcome: dict[str, Any]) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR REPLACE INTO eval_outcomes (
                    candidate_key, outcome_status, entry_bar_5m_utc, entry_open_price,
                    fee_rate_per_side, slippage_rate_per_side,
                    return_1h_gross, return_1h_net, mfe_1h_gross, mae_1h_gross, mfe_1h_net, mae_1h_net,
                    return_4h_gross, return_4h_net, mfe_4h_gross, mae_4h_gross, mfe_4h_net, mae_4h_net,
                    missing_reason, evaluated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outcome["candidate_key"],
                    str(outcome["outcome_status"]),
                    str(outcome.get("entry_bar_5m_utc", "")),
                    outcome.get("entry_open_price"),
                    float(outcome["fee_rate_per_side"]),
                    float(outcome["slippage_rate_per_side"]),
                    outcome.get("return_1h_gross"),
                    outcome.get("return_1h_net"),
                    outcome.get("mfe_1h_gross"),
                    outcome.get("mae_1h_gross"),
                    outcome.get("mfe_1h_net"),
                    outcome.get("mae_1h_net"),
                    outcome.get("return_4h_gross"),
                    outcome.get("return_4h_net"),
                    outcome.get("mfe_4h_gross"),
                    outcome.get("mae_4h_gross"),
                    outcome.get("mfe_4h_net"),
                    outcome.get("mae_4h_net"),
                    str(outcome.get("missing_reason", ""))[:160],
                    float(outcome.get("evaluated_at", time.time())),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def fetch_joined_records(self) -> list[dict[str, Any]]:
        """후보·판단·성과를 조인해 리포트 비교용 레코드를 반환한다."""
        conn = self._connect()
        try:
            rows = conn.execute("""
                SELECT
                    c.*,
                    j.status AS judgment_status,
                    j.verdict AS judgment_verdict,
                    j.model_id AS judgment_model_id,
                    j.reason_codes_json AS judgment_reason_codes_json,
                    j.evidence_values_json AS judgment_evidence_values_json,
                    j.latency_ms AS judgment_latency_ms,
                    j.error_code AS judgment_error_code,
                    o.outcome_status,
                    o.entry_bar_5m_utc,
                    o.entry_open_price,
                    o.fee_rate_per_side,
                    o.slippage_rate_per_side,
                    o.return_1h_gross,
                    o.return_1h_net,
                    o.mfe_1h_gross,
                    o.mae_1h_gross,
                    o.mfe_1h_net,
                    o.mae_1h_net,
                    o.return_4h_gross,
                    o.return_4h_net,
                    o.mfe_4h_gross,
                    o.mae_4h_gross,
                    o.mfe_4h_net,
                    o.mae_4h_net,
                    o.missing_reason
                FROM eval_candidates c
                LEFT JOIN eval_judgments j ON j.candidate_key = c.candidate_key
                LEFT JOIN eval_outcomes o ON o.candidate_key = c.candidate_key
                ORDER BY c.decision_ts DESC
            """).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = self._row_to_candidate(r)
                item["judgment"] = {
                    "status": r["judgment_status"],
                    "verdict": r["judgment_verdict"],
                    "model_id": r["judgment_model_id"],
                    "reason_codes": json.loads(r["judgment_reason_codes_json"] or "[]"),
                    "evidence_values": json.loads(r["judgment_evidence_values_json"] or "{}"),
                    "latency_ms": r["judgment_latency_ms"],
                    "error_code": r["judgment_error_code"],
                } if r["judgment_status"] is not None else None
                item["outcome"] = {
                    "outcome_status": r["outcome_status"],
                    "entry_bar_5m_utc": r["entry_bar_5m_utc"],
                    "entry_open_price": r["entry_open_price"],
                    "fee_rate_per_side": r["fee_rate_per_side"],
                    "slippage_rate_per_side": r["slippage_rate_per_side"],
                    "return_1h_gross": r["return_1h_gross"],
                    "return_1h_net": r["return_1h_net"],
                    "mfe_1h_gross": r["mfe_1h_gross"],
                    "mae_1h_gross": r["mae_1h_gross"],
                    "mfe_1h_net": r["mfe_1h_net"],
                    "mae_1h_net": r["mae_1h_net"],
                    "return_4h_gross": r["return_4h_gross"],
                    "return_4h_net": r["return_4h_net"],
                    "mfe_4h_gross": r["mfe_4h_gross"],
                    "mae_4h_gross": r["mae_4h_gross"],
                    "mfe_4h_net": r["mfe_4h_net"],
                    "mae_4h_net": r["mae_4h_net"],
                    "missing_reason": r["missing_reason"],
                } if r["outcome_status"] is not None else None
                out.append(item)
            return out
        finally:
            conn.close()

    def get_summary_counts(self) -> dict[str, int]:
        conn = self._connect()
        try:
            return {
                "runs": int(conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0]),
                "candidates_total": int(conn.execute("SELECT COUNT(*) FROM eval_candidates").fetchone()[0]),
                "candidates_eval": int(conn.execute("SELECT COUNT(*) FROM eval_candidates WHERE role='EVAL'").fetchone()[0]),
                "candidates_control": int(conn.execute("SELECT COUNT(*) FROM eval_candidates WHERE role='CONTROL'").fetchone()[0]),
                "judgments": int(conn.execute("SELECT COUNT(*) FROM eval_judgments").fetchone()[0]),
                "outcomes_complete": int(conn.execute("SELECT COUNT(*) FROM eval_outcomes WHERE outcome_status='COMPLETE'").fetchone()[0]),
                "outcomes_pending": int(conn.execute("SELECT COUNT(*) FROM eval_outcomes WHERE outcome_status!='COMPLETE'").fetchone()[0]),
            }
        finally:
            conn.close()

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "candidate_key": str(row["candidate_key"]),
            "run_id": str(row["run_id"]),
            "exchange": str(row["exchange"]),
            "group_code": str(row["group_code"]),
            "role": str(row["role"]),
            "matched_to_key": row["matched_to_key"],
            "control_match_status": str(row["control_match_status"] or ""),
            "cycle_id": str(row["cycle_id"] or ""),
            "decision_ts": float(row["decision_ts"]),
            "bar_5m_utc": str(row["bar_5m_utc"]),
            "bar_5m_ts": row["bar_5m_ts"],
            "market": str(row["market"]),
            "candidate_group": str(row["candidate_group"]),
            "btc_regime": str(row["btc_regime"]),
            "strategy_path": str(row["strategy_path"]),
            "local_allow_buy": bool(row["local_allow_buy"]),
            "alpha_score": int(row["alpha_score"]),
            "alpha_band": str(row["alpha_band"]),
            "block_reasons": json.loads(row["block_reasons_json"] or "[]"),
            "near_miss": json.loads(row["near_miss_json"] or "{}"),
            "safety_state": json.loads(row["safety_state_json"] or "{}"),
            "input_snapshot": json.loads(row["input_snapshot_json"] or "{}"),
            "selection_rule_version": str(row["selection_rule_version"]),
            "created_at": float(row["created_at"]),
        }
