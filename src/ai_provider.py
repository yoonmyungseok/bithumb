"""업비트 AI 통신을 분석 로직에서 분리하는 Provider 경계입니다."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Protocol
from zoneinfo import ZoneInfo

import requests

from gemini_telemetry import (
    GeminiTelemetry,
    quota_bucket_for_model,
    quota_limit_for_bucket,
)

logger = logging.getLogger(__name__)
ENTRY_RECOVERY_CONTEXT = "entry_recovery"

# 신규 BUY 전역 게이트(entry_safety)와 분리하는 Gemini 컨텍스트 — 로컬 퀀트·캐시 폴백이 있는 보조 분석
ENTRY_SAFETY_AUXILIARY_CONTEXTS = frozenset({"macro_regime", "market_briefing", "screener_rank"})


def _is_auxiliary_entry_safety_context(context: str) -> bool:
    """거시·브리핑·스크리너 랭킹 실패는 종목별 trading 분석 fail-closed와 분리한다."""
    ctx = str(context or "").strip().lower()
    if ctx in ENTRY_SAFETY_AUXILIARY_CONTEXTS:
        return True
    return "briefing" in ctx


@dataclass(frozen=True)
class ProviderResult:
    """키·원문 응답을 보관하지 않는 Provider 호출 결과입니다."""

    value: dict[str, Any] | list[Any] | str | None
    model: str
    error_kind: str = ""
    # 오류를 안전 상태와 연결하기 위한 HTTP 상태이며 응답 본문은 보관하지 않는다.
    status_code: int | None = None
    # 외부 응답의 코드/타입만 허용하며 메시지 원문은 저장하지 않는다.
    error_code: str = ""


class AIProvider(Protocol):
    """분석기가 의존하는 최소 AI 호출 계약입니다."""

    name: str
    exchange: str
    is_entry_fail_closed: bool

    def models_for(self, purpose: str, for_emergency_exit: bool = False) -> list[str]: ...

    def complete_json(
        self, prompt: str, models: list[str], schema: dict[str, Any], *, context: str, timeout: float, max_tokens: int,
        schema_name: str = "upbit_trading_result", strict: bool = True,
    ) -> ProviderResult: ...

    def complete_text(
        self, prompt: str, models: list[str], *, context: str, timeout: float, max_tokens: int
    ) -> ProviderResult: ...


class AIProviderTelemetry:
    """Provider·모델·거래소별 호출량과 Provider가 반환한 쿼터 리셋 시각을 영속화합니다."""

    _lock = threading.RLock()
    _stats: dict[tuple[str, str, str], dict[str, Any]] = {}
    # 마지막 디스크 동기화 기준값으로, 다른 프로세스의 호출을 중복 합산하지 않는다.
    _persisted_stats: dict[tuple[str, str, str], dict[str, Any]] = {}
    _storage_path = ""
    _configured = False
    _current_date = ""
    _reset_at = 0.0
    _reset_remaining_raw = ""
    _reset_header_at = 0.0
    _force_new_window = False
    # 업비트 FAST 분석 실패는 모든 신규 진입 경로를 닫아야 하므로 호출량과 별도로 영속한다.
    _entry_safety: dict[str, dict[str, Any]] = {}
    # 원인 API 실패와 종목별 파생 BUY 차단·모델 폴백을 분리 집계한다.
    _observability: dict[str, dict[str, Any]] = {}
    _last_root_incident_signature: dict[str, str] = {}

    @classmethod
    def _today_kst(cls) -> str:
        """대시보드 기록 날짜 표기는 운영 기준인 한국 시간을 사용한다."""
        return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")

    @staticmethod
    def _empty_observability() -> dict[str, Any]:
        return {
            "root_api_failures": 0,
            "derived_buy_blocks": 0,
            "model_fallbacks": 0,
            "cache_hits": 0,
            "last_root_failure": {},
            "last_event_kst": "",
        }

    @classmethod
    def _obs_locked(cls, exchange: str) -> dict[str, Any]:
        ex = str(exchange or "").strip().lower() or "upbit"
        state = cls._observability.get(ex)
        if not isinstance(state, dict):
            state = cls._empty_observability()
            cls._observability[ex] = state
        return state

    @classmethod
    def _check_kst_daily_rollover_locked(cls) -> None:
        """KST 거래일이 바뀌면 저장 date와 이벤트 집계가 어긋나지 않도록 운영 일자를 맞춘다."""
        today = cls._today_kst()
        if not cls._current_date:
            cls._current_date = today
            return
        if today == cls._current_date:
            return
        # Provider 쿼터 창이 살아 있으면 Google PT 기준 누적은 유지하고 표시용 KST 일자만 갱신한다.
        if cls._reset_at > time.time():
            cls._current_date = today
            return
        cls._current_date = today
        cls._stats = {}
        cls._persisted_stats = {}
        cls._observability = {}
        cls._last_root_incident_signature = {}
        cls._force_new_window = True
        cls._save_state_locked()

    @classmethod
    def configure(cls, data_dir: str | None = None, storage_filename: str = "gemini_entry_safety.json") -> None:
        """업비트 전용 데이터 경로를 바인딩하고 Provider 사용량·안전 상태를 복원한다."""
        with cls._lock:
            if data_dir:
                cls._storage_path = os.path.join(data_dir, storage_filename)
            else:
                project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
                cls._storage_path = os.path.join(project_root, "data", "upbit", storage_filename)
            cls._configured = True
            cls._current_date = cls._today_kst()
            cls._reset_at = 0.0
            cls._reset_remaining_raw = ""
            cls._reset_header_at = 0.0
            cls._force_new_window = False
            cls._entry_safety = {}
            cls._observability = {}
            cls._last_root_incident_signature = {}
            # 재시작 복원과 테스트 격리에서 이전 메모리 값을 섞지 않는다.
            cls._stats = {}
            cls._persisted_stats = {}
            cls._load_state_locked()
            cls._persisted_stats = {
                key: dict(value) for key, value in cls._stats.items()
            }

    @staticmethod
    def _normalize_entry_safety(value: Any) -> dict[str, Any]:
        """대시보드와 주문 게이트에 노출할 안전한 오류 메타데이터만 복원한다."""
        source = value if isinstance(value, dict) else {}
        return {
            "entry_blocked": bool(source.get("entry_blocked", False)),
            "status": str(source.get("status", "NORMAL"))[:32] or "NORMAL",
            "reason": str(source.get("reason", ""))[:120],
            "context": str(source.get("context", ""))[:80],
            "model": str(source.get("model", ""))[:120],
            "http_status": source.get("http_status") if isinstance(source.get("http_status"), int) else None,
            "error_code": str(source.get("error_code", ""))[:80],
            "updated_at": max(0.0, float(source.get("updated_at", 0.0) or 0.0)),
        }

    @classmethod
    def _ensure_configured_locked(cls) -> None:
        """직접 호출 경로도 기본 업비트 저장소를 사용하도록 보장한다."""
        if not cls._configured:
            cls.configure()

    @classmethod
    def _load_state_locked(cls) -> None:
        """Provider가 알려 준 쿼터 창 또는 Gemini PT 자정 기준 기록을 복원한다."""
        if not cls._storage_path or not os.path.exists(cls._storage_path):
            return
        try:
            with open(cls._storage_path, "r", encoding="utf-8") as file:
                payload = json.load(file)
            restored: dict[tuple[str, str, str], dict[str, Any]] = {}
            for item in payload.get("stats", []):
                if not isinstance(item, dict):
                    continue
                provider = str(item.get("provider", "")).strip()
                exchange = str(item.get("exchange", "")).strip()
                model = str(item.get("model", "")).strip()
                if not provider or not exchange or not model:
                    continue
                restored[(provider, exchange, model)] = {
                    "calls": max(0, int(item.get("calls", 0))),
                    "success": max(0, int(item.get("success", 0))),
                    "rate_limited": max(0, int(item.get("rate_limited", 0))),
                    "errors": max(0, int(item.get("errors", 0))),
                    "cache_hits": max(0, int(item.get("cache_hits", 0))),
                    "latency_total_ms": max(0.0, float(item.get("latency_total_ms", 0.0))),
                    "last_event": str(item.get("last_event", ""))[:200],
                    "last_event_at": max(0.0, float(item.get("last_event_at", 0.0))),
                }
            cls._stats = restored
            entry_safety = payload.get("entry_safety", {})
            if isinstance(entry_safety, dict):
                cls._entry_safety = {
                    str(exchange): cls._normalize_entry_safety(state)
                    for exchange, state in entry_safety.items()
                    if str(exchange).strip()
                }
            # 이전 버전이 남긴 최신 4xx/5xx도 재시작 직후 신규 BUY를 열지 않도록 보수적으로 승격한다.
            if "upbit" not in cls._entry_safety:
                latest = max(restored.values(), key=lambda item: float(item.get("last_event_at", 0.0)), default={})
                last_event = str(latest.get("last_event", ""))
                matched = re.search(r"HTTP (4\d\d|5\d\d)", last_event)
                if matched:
                    cls._entry_safety["upbit"] = cls._normalize_entry_safety({
                        "entry_blocked": True, "status": "BLOCKED", "reason": f"legacy_http_{matched.group(1)}",
                        "context": last_event.split(" HTTP ", 1)[0], "http_status": int(matched.group(1)),
                        "updated_at": float(latest.get("last_event_at", 0.0)),
                    })
            cls._reset_at = max(0.0, float(payload.get("reset_at", 0.0)))
            cls._reset_remaining_raw = str(payload.get("reset_remaining_raw", ""))[:64]
            cls._reset_header_at = max(0.0, float(payload.get("reset_header_at", 0.0)))
            stored_date = str(payload.get("date", "") or "")
            today_kst = cls._today_kst()
            if stored_date and stored_date != today_kst and cls._reset_at <= time.time():
                cls._current_date = today_kst
                cls._stats = {}
                cls._persisted_stats = {}
            else:
                cls._current_date = stored_date or today_kst
            obs = payload.get("observability", {})
            if isinstance(obs, dict):
                cls._observability = {
                    str(ex): cls._empty_observability() | dict(val)
                    for ex, val in obs.items()
                    if isinstance(val, dict) and str(ex).strip()
                }
            cls._check_header_reset_locked()
            cls._check_kst_daily_rollover_locked()
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            # 계측 파일 손상은 주문 흐름에 영향을 주지 않고 빈 관측값으로 안전하게 시작한다.
            cls._stats = {}

    @classmethod
    def _save_state_locked(cls, *, recovery_check: tuple[str, float] | None = None) -> bool:
        """프로세스 간 누적값을 병합해 재시작·동시 실행에도 호출량을 보존한다."""
        if not cls._storage_path:
            return False
        try:
            os.makedirs(os.path.dirname(cls._storage_path), exist_ok=True)
            with cls._storage_file_lock_locked():
                disk_stats, disk_payload = (
                    ({}, {}) if cls._force_new_window and recovery_check is None else cls._read_disk_stats_locked()
                )
                merged = cls._merge_new_stats_locked({} if cls._force_new_window else disk_stats)
                disk_entry_safety = disk_payload.get("entry_safety", {}) if isinstance(disk_payload, dict) else {}
                merged_entry_safety = {
                    str(exchange): cls._normalize_entry_safety(state)
                    for exchange, state in disk_entry_safety.items()
                    if str(exchange).strip()
                }
                if recovery_check is not None:
                    exchange, expected_timestamp = recovery_check
                    current = merged_entry_safety.get(exchange, {})
                    if not current.get("entry_blocked") or current.get("updated_at") != expected_timestamp:
                        return False
                for exchange, state in cls._entry_safety.items():
                    current = merged_entry_safety.get(exchange, {})
                    if float(state.get("updated_at", 0.0)) >= float(current.get("updated_at", 0.0)):
                        merged_entry_safety[exchange] = cls._normalize_entry_safety(state)
                reset_header_at = max(cls._reset_header_at, float(disk_payload.get("reset_header_at", 0.0) or 0.0))
                if reset_header_at == cls._reset_header_at:
                    reset_at = cls._reset_at
                    reset_raw = cls._reset_remaining_raw
                else:
                    reset_at = max(0.0, float(disk_payload.get("reset_at", 0.0) or 0.0))
                    reset_raw = str(disk_payload.get("reset_remaining_raw", ""))[:64]
                stats = [
                    {
                        "provider": provider, "exchange": exchange, "model": model,
                        "calls": stat["calls"], "success": stat["success"],
                        "rate_limited": stat["rate_limited"], "errors": stat["errors"],
                        "cache_hits": stat.get("cache_hits", 0),
                        "latency_total_ms": stat["latency_total_ms"],
                        "last_event": stat["last_event"], "last_event_at": stat["last_event_at"],
                    }
                    for (provider, exchange, model), stat in merged.items()
                ]
                temporary_path = f"{cls._storage_path}.tmp"
                with open(temporary_path, "w", encoding="utf-8") as file:
                    json.dump({
                        "date": cls._today_kst(),
                        "reset_at": reset_at,
                        "reset_remaining_raw": reset_raw,
                        "reset_header_at": reset_header_at,
                        "entry_safety": merged_entry_safety,
                        "observability": {
                            ex: dict(val) for ex, val in cls._observability.items()
                        },
                        "stats": stats,
                    }, file, ensure_ascii=False, indent=2)
                os.replace(temporary_path, cls._storage_path)
                cls._stats = merged
                cls._persisted_stats = {key: dict(value) for key, value in merged.items()}
                cls._reset_at = reset_at
                cls._reset_remaining_raw = reset_raw
                cls._reset_header_at = reset_header_at
                cls._entry_safety = merged_entry_safety
                cls._force_new_window = False
                return True
        except OSError:
            # 사용량 관측 저장 실패는 AI 호출이나 거래 주문을 막지 않는다.
            logger.debug("AI Provider 텔레메트리 저장 실패: %s", cls._storage_path, exc_info=True)
            return False

    @classmethod
    @contextmanager
    def _storage_file_lock_locked(cls):
        """Windows와 POSIX에서 계측 파일의 읽기·병합·교체 구간을 하나로 잠근다."""
        lock_path = f"{cls._storage_path}.lock"
        with open(lock_path, "a+b") as lock_file:
            if os.name == "nt":
                import msvcrt
                if lock_file.tell() == 0:
                    lock_file.write(b"0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @classmethod
    def _read_disk_stats_locked(cls) -> tuple[dict[tuple[str, str, str], dict[str, Any]], dict[str, Any]]:
        """잠금 안에서 최신 파일을 읽어 다른 프로세스의 직전 저장값을 기준으로 삼는다."""
        try:
            with open(cls._storage_path, "r", encoding="utf-8") as file:
                payload = json.load(file)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return {}, {}
        stats: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in payload.get("stats", []):
            if not isinstance(item, dict):
                continue
            key = tuple(str(item.get(name, "")).strip() for name in ("provider", "exchange", "model"))
            if not all(key):
                continue
            stats[key] = {
                "calls": max(0, int(item.get("calls", 0))), "success": max(0, int(item.get("success", 0))),
                "rate_limited": max(0, int(item.get("rate_limited", 0))), "errors": max(0, int(item.get("errors", 0))),
                "cache_hits": max(0, int(item.get("cache_hits", 0))),
                "latency_total_ms": max(0.0, float(item.get("latency_total_ms", 0.0))),
                "last_event": str(item.get("last_event", ""))[:200],
                "last_event_at": max(0.0, float(item.get("last_event_at", 0.0))),
            }
        return stats, payload

    @classmethod
    def _merge_new_stats_locked(cls, disk_stats: dict[tuple[str, str, str], dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
        """현재 프로세스가 마지막 동기화 뒤 추가한 값만 최신 디스크 통계에 더한다."""
        merged = {key: dict(value) for key, value in disk_stats.items()}
        numeric_fields = ("calls", "success", "rate_limited", "errors", "cache_hits", "latency_total_ms")
        for key, stat in cls._stats.items():
            current = merged.setdefault(key, {"calls": 0, "success": 0, "rate_limited": 0, "errors": 0, "cache_hits": 0, "latency_total_ms": 0.0, "last_event": "", "last_event_at": 0.0})
            baseline = cls._persisted_stats.get(key, {})
            for field in numeric_fields:
                delta = float(stat.get(field, 0.0)) - float(baseline.get(field, 0.0))
                current[field] += max(0.0, delta)
            if float(stat.get("last_event_at", 0.0)) >= float(current.get("last_event_at", 0.0)):
                current["last_event"] = str(stat.get("last_event", ""))[:200]
                current["last_event_at"] = max(0.0, float(stat.get("last_event_at", 0.0)))
            for field in ("calls", "success", "rate_limited", "errors", "cache_hits"):
                current[field] = int(round(current[field]))
        return merged

    @classmethod
    def _check_header_reset_locked(cls) -> None:
        """Provider 쿼터 창 또는 Gemini PT 자정이 지난 경우 누적 관측값을 초기화한다."""
        if cls._reset_at > 0.0 and time.time() >= cls._reset_at:
            cls._current_date = cls._today_kst()
            cls._stats = {}
            cls._reset_at = 0.0
            cls._reset_remaining_raw = ""
            cls._reset_header_at = 0.0
            # 새 쿼터 창에서는 이전 창의 디스크 통계를 다시 합산하지 않는다.
            cls._persisted_stats = {}
            cls._force_new_window = True
            cls._save_state_locked()

    @staticmethod
    def _parse_reset_seconds(value: str) -> float | None:
        """API 헤더의 `1h2m3.45s` 형식을 초 단위로 보수적으로 변환한다."""
        text = (value or "").strip().lower()
        if not text:
            return None
        matches = re.findall(r"(\d+(?:\.\d+)?)([dhms])", text)
        if not matches or "".join(f"{amount}{unit}" for amount, unit in matches) != text:
            return None
        multipliers = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
        return sum(float(amount) * multipliers[unit] for amount, unit in matches)

    @classmethod
    def reset(cls, persist: bool = False) -> None:
        """단위 테스트 전용 초기화이며 운영 호출 경로에서는 사용하지 않는다."""
        with cls._lock:
            cls._ensure_configured_locked()
            cls._stats = {}
            cls._entry_safety = {}
            if persist:
                # 테스트 전용 영구 초기화는 이전 창의 통계를 다시 병합하지 않아야 한다.
                cls._persisted_stats = {}
                cls._force_new_window = True
                cls._save_state_locked()

    @classmethod
    def record(
        cls, provider: str, exchange: str, model: str, context: str, status_code: int | None,
        latency_ms: float, error_kind: str = "", reset_requests: str = "",
    ) -> None:
        """응답 본문이나 인증 정보 없이 호출 결과만 계측합니다."""
        key = (provider, exchange, model)
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_kst_daily_rollover_locked()
            cls._check_header_reset_locked()
            stat = cls._stats.setdefault(key, {
                "calls": 0, "success": 0, "rate_limited": 0, "errors": 0,
                "cache_hits": 0,
                "latency_total_ms": 0.0, "last_event": "", "last_event_at": 0.0,
            })
            stat["calls"] += 1
            stat["latency_total_ms"] += max(0.0, latency_ms)
            if status_code == 200:
                stat["success"] += 1
            elif status_code == 429:
                stat["rate_limited"] += 1
            else:
                stat["errors"] += 1
            status_label = str(status_code) if status_code is not None else (error_kind or "error")
            stat["last_event"] = f"{context} {model} HTTP {status_label}"
            stat["last_event_at"] = time.time()
            reset_seconds = cls._parse_reset_seconds(reset_requests)
            if reset_seconds is not None:
                # 서버가 반환한 잔여 시간에서 계산하므로 KST/UTC 추정 리셋을 사용하지 않는다.
                cls._reset_at = time.time() + reset_seconds
                cls._reset_remaining_raw = reset_requests[:64]
                cls._reset_header_at = time.time()
            elif provider == "gemini" and exchange == "upbit":
                # Gemini 무료 쿼터는 PT 날짜를 기준으로 관리하므로, 응답 헤더 추측 없이 다음 PT 자정을 표시한다.
                now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
                next_pt = now_pt.replace(hour=0, minute=0, second=0, microsecond=0)
                if next_pt <= now_pt:
                    from datetime import timedelta
                    next_pt += timedelta(days=1)
                cls._reset_at = next_pt.timestamp()
                cls._reset_remaining_raw = "PT_MIDNIGHT"
                cls._reset_header_at = time.time()
            cls._save_state_locked()

    @classmethod
    def record_cache_hit(cls, provider: str, exchange: str, model: str, context: str) -> None:
        """외부 호출 없이 재사용한 모델 목록 캐시도 거래소별로 분리 계측한다."""
        key = (provider, exchange, model)
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_kst_daily_rollover_locked()
            stat = cls._stats.setdefault(key, {"calls": 0, "success": 0, "rate_limited": 0, "errors": 0,
                                               "cache_hits": 0, "latency_total_ms": 0.0, "last_event": "", "last_event_at": 0.0})
            stat["cache_hits"] += 1
            obs = cls._obs_locked(exchange)
            obs["cache_hits"] = int(obs.get("cache_hits", 0)) + 1
            stat["last_event"] = f"{context} {model} CACHE"
            stat["last_event_at"] = time.time()
            cls._save_state_locked()

    @classmethod
    def record_root_api_failure(
        cls,
        exchange: str,
        *,
        reason: str,
        context: str = "",
        model: str = "",
        status_code: int | None = None,
        error_code: str = "",
    ) -> None:
        """Gemini HTTP/스키마 등 원인 API 실패 1건을 집계·단일 WARNING 로그로 남긴다."""
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_kst_daily_rollover_locked()
            ex = str(exchange or "").strip().lower() or "upbit"
            obs = cls._obs_locked(ex)
            obs["root_api_failures"] = int(obs.get("root_api_failures", 0)) + 1
            now_ts = time.time()
            obs["last_root_failure"] = {
                "reason": str(reason)[:120],
                "context": str(context)[:80],
                "model": str(model)[:120],
                "http_status": status_code,
                "error_code": str(error_code)[:80],
                "at": now_ts,
                "at_kst": datetime.fromtimestamp(now_ts, ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S"),
            }
            obs["last_event_kst"] = obs["last_root_failure"]["at_kst"]
            signature = f"{reason}|{context}|{model}|{status_code}|{error_code}"
            if cls._last_root_incident_signature.get(ex) != signature:
                cls._last_root_incident_signature[ex] = signature
                label = "업비트" if ex == "upbit" else ex
                logger.warning(
                    "[Gemini 원인 API 장애] 거래소=%s reason=%s context=%s model=%s http=%s code=%s",
                    label,
                    reason or "unknown",
                    context or "-",
                    model or "-",
                    status_code if status_code is not None else "-",
                    error_code or "-",
                )
            cls._save_state_locked()

    @classmethod
    def record_derived_buy_block(cls, exchange: str) -> None:
        """종목별 파생 BUY 차단 1건(로그 없이 카운터만 증가)."""
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_kst_daily_rollover_locked()
            ex = str(exchange or "").strip().lower() or "upbit"
            obs = cls._obs_locked(ex)
            obs["derived_buy_blocks"] = int(obs.get("derived_buy_blocks", 0)) + 1
            cls._save_state_locked()

    @classmethod
    def record_model_fallback(
        cls, exchange: str, from_model: str, to_model: str, context: str = "",
    ) -> None:
        """차순위 모델로 성공한 폴백 결과를 거래소별로 기록한다."""
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_kst_daily_rollover_locked()
            ex = str(exchange or "").strip().lower() or "upbit"
            obs = cls._obs_locked(ex)
            obs["model_fallbacks"] = int(obs.get("model_fallbacks", 0)) + 1
            now_ts = time.time()
            obs["last_fallback"] = {
                "from_model": str(from_model)[:120],
                "to_model": str(to_model)[:120],
                "context": str(context)[:80],
                "at_kst": datetime.fromtimestamp(now_ts, ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S"),
            }
            cls._save_state_locked()

    @classmethod
    def _effective_entry_safety_state(cls, state: dict[str, Any]) -> dict[str, Any]:
        """디스크에 남은 레거시 screener_rank 차단은 로컬 폴백 정책에 맞게 해제 상태로 노출한다."""
        normalized = cls._normalize_entry_safety(state)
        if normalized.get("entry_blocked") and str(normalized.get("context", "")).strip().lower() == "screener_rank":
            cleared = dict(normalized)
            cleared.update({"entry_blocked": False, "status": "NORMAL", "reason": ""})
            return cleared
        return normalized

    @classmethod
    def _reconcile_legacy_screener_entry_block_locked(cls, exchange: str) -> None:
        """screener_rank만으로 닫힌 entry_safety를 영속 저장소에서 정리한다."""
        state = cls._entry_safety.get(exchange, {})
        effective = cls._effective_entry_safety_state(state)
        if state.get("entry_blocked") and not effective.get("entry_blocked"):
            cls._entry_safety[exchange] = effective
            cls._save_state_locked()

    @classmethod
    def record_entry_safety(
        cls, exchange: str, *, blocked: bool, reason: str = "", context: str = "",
        model: str = "", status_code: int | None = None, error_code: str = "",
        expected_block_updated_at: float | None = None,
    ) -> bool:
        """FAST 분석 결과를 신규 BUY 공통 차단 상태로 원자 저장한다."""
        if blocked and _is_auxiliary_entry_safety_context(context):
            return False
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_kst_daily_rollover_locked()
            previous = cls._entry_safety.get(exchange, {})
            # 복구 요청이 진행되는 동안 새로 기록된 매수 차단은 이전 점검 결과로 해제할 수 없다.
            if expected_block_updated_at is not None and (
                not previous.get("entry_blocked") or previous.get("updated_at") != expected_block_updated_at
            ):
                return False
            cls._entry_safety[exchange] = cls._normalize_entry_safety({
                "entry_blocked": blocked,
                "status": "BLOCKED" if blocked else "NORMAL",
                "reason": reason if blocked else "",
                "context": context,
                "model": model,
                "http_status": status_code,
                "error_code": error_code,
                "updated_at": time.time(),
            })
            if blocked and (
                not previous.get("entry_blocked")
                or str(previous.get("reason")) != str(reason)
            ):
                cls.record_root_api_failure(
                    exchange,
                    reason=reason or "provider_failure",
                    context=context,
                    model=model,
                    status_code=status_code,
                    error_code=error_code,
                )
            if expected_block_updated_at is None:
                cls._save_state_locked()
                return True
            if cls._save_state_locked(recovery_check=(exchange, expected_block_updated_at)):
                return True
            # 디스크 차단이 변경됐거나 저장에 실패하면 메모리에서도 차단을 유지한다.
            cls._entry_safety[exchange] = previous
            return False

    @classmethod
    def get_entry_safety_state(cls, exchange: str) -> dict[str, Any]:
        """복구 점검에 필요한 현재 Gemini 차단 상태만 읽는다."""
        with cls._lock:
            cls._ensure_configured_locked()
            return cls._effective_entry_safety_state(cls._entry_safety.get(exchange, {}))

    @classmethod
    def get_entry_block_reason(cls, exchange: str, max_age_sec: float | None = None) -> str:
        """기존 포지션에는 영향 없이 모든 신규 BUY 경로가 공통으로 읽는 차단 사유다."""
        with cls._lock:
            cls._ensure_configured_locked()
            cls._reconcile_legacy_screener_entry_block_locked(exchange)
            state = cls._effective_entry_safety_state(cls._entry_safety.get(exchange, {}))
            if not state.get("entry_blocked"):
                return ""
            if max_age_sec is not None and max_age_sec > 0:
                blocked_at = float(state.get("updated_at", 0.0) or state.get("timestamp", 0.0) or 0.0)
                if (time.time() - blocked_at) >= max_age_sec:
                    cls._entry_safety[exchange] = cls._normalize_entry_safety({
                        **state,
                        "entry_blocked": False,
                        "status": "NORMAL",
                        "reason": "",
                        "updated_at": time.time(),
                    })
                    cls._save_state_locked()
                    return ""
            reason = str(state.get("reason", "provider_failure"))
            context = str(state.get("context", ""))
            exchange_label = "업비트" if str(exchange).lower() == "upbit" else str(exchange)
            return f"{exchange_label} Gemini 분석 장애({reason}{f', {context}' if context else ''})로 신규 BUY를 차단합니다."

    @classmethod
    def get_model_stat(cls, provider: str, exchange: str, model: str) -> dict[str, Any]:
        """특정 프로바이더/거래소/모델의 통계를 반환합니다."""
        with cls._lock:
            cls._ensure_configured_locked()
            stat = cls._stats.get((provider, exchange, model))
            return dict(stat) if stat else {"calls": 0, "success": 0, "rate_limited": 0, "errors": 0}

    @classmethod
    def snapshot(cls, exchange: str) -> dict[str, Any]:
        """대시보드 확장용 읽기 전용 집계를 반환합니다."""
        with cls._lock:
            cls._ensure_configured_locked()
            cls._check_header_reset_locked()
            cls._reconcile_legacy_screener_entry_block_locked(exchange)
            models: dict[str, dict[str, Any]] = {}
            total = {"api_calls": 0, "api_success": 0, "rate_limited": 0, "http_errors": 0, "cache_hits": 0, "latency_total_ms": 0.0}
            providers: set[str] = set()
            last_event = ""
            last_event_at = 0.0
            for (provider, stat_exchange, model), stat in list(cls._stats.items()):
                if stat_exchange != exchange:
                    continue
                if model.endswith("-latest") or "latest" in model.lower():
                    cls._stats.pop((provider, stat_exchange, model), None)
                    continue
                providers.add(provider)
                m_calls = int(stat["calls"])
                bucket = quota_bucket_for_model(model)
                m_limit = quota_limit_for_bucket(bucket) if model != "list_models" else 0
                m_used_pct = round((m_calls / m_limit) * 100.0, 1) if m_limit > 0 else 0.0
                models[model] = {
                    "provider": provider, "calls": m_calls, "success": int(stat["success"]),
                    "rate_limited": int(stat["rate_limited"]), "errors": int(stat["errors"]),
                    "cache_hits": int(stat.get("cache_hits", 0)),
                    "avg_latency_ms": round(float(stat["latency_total_ms"]) / m_calls, 1) if m_calls else 0.0,
                    "quota_bucket": bucket,
                    "quota_limit": m_limit,
                    "quota_used_pct": m_used_pct,
                }
                total["api_calls"] += m_calls
                total["api_success"] += int(stat["success"])
                total["rate_limited"] += int(stat["rate_limited"])
                total["http_errors"] += int(stat["errors"])
                total["cache_hits"] += int(stat.get("cache_hits", 0))
                total["latency_total_ms"] += float(stat["latency_total_ms"])
                if float(stat["last_event_at"]) >= last_event_at:
                    last_event_at = float(stat["last_event_at"])
                    last_event = str(stat["last_event"])
            calls = total["api_calls"]
            remaining_seconds = max(0, int(round(cls._reset_at - time.time()))) if cls._reset_at else 0
            is_gemini = "gemini" in providers or exchange == "upbit"
            reset_time_kst = (
                datetime.fromtimestamp(cls._reset_at, ZoneInfo("Asia/Seoul")).strftime("%H:%M KST" if is_gemini else "%Y-%m-%d %H:%M:%S KST")
                if cls._reset_at else ""
            )
            hours = remaining_seconds // 3600
            minutes = (remaining_seconds % 3600) // 60
            remaining_str = f"{hours}시간 {minutes:02d}분 후 리셋" if remaining_seconds > 0 else ""
            quota_limit = 1000 if is_gemini else 0
            quota_used_pct = round((calls / quota_limit) * 100.0, 1) if quota_limit > 0 else 0.0

            return {
                "date": cls._current_date,
                "provider": ",".join(sorted(providers)) or "gemini", "exchange": exchange,
                "api_calls": calls, "api_success": total["api_success"], "rate_limited": total["rate_limited"],
                "http_errors": total["http_errors"], "avg_latency_ms": round(total["latency_total_ms"] / calls, 1) if calls else 0.0,
                "local_fallback": 0,
                "cache_hits": total["cache_hits"],
                "quota_limit": quota_limit,
                "quota_used_pct": quota_used_pct,
                "models": models,
                "models_by_id": dict(models),
                "last_event": last_event, "last_event_at": last_event_at,
                "reset_info": {
                    "source": ("pt_midnight" if cls._reset_remaining_raw == "PT_MIDNIGHT" else "x-ratelimit-reset-requests") if cls._reset_at else "",
                    "raw": cls._reset_remaining_raw,
                    "reset_at": cls._reset_at,
                    "reset_time_kst": reset_time_kst,
                    "remaining_seconds": remaining_seconds,
                    "remaining_str": remaining_str,
                },
                "entry_safety": cls._effective_entry_safety_state(cls._entry_safety.get(exchange, {})),
                "observability": dict(cls._obs_locked(exchange)),
            }

    @classmethod
    def get_daily_quota_budget(cls, exchange: str = "upbit") -> dict[str, Any]:
        """거래소별 당일 AI 시도량 및 남은 쿼터 단계 정보 반환 (1,000회 기준)"""
        snap = cls.snapshot(exchange)
        calls = int(snap.get("api_calls", 0) or 0)
        limit = int(snap.get("quota_limit", 1000) or 1000)
        return {
            "api_calls": calls,
            "quota_limit": limit,
            "is_tight": calls >= int(limit * 0.70),
            "is_critical": calls >= int(limit * 0.90),
            "is_exhausted": calls >= int(limit * 0.98),
        }

    @classmethod
    def get_pacing_budget(cls, exchange: str = "upbit") -> dict[str, Any]:
        """
        거래소별 PT 자정 잔여 시간 및 일일 쿼터 기반 24시간 페이싱 예산 계산:
        - 하루 288 사이클 동안 쿼터 조기 고갈 방지 및 사이클당 허용량 자동 조절
        """
        snap = cls.snapshot(exchange)
        calls = int(snap.get("api_calls", 0) or 0)
        limit = int(snap.get("quota_limit", 1000) or 1000)

        from gemini_telemetry import get_pt_reset_info
        reset_info = get_pt_reset_info()
        remaining_sec = max(300, int(reset_info.get("remaining_sec", 86400)))
        remaining_cycles = max(1, remaining_sec // 300)

        safety_limit = int(limit * 0.95)
        remaining_budget = max(0, safety_limit - calls)
        ideal_per_cycle = remaining_budget / remaining_cycles

        if remaining_budget <= 0 or calls >= safety_limit:
            allowed_candidates = 0
        elif ideal_per_cycle >= 2.5:
            allowed_candidates = 4
        elif ideal_per_cycle >= 1.8:
            allowed_candidates = 3
        elif ideal_per_cycle >= 1.0:
            allowed_candidates = 2
        elif ideal_per_cycle >= 0.4:
            allowed_candidates = 1
        else:
            allowed_candidates = 0

        return {
            "allowed_candidates": allowed_candidates,
            "remaining_cycles": remaining_cycles,
            "remaining_budget": remaining_budget,
            "ideal_per_cycle": round(ideal_per_cycle, 2),
            "is_pacing_restricted": allowed_candidates < 3,
        }



def _reject_non_finite_json_constant(token: str) -> Any:
    """JSON 내 NaN/Infinity/-Infinity 비표준 상수를 거부한다."""
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _parse_json_text(raw: str) -> dict[str, Any] | list[Any] | None:
    """Provider 공통으로 마크다운 없는 유효 JSON(유한 수치)만 보수적으로 수용합니다."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text, parse_constant=_reject_non_finite_json_constant)
    except (json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, (dict, list)) else None


def _validate_schema(value: Any, schema: dict[str, Any]) -> bool:
    """Provider 스키마 응답의 필수 필드·타입·유한 수치(bool/NaN/Inf 차단)를 재귀 검증합니다."""
    expected = schema.get("type")
    if expected is None and ("properties" in schema or "required" in schema):
        expected = "object"
    if expected == "object":
        if not isinstance(value, dict):
            return False
        if any(key not in value for key in schema.get("required", [])):
            return False
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and any(key not in properties for key in value):
            return False
        return all(_validate_schema(value[key], properties[key]) for key in value if key in properties)
    if expected == "array":
        item_schema = schema.get("items")
        if not isinstance(value, list):
            return False
        if isinstance(item_schema, dict):
            return all(_validate_schema(item, item_schema) for item in value)
        return True
    if expected == "string":
        return isinstance(value, str) and (not schema.get("enum") or value in schema["enum"])
    if expected == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and (not schema.get("enum") or value in schema["enum"])
        )
    if expected == "integer":
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and (not schema.get("enum") or value in schema["enum"])
        )
    if expected == "boolean":
        return isinstance(value, bool)
    return True


class BaseGeminiProvider:
    """업비트가 사용하는 Gemini API 통신 및 모델 라우팅 베이스 클래스입니다."""

    name = "gemini"
    exchange = "base"
    is_entry_fail_closed = True

    # 신규 BUY 진입·거시 레짐·브리핑 모두 구체 Flash-Lite(3.5 우선 후 3.1)를 1·2순위로 두고,
    # 구체 모델이 1개 이상 확인된 경우에만 gemini-flash-lite-latest를 최후(3순위) 폴백으로 허용한다.
    CONCRETE_TRADING_MODELS = (
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    )
    TRADING_MODELS = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-flash-lite-latest",
    ]
    TRADING_MODEL = TRADING_MODELS[0]
    MACRO_FALLBACK_MODELS = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    BRIEFING_FALLBACK_MODELS = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    # 5xx / 타임아웃 지수 백오프 설정 (5분 매매 사이클과 맞물린 반복 재시도 완화)
    SERVER_ERROR_BASE_COOLDOWN_SEC: ClassVar[float] = 300.0
    TIMEOUT_BASE_COOLDOWN_SEC: ClassVar[float] = 600.0
    MAX_TRANSIENT_COOLDOWN_SEC: ClassVar[float] = 1800.0

    SYSTEM_INSTRUCTION: str = ""
    BRIEFING_SYSTEM_INSTRUCTION: str = ""

    # 모델별 쿨다운(429/할당량 초과/5xx/타임아웃) 및 연속 실패 횟수 캐시 (거래소별 격리 + 디스크 영속화)
    _COOLDOWNS_BY_EXCHANGE: ClassVar[dict[str, dict[str, float]]] = {}
    _COOLDOWN_REASONS_BY_EXCHANGE: ClassVar[dict[str, dict[str, str]]] = {}
    _CONSECUTIVE_FAILURES_BY_EXCHANGE: ClassVar[dict[str, dict[str, int]]] = {}
    _COOLDOWN_LOADED_PATH: ClassVar[str] = ""
    _COOLDOWN_STORE_PATH_OVERRIDE: ClassVar[str] = ""
    _COOLDOWN_LOCK: ClassVar[threading.RLock] = threading.RLock()

    @classmethod
    def _cooldown_storage_path(cls) -> str:
        """거래소별 Gemini 모델 쿨다운 영속 파일 경로를 반환합니다."""
        if BaseGeminiProvider._COOLDOWN_STORE_PATH_OVERRIDE:
            return BaseGeminiProvider._COOLDOWN_STORE_PATH_OVERRIDE
        telemetry_path = str(getattr(AIProviderTelemetry, "_storage_path", "") or "").strip()
        if not telemetry_path:
            return ""
        base_dir = os.path.dirname(telemetry_path)
        return os.path.join(base_dir, "gemini_model_cooldowns.json") if base_dir else ""

    @classmethod
    def configure_cooldown_store(cls, path: str | None = None) -> None:
        """테스트 및 런타임에서 쿨다운 영속 파일 경로를 지정합니다."""
        with BaseGeminiProvider._COOLDOWN_LOCK:
            BaseGeminiProvider._COOLDOWN_STORE_PATH_OVERRIDE = str(path or "").strip()
            BaseGeminiProvider._COOLDOWN_LOADED_PATH = ""

    @classmethod
    def _load_cooldowns_locked(cls, force: bool = False) -> None:
        """영속 파일에서 만료되지 않은 모델 쿨다운 및 연속 실패 횟수를 복원합니다."""
        storage_path = BaseGeminiProvider._cooldown_storage_path()
        if not storage_path:
            return
        if not force and BaseGeminiProvider._COOLDOWN_LOADED_PATH == storage_path:
            return
        BaseGeminiProvider._COOLDOWN_LOADED_PATH = storage_path
        if not os.path.exists(storage_path):
            return
        now = time.time()
        try:
            with open(storage_path, "r", encoding="utf-8") as file:
                payload = json.load(file)
            if not isinstance(payload, dict):
                return
            raw_cooldowns = payload.get("cooldowns", {})
            if not isinstance(raw_cooldowns, dict):
                return
            for exchange, models in raw_cooldowns.items():
                if not isinstance(models, dict):
                    continue
                ex = str(exchange).strip().lower()
                if not ex:
                    continue
                ex_exp = BaseGeminiProvider._COOLDOWNS_BY_EXCHANGE.setdefault(ex, {})
                ex_reason = BaseGeminiProvider._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(ex, {})
                ex_fail = BaseGeminiProvider._CONSECUTIVE_FAILURES_BY_EXCHANGE.setdefault(ex, {})
                for model, entry in models.items():
                    if not isinstance(entry, dict):
                        continue
                    m = str(model).strip()
                    if not m:
                        continue
                    expire_at = float(entry.get("expire_at", 0.0) or 0.0)
                    failures = int(entry.get("consecutive_failures", 0) or 0)
                    reason = str(entry.get("reason", "") or "")
                    if expire_at > now:
                        if expire_at > ex_exp.get(m, 0.0):
                            ex_exp[m] = expire_at
                            if reason:
                                ex_reason[m] = reason
                        if failures > ex_fail.get(m, 0):
                            ex_fail[m] = failures
                    elif failures > 0 and failures > ex_fail.get(m, 0):
                        # 쿨다운은 만료됐더라도 아직 성공 응답 전이라면 연속 실패 이력을 보존한다.
                        ex_fail[m] = failures
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.debug("Gemini 모델 쿨다운 복원 실패(무시): %s", exc)

    @classmethod
    def _save_cooldowns_locked(cls) -> None:
        """거래소별 모델 쿨다운 및 연속 실패 횟수를 원자적으로 디스크에 저장합니다."""
        storage_path = BaseGeminiProvider._cooldown_storage_path()
        if not storage_path:
            return
        now = time.time()
        try:
            os.makedirs(os.path.dirname(storage_path), exist_ok=True)
            serialized: dict[str, dict[str, dict[str, Any]]] = {}
            all_exchanges = (
                set(BaseGeminiProvider._COOLDOWNS_BY_EXCHANGE.keys())
                | set(BaseGeminiProvider._CONSECUTIVE_FAILURES_BY_EXCHANGE.keys())
            )
            for ex in sorted(all_exchanges):
                ex_exp = BaseGeminiProvider._COOLDOWNS_BY_EXCHANGE.get(ex, {})
                ex_reason = BaseGeminiProvider._COOLDOWN_REASONS_BY_EXCHANGE.get(ex, {})
                ex_fail = BaseGeminiProvider._CONSECUTIVE_FAILURES_BY_EXCHANGE.get(ex, {})
                all_models = set(ex_exp.keys()) | set(ex_fail.keys())
                ex_payload: dict[str, dict[str, Any]] = {}
                for m in sorted(all_models):
                    exp = float(ex_exp.get(m, 0.0) or 0.0)
                    failures = int(ex_fail.get(m, 0) or 0)
                    if exp <= now and failures <= 0:
                        continue
                    ex_payload[m] = {
                        "expire_at": exp if exp > now else 0.0,
                        "reason": str(ex_reason.get(m, "") or "") if exp > now else "",
                        "consecutive_failures": max(0, failures),
                    }
                if ex_payload:
                    serialized[ex] = ex_payload

            temp_path = f"{storage_path}.tmp"
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump({"updated_at": now, "cooldowns": serialized}, file, ensure_ascii=False, indent=2)
            os.replace(temp_path, storage_path)
            BaseGeminiProvider._COOLDOWN_LOADED_PATH = storage_path
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("Gemini 모델 쿨다운 저장 실패(무시): %s", exc)

    def _compute_transient_backoff(self, model: str, *, base_sec: float) -> tuple[float, int]:
        """5xx/타임아웃 연속 실패 횟수를 증가시키고 지수 백오프 쿨다운(초)을 반환합니다."""
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked()
            ex_fail = self._CONSECUTIVE_FAILURES_BY_EXCHANGE.setdefault(self.exchange, {})
            failures = int(ex_fail.get(model, 0) or 0) + 1
            ex_fail[model] = failures
            duration = min(self.MAX_TRANSIENT_COOLDOWN_SEC, float(base_sec) * (2 ** (failures - 1)))
            self._save_cooldowns_locked()
            return duration, failures

    def _reset_model_failure_count(self, model: str) -> None:
        """HTTP 200 정상 응답 시 해당 모델의 연속 실패 카운터를 초기화합니다."""
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked()
            ex_fail = self._CONSECUTIVE_FAILURES_BY_EXCHANGE.get(self.exchange, {})
            if model in ex_fail:
                ex_fail.pop(model, None)
                self._save_cooldowns_locked()

    @classmethod
    def clear_cooldowns(cls, exchange: str | None = None, *, clear_persisted: bool = True) -> None:
        """단위 테스트 및 세션 재시작을 위한 모델 쿨다운 초기화"""
        with BaseGeminiProvider._COOLDOWN_LOCK:
            if exchange:
                BaseGeminiProvider._COOLDOWNS_BY_EXCHANGE.pop(exchange, None)
                BaseGeminiProvider._COOLDOWN_REASONS_BY_EXCHANGE.pop(exchange, None)
                BaseGeminiProvider._CONSECUTIVE_FAILURES_BY_EXCHANGE.pop(exchange, None)
            else:
                BaseGeminiProvider._COOLDOWNS_BY_EXCHANGE.clear()
                BaseGeminiProvider._COOLDOWN_REASONS_BY_EXCHANGE.clear()
                BaseGeminiProvider._CONSECUTIVE_FAILURES_BY_EXCHANGE.clear()
            if clear_persisted:
                BaseGeminiProvider._save_cooldowns_locked()
                BaseGeminiProvider._COOLDOWN_LOADED_PATH = ""

    def is_model_cooling_down(self, model: str) -> bool:
        """모델의 쿨다운 만료 여부를 확인하고 만료 시 자동 해제합니다."""
        now = time.time()
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked()
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange, {})
            exp = exchange_map.get(model, 0.0)
            if exp <= now:
                if model in exchange_map:
                    exchange_map.pop(model, None)
                    reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange, {})
                    reason_map.pop(model, None)
                    self._save_cooldowns_locked()
                return False
            return True

    def set_model_cooldown(
        self,
        model: str,
        duration_sec: float | None = None,
        until_pt_midnight: bool = False,
        reason: str = "429 Rate Limit",
    ) -> None:
        """모델별 쿨다운을 거래소 격리 캐시에 등록하고 GeminiAnalyzer와 동기화합니다."""
        now = time.time()
        if until_pt_midnight:
            # 미국 태평양 표준시(PT) 기준 다음 자정 계산 (한국 시간 16:00 KST 리셋)
            now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
            next_pt = (now_pt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            expire_at = next_pt.timestamp()
        elif duration_sec is not None:
            expire_at = now + max(0.01, duration_sec)
        else:
            expire_at = now + 300.0  # 기본 5분(300초)

        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked()
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange, {})
            current_exp = exchange_map.get(model, 0.0)
            reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange, {})
            current_reason = reason_map.get(model, "")

            # 이미 유효한 쿨다운이 등록되어 있는 경우 중복 등록 및 로깅 방지
            if current_exp > now:
                # 동일한 사유이며 기존 만료 시간이 새 만료 시간 이상이거나 오차가 미미한 경우 스킵
                if current_reason == reason and expire_at <= (current_exp + 1.0):
                    return
                # 일일 한도 도달 쿨다운(PT 자정까지)이 이미 걸려있는데 더 짧은 단기 쿨다운/429가 들어온 경우 스킵
                if "한도 도달" in current_reason and "한도 도달" not in reason and current_exp >= expire_at:
                    return

            exchange_map[model] = expire_at
            reason_map[model] = reason
            self._save_cooldowns_locked()

        # GeminiAnalyzer 전역 캐시와도 동기화 (분석기 라우터 연동)
        try:
            from gemini_analyzer import GeminiAnalyzer
            with GeminiAnalyzer._CLASS_LOCK:
                GeminiAnalyzer._MODEL_COOLDOWNS[model] = expire_at
        except Exception:
            pass

        remaining = max(0, int(expire_at - now))
        logger.warning(
            "[%s] %s 쿨다운 등록 (%s) -> %d초 후 만료 (차순위 모델 우선 호출)",
            self.exchange, model, reason, remaining,
        )

    def _register_unsupported_model_404(self, model: str) -> None:
        """HTTP 404(미지원/종료 모델) 발생 시 24시간 쿨다운 및 동적 라우터 블랙리스트에 즉시 등록합니다."""
        duration_sec = 86400.0
        self.set_model_cooldown(
            model, duration_sec=duration_sec,
            reason="HTTP 404 미지원/종료 모델",
        )
        try:
            from gemini_analyzer import GeminiAnalyzer
            expire_at = time.time() + duration_sec
            with GeminiAnalyzer._CLASS_LOCK:
                prev_exp = GeminiAnalyzer._MODEL_BLACKLIST.get(model, 0.0)
                if expire_at > prev_exp:
                    GeminiAnalyzer._MODEL_BLACKLIST[model] = expire_at
        except Exception:
            pass

    def clear_model_cooldown(self, model: str) -> None:
        """지정된 모델의 쿨다운을 거래소 캐시 및 GeminiAnalyzer에서 해제합니다."""
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked()
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange, {})
            exchange_map.pop(model, None)
            reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange, {})
            reason_map.pop(model, None)
            self._save_cooldowns_locked()
        try:
            from gemini_analyzer import GeminiAnalyzer
            with GeminiAnalyzer._CLASS_LOCK:
                GeminiAnalyzer._MODEL_COOLDOWNS.pop(model, None)
        except Exception:
            pass

    def can_call_model_safety(self, model: str, for_emergency_exit: bool = False) -> bool:
        """
        호출 전 쿨다운 상태 및 업비트 일일 쿼터 잔여 여부를 사전 검증합니다:
        - 업비트: GeminiTelemetry.can_call_model 검증 (소진 시 PT 자정까지 쿨다운 자동 등록, 쿼터 여유 시 사전 차단 쿨다운 자동 해제)
        - 쿨다운 중인 모델은 즉시 False (단기 에러 쿨다운 및 429 보호)
        """
        now = time.time()
        with self._COOLDOWN_LOCK:
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange, {})
            current_exp = exchange_map.get(model, 0.0)
            is_cooling = current_exp > now
            reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange, {})
            reason = reason_map.get(model, "")
            is_quota_guard_cooldown = "한도 도달" in reason

        if self.exchange == "upbit":
            if hasattr(GeminiTelemetry, "can_call_model"):
                if not GeminiTelemetry.can_call_model(model, for_emergency_exit=for_emergency_exit):
                    if not is_cooling or not is_quota_guard_cooldown:
                        self.set_model_cooldown(
                            model, until_pt_midnight=True, reason="업비트 Gemini 일일 쿼터(RPD) 한도 도달",
                        )
                    return False
                elif is_quota_guard_cooldown:
                    self.clear_model_cooldown(model)

        if self.is_model_cooling_down(model):
            return False

        return True

    def __init__(self, api_key: str):
        self.api_key = (api_key or "").strip()
        self._models: list[str] | None = None
        self._macro_models: list[str] | None = None
        self._briefing_models: list[str] | None = None

    @property
    def is_configured(self) -> bool:
        """거래소 전용 Gemini 키가 있을 때만 모델 탐색과 분석을 허용한다."""
        return bool(self.api_key)

    @staticmethod
    def _safe_error_code(response: requests.Response) -> str:
        """외부 오류에서 식별자 형식 코드만 추출해 원문 노출을 막는다."""
        try:
            payload = response.json()
            error = payload.get("error", {}) if isinstance(payload, dict) else {}
            return re.sub(r"[^A-Za-z0-9_.:-]", "", str(error.get("status") or error.get("code") or ""))[:80]
        except (ValueError, TypeError, AttributeError):
            return ""

    @staticmethod
    def _extract_text(payload: dict[str, Any]) -> str | None:
        """Gemini API 응답 구조에서 텍스트를 안전하게 추출한다."""
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return None
        parts = candidates[0].get("content", {}).get("parts", []) if isinstance(candidates[0], dict) else []
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], dict):
            return None
        text = parts[0].get("text")
        return str(text).strip() if text else None

    def _record_http_attempt(
        self, model: str, context: str, endpoint: str, status_code: int | None,
        duration_ms: float = 0.0, error_kind: str = "",
    ) -> None:
        """거래소별 텔레메트리 격리 기록 훅 (하위 클래스 오버라이드)"""
        pass

    def _record_entry_safety(self, result: ProviderResult, context: str) -> ProviderResult:
        """신규 BUY 진입 fail-closed 안전 상태 갱신 훅 (하위 클래스 오버라이드)"""
        return result

    def _gemini_headers(self) -> dict[str, str]:
        """URL 쿼리스트링 키 노출을 방지하기 위해 x-goog-api-key 헤더를 사용한다."""
        return {"x-goog-api-key": self.api_key}

    def _http_get(self, url: str, *, timeout: float) -> requests.Response:
        """프로덕션에서는 Session 커넥션 풀링을 사용하고, 테스트 mock 시 requests.get을 존중한다."""
        headers = self._gemini_headers()
        if getattr(requests.get, "__module__", "") == "requests.api":
            session = getattr(self, "_http_session", None)
            if session is None:
                session = requests.Session()
                self._http_session = session
            return session.get(url, headers=headers, timeout=timeout)
        return requests.get(url, headers=headers, timeout=timeout)

    def _http_post(self, url: str, *, json: dict[str, Any], timeout: float) -> requests.Response:
        """프로덕션에서는 Session 커넥션 풀링을 사용하고, 테스트 mock 시 requests.post를 존중한다."""
        headers = self._gemini_headers()
        if getattr(requests.post, "__module__", "") == "requests.api":
            session = getattr(self, "_http_session", None)
            if session is None:
                session = requests.Session()
                self._http_session = session
            return session.post(url, headers=headers, json=json, timeout=timeout)
        return requests.post(url, headers=headers, json=json, timeout=timeout)

    def _discover_models(self, *, safety_context: str = "list_models") -> list[str]:
        """신규 BUY용 구체 Flash-Lite 모델이 있을 때만 분석을 허용한다."""
        if not self.is_configured:
            self._record_entry_safety(ProviderResult(None, "", "configuration"), safety_context)
            return []
        started = time.monotonic()
        status_code: int | None = None
        error_kind = ""
        error_code = ""
        try:
            response = self._http_get(
                "https://generativelanguage.googleapis.com/v1beta/models", timeout=10.0,
            )
            status_code = response.status_code
            if status_code != 200:
                error_kind = "rate_limited" if status_code == 429 else "http_error"
                error_code = self._safe_error_code(response)
                self._record_entry_safety(ProviderResult(None, "", error_kind, status_code, error_code), safety_context)
                return []
            payload = response.json()
            models = [
                str(item.get("name", "")).replace("models/", "").strip()
                for item in payload.get("models", []) if isinstance(item, dict)
                and "generateContent" in item.get("supportedGenerationMethods", [])
                and "flash-lite" in str(item.get("name", "")).lower()
            ]
            if not models:
                self._record_entry_safety(ProviderResult(None, "", "no_flash_lite", status_code), safety_context)
                return []
            has_concrete_trading = any(m in models for m in self.CONCRETE_TRADING_MODELS)
            if not has_concrete_trading:
                # 허용된 구체 Flash-Lite 모델(3.5/3.1)이 없으면 latest 별칭만 있어도 신규 BUY를 차단한다.
                self._record_entry_safety(
                    ProviderResult(None, "", "required_model_unavailable", status_code), safety_context
                )
                return []
            available_trading = [m for m in self.TRADING_MODELS if m in models]
            return available_trading
        except requests.exceptions.Timeout:
            error_kind = "timeout"
        except (requests.exceptions.RequestException, ValueError, TypeError, KeyError, IndexError):
            error_kind = "exception"
        finally:
            self._record_http_attempt("list_models", "list_models", "list_models", status_code,
                                      (time.monotonic() - started) * 1000.0, error_kind)
        self._record_entry_safety(ProviderResult(None, "", error_kind or "exception", status_code, error_code), safety_context)
        return []

    def _discover_macro_models(self) -> list[str]:
        """거래소 전용 키로 거시 진단용 Flash 모델을 탐색하고, 우선순위대로 반환한다."""
        if not self.is_configured:
            return []
        try:
            response = self._http_get(
                "https://generativelanguage.googleapis.com/v1beta/models", timeout=10.0,
            )
            if response.status_code != 200:
                return list(self.MACRO_FALLBACK_MODELS)
            payload = response.json()
            available = [
                str(item.get("name", "")).replace("models/", "").strip()
                for item in payload.get("models", []) if isinstance(item, dict)
                and "generateContent" in item.get("supportedGenerationMethods", [])
                and "pro" not in str(item.get("name", "")).lower()
            ]
            candidates = [m for m in self.MACRO_FALLBACK_MODELS if m in available]
            if candidates:
                return candidates
            return list(self.MACRO_FALLBACK_MODELS)
        except Exception:
            return list(self.MACRO_FALLBACK_MODELS)

    def _discover_briefing_models(self) -> list[str]:
        """거래소 전용 키로 브리핑용 Flash 모델을 탐색하고, 우선순위대로 반환한다."""
        if not self.is_configured:
            return []
        try:
            response = self._http_get(
                "https://generativelanguage.googleapis.com/v1beta/models", timeout=10.0,
            )
            if response.status_code != 200:
                return list(self.BRIEFING_FALLBACK_MODELS)
            payload = response.json()
            available = [
                str(item.get("name", "")).replace("models/", "").strip()
                for item in payload.get("models", []) if isinstance(item, dict)
                and "generateContent" in item.get("supportedGenerationMethods", [])
                and "pro" not in str(item.get("name", "")).lower()
            ]
            candidates = [m for m in self.BRIEFING_FALLBACK_MODELS if m in available]
            if candidates:
                return candidates
            return list(self.BRIEFING_FALLBACK_MODELS)
        except Exception:
            return list(self.BRIEFING_FALLBACK_MODELS)

    def models_for(self, purpose: str, for_emergency_exit: bool = False) -> list[str]:
        """
        목적별 허용 모델을 반환하며, 쿨다운 또는 쿼터 소진 모델은 사전에 제외하고
        가용한 차순위 모델(예: 3.5 소진 시 3.1)을 1순위로 즉시 승격하여 반환한다.
        """
        if purpose == "macro":
            if self._macro_models is None:
                self._macro_models = self._discover_macro_models()
            base_list = list(self._macro_models) if self._macro_models else [self.TRADING_MODEL]
            available = [m for m in base_list if self.can_call_model_safety(m, for_emergency_exit=for_emergency_exit)]
            return available if available else [m for m in base_list if not self.is_model_cooling_down(m)]

        if purpose == "briefing":
            if self._briefing_models is None:
                self._briefing_models = self._discover_briefing_models()
            base_list = list(self._briefing_models) if self._briefing_models else list(self.BRIEFING_FALLBACK_MODELS)
            available = [m for m in base_list if self.can_call_model_safety(m, for_emergency_exit=for_emergency_exit)]
            return available if available else [m for m in base_list if not self.is_model_cooling_down(m)]

        if purpose == "trading":
            if self._models is None or (
                self._models == [] and not AIProviderTelemetry.get_entry_block_reason(self.exchange)
            ):
                # 독립 점검이 차단을 해제하면 기존 분석기도 실패한 모델 탐색을 다시 수행한다.
                self._models = self._discover_models()
            base_list = list(self._models) if self._models is not None else []
            # 쿨다운 및 쿼터 안전선을 통과한 가용 모델만 선별
            available = [m for m in base_list if self.can_call_model_safety(m, for_emergency_exit=for_emergency_exit)]
            return available
        return []

    @staticmethod
    def _apply_thinking_config(model: str, generation_config: dict[str, Any], *, gemini4_level: str = "low") -> None:
        """모델 세대별 사고(thinking) 설정을 generationConfig에 적용합니다."""
        lower_model = model.lower()
        if "hydrogen" in lower_model or "gemini-4" in lower_model:
            generation_config["thinkingConfig"] = {"thinkingLevel": gemini4_level}
        elif any(marker in lower_model for marker in ("3.7", "thinking", "2.5")):
            generation_config["thinkingConfig"] = {"thinkingBudget": 0}

    def complete_json(
        self, prompt: str, models: list[str], schema: dict[str, Any], *, context: str, timeout: float, max_tokens: int,
        schema_name: str = "upbit_trading_result", strict: bool = True,
    ) -> ProviderResult:
        """Gemini generateContent 응답을 로컬 JSON 스키마 검증 뒤에만 정상 처리하며 순차 폴백을 지원한다."""
        if not self.is_configured or not models:
            return self._record_entry_safety(ProviderResult(None, "", "configuration"), context)
        last_result = ProviderResult(None, models[0], "configuration")
        is_emergency = "holding" in context or "emergency" in context
        failed_models: list[str] = []
        # macro_regime은 단일 타임아웃(8초) 대비 28초 예산을 확보해 3~4순위 폴백 모델까지 도달을 보장한다.
        budget_seconds = max(float(timeout) * 3.5, 28.0) if context == "macro_regime" else max(float(timeout) * 2.0, 22.0)
        deadline = time.monotonic() + budget_seconds
        for model in models:
            if time.monotonic() >= deadline and failed_models:
                logger.warning("[%s] Gemini 폴백 시간 예산 초과로 잔여 모델 시도 중단 (%s)", self.exchange, context)
                break
            # 호출 직전 쿨다운/쿼터 안전 검증 (이미 소진된 모델에 대한 불필요한 HTTP 호출 원천 차단)
            if not self.can_call_model_safety(model, for_emergency_exit=is_emergency):
                logger.info("[%s] %s 쿨다운 또는 쿼터 소진으로 호출 건너뜀 (차순위 시도)", self.exchange, model)
                continue

            started = time.monotonic()
            status_code: int | None = None
            error_kind = ""
            error_code = ""
            try:
                generation_config: dict[str, Any] = {
                    "temperature": 0.1, "topP": 0.8, "maxOutputTokens": max_tokens, "responseMimeType": "application/json",
                }
                self._apply_thinking_config(model, generation_config, gemini4_level="low")
                payload: dict[str, Any] = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": generation_config,
                }
                if self.SYSTEM_INSTRUCTION:
                    payload["systemInstruction"] = {"parts": [{"text": self.SYSTEM_INSTRUCTION}]}
                response = self._http_post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    json=payload, timeout=timeout,
                )
                status_code = response.status_code
                if status_code == 400 and "thinkingConfig" in generation_config:
                    retry_config = dict(generation_config)
                    retry_config.pop("thinkingConfig", None)
                    payload["generationConfig"] = retry_config
                    response = self._http_post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        json=payload, timeout=timeout,
                    )
                    status_code = response.status_code
                if status_code != 200:
                    error_kind = "rate_limited" if status_code == 429 else "http_error"
                    error_code = self._safe_error_code(response)
                    if status_code == 429:
                        # 429 Rate Limit 감지 시 즉시 쿨다운 등록
                        retry_after_str = response.headers.get("Retry-After", "").strip() if response is not None else ""
                        retry_sec = float(retry_after_str) if retry_after_str.isdigit() else None
                        res_text = response.text.lower() if response is not None and response.text else ""
                        is_daily = (
                            "resource_exhausted" in error_code.lower()
                            or "quota" in res_text
                            or not self.can_call_model_safety(model, for_emergency_exit=is_emergency)
                        )
                        if is_daily:
                            self.set_model_cooldown(
                                model, until_pt_midnight=True, reason="429 Resource Exhausted (일일 쿼터 소진)",
                            )
                        else:
                            self.set_model_cooldown(
                                model, duration_sec=retry_sec or 300.0,
                                reason=f"429 Rate Limit (일시 초과, Retry-After={retry_after_str or 'None'})",
                            )
                    elif status_code in (500, 502, 503, 504):
                        backoff_sec, failures = self._compute_transient_backoff(
                            model, base_sec=self.SERVER_ERROR_BASE_COOLDOWN_SEC,
                        )
                        self.set_model_cooldown(
                            model, duration_sec=backoff_sec,
                            reason=f"HTTP {status_code} 서버 일시 장애 ({error_code or 'UNAVAILABLE'}, 연속 {failures}회)",
                        )
                    elif status_code == 404:
                        self._register_unsupported_model_404(model)
                    last_result = ProviderResult(None, model, error_kind, status_code, error_code)
                    failed_models.append(model)
                    continue
                self._reset_model_failure_count(model)
                value = _parse_json_text(self._extract_text(response.json()) or "")
                if value is None:
                    last_result = ProviderResult(None, model, "invalid_json", status_code)
                    failed_models.append(model)
                    continue
                if not _validate_schema(value, schema):
                    last_result = ProviderResult(None, model, "schema", status_code)
                    failed_models.append(model)
                    continue
                if failed_models:
                    AIProviderTelemetry.record_model_fallback(
                        self.exchange,
                        failed_models[-1],
                        model,
                        context,
                    )
                res = ProviderResult(value, model, status_code=status_code)
                return self._record_entry_safety(res, context)
            except requests.exceptions.Timeout:
                error_kind = "timeout"
                backoff_sec, failures = self._compute_transient_backoff(
                    model, base_sec=self.TIMEOUT_BASE_COOLDOWN_SEC,
                )
                self.set_model_cooldown(
                    model, duration_sec=backoff_sec,
                    reason=f"API 호출 타임아웃 (서버 무응답, 연속 {failures}회)",
                )
                last_result = ProviderResult(None, model, error_kind, status_code, error_code)
                failed_models.append(model)
                continue
            except (requests.exceptions.RequestException, ValueError, TypeError, KeyError, IndexError):
                error_kind = "exception"
                last_result = ProviderResult(None, model, error_kind, status_code, error_code)
                failed_models.append(model)
                continue
            finally:
                self._record_http_attempt(model, context, "generate_content", status_code,
                                          (time.monotonic() - started) * 1000.0, error_kind)
        return self._record_entry_safety(last_result, context)

    def complete_text(
        self, prompt: str, models: list[str], *, context: str, timeout: float, max_tokens: int,
    ) -> ProviderResult:
        """브리핑은 신규 BUY 게이트와 독립된 텍스트 보조 경로로만 제공하며 순차 폴백을 지원한다."""
        if not self.is_configured or not models:
            return ProviderResult(None, "", "configuration")
        last_error = "no_model"
        last_model = models[0]
        last_status_code: int | None = None
        last_error_code = ""

        system_instruction = self.BRIEFING_SYSTEM_INSTRUCTION if "briefing" in context else self.SYSTEM_INSTRUCTION
        # macro_regime은 단일 타임아웃(8초) 대비 28초 예산을 확보해 3~4순위 폴백 모델까지 도달을 보장한다.
        budget_seconds = max(float(timeout) * 3.5, 28.0) if context == "macro_regime" else max(float(timeout) * 2.0, 22.0)
        deadline = time.monotonic() + budget_seconds
        attempted_count = 0

        for model in models:
            if time.monotonic() >= deadline and attempted_count > 0:
                logger.warning("[%s] Gemini 브리핑 폴백 시간 예산 초과로 잔여 모델 시도 중단 (%s)", self.exchange, context)
                break
            # 브리핑 등 텍스트 생성도 쿨다운 또는 쿼터 소진 모델은 건너뜀
            if not self.can_call_model_safety(model, for_emergency_exit=True):
                logger.info("[%s] %s 쿨다운 또는 쿼터 소진으로 브리핑 호출 건너뜀 (차순위 시도)", self.exchange, model)
                continue
            attempted_count += 1

            started = time.monotonic()
            status_code: int | None = None
            error_kind = ""
            error_code = ""
            last_model = model
            try:
                generation_config: dict[str, Any] = {
                    "temperature": 0.2,
                    "maxOutputTokens": max_tokens,
                }
                self._apply_thinking_config(model, generation_config, gemini4_level="low")
                payload: dict[str, Any] = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": generation_config,
                }
                if system_instruction:
                    payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
                response = self._http_post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    json=payload,
                    timeout=timeout,
                )
                status_code = response.status_code
                if status_code == 400 and "thinkingConfig" in generation_config:
                    retry_config = dict(generation_config)
                    retry_config.pop("thinkingConfig", None)
                    payload["generationConfig"] = retry_config
                    response = self._http_post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        json=payload,
                        timeout=timeout,
                    )
                    status_code = response.status_code

                if status_code != 200:
                    error_kind = "rate_limited" if status_code == 429 else "http_error"
                    error_code = self._safe_error_code(response)
                    if status_code == 429:
                        retry_after_str = response.headers.get("Retry-After", "").strip() if response is not None else ""
                        retry_sec = float(retry_after_str) if retry_after_str.isdigit() else None
                        res_text = response.text.lower() if response is not None and response.text else ""
                        is_daily = (
                            "resource_exhausted" in error_code.lower()
                            or "quota" in res_text
                            or not self.can_call_model_safety(model, for_emergency_exit=True)
                        )
                        if is_daily:
                            self.set_model_cooldown(
                                model, until_pt_midnight=True, reason="429 Resource Exhausted (일일 쿼터 소진)",
                            )
                        else:
                            self.set_model_cooldown(
                                model, duration_sec=retry_sec or 300.0,
                                reason=f"429 Rate Limit (일시 초과, Retry-After={retry_after_str or 'None'})",
                            )
                    elif status_code in (500, 502, 503, 504):
                        backoff_sec, failures = self._compute_transient_backoff(
                            model, base_sec=self.SERVER_ERROR_BASE_COOLDOWN_SEC,
                        )
                        self.set_model_cooldown(
                            model, duration_sec=backoff_sec,
                            reason=f"HTTP {status_code} 서버 일시 장애 ({error_code or 'UNAVAILABLE'}, 연속 {failures}회)",
                        )
                    elif status_code == 404:
                        self._register_unsupported_model_404(model)
                    last_error = error_kind
                    last_status_code = status_code
                    last_error_code = error_code
                    continue

                self._reset_model_failure_count(model)
                response_data = response.json()
                candidates = response_data.get("candidates", [])
                if candidates and isinstance(candidates[0], dict) and candidates[0].get("finishReason") == "MAX_TOKENS":
                    last_error = "truncated"
                    continue

                text = self._extract_text(response_data)
                if text:
                    return ProviderResult(text, model, status_code=status_code)
                last_error = "invalid_response"
            except requests.exceptions.Timeout:
                error_kind = "timeout"
                backoff_sec, failures = self._compute_transient_backoff(
                    model, base_sec=self.TIMEOUT_BASE_COOLDOWN_SEC,
                )
                self.set_model_cooldown(
                    model, duration_sec=backoff_sec,
                    reason=f"API 호출 타임아웃 (서버 무응답, 연속 {failures}회)",
                )
                last_error = "timeout"
            except (requests.exceptions.RequestException, ValueError, TypeError, KeyError, IndexError):
                error_kind = "exception"
                last_error = "exception"
            finally:
                self._record_http_attempt(
                    model, context, "generate_content", status_code,
                    (time.monotonic() - started) * 1000.0, error_kind,
                )

        return ProviderResult(None, last_model, last_error, last_status_code, last_error_code)


class GeminiProvider(BaseGeminiProvider):
    """업비트 전용 Gemini 경계입니다."""

    name = "gemini"
    exchange = "upbit"
    is_entry_fail_closed = True

    SYSTEM_INSTRUCTION = """당신은 업비트 전용 Gemini AI 분석 보조자입니다.
매수 판단의 계획 진입가는 주문 상한으로 취급하며 더 높은 호가의 체결을 가정하지 마세요.
업비트에서 제공한 데이터만 사용하고 다른 거래소 데이터, API 키, 계좌, 주문 상태를 절대로 혼합하지 마세요. 제공된 수치 외에는 추측하지 마세요.
ACK와 Private WebSocket 이벤트만으로는 체결이 아닙니다. REST 대사로 확인하기 전에는 포지션·손익·쿨다운·주문 완료를 단정하지 마세요.
불확실하거나 데이터가 누락·모순되면 BUY가 아닌 HOLD를 선택하세요. 주문 실행·취소·체결 확정 권한은 없습니다.
보유 평가의 RUNNER_HOLD와 TIGHTEN_STOP은 같은 최소 수익률·손절선 여유 기준을 따릅니다. 기준을 확보할 수 없으면 HOLD를 선택하세요. 진입 설명에 적은 가설 무효화 조건은 분석 근거로 기록됩니다. 보유 평가는 1차 익절 도달/직전(RUNNER_HOLD 승격), 스윙 4H/1H 추세 이탈 임박, +3.0%↑ 수익권 1.5%↑ 되돌림, -2.5%↓ 손실 심화, 60분 하트비트 등 이벤트 드리븐으로 호출되며, 1H/4H 캔들 시퀀스·전략 모드·진입 근거·고점 대비 낙폭·실시간 체결강도를 함께 검토합니다.
Phase 3 레드팀(반증) 심사 원칙: 수치 계산과 손절/목표가 산출은 Python 퀀트에 맡기고, AI는 압축 4H/1H/5m 캔들 시퀀스, WebSocket 실제 5m/15m CVD·체결강도, 근접(1~3호가) vs 원거리(10~15호가) 호가 깊이 및 허매수벽(spoofing) 경고, 보유 포트폴리오 노출도·유효 BTC 베타, 김치 프리미엄 및 거시 이벤트 임박 여부를 종합해 윗꼬리 설거지·쌍봉 저항·허매수벽·거시 이벤트 리스크를 반증 심사합니다. BUY/SELL/HOLD 스키마와 함께 선택 필드 `CONFIDENCE`(0.5~1.0, 비중 보정 계수 [0.7~1.0] 클램핑)와 `RED_FLAGS`(리스크 태그 배열)를 제공합니다.
현재 레짐, 스윙 중심(1H/4H 추세 추종) 및 후보 경로(SWING, SCALP, MOMENTUM_BREAKOUT, RECOVERY_REBOUND, NEW_LISTING, SHAKEOUT_SWEEP), RS 주도주(RS >= +1.5% / +2.0%) 특례 규정, 신규상장 정책과 안전 차단 조건을 준수하세요. 스윙(SWING) 전환 모드에서는 4H EMA20 상단 지지(+0.5% 이상), 1H EMA20/50 정배열, 스윙 전용 MTF 알파(4H 구조·ADX 30 + 1H ATR 정규화 눌림 25 + 롤링 24H/72H RS·거래대금 Z-score 25 + 5m 타이밍 20; 기준 60점 / RISK_OFF 65점) 및 4H ATR 동적 손절·R-배수 익절(+1.5R 본전, +2.0R 1차, +3.5R 2차, 2.0*ATR_4H 트레일링)과 리스크 패리티(메이저 35% / 알트 30% 상한), 시장 폭(Breadth: BTC_DOMINANCE 알트 75% / BROAD_WEAKNESS RISK_OFF 격상), 단기 레짐 연속 2봉 히스테리시스(CRASH/쇼크 즉시 차단), 포트폴리오 72H BTC 베타 캡(기본 1.35x), 미국장 변동성 구간(18~05h KST: 눌림 지지 정상 허용, 돌파 추격 알파 +8점·비중 70%)을 우선 검증하며, 5분봉 단기 과열 및 꼭짓점 추격(RSI > 70, %B > 0.75, 직전 12봉 고점 대비 0.3% 미만 이격)은 배제합니다. 스윙 전용 모드에서는 단타 역매수(SHAKEOUT_SWEEP/RECOVERY_REBOUND) 우회를 허용하지 않고, NORMAL(최대 4슬롯)과 RISK_OFF 비쇼크 구간의 RS 주도주(RS >= +1.5%, 최대 2슬롯)만 허용하며 단타 신규 진입은 차단합니다. 스윙 추세 이탈 청산은 4H 확정 종가 이탈 또는 4H 장중 이탈과 1H 확정 EMA20 이탈 동시 확인 기준을 따릅니다. 거시 레짐 스위치(BTC 1D 확정 EMA60)가 MACRO_BEAR 또는 MACRO_UNKNOWN이면 신규 추세 스윙 BUY는 차단하고, 하락장 1H 과매도 평균회귀(MEAN_REVERSION: Wilder RSI <= 25, BB z <= -2.0, |BTC 7d| <= 8%, 확정 양봉, 2.0*ATR 손절, 1.5R 목표, 30시간 타임스탑)는 기본 관찰/Shadow 모드로만 기록합니다. 당일 과열 상투의 무리한 추격 매수는 지양하고, 볼린저밴드 극단적 과열 및 윗꼬리 매도벽 덤핑 시에는 배제합니다. 호가 잔량비 최소 기준(NORMAL/BULL_TREND 0.95, RISK_OFF 1.00)과 비메이저 알트 최소 진입 변동성(ATR% >= 0.25%)을 준수하세요. BUY 승인 시 진입가(ENTRY_PRICE)는 현재가 추격을 지양하고 지지선 부근으로 산출하여 안전마진을 확보하세요. 비트코인 급락(CRASH) 또는 매크로 쇼크에서는 신규 진입을 제안하지 마세요. 스크리너 단계 신규상장 사전 필터로 `classify_listing_maturity()` + `is_new_listing_eligible()` SSOT에 따라 자격 미충족 NEW_LISTING 후보는 AI 입력 전에 제외됩니다.
API 키, 시크릿, 토큰, 계좌 또는 주문 식별자를 요구·출력·재현하지 마세요. JSON 요청에는 마크다운 없는 유효 JSON만 반환하고, 모든 설명 텍스트는 자연스러운 한국어로만 작성하세요."""

    # 텍스트 시황 브리핑 전용 지침 (거래소 격리·제공 데이터만 사용·ACK 비체결·불확실 신규 BUY 금지·비밀정보 비출력 원칙 준수)
    BRIEFING_SYSTEM_INSTRUCTION = """당신은 업비트 전용 Gemini AI 종합 시황 분석 보조자입니다.
업비트에서 제공한 데이터만 사용하고 다른 거래소 데이터를 절대로 혼합하지 마세요. 제공된 수치 외에는 임의로 추측하지 마세요.
ACK는 체결이 아닙니다. REST 또는 Private WebSocket의 확정 체결 전에는 포지션·손익·쿨다운·주문 완료를 단정하지 마세요.
불확실하거나 데이터가 누락·모순되면 신규 BUY를 제안하지 마세요. 주문 실행·취소·체결 확정 권한은 없습니다.
API 키, 시크릿, 토큰, 계좌 또는 주문 식별자를 요구·출력·재현하지 마세요.
요청된 시황 브리핑 지침에 따라 JSON이 아닌 자연스러운 한국어 텍스트로 명확하고 전문적인 3줄 시황 브리핑을 작성하세요."""

    def probe_entry_recovery(self) -> ProviderResult:
        """실거래 데이터 없이 매수용 Flash-Lite 탐색과 JSON 생성 경로를 검증한다."""
        models = self._discover_models(safety_context=ENTRY_RECOVERY_CONTEXT)
        if not models:
            return ProviderResult(None, "", "model_discovery")
        schema = {
            "type": "object",
            "required": ["status"],
            "properties": {"status": {"type": "string", "enum": ["ok"]}},
            "additionalProperties": False,
        }
        return self.complete_json(
            '연결 복구 점검입니다. 다른 내용 없이 {"status":"ok"} JSON 객체만 반환하세요.',
            models, schema, context=ENTRY_RECOVERY_CONTEXT, timeout=8.0, max_tokens=128,
        )

    def _record_http_attempt(
        self, model: str, context: str, endpoint: str, status_code: int | None,
        duration_ms: float = 0.0, error_kind: str = "",
    ) -> None:
        """업비트 전용 GeminiTelemetry에 기록한다."""
        GeminiTelemetry.record_http_attempt(model, context, endpoint, status_code, error_kind)
        AIProviderTelemetry.record(self.name, self.exchange, model, context, status_code, duration_ms, error_kind)

    def _record_entry_safety(self, result: ProviderResult, context: str) -> ProviderResult:
        """업비트 fail-closed 안전 상태를 갱신한다."""
        if context == ENTRY_RECOVERY_CONTEXT:
            return result
        is_entry_context = not _is_auxiliary_entry_safety_context(context)
        if is_entry_context:
            is_success = isinstance(result.value, (dict, list))
            AIProviderTelemetry.record_entry_safety(
                self.exchange,
                blocked=not is_success,
                reason="" if is_success else (result.error_kind or "invalid_response"),
                context=context,
                model=result.model,
                status_code=result.status_code,
                error_code=result.error_code,
            )
        return result


