"""Groq API 일일 사용량·토큰·지연시간·오류 텔레메트리 (거래소별 격리 저장)."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

KST_TZ = timezone(timedelta(hours=9))
UTC_TZ = timezone.utc

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TASK_LABELS_KO: dict[str, str] = {
    "market_intelligence": "거시 시장 분석",
    "market_briefing": "시황 브리핑",
    "screener_rank": "후보 종목 랭킹",
    "entry_eval": "신규 진입 평가",
    "holding_eval": "보유 포지션 감시",
    "analysis_24h": "24h 종목 보고서",
    "daily_report": "일일 퀀트 리포트",
    "market_context_report": "시장 환경 리포트",
    "trade_review": "매매 사후 복기",
    "general": "기타 요청",
}

# Groq 콘솔 Chat Completions 기준 일일 한도 (RPD / TPD)
MODEL_QUOTA_LIMITS: dict[str, dict[str, int]] = {
    "openai/gpt-oss-120b": {"rpd": 1000, "tpd": 200000},
    "qwen/qwen3.8-27b": {"rpd": 1000, "tpd": 200000},
    "openai/gpt-oss-20b": {"rpd": 1000, "tpd": 200000},
}
DEFAULT_MODEL_RPD = 1000
DEFAULT_MODEL_TPD = 200000
# 429 사전 차단을 위한 안전선 비율 (평시 95%, 긴급/보유 포지션 보호 98%)
QUOTA_SAFETY_RATIO = 0.95
EMERGENCY_QUOTA_SAFETY_RATIO = 0.98


def _normalize_scope(exchange_scope: str | None) -> str:
    return "upbit"


def get_groq_quota_date_str() -> str:
    """Groq 일일 쿼터 기준 날짜(UTC YYYY-MM-DD)를 반환한다."""
    return datetime.now(UTC_TZ).strftime("%Y-%m-%d")


def get_kst_today_str() -> str:
    """한국 표준시(KST) 기준 오늘 날짜(YYYY-MM-DD)를 반환한다."""
    return datetime.now(KST_TZ).strftime("%Y-%m-%d")


def _format_kst_time(ts: float) -> str:
    if not ts or ts <= 0:
        return "-"
    return datetime.fromtimestamp(ts, tz=KST_TZ).strftime("%H:%M:%S")


def _get_reset_info() -> dict[str, Any]:
    """Groq 일일 쿼터 리셋(UTC 자정 = 09:00 KST)까지 남은 시간을 계산한다."""
    now_utc = datetime.now(UTC_TZ)
    next_reset = (now_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    rem_sec = max(0, int((next_reset - now_utc).total_seconds()))
    rem_h = rem_sec // 3600
    rem_m = (rem_sec % 3600) // 60
    return {
        "reset_time_kst": "09:00 KST",
        "remaining_seconds": rem_sec,
        "remaining_str": f"{rem_h}시간 {rem_m:02d}분 후 리셋",
    }


def _default_storage_path(scope: str) -> str:
    return os.path.join(PROJECT_ROOT, "data", scope, "groq_usage_daily.json")


class _ScopeState:
    """단일 거래소 스코프의 Groq 일일 텔레메트리 인메모리 상태."""

    def __init__(self, scope: str, storage_path: str | None = None) -> None:
        self.scope = scope
        self.storage_path = storage_path or _default_storage_path(scope)
        self.configured = False
        self.reset(get_groq_quota_date_str())

    def reset(self, quota_date: str) -> None:
        self.quota_date = quota_date
        self.date_kst = get_kst_today_str()
        self.total_calls = 0
        self.success_calls = 0
        self.failed_calls = 0
        self.rate_limited = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.total_latency_sec = 0.0
        self.last_latency_sec = 0.0
        self.max_latency_sec = 0.0
        self.last_model = ""
        self.last_task = ""
        self.last_error = ""
        self.last_status_code: int | None = None
        self.last_event = ""
        self.last_event_at = 0.0
        self.models: dict[str, dict[str, int]] = {}
        self.by_task: dict[str, dict[str, int]] = {}
        self.by_error: dict[str, int] = {}


class GroqTelemetry:
    """거래소별 Groq API 호출·토큰·지연시간·오류 통계를 추적·영속화한다."""

    _lock = threading.Lock()
    _states: dict[str, _ScopeState] = {}

    @classmethod
    def _get_state_locked(cls, exchange_scope: str | None) -> _ScopeState:
        scope = _normalize_scope(exchange_scope)
        state = cls._states.get(scope)
        if state is None:
            state = _ScopeState(scope)
            cls._states[scope] = state
        return state

    @classmethod
    def configure_storage(
        cls,
        exchange_scope: str,
        path: str | None = None,
        *,
        reset_memory: bool = False,
    ) -> None:
        """거래소 스코프의 저장 경로를 설정하고 디스크 상태를 적재한다."""
        with cls._lock:
            state = cls._get_state_locked(exchange_scope)
            state.storage_path = (path or _default_storage_path(state.scope)).strip() or _default_storage_path(state.scope)
            state.configured = True
            if reset_memory:
                state.reset(get_groq_quota_date_str())
            cls._load_from_disk_locked(state)
            cls._rollover_if_needed_locked(state)

    @classmethod
    def reset_for_tests(cls, exchange_scope: str = "upbit", storage_path: str | None = None) -> None:
        """단위 테스트용 인메모리 및 저장 경로 초기화."""
        with cls._lock:
            scope = _normalize_scope(exchange_scope)
            state = _ScopeState(scope, storage_path=storage_path)
            state.configured = True
            cls._states[scope] = state

    @classmethod
    def _ensure_loaded_locked(cls, state: _ScopeState) -> None:
        if not state.configured:
            state.configured = True
            cls._load_from_disk_locked(state)
        cls._rollover_if_needed_locked(state)

    @classmethod
    def _rollover_if_needed_locked(cls, state: _ScopeState) -> None:
        today_utc = get_groq_quota_date_str()
        if state.quota_date != today_utc:
            state.reset(today_utc)
            cls._save_to_disk_locked(state)

    @classmethod
    def _peek_disk_total_calls_locked(cls, state: _ScopeState) -> int:
        path = state.storage_path
        if not path or not os.path.isfile(path):
            return 0
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if isinstance(raw, dict) and str(raw.get("quota_date") or "") == state.quota_date:
                return int(raw.get("total_calls", 0) or 0)
        except Exception:
            pass
        return 0

    @classmethod
    def _load_from_disk_locked(cls, state: _ScopeState) -> None:
        path = state.storage_path
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, dict):
                return
            today_utc = get_groq_quota_date_str()
            if str(raw.get("quota_date") or "") != today_utc:
                return

            state.quota_date = today_utc
            state.date_kst = str(raw.get("date_kst") or get_kst_today_str())
            state.total_calls = int(raw.get("total_calls", 0) or 0)
            state.success_calls = int(raw.get("success_calls", 0) or 0)
            state.failed_calls = int(raw.get("failed_calls", 0) or 0)
            state.rate_limited = int(raw.get("rate_limited", 0) or 0)
            state.prompt_tokens = int(raw.get("prompt_tokens", 0) or 0)
            state.completion_tokens = int(raw.get("completion_tokens", 0) or 0)
            state.total_tokens = int(raw.get("total_tokens", 0) or 0)
            state.total_latency_sec = float(raw.get("total_latency_sec", 0.0) or 0.0)
            state.last_latency_sec = float(raw.get("last_latency_sec", 0.0) or 0.0)
            state.max_latency_sec = float(raw.get("max_latency_sec", 0.0) or 0.0)
            state.last_model = str(raw.get("last_model") or "")
            state.last_task = str(raw.get("last_task") or "")
            state.last_error = str(raw.get("last_error") or "")
            raw_status = raw.get("last_status_code")
            state.last_status_code = int(raw_status) if raw_status is not None else None
            state.last_event = str(raw.get("last_event") or "")
            state.last_event_at = float(raw.get("last_event_at", 0.0) or 0.0)

            raw_models = raw.get("models")
            if isinstance(raw_models, dict):
                state.models = {
                    str(m): {
                        "calls": int(v.get("calls", 0) or 0),
                        "success": int(v.get("success", 0) or 0),
                        "errors": int(v.get("errors", 0) or 0),
                        "rate_limited": int(v.get("rate_limited", 0) or 0),
                        "total_tokens": int(v.get("total_tokens", 0) or 0),
                    }
                    for m, v in raw_models.items()
                    if isinstance(v, dict)
                }

            raw_tasks = raw.get("by_task")
            if isinstance(raw_tasks, dict):
                state.by_task = {
                    str(k): {
                        "calls": int(v.get("calls", 0) or 0),
                        "success": int(v.get("success", 0) or 0),
                        "failed": int(v.get("failed", 0) or 0),
                        "total_tokens": int(v.get("total_tokens", 0) or 0),
                    }
                    for k, v in raw_tasks.items()
                    if isinstance(v, dict)
                }

            raw_errors = raw.get("by_error")
            if isinstance(raw_errors, dict):
                state.by_error = {
                    str(k): int(v or 0)
                    for k, v in raw_errors.items()
                    if int(v or 0) > 0
                }
        except Exception:
            pass

    @classmethod
    def _save_to_disk_locked(cls, state: _ScopeState) -> None:
        path = state.storage_path
        if not path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "exchange_scope": state.scope,
                "quota_date": state.quota_date,
                "date_kst": state.date_kst,
                "total_calls": state.total_calls,
                "success_calls": state.success_calls,
                "failed_calls": state.failed_calls,
                "rate_limited": state.rate_limited,
                "prompt_tokens": state.prompt_tokens,
                "completion_tokens": state.completion_tokens,
                "total_tokens": state.total_tokens,
                "total_latency_sec": round(state.total_latency_sec, 3),
                "last_latency_sec": round(state.last_latency_sec, 3),
                "max_latency_sec": round(state.max_latency_sec, 3),
                "last_model": state.last_model,
                "last_task": state.last_task,
                "last_error": state.last_error,
                "last_status_code": state.last_status_code,
                "last_event": state.last_event,
                "last_event_at": state.last_event_at,
                "models": state.models,
                "by_task": state.by_task,
                "by_error": state.by_error,
            }
            tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp_path, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass

    @classmethod
    def record_call(
        cls,
        *,
        exchange_scope: str,
        model: str,
        success: bool,
        latency_sec: float,
        task: str = "general",
        error_kind: str = "",
        status_code: int | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        """Groq API 단일 시도 결과를 거래소별 일일 통계에 기록한다."""
        norm_task = str(task or "general").strip() or "general"
        norm_model = str(model or "unknown").strip() or "unknown"
        norm_err = str(error_kind or "").strip().upper()
        lat = max(0.0, float(latency_sec or 0.0))
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        t_tok = max(0, int(total_tokens or (p_tok + c_tok)))
        now_ts = time.time()

        with cls._lock:
            state = cls._get_state_locked(exchange_scope)
            cls._ensure_loaded_locked(state)

            disk_total = cls._peek_disk_total_calls_locked(state)
            if disk_total > state.total_calls:
                cls._load_from_disk_locked(state)
                cls._rollover_if_needed_locked(state)

            state.date_kst = get_kst_today_str()
            state.total_calls += 1
            is_rate_limited = status_code == 429 or norm_err == "RATE_LIMIT_EXCEEDED"
            if is_rate_limited:
                state.rate_limited += 1

            if success:
                state.success_calls += 1
                state.last_error = ""
            else:
                state.failed_calls += 1
                err_key = norm_err or "UNKNOWN_ERROR"
                state.by_error[err_key] = state.by_error.get(err_key, 0) + 1
                state.last_error = err_key

            state.prompt_tokens += p_tok
            state.completion_tokens += c_tok
            state.total_tokens += t_tok

            state.total_latency_sec += lat
            state.last_latency_sec = round(lat, 3)
            if lat > state.max_latency_sec:
                state.max_latency_sec = round(lat, 3)

            m_stat = state.models.setdefault(
                norm_model,
                {"calls": 0, "success": 0, "errors": 0, "rate_limited": 0, "total_tokens": 0},
            )
            m_stat["calls"] += 1
            if success:
                m_stat["success"] += 1
            else:
                m_stat["errors"] += 1
            if is_rate_limited:
                m_stat["rate_limited"] += 1
            m_stat["total_tokens"] += t_tok

            t_stat = state.by_task.setdefault(
                norm_task,
                {"calls": 0, "success": 0, "failed": 0, "total_tokens": 0},
            )
            t_stat["calls"] += 1
            if success:
                t_stat["success"] += 1
            else:
                t_stat["failed"] += 1
            t_stat["total_tokens"] += t_tok

            state.last_model = norm_model
            state.last_task = norm_task
            state.last_status_code = status_code
            state.last_event_at = now_ts

            task_ko = TASK_LABELS_KO.get(norm_task, norm_task)
            if success:
                state.last_event = f"{task_ko} · 성공 ({lat:.2f}s)"
            else:
                state.last_event = f"{task_ko} · 실패 ({state.last_error or 'ERROR'})"

            cls._save_to_disk_locked(state)

    @classmethod
    def get_model_quota_status(
        cls,
        model: str,
        exchange_scope: str = "upbit",
        *,
        for_emergency: bool = False,
        safety_ratio: float | None = None,
        estimated_tokens: int = 0,
        refresh_from_disk: bool = True,
    ) -> dict[str, Any]:
        """모델별 일일 RPD/TPD 안전선 도달 여부를 반환해 429 발생 전에 사전 차단한다."""
        norm_model = str(model or "").strip()
        ratio = (
            float(safety_ratio)
            if safety_ratio is not None
            else (EMERGENCY_QUOTA_SAFETY_RATIO if for_emergency else QUOTA_SAFETY_RATIO)
        )
        ratio = min(1.0, max(0.05, ratio))
        est_tok = max(0, int(estimated_tokens or 0))

        with cls._lock:
            state = cls._get_state_locked(exchange_scope)
            cls._ensure_loaded_locked(state)
            if refresh_from_disk:
                disk_total = cls._peek_disk_total_calls_locked(state)
                if disk_total > state.total_calls:
                    cls._load_from_disk_locked(state)
                    cls._rollover_if_needed_locked(state)

            limits = MODEL_QUOTA_LIMITS.get(
                norm_model,
                {"rpd": DEFAULT_MODEL_RPD, "tpd": DEFAULT_MODEL_TPD},
            )
            rpd_limit = max(0, int(limits.get("rpd", DEFAULT_MODEL_RPD)))
            tpd_limit = max(0, int(limits.get("tpd", DEFAULT_MODEL_TPD)))
            m_stat = state.models.get(norm_model, {})
            rpd_used = max(0, int(m_stat.get("success", 0) or 0))
            tpd_used = max(0, int(m_stat.get("total_tokens", 0) or 0))

            rpd_threshold = int(rpd_limit * ratio) if rpd_limit > 0 else 0
            tpd_threshold = int(tpd_limit * ratio) if tpd_limit > 0 else 0

            allowed = True
            reason = ""
            if rpd_threshold > 0 and rpd_used >= rpd_threshold:
                allowed = False
                reason = "RPD_LIMIT_REACHED"
            elif tpd_threshold > 0 and (tpd_used + est_tok) >= tpd_threshold:
                allowed = False
                reason = "TPD_LIMIT_REACHED"

            return {
                "allowed": allowed,
                "reason": reason,
                "model": norm_model,
                "rpd_used": rpd_used,
                "rpd_limit": rpd_limit,
                "rpd_threshold": rpd_threshold,
                "tpd_used": tpd_used,
                "tpd_limit": tpd_limit,
                "tpd_threshold": tpd_threshold,
            }

    @classmethod
    def can_call_model(
        cls,
        model: str,
        exchange_scope: str = "upbit",
        *,
        for_emergency: bool = False,
        estimated_tokens: int = 0,
    ) -> bool:
        """지정한 Groq 모델이 일일 RPD/TPD 안전선 이내인지 확인한다."""
        status = cls.get_model_quota_status(
            model,
            exchange_scope=exchange_scope,
            for_emergency=for_emergency,
            estimated_tokens=estimated_tokens,
        )
        return bool(status["allowed"])

    @classmethod
    def snapshot(cls, exchange_scope: str = "upbit", *, refresh_from_disk: bool = True) -> dict[str, Any]:
        """지정한 거래소 스코프의 현재 Groq 텔레메트리 스냅샷을 반환한다."""
        with cls._lock:
            state = cls._get_state_locked(exchange_scope)
            cls._ensure_loaded_locked(state)
            if refresh_from_disk:
                disk_total = cls._peek_disk_total_calls_locked(state)
                if disk_total > state.total_calls:
                    cls._load_from_disk_locked(state)
                    cls._rollover_if_needed_locked(state)

            total = state.total_calls
            success = state.success_calls
            failed = state.failed_calls
            success_rate = round((success / total) * 100.0, 1) if total > 0 else 0.0
            avg_latency = round(state.total_latency_sec / total, 3) if total > 0 else 0.0

            env_key_name = "UPBIT_GROQ_API_KEY"
            configured = bool(os.getenv(env_key_name, "").strip())

            models_snapshot: dict[str, dict[str, Any]] = {}
            for model_id, m_stat in state.models.items():
                limits = MODEL_QUOTA_LIMITS.get(
                    model_id,
                    {"rpd": DEFAULT_MODEL_RPD, "tpd": DEFAULT_MODEL_TPD},
                )
                rpd_limit = limits["rpd"]
                tpd_limit = limits["tpd"]
                m_success = int(m_stat.get("success", 0) or 0)
                m_tokens = int(m_stat.get("total_tokens", 0) or 0)
                models_snapshot[model_id] = {
                    "calls": int(m_stat.get("calls", 0) or 0),
                    "success": m_success,
                    "errors": int(m_stat.get("errors", 0) or 0),
                    "rate_limited": int(m_stat.get("rate_limited", 0) or 0),
                    "total_tokens": m_tokens,
                    "quota_limit_rpd": rpd_limit,
                    "quota_limit_tpd": tpd_limit,
                    "rpd_used_pct": round((m_success / max(1, rpd_limit)) * 100.0, 1),
                    "tpd_used_pct": round((m_tokens / max(1, tpd_limit)) * 100.0, 1),
                }

            return {
                "exchange_scope": state.scope,
                "configured": configured,
                "quota_date": state.quota_date,
                "date": state.date_kst,
                "date_kst": state.date_kst,
                "total_calls": total,
                "success_calls": success,
                "failed_calls": failed,
                "rate_limited": state.rate_limited,
                "success_rate_pct": success_rate,
                "prompt_tokens": state.prompt_tokens,
                "completion_tokens": state.completion_tokens,
                "total_tokens": state.total_tokens,
                "quota_limit_rpd": DEFAULT_MODEL_RPD,
                "quota_limit_tpd": DEFAULT_MODEL_TPD,
                "rpd_used_pct": round((success / DEFAULT_MODEL_RPD) * 100.0, 1),
                "tpd_used_pct": round((state.total_tokens / DEFAULT_MODEL_TPD) * 100.0, 1),
                "avg_latency_sec": avg_latency,
                "last_latency_sec": round(state.last_latency_sec, 3),
                "max_latency_sec": round(state.max_latency_sec, 3),
                "last_model": state.last_model,
                "last_task": state.last_task,
                "last_error": state.last_error,
                "last_status_code": state.last_status_code,
                "last_event": state.last_event or "-",
                "last_event_at": state.last_event_at,
                "last_event_time_kst": _format_kst_time(state.last_event_at),
                "reset_info": _get_reset_info(),
                "models": models_snapshot,
                "by_task": {k: dict(v) for k, v in state.by_task.items()},
                "by_error": dict(state.by_error),
            }
