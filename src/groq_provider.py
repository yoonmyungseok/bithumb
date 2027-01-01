"""Groq API를 활용한 초저지연 분석 Provider 경계입니다.

- requests.Session 커넥션 풀링으로 반복 호출의 TCP/TLS 오버헤드를 줄입니다.
- API 키 및 비밀정보는 로그와 결과 객체에 절대 노출하지 않습니다.
- JSON 모드와 스키마 검증, 모델 순차 폴백(gpt-oss-120b -> qwen3.8-27b -> gpt-oss-20b),
  거래소별 모델 쿨다운 영속화·지수 백오프, 사전 RPD/TPD 쿼터 가드, 태스크별 reasoning_effort 제어를 지원합니다.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar

import requests
from requests.adapters import HTTPAdapter

try:
    from groq_telemetry import GroqTelemetry
except ImportError:
    from src.groq_telemetry import GroqTelemetry

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UTC_TZ = timezone.utc

DEFAULT_GROQ_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
]

# 태스크별 기본 추론 강도(reasoning_effort) 매핑: 빠른 스크리닝/거시 요약은 low, 심층 판단/복기/리포트는 medium
TASK_REASONING_EFFORT: dict[str, str] = {
    "screener_rank": "low",
    "market_intelligence": "low",
    "market_briefing": "low",
    "entry_eval": "medium",
    "holding_eval": "medium",
    "trade_review": "medium",
    "analysis_24h": "medium",
    "daily_report": "medium",
    "market_context_report": "medium",
}

VALID_REASONING_EFFORTS = frozenset({"none", "default", "low", "medium", "high"})

MAX_GROQ_PROMPT_CHARS = 18000


def _prepare_groq_prompt(prompt: str, max_chars: int = MAX_GROQ_PROMPT_CHARS) -> str:
    """컨텍스트 길이 초과(HTTP 400) 방지를 위해 과도하게 긴 프롬프트를 앞뒤 보존 방식으로 축약한다."""
    text = str(prompt or "")
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.6)
    tail_len = max(0, max_chars - head_len - 64)
    return text[:head_len] + "\n\n... [중략: 컨텍스트 길이 제한 보호] ...\n\n" + text[-tail_len:]


def _resolve_reasoning_effort(
    model: str,
    *,
    task: str = "general",
    reasoning_effort: str | None = None,
) -> str | None:
    """모델 패밀리와 태스크에 맞는 안전한 Groq reasoning_effort 값을 결정한다."""
    if reasoning_effort is not None:
        requested = str(reasoning_effort).strip().lower()
    else:
        norm_task = str(task or "general").strip().lower()
        requested = TASK_REASONING_EFFORT.get(norm_task, "")

    if not requested or requested not in VALID_REASONING_EFFORTS:
        return None

    lower_model = str(model or "").strip().lower()
    if "gpt-oss" in lower_model:
        # GPT-OSS 계열은 low/medium/high만 허용한다.
        if requested in ("low", "medium", "high"):
            return requested
        if requested == "none":
            return "low"
        return None

    if "qwen3" in lower_model:
        # Qwen3 계열(예: qwen3.8-27b)은 none/default 및 low/medium/high를 지원한다.
        return requested

    return None


def _extract_safe_error_info(resp: Any) -> tuple[str, str]:
    """HTTP 오류 응답에서 로그·분류용 코드와 짧은 메시지만 안전하게 추출한다."""
    try:
        err_payload = resp.json().get("error", {})
        if not isinstance(err_payload, dict):
            return "", ""
        err_code = str(err_payload.get("code") or err_payload.get("type") or "").strip()
        raw_msg = str(err_payload.get("message") or "").strip()[:120]
        return err_code, raw_msg
    except Exception:
        return "", ""


def _parse_retry_after_seconds(resp: Any) -> float | None:
    """응답 헤더의 Retry-After(초) 값을 안전하게 파싱한다."""
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if val > 0 else None
    except ValueError:
        return None


def _is_daily_rate_limit_error(err_code: str, err_msg: str) -> bool:
    """429 오류 메시지가 일일(TPD/RPD) 한도 소진인지 판별한다."""
    combined = f"{err_code} {err_msg}".lower()
    return any(
        marker in combined
        for marker in ("tokens per day", "requests per day", "tpd", "rpd", "daily")
    )


def _should_retry_without_reasoning_effort(
    status_code: int,
    err_code: str,
    err_msg: str,
    payload: dict[str, Any],
) -> bool:
    """reasoning_effort 파라미터 미지원으로 인한 HTTP 400일 때만 1회 재시도 여부를 판단한다."""
    if status_code != 400 or "reasoning_effort" not in payload:
        return False
    lower_code = err_code.lower()
    lower_msg = err_msg.lower()
    if "json_validate_failed" in lower_code:
        return False
    return (
        "reasoning" in lower_code
        or "reasoning" in lower_msg
        or "unsupported" in lower_msg
        or "invalid_request_error" in lower_code
    )


@dataclass(frozen=True)
class GroqResult:
    """API 키와 원문 전체를 노출하지 않는 안전한 Groq 호출 결과입니다."""

    value: dict[str, Any] | str | None
    model: str
    success: bool
    latency_sec: float
    error_kind: str = ""
    status_code: int | None = None


class GroqProvider:
    """OpenAI 호환 규격의 Groq API를 호출하는 경량 Provider입니다."""

    API_URL = "https://api.groq.com/openai/v1/chat/completions"

    # 쿨다운·지수 백오프 설정 (429/5xx/타임아웃 반복 호출로 인한 지연 폭주 방지)
    RATE_LIMIT_DEFAULT_COOLDOWN_SEC: ClassVar[float] = 60.0
    SERVER_ERROR_BASE_COOLDOWN_SEC: ClassVar[float] = 180.0
    TIMEOUT_BASE_COOLDOWN_SEC: ClassVar[float] = 300.0
    MAX_TRANSIENT_COOLDOWN_SEC: ClassVar[float] = 1800.0
    UNSUPPORTED_MODEL_COOLDOWN_SEC: ClassVar[float] = 86400.0

    # 모델별 쿨다운 및 연속 실패 횟수 (거래소별 격리 + 디스크 원자적 영속화)
    _COOLDOWNS_BY_EXCHANGE: ClassVar[dict[str, dict[str, float]]] = {}
    _COOLDOWN_REASONS_BY_EXCHANGE: ClassVar[dict[str, dict[str, str]]] = {}
    _CONSECUTIVE_FAILURES_BY_EXCHANGE: ClassVar[dict[str, dict[str, int]]] = {}
    _COOLDOWN_LOADED_PATHS: ClassVar[set[str]] = set()
    _COOLDOWN_STORE_PATH_OVERRIDE: ClassVar[str] = ""
    _COOLDOWN_LOCK: ClassVar[threading.RLock] = threading.RLock()

    @classmethod
    def _normalize_scope(cls, exchange_scope: str | None) -> str:
        scope = str(exchange_scope or "upbit").strip().lower()
        return scope or "upbit"

    @classmethod
    def _cooldown_storage_path(cls, exchange_scope: str = "upbit") -> str:
        """거래소별 Groq 모델 쿨다운 영속 파일 경로를 반환한다."""
        if cls._COOLDOWN_STORE_PATH_OVERRIDE:
            return cls._COOLDOWN_STORE_PATH_OVERRIDE
        scope = cls._normalize_scope(exchange_scope)
        return os.path.join(PROJECT_ROOT, "data", scope, "groq_model_cooldowns.json")

    @classmethod
    def configure_cooldown_store(cls, path: str | None = None) -> None:
        """테스트 및 런타임에서 쿨다운 영속 파일 경로를 지정한다."""
        with cls._COOLDOWN_LOCK:
            cls._COOLDOWN_STORE_PATH_OVERRIDE = str(path or "").strip()
            cls._COOLDOWN_LOADED_PATHS.clear()

    @classmethod
    def _load_cooldowns_locked(cls, exchange_scope: str = "upbit", *, force: bool = False) -> None:
        """영속 파일에서 만료되지 않은 모델 쿨다운 및 연속 실패 횟수를 복원한다."""
        storage_path = cls._cooldown_storage_path(exchange_scope)
        if not storage_path:
            return
        if not force and storage_path in cls._COOLDOWN_LOADED_PATHS:
            return
        cls._COOLDOWN_LOADED_PATHS.add(storage_path)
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
                ex = cls._normalize_scope(exchange)
                ex_exp = cls._COOLDOWNS_BY_EXCHANGE.setdefault(ex, {})
                ex_reason = cls._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(ex, {})
                ex_fail = cls._CONSECUTIVE_FAILURES_BY_EXCHANGE.setdefault(ex, {})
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
                        # 쿨다운 만료 후에도 정상 200 응답 전까지 연속 실패 이력을 보존한다.
                        ex_fail[m] = failures
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.debug("Groq 모델 쿨다운 복원 실패(무시): %s", exc)

    @classmethod
    def _save_cooldowns_locked(cls, exchange_scope: str = "upbit") -> None:
        """거래소별 모델 쿨다운 및 연속 실패 횟수를 원자적으로 디스크에 저장한다."""
        storage_path = cls._cooldown_storage_path(exchange_scope)
        if not storage_path:
            return
        now = time.time()
        try:
            parent = os.path.dirname(os.path.abspath(storage_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            serialized: dict[str, dict[str, dict[str, Any]]] = {}
            target_exchanges = (
                sorted(
                    set(cls._COOLDOWNS_BY_EXCHANGE.keys())
                    | set(cls._CONSECUTIVE_FAILURES_BY_EXCHANGE.keys())
                )
                if cls._COOLDOWN_STORE_PATH_OVERRIDE
                else [cls._normalize_scope(exchange_scope)]
            )
            for ex in target_exchanges:
                ex_exp = cls._COOLDOWNS_BY_EXCHANGE.get(ex, {})
                ex_reason = cls._COOLDOWN_REASONS_BY_EXCHANGE.get(ex, {})
                ex_fail = cls._CONSECUTIVE_FAILURES_BY_EXCHANGE.get(ex, {})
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

            temp_path = f"{storage_path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump({"updated_at": now, "cooldowns": serialized}, file, ensure_ascii=False, indent=2)
            os.replace(temp_path, storage_path)
            cls._COOLDOWN_LOADED_PATHS.add(storage_path)
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("Groq 모델 쿨다운 저장 실패(무시): %s", exc)

    @classmethod
    def clear_cooldowns(cls, exchange: str | None = None, *, clear_persisted: bool = True) -> None:
        """단위 테스트 및 세션 재시작을 위한 Groq 모델 쿨다운 초기화."""
        with cls._COOLDOWN_LOCK:
            if exchange:
                ex = cls._normalize_scope(exchange)
                cls._COOLDOWNS_BY_EXCHANGE.pop(ex, None)
                cls._COOLDOWN_REASONS_BY_EXCHANGE.pop(ex, None)
                cls._CONSECUTIVE_FAILURES_BY_EXCHANGE.pop(ex, None)
                if clear_persisted:
                    cls._save_cooldowns_locked(ex)
                    cls._COOLDOWN_LOADED_PATHS.discard(cls._cooldown_storage_path(ex))
            else:
                known_scopes = (
                    set(cls._COOLDOWNS_BY_EXCHANGE.keys())
                    | set(cls._CONSECUTIVE_FAILURES_BY_EXCHANGE.keys())
                    | {"upbit"}
                )
                cls._COOLDOWNS_BY_EXCHANGE.clear()
                cls._COOLDOWN_REASONS_BY_EXCHANGE.clear()
                cls._CONSECUTIVE_FAILURES_BY_EXCHANGE.clear()
                if clear_persisted:
                    if cls._COOLDOWN_STORE_PATH_OVERRIDE:
                        cls._save_cooldowns_locked("upbit")
                    else:
                        for scope in known_scopes:
                            cls._save_cooldowns_locked(scope)
                    cls._COOLDOWN_LOADED_PATHS.clear()

    def _compute_transient_backoff(self, model: str, *, base_sec: float) -> tuple[float, int]:
        """5xx/타임아웃 연속 실패 횟수를 증가시키고 지수 백오프 쿨다운(초)을 반환한다."""
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked(self.exchange_scope)
            ex_fail = self._CONSECUTIVE_FAILURES_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            failures = int(ex_fail.get(model, 0) or 0) + 1
            ex_fail[model] = failures
            duration = min(self.MAX_TRANSIENT_COOLDOWN_SEC, float(base_sec) * (2 ** (failures - 1)))
            self._save_cooldowns_locked(self.exchange_scope)
            return duration, failures

    def _reset_model_failure_count(self, model: str) -> None:
        """HTTP 200 정상 응답 시 해당 모델의 연속 실패 카운터를 초기화한다."""
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked(self.exchange_scope)
            ex_fail = self._CONSECUTIVE_FAILURES_BY_EXCHANGE.get(self.exchange_scope, {})
            if model in ex_fail:
                ex_fail.pop(model, None)
                self._save_cooldowns_locked(self.exchange_scope)

    def is_model_cooling_down(self, model: str) -> bool:
        """모델의 쿨다운 만료 여부를 확인하고 만료 시 자동 해제한다."""
        now = time.time()
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked(self.exchange_scope)
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            exp = exchange_map.get(model, 0.0)
            if exp <= now:
                if model in exchange_map:
                    exchange_map.pop(model, None)
                    reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
                    reason_map.pop(model, None)
                    self._save_cooldowns_locked(self.exchange_scope)
                return False
            return True

    def set_model_cooldown(
        self,
        model: str,
        duration_sec: float | None = None,
        *,
        until_utc_midnight: bool = False,
        reason: str = "429 Rate Limit",
    ) -> None:
        """모델별 쿨다운을 거래소 격리 캐시에 등록하고 디스크에 영속화한다."""
        now = time.time()
        if until_utc_midnight:
            # Groq 일일 쿼터 리셋(UTC 자정 = 09:00 KST)까지 쿨다운
            now_utc = datetime.now(UTC_TZ)
            next_utc = (now_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            expire_at = next_utc.timestamp()
        elif duration_sec is not None:
            expire_at = now + max(0.01, float(duration_sec))
        else:
            expire_at = now + self.RATE_LIMIT_DEFAULT_COOLDOWN_SEC

        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked(self.exchange_scope)
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            current_exp = exchange_map.get(model, 0.0)
            reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            current_reason = reason_map.get(model, "")

            if current_exp > now:
                if current_reason == reason and expire_at <= (current_exp + 1.0):
                    return
                if "일일 쿼터" in current_reason and "일일 쿼터" not in reason and current_exp >= expire_at:
                    return

            exchange_map[model] = expire_at
            reason_map[model] = reason
            self._save_cooldowns_locked(self.exchange_scope)

        remaining = max(0, int(expire_at - now))
        logger.warning(
            "[%s] Groq %s 쿨다운 등록 (%s) -> %d초 후 만료 (차순위 모델 우선 호출)",
            self.exchange_scope, model, reason, remaining,
        )

    def clear_model_cooldown(self, model: str) -> None:
        """지정된 모델의 쿨다운을 해제하고 디스크에 반영한다."""
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked(self.exchange_scope)
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            exchange_map.pop(model, None)
            reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            reason_map.pop(model, None)
            self._save_cooldowns_locked(self.exchange_scope)

    def _check_model_availability(
        self,
        model: str,
        *,
        for_emergency: bool = False,
        estimated_tokens: int = 0,
    ) -> tuple[bool, str]:
        """호출 전 사전 RPD/TPD 쿼터 안전선과 쿨다운 상태를 함께 검증한다."""
        now = time.time()
        with self._COOLDOWN_LOCK:
            self._load_cooldowns_locked(self.exchange_scope)
            exchange_map = self._COOLDOWNS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            current_exp = exchange_map.get(model, 0.0)
            is_cooling = current_exp > now
            reason_map = self._COOLDOWN_REASONS_BY_EXCHANGE.setdefault(self.exchange_scope, {})
            reason = reason_map.get(model, "")
            is_quota_guard_cooldown = "일일 쿼터" in reason

        if hasattr(GroqTelemetry, "get_model_quota_status"):
            quota_status = GroqTelemetry.get_model_quota_status(
                model,
                exchange_scope=self.exchange_scope,
                for_emergency=for_emergency,
                estimated_tokens=estimated_tokens,
            )
            if not quota_status.get("allowed", True):
                quota_reason = str(quota_status.get("reason") or "QUOTA_EXHAUSTED")
                if not is_cooling or not is_quota_guard_cooldown:
                    self.set_model_cooldown(
                        model,
                        until_utc_midnight=True,
                        reason=f"Groq 일일 쿼터 한도 도달 ({quota_reason})",
                    )
                return False, quota_reason
            if is_quota_guard_cooldown:
                # UTC 롤오버 또는 긴급 안전선 상향으로 쿼터 여유가 확보되면 사전 차단 쿨다운을 해제한다.
                self.clear_model_cooldown(model)

        if self.is_model_cooling_down(model):
            return False, "COOLDOWN"

        return True, ""

    def can_call_model_safety(
        self,
        model: str,
        *,
        for_emergency: bool = False,
        estimated_tokens: int = 0,
    ) -> bool:
        """호출 전 쿨다운 및 사전 RPD/TPD 쿼터 안전선 통과 여부를 반환한다."""
        allowed, _ = self._check_model_availability(
            model,
            for_emergency=for_emergency,
            estimated_tokens=estimated_tokens,
        )
        return allowed

    def get_available_models(
        self,
        models: list[str] | None = None,
        *,
        for_emergency: bool = False,
        estimated_tokens: int = 0,
    ) -> list[str]:
        """쿨다운과 사전 쿼터 가드를 통과한 가용 모델 목록을 우선순위대로 반환한다."""
        candidate_models = list(models) if models else list(self.models)
        return [
            m for m in candidate_models
            if self.can_call_model_safety(
                m,
                for_emergency=for_emergency,
                estimated_tokens=estimated_tokens,
            )
        ]

    def __init__(
        self,
        api_key: str | None = None,
        exchange_scope: str = "upbit",
        models: list[str] | None = None,
        timeout: float = 8.0,
        pool_maxsize: int = 10,
    ) -> None:
        self.exchange_scope = self._normalize_scope(exchange_scope)
        self.timeout = float(timeout)
        self._pool_maxsize = max(2, int(pool_maxsize))
        self._session_lock = threading.Lock()
        self._http_session: requests.Session | None = None

        custom_model = os.getenv("GROQ_MODEL", "").strip()
        if models:
            self.models = list(models)
        elif custom_model:
            self.models = [custom_model] + [m for m in DEFAULT_GROQ_MODELS if m != custom_model]
        else:
            self.models = list(DEFAULT_GROQ_MODELS)

        # 업비트 전용 키 엄격 조회 (공용 키 폴백 금지 - 키 격리 준수)
        resolved_key = (api_key or "").strip()
        if not resolved_key and self.exchange_scope == "upbit":
            resolved_key = os.getenv("UPBIT_GROQ_API_KEY", "").strip()
        self._api_key = resolved_key

        # 운영 통계 (메모리)
        self.total_calls = 0
        self.success_calls = 0
        self.failed_calls = 0
        self.last_call_ts = 0.0
        self.last_latency_sec = 0.0
        self.last_error = ""

    def _get_http_session(self) -> requests.Session:
        """스레드 안전하게 커넥션 풀이 적용된 requests.Session을 지연 생성·재사용한다."""
        with self._session_lock:
            if self._http_session is None:
                session = requests.Session()
                adapter = HTTPAdapter(
                    pool_connections=self._pool_maxsize,
                    pool_maxsize=self._pool_maxsize,
                )
                session.mount("https://", adapter)
                session.mount("http://", adapter)
                self._http_session = session
            return self._http_session

    def _http_post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: float,
    ) -> requests.Response:
        """프로덕션에서는 Session 커넥션 풀링을 사용하고, 단위 테스트의 requests.post 모킹을 존중한다."""
        if getattr(requests.post, "__module__", "") == "requests.api":
            return self._get_http_session().post(url, headers=headers, json=json, timeout=timeout)
        return requests.post(url, headers=headers, json=json, timeout=timeout)

    def _post_with_market_attempt_log(
        self, url: str, *, headers: dict[str, str], json: dict[str, Any],
        timeout: float, task: str, model: str,
    ) -> requests.Response:
        """시장 인텔리전스의 전송 시도를 응답과 무관하게 구분해 기록한다."""
        if task != "market_intelligence":
            return self._http_post(url, headers=headers, json=json, timeout=timeout)

        started_at = datetime.now(UTC_TZ).isoformat(timespec="seconds")
        safe_model = model if model in DEFAULT_GROQ_MODELS else "other"
        status = "no_response"
        try:
            response = self._http_post(url, headers=headers, json=json, timeout=timeout)
            if type(response.status_code) is int and 100 <= response.status_code <= 599:
                status = str(response.status_code)
            return response
        finally:
            try:
                logger.info(
                    "[Groq 시장 분석 HTTP 시도] 시작_UTC=%s 모델=%s 상태=%s",
                    started_at, safe_model, status,
                )
            except Exception:
                pass

    def close(self) -> None:
        """할당된 HTTP 커넥션 풀 세션을 안전하게 닫는다."""
        with self._session_lock:
            if self._http_session is not None:
                try:
                    self._http_session.close()
                finally:
                    self._http_session = None

    @staticmethod
    def _validate_schema(data: Any, schema: dict[str, Any]) -> bool:
        """ai_provider 공통 재귀 스키마 검증기(bool/NaN/Infinity 차단)를 재사용한다."""
        if not isinstance(data, dict):
            return False
        for field in schema.get("required", []):
            if field not in data or data[field] is None:
                return False
        try:
            from ai_provider import _validate_schema as shared_validate_schema
        except ImportError:
            from src.ai_provider import _validate_schema as shared_validate_schema
        return shared_validate_schema(data, schema)

    @staticmethod
    def _extract_usage_tokens(data: Any) -> tuple[int, int, int]:
        """Groq 응답의 usage 객체에서 토큰 사용량을 안전하게 추출한다."""
        if not isinstance(data, dict):
            return 0, 0, 0
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return 0, 0, 0
        p_tok = int(usage.get("prompt_tokens", 0) or 0)
        c_tok = int(usage.get("completion_tokens", 0) or 0)
        t_tok = int(usage.get("total_tokens", 0) or (p_tok + c_tok))
        return max(0, p_tok), max(0, c_tok), max(0, t_tok)

    def _record_telemetry(
        self,
        *,
        model: str,
        success: bool,
        latency_sec: float,
        task: str,
        error_kind: str = "",
        status_code: int | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        """일일 영속 텔레메트리에 호출 결과를 안전하게 기록한다."""
        try:
            GroqTelemetry.record_call(
                exchange_scope=self.exchange_scope,
                model=model,
                success=success,
                latency_sec=latency_sec,
                task=task,
                error_kind=error_kind,
                status_code=status_code,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )
        except Exception:
            pass

    def _handle_http_error(self, model: str, resp: Any) -> str:
        """HTTP 비정상 응답에 따른 오류 분류 및 쿨다운/지수 백오프 등록을 공통 처리한다."""
        status_code = resp.status_code
        err_code, err_msg = _extract_safe_error_info(resp)
        err_detail = f" ({err_code}: {err_msg[:80]})" if err_code or err_msg else ""

        if status_code == 404:
            self.set_model_cooldown(
                model,
                duration_sec=self.UNSUPPORTED_MODEL_COOLDOWN_SEC,
                reason="HTTP 404 미지원/종료 모델",
            )
            logger.info("Groq API 404 Model Not Found (모델 '%s' 미지원/종료) -> 다음 모델 폴백", model)
            return "MODEL_NOT_FOUND"

        if status_code == 429:
            retry_sec = _parse_retry_after_seconds(resp)
            if _is_daily_rate_limit_error(err_code, err_msg):
                self.set_model_cooldown(
                    model,
                    until_utc_midnight=True,
                    reason="429 일일 쿼터 소진 (UTC 자정까지)",
                )
            else:
                self.set_model_cooldown(
                    model,
                    duration_sec=retry_sec or self.RATE_LIMIT_DEFAULT_COOLDOWN_SEC,
                    reason=f"429 Rate Limit (Retry-After={retry_sec or 'None'})",
                )
            logger.info("Groq API 429 Rate Limit (모델: %s) -> 다음 모델 폴백", model)
            return "RATE_LIMIT_EXCEEDED"

        if status_code in (500, 502, 503, 504):
            backoff_sec, failures = self._compute_transient_backoff(
                model,
                base_sec=self.SERVER_ERROR_BASE_COOLDOWN_SEC,
            )
            self.set_model_cooldown(
                model,
                duration_sec=backoff_sec,
                reason=f"HTTP {status_code} 서버 일시 장애 (연속 {failures}회)",
            )
            logger.warning("Groq API 오류 HTTP %s%s (모델: %s)", status_code, err_detail, model)
            return f"HTTP_{status_code}"

        logger.warning("Groq API 오류 HTTP %s%s (모델: %s)", status_code, err_detail, model)
        return f"HTTP_{status_code}"

    @staticmethod
    def _summarize_skip_error(skip_reasons: list[str]) -> str:
        """모든 후보 모델이 사전 가드/쿨다운으로 스킵되었을 때의 대표 오류 코드를 결정한다."""
        if not skip_reasons:
            return "NO_MODELS"
        quota_reasons = {"RPD_LIMIT_REACHED", "TPD_LIMIT_REACHED", "QUOTA_EXHAUSTED"}
        if all(r in quota_reasons for r in skip_reasons):
            return "QUOTA_EXHAUSTED"
        if all(r == "COOLDOWN" for r in skip_reasons):
            return "ALL_MODELS_COOLING_DOWN"
        return "ALL_MODELS_UNAVAILABLE"

    @property
    def is_available(self) -> bool:
        """API 키가 설정되어 호출 가능한 상태인지 확인합니다."""
        return bool(self._api_key)

    def complete_json(
        self,
        prompt: str,
        *,
        system_instruction: str = "You are a professional crypto quant analyst. Always respond in valid JSON.",
        models: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        timeout: float | None = None,
        max_tokens: int = 2048,
        temperature: float = 0.2,
        reasoning_effort: str | None = None,
        for_emergency: bool = False,
        task: str = "general",
    ) -> GroqResult:
        """JSON 모드로 Groq를 호출하고 파싱된 dict를 반환합니다."""
        if not self.is_available:
            return GroqResult(
                value=None,
                model="",
                success=False,
                latency_sec=0.0,
                error_kind="API_KEY_MISSING",
            )

        candidate_models = models or self.models
        req_timeout = float(timeout if timeout is not None else self.timeout)
        safe_prompt = _prepare_groq_prompt(prompt)
        deadline = time.monotonic() + max(req_timeout * 2.5, 20.0)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        last_status: int | None = None
        last_error_kind = ""
        attempted_count = 0
        last_attempt_start = 0.0
        skip_reasons: list[str] = []

        for model in candidate_models:
            if attempted_count > 0 and time.monotonic() >= deadline:
                logger.warning("Groq API 폴백 시간 예산 초과로 잔여 모델 시도 중단")
                break

            allowed, skip_reason = self._check_model_availability(
                model,
                for_emergency=for_emergency,
            )
            if not allowed:
                skip_reasons.append(skip_reason)
                logger.info(
                    "[%s] Groq %s 사전 스킵 (%s) -> 차순위 모델 시도",
                    self.exchange_scope, model, skip_reason,
                )
                continue

            attempted_count += 1
            start_ts = time.time()
            last_attempt_start = start_ts
            self.total_calls += 1
            self.last_call_ts = start_ts

            payload: dict[str, Any] = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": safe_prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            resolved_effort = _resolve_reasoning_effort(
                model,
                task=task,
                reasoning_effort=reasoning_effort,
            )
            if resolved_effort:
                payload["reasoning_effort"] = resolved_effort

            try:
                resp = self._post_with_market_attempt_log(
                    self.API_URL,
                    headers=headers,
                    json=payload,
                    timeout=req_timeout, task=task, model=model,
                )
                if resp.status_code == 400 and "reasoning_effort" in payload:
                    err_code, err_msg = _extract_safe_error_info(resp)
                    if _should_retry_without_reasoning_effort(resp.status_code, err_code, err_msg, payload):
                        retry_payload = dict(payload)
                        retry_payload.pop("reasoning_effort", None)
                        resp = self._post_with_market_attempt_log(
                            self.API_URL,
                            headers=headers,
                            json=retry_payload,
                            timeout=req_timeout, task=task, model=model,
                        )

                latency = time.time() - start_ts
                self.last_latency_sec = latency
                last_status = resp.status_code

                if resp.status_code == 200:
                    self._reset_model_failure_count(model)
                    data = resp.json()
                    p_tok, c_tok, t_tok = self._extract_usage_tokens(data)
                    choices = data.get("choices", [])
                    if not choices:
                        last_error_kind = "EMPTY_CHOICES"
                        self.failed_calls += 1
                        self._record_telemetry(
                            model=model,
                            success=False,
                            latency_sec=latency,
                            task=task,
                            error_kind=last_error_kind,
                            status_code=resp.status_code,
                        )
                        continue

                    raw_content = choices[0].get("message", {}).get("content", "")
                    try:
                        from ai_provider import _parse_json_text as shared_parse_json_text
                    except ImportError:
                        from src.ai_provider import _parse_json_text as shared_parse_json_text
                    parsed_json = shared_parse_json_text(raw_content)
                    if parsed_json is None:
                        last_error_kind = "JSON_PARSE_ERROR"
                        self.failed_calls += 1
                        self._record_telemetry(
                            model=model,
                            success=False,
                            latency_sec=latency,
                            task=task,
                            error_kind=last_error_kind,
                            status_code=resp.status_code,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            total_tokens=t_tok,
                        )
                        continue

                    # 스키마 필수 필드 및 타입/enum 검증 (제공된 경우)
                    if schema and not self._validate_schema(parsed_json, schema):
                        last_error_kind = "SCHEMA_VALIDATION_FAILED"
                        self.failed_calls += 1
                        self._record_telemetry(
                            model=model,
                            success=False,
                            latency_sec=latency,
                            task=task,
                            error_kind=last_error_kind,
                            status_code=resp.status_code,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            total_tokens=t_tok,
                        )
                        continue

                    self.success_calls += 1
                    self.last_error = ""
                    self._record_telemetry(
                        model=model,
                        success=True,
                        latency_sec=latency,
                        task=task,
                        status_code=resp.status_code,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                    )
                    return GroqResult(
                        value=parsed_json,
                        model=model,
                        success=True,
                        latency_sec=latency,
                        status_code=resp.status_code,
                    )

                last_error_kind = self._handle_http_error(model, resp)
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=latency,
                    task=task,
                    error_kind=last_error_kind,
                    status_code=resp.status_code,
                )

            except requests.Timeout:
                last_error_kind = "TIMEOUT"
                backoff_sec, failures = self._compute_transient_backoff(
                    model,
                    base_sec=self.TIMEOUT_BASE_COOLDOWN_SEC,
                )
                self.set_model_cooldown(
                    model,
                    duration_sec=backoff_sec,
                    reason=f"API 호출 타임아웃 (서버 무응답, 연속 {failures}회)",
                )
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    task=task,
                    error_kind=last_error_kind,
                )
                logger.warning("Groq API 타임아웃 (%ss, 모델: %s)", req_timeout, model)
            except Exception as exc:
                last_error_kind = "NETWORK_ERROR"
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    task=task,
                    error_kind=last_error_kind,
                )
                logger.warning("Groq API 호출 예외 (%s): %s", model, exc)

        if attempted_count == 0:
            last_error_kind = self._summarize_skip_error(skip_reasons)

        self.last_error = last_error_kind
        return GroqResult(
            value=None,
            model=candidate_models[-1] if candidate_models else "",
            success=False,
            latency_sec=0.0 if attempted_count == 0 else max(0.0, time.time() - last_attempt_start),
            error_kind=last_error_kind,
            status_code=last_status,
        )

    def complete_text(
        self,
        prompt: str,
        *,
        system_instruction: str = "You are a professional crypto quant analyst. Always respond in high quality markdown.",
        models: list[str] | None = None,
        timeout: float | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
        reasoning_effort: str | None = None,
        for_emergency: bool = False,
        task: str = "general",
    ) -> GroqResult:
        """텍스트/마크다운 형식으로 Groq를 호출하고 결과 문자열을 반환합니다."""
        if not self.is_available:
            return GroqResult(
                value=None,
                model="",
                success=False,
                latency_sec=0.0,
                error_kind="API_KEY_MISSING",
            )

        candidate_models = models or self.models
        req_timeout = float(timeout if timeout is not None else self.timeout)
        safe_prompt = _prepare_groq_prompt(prompt)
        deadline = time.monotonic() + max(req_timeout * 2.5, 20.0)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        last_status: int | None = None
        last_error_kind = ""
        attempted_count = 0
        last_attempt_start = 0.0
        skip_reasons: list[str] = []

        for model in candidate_models:
            if attempted_count > 0 and time.monotonic() >= deadline:
                logger.warning("Groq API 폴백 시간 예산 초과로 잔여 모델 시도 중단")
                break

            allowed, skip_reason = self._check_model_availability(
                model,
                for_emergency=for_emergency,
            )
            if not allowed:
                skip_reasons.append(skip_reason)
                logger.info(
                    "[%s] Groq %s 사전 스킵 (%s) -> 차순위 모델 시도",
                    self.exchange_scope, model, skip_reason,
                )
                continue

            attempted_count += 1
            start_ts = time.time()
            last_attempt_start = start_ts
            self.total_calls += 1
            self.last_call_ts = start_ts

            payload: dict[str, Any] = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": safe_prompt},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            resolved_effort = _resolve_reasoning_effort(
                model,
                task=task,
                reasoning_effort=reasoning_effort,
            )
            if resolved_effort:
                payload["reasoning_effort"] = resolved_effort

            try:
                resp = self._post_with_market_attempt_log(
                    self.API_URL,
                    headers=headers,
                    json=payload,
                    timeout=req_timeout, task=task, model=model,
                )
                if resp.status_code == 400 and "reasoning_effort" in payload:
                    err_code, err_msg = _extract_safe_error_info(resp)
                    if _should_retry_without_reasoning_effort(resp.status_code, err_code, err_msg, payload):
                        retry_payload = dict(payload)
                        retry_payload.pop("reasoning_effort", None)
                        resp = self._post_with_market_attempt_log(
                            self.API_URL,
                            headers=headers,
                            json=retry_payload,
                            timeout=req_timeout, task=task, model=model,
                        )

                latency = time.time() - start_ts
                self.last_latency_sec = latency
                last_status = resp.status_code

                if resp.status_code == 200:
                    self._reset_model_failure_count(model)
                    data = resp.json()
                    p_tok, c_tok, t_tok = self._extract_usage_tokens(data)
                    choices = data.get("choices", [])
                    if not choices:
                        last_error_kind = "EMPTY_CHOICES"
                        self.failed_calls += 1
                        self._record_telemetry(
                            model=model,
                            success=False,
                            latency_sec=latency,
                            task=task,
                            error_kind=last_error_kind,
                            status_code=resp.status_code,
                        )
                        continue

                    raw_content = choices[0].get("message", {}).get("content", "")
                    if not raw_content or not raw_content.strip():
                        last_error_kind = "EMPTY_CONTENT"
                        self.failed_calls += 1
                        self._record_telemetry(
                            model=model,
                            success=False,
                            latency_sec=latency,
                            task=task,
                            error_kind=last_error_kind,
                            status_code=resp.status_code,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            total_tokens=t_tok,
                        )
                        continue

                    self.success_calls += 1
                    self.last_error = ""
                    self._record_telemetry(
                        model=model,
                        success=True,
                        latency_sec=latency,
                        task=task,
                        status_code=resp.status_code,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                    )
                    return GroqResult(
                        value=raw_content.strip(),
                        model=model,
                        success=True,
                        latency_sec=latency,
                        status_code=resp.status_code,
                    )

                last_error_kind = self._handle_http_error(model, resp)
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=latency,
                    task=task,
                    error_kind=last_error_kind,
                    status_code=resp.status_code,
                )

            except requests.Timeout:
                last_error_kind = "TIMEOUT"
                backoff_sec, failures = self._compute_transient_backoff(
                    model,
                    base_sec=self.TIMEOUT_BASE_COOLDOWN_SEC,
                )
                self.set_model_cooldown(
                    model,
                    duration_sec=backoff_sec,
                    reason=f"API 호출 타임아웃 (서버 무응답, 연속 {failures}회)",
                )
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    task=task,
                    error_kind=last_error_kind,
                )
                logger.warning("Groq API 타임아웃 (%ss, 모델: %s)", req_timeout, model)
            except Exception as exc:
                last_error_kind = "NETWORK_ERROR"
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    task=task,
                    error_kind=last_error_kind,
                )
                logger.warning("Groq API 호출 예외 (%s): %s", model, exc)

        if attempted_count == 0:
            last_error_kind = self._summarize_skip_error(skip_reasons)

        self.last_error = last_error_kind
        return GroqResult(
            value=None,
            model=candidate_models[-1] if candidate_models else "",
            success=False,
            latency_sec=0.0 if attempted_count == 0 else max(0.0, time.time() - last_attempt_start),
            error_kind=last_error_kind,
            status_code=last_status,
        )

    def get_stats(self) -> dict[str, Any]:
        """외부 모니터링을 위한 호출 통계를 반환합니다."""
        return {
            "available": self.is_available,
            "total_calls": self.total_calls,
            "success_calls": self.success_calls,
            "failed_calls": self.failed_calls,
            "last_call_ts": self.last_call_ts,
            "last_latency_sec": round(self.last_latency_sec, 3),
            "last_error": self.last_error,
        }
