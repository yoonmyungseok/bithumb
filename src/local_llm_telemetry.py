"""로컬 Ollama LLM 일일 사용량·지연시간·가용 상태 텔레메트리 (KST 자정 리셋)."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

KST_TZ = timezone(timedelta(hours=9))
DEFAULT_STORAGE_PATH = os.path.join("data", "local_llm_usage_daily.json")

TASK_LABELS_KO: dict[str, str] = {
    "external_briefing": "외부 거시·김프 브리핑",
    "daily_report": "일일 퀀트 리포트",
    "analysis_24h": "24h 종목 분석",
    "trade_review": "매매 사후 복기",
    "analytics_advisor": "전략 분석 AI 진단",
    "general": "기타 추론",
}


def get_kst_today_str() -> str:
    """한국 표준시(KST) 기준 오늘 날짜(YYYY-MM-DD)를 반환한다."""
    return datetime.now(KST_TZ).strftime("%Y-%m-%d")


def _format_kst_time(ts: float) -> str:
    if not ts or ts <= 0:
        return "-"
    return datetime.fromtimestamp(ts, tz=KST_TZ).strftime("%H:%M:%S")


class LocalLLMTelemetry:
    """로컬 Ollama LLM 호출의 일일 누적 통계와 최근 상태를 추적·영속화한다."""

    _lock = threading.Lock()
    _storage_path: str = DEFAULT_STORAGE_PATH
    _configured: bool = False

    _date_kst: str = get_kst_today_str()
    _total_calls: int = 0
    _success_calls: int = 0
    _failed_calls: int = 0
    _total_latency_sec: float = 0.0
    _last_latency_sec: float = 0.0
    _max_latency_sec: float = 0.0
    _prompt_chars_total: int = 0
    _response_chars_total: int = 0
    _last_model: str = ""
    _last_task: str = ""
    _last_event: str = ""
    _last_event_at: float = 0.0
    _by_task: dict[str, dict[str, int]] = {}
    _by_error: dict[str, int] = {}

    @classmethod
    def configure_storage(cls, path: str | None = None, *, reset_memory: bool = False) -> None:
        """저장 경로를 설정하고 필요 시 디스크 상태를 다시 읽는다."""
        with cls._lock:
            cls._storage_path = (path or DEFAULT_STORAGE_PATH).strip() or DEFAULT_STORAGE_PATH
            cls._configured = True
            if reset_memory:
                cls._reset_counters_locked(get_kst_today_str())
            cls._load_from_disk_locked()
            cls._rollover_if_needed_locked()

    @classmethod
    def reset_for_tests(cls, storage_path: str | None = None) -> None:
        """단위 테스트용 인메모리/저장 경로 초기화."""
        with cls._lock:
            cls._storage_path = (storage_path or DEFAULT_STORAGE_PATH).strip() or DEFAULT_STORAGE_PATH
            cls._configured = True
            cls._reset_counters_locked(get_kst_today_str())

    @classmethod
    def _ensure_loaded_locked(cls) -> None:
        if not cls._configured:
            cls._configured = True
            cls._load_from_disk_locked()
        cls._rollover_if_needed_locked()

    @classmethod
    def _reset_counters_locked(cls, date_kst: str) -> None:
        cls._date_kst = date_kst
        cls._total_calls = 0
        cls._success_calls = 0
        cls._failed_calls = 0
        cls._total_latency_sec = 0.0
        cls._last_latency_sec = 0.0
        cls._max_latency_sec = 0.0
        cls._prompt_chars_total = 0
        cls._response_chars_total = 0
        cls._last_model = ""
        cls._last_task = ""
        cls._last_event = ""
        cls._last_event_at = 0.0
        cls._by_task = {}
        cls._by_error = {}

    @classmethod
    def _rollover_if_needed_locked(cls) -> None:
        today = get_kst_today_str()
        if cls._date_kst != today:
            cls._reset_counters_locked(today)
            cls._save_to_disk_locked()

    @classmethod
    def _load_from_disk_locked(cls) -> None:
        path = cls._storage_path
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, dict):
                return
            today = get_kst_today_str()
            if str(raw.get("date_kst") or "") != today:
                return
            cls._date_kst = today
            cls._total_calls = int(raw.get("total_calls", 0) or 0)
            cls._success_calls = int(raw.get("success_calls", 0) or 0)
            cls._failed_calls = int(raw.get("failed_calls", 0) or 0)
            cls._total_latency_sec = float(raw.get("total_latency_sec", 0.0) or 0.0)
            cls._last_latency_sec = float(raw.get("last_latency_sec", 0.0) or 0.0)
            cls._max_latency_sec = float(raw.get("max_latency_sec", 0.0) or 0.0)
            cls._prompt_chars_total = int(raw.get("prompt_chars_total", 0) or 0)
            cls._response_chars_total = int(raw.get("response_chars_total", 0) or 0)
            cls._last_model = str(raw.get("last_model") or "")
            cls._last_task = str(raw.get("last_task") or "")
            cls._last_event = str(raw.get("last_event") or "")
            cls._last_event_at = float(raw.get("last_event_at", 0.0) or 0.0)

            raw_tasks = raw.get("by_task")
            if isinstance(raw_tasks, dict):
                cls._by_task = {
                    str(k): {
                        "calls": int((v or {}).get("calls", 0) or 0),
                        "success": int((v or {}).get("success", 0) or 0),
                        "failed": int((v or {}).get("failed", 0) or 0),
                    }
                    for k, v in raw_tasks.items()
                    if isinstance(v, dict)
                }
            raw_errors = raw.get("by_error")
            if isinstance(raw_errors, dict):
                cls._by_error = {
                    str(k): int(v or 0)
                    for k, v in raw_errors.items()
                    if int(v or 0) > 0
                }
        except Exception:
            # 손상된 파일이나 읽기 경합 시 기본 카운터를 유지한다.
            pass

    @classmethod
    def _save_to_disk_locked(cls) -> None:
        path = cls._storage_path
        if not path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "date_kst": cls._date_kst,
                "total_calls": cls._total_calls,
                "success_calls": cls._success_calls,
                "failed_calls": cls._failed_calls,
                "total_latency_sec": round(cls._total_latency_sec, 3),
                "last_latency_sec": round(cls._last_latency_sec, 3),
                "max_latency_sec": round(cls._max_latency_sec, 3),
                "prompt_chars_total": cls._prompt_chars_total,
                "response_chars_total": cls._response_chars_total,
                "last_model": cls._last_model,
                "last_task": cls._last_task,
                "last_event": cls._last_event,
                "last_event_at": cls._last_event_at,
                "by_task": cls._by_task,
                "by_error": cls._by_error,
            }
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass

    @classmethod
    def record_call(
        cls,
        *,
        model: str,
        success: bool,
        latency_sec: float,
        task: str = "general",
        error_kind: str = "",
        prompt_chars: int = 0,
        response_chars: int = 0,
    ) -> None:
        """로컬 LLM 호출 결과를 일일 통계에 기록한다."""
        norm_task = str(task or "general").strip() or "general"
        norm_err = str(error_kind or "").strip().upper()
        lat = max(0.0, float(latency_sec or 0.0))
        now_ts = time.time()

        with cls._lock:
            cls._ensure_loaded_locked()
            # 다른 프로세스(예: 봇/리포터)가 기록한 당일 통계를 반영하기 위해 디스크 재적재 후 누적하지 않고
            # 현재 프로세스가 단일 대시보드/봇일 때도 일관되도록 파일의 최신값과 비교 동기화한다.
            disk_total = cls._peek_disk_total_calls_locked()
            if disk_total > cls._total_calls:
                cls._load_from_disk_locked()
                cls._rollover_if_needed_locked()

            cls._total_calls += 1
            if success:
                cls._success_calls += 1
            else:
                cls._failed_calls += 1
                err_key = norm_err or "UNKNOWN_ERROR"
                cls._by_error[err_key] = cls._by_error.get(err_key, 0) + 1

            cls._total_latency_sec += lat
            cls._last_latency_sec = round(lat, 3)
            if lat > cls._max_latency_sec:
                cls._max_latency_sec = round(lat, 3)

            cls._prompt_chars_total += max(0, int(prompt_chars or 0))
            cls._response_chars_total += max(0, int(response_chars or 0))

            task_stat = cls._by_task.setdefault(norm_task, {"calls": 0, "success": 0, "failed": 0})
            task_stat["calls"] += 1
            if success:
                task_stat["success"] += 1
            else:
                task_stat["failed"] += 1

            cls._last_model = str(model or "").strip()
            cls._last_task = norm_task
            cls._last_event_at = now_ts
            task_ko = TASK_LABELS_KO.get(norm_task, norm_task)
            if success:
                cls._last_event = f"{task_ko} · 성공 ({lat:.2f}s)"
            else:
                cls._last_event = f"{task_ko} · 실패 ({norm_err or 'ERROR'})"

            cls._save_to_disk_locked()

    @classmethod
    def _peek_disk_total_calls_locked(cls) -> int:
        path = cls._storage_path
        if not path or not os.path.isfile(path):
            return 0
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if isinstance(raw, dict) and str(raw.get("date_kst") or "") == cls._date_kst:
                return int(raw.get("total_calls", 0) or 0)
        except Exception:
            pass
        return 0

    @classmethod
    def get_snapshot(cls, *, refresh_from_disk: bool = True) -> dict[str, Any]:
        """현재 일일 로컬 LLM 텔레메트리 스냅샷을 반환한다."""
        with cls._lock:
            cls._ensure_loaded_locked()
            if refresh_from_disk:
                disk_total = cls._peek_disk_total_calls_locked()
                if disk_total > cls._total_calls:
                    cls._load_from_disk_locked()
                    cls._rollover_if_needed_locked()

            total = cls._total_calls
            success = cls._success_calls
            failed = cls._failed_calls
            success_rate = round((success / total) * 100.0, 1) if total > 0 else 0.0
            avg_latency = round(cls._total_latency_sec / total, 3) if total > 0 else 0.0

            return {
                "date": cls._date_kst,
                "date_kst": cls._date_kst,
                "total_calls": total,
                "success_calls": success,
                "failed_calls": failed,
                "success_rate_pct": success_rate,
                "avg_latency_sec": avg_latency,
                "last_latency_sec": round(cls._last_latency_sec, 3),
                "max_latency_sec": round(cls._max_latency_sec, 3),
                "prompt_chars_total": cls._prompt_chars_total,
                "response_chars_total": cls._response_chars_total,
                "last_model": cls._last_model,
                "last_task": cls._last_task,
                "last_event": cls._last_event or "-",
                "last_event_at": cls._last_event_at,
                "last_event_time_kst": _format_kst_time(cls._last_event_at),
                "by_task": {k: dict(v) for k, v in cls._by_task.items()},
                "by_error": dict(cls._by_error),
            }
