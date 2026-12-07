"""로컬 Ollama 기반 읽기 전용 LLM Provider 경계입니다.

- 실매매 의사결정 경로(trading_runtime, trading_orchestrator, strategy_engine, order_safety)에서는
  절대 참조하지 않는 읽기 전용 관찰자(Read-Only Observer) 전용 클라이언트입니다.
- 외부 SDK 없이 requests로 Ollama의 /api/chat 및 /api/tags 엔드포인트를 호출합니다.
- 24GB 통합 메모리 환경(Mac mini)에서 트레이딩 봇과 안전하게 공존할 수 있도록
  동시 추론 직렬화 락, num_ctx 상한, keep_alive 자동 언로드, 타임아웃 방어를 기본 적용합니다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

try:
    from src.local_llm_telemetry import LocalLLMTelemetry
except ImportError:
    from local_llm_telemetry import LocalLLMTelemetry

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_LLM_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_LOCAL_LLM_MODEL = "qwen3.5:9b"
DEFAULT_LOCAL_LLM_TIMEOUT_SEC = 25.0
DEFAULT_LOCAL_LLM_NUM_CTX = 8192
DEFAULT_LOCAL_LLM_KEEP_ALIVE = "5m"
MAX_LOCAL_LLM_PROMPT_CHARS = 18000

# Mac mini 24GB RAM 환경에서 복수 백그라운드 워커가 동시에 추론을 걸어 스왑이 발생하지 않도록 직렬화한다.
_INFERENCE_SERIAL_LOCK = threading.Lock()


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "enable", "enabled"}


def _parse_float_env(name: str, default: float, *, minimum: float = 1.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return max(minimum, val)
    except ValueError:
        return default


def _parse_int_env(name: str, default: int, *, minimum: int = 512) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(float(raw.strip()))
        return max(minimum, val)
    except ValueError:
        return default


def _prepare_prompt(prompt: str, max_chars: int = MAX_LOCAL_LLM_PROMPT_CHARS) -> str:
    """과도하게 긴 프롬프트로 인한 KV 캐시 급증 및 응답 지연을 막기 위해 앞뒤를 보존해 축약한다."""
    text = str(prompt or "")
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.6)
    tail_len = max(0, max_chars - head_len - 64)
    return text[:head_len] + "\n\n... [중략: 로컬 LLM 컨텍스트 보호] ...\n\n" + text[-tail_len:]


def strip_thinking_and_fences(raw_text: str) -> str:
    """Qwen 계열의 <think>...</think> 블록 및 마크다운 코드 펜스를 안전하게 제거한다."""
    text = str(raw_text or "").strip()
    if not text:
        return ""
    # 닫힌 <think>...</think> 블록 제거
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    # 닫히지 않은 <think> 잔여물 방어
    if "<think>" in text.lower():
        text = re.split(r"<think>", text, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    # 마크다운 코드 펜스(```json ... ```) 제거
    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()
    return text


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """정제된 응답에서 첫 번째 유효 JSON 객체를 안전하게 추출한다."""
    cleaned = strip_thinking_and_fences(raw_text)
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _validate_required_schema(data: dict[str, Any], schema: dict[str, Any] | None) -> bool:
    """JSON 스키마의 필수 키와 기본 타입을 경량 검증한다."""
    if not isinstance(data, dict):
        return False
    if not isinstance(schema, dict):
        return True
    required = schema.get("required") or []
    for key in required:
        if key not in data or data[key] is None:
            return False
    properties = schema.get("properties") or {}
    for key, spec in properties.items():
        if key not in data or not isinstance(spec, dict):
            continue
        expected_type = spec.get("type")
        val = data[key]
        if expected_type == "string" and not isinstance(val, str):
            return False
        if expected_type == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            return False
        if expected_type == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            return False
        if expected_type == "boolean" and not isinstance(val, bool):
            return False
        if expected_type == "array" and not isinstance(val, list):
            return False
        if expected_type == "object" and not isinstance(val, dict):
            return False
        enum_vals = spec.get("enum")
        if isinstance(enum_vals, list) and enum_vals and val not in enum_vals:
            return False
    return True


@dataclass(frozen=True)
class LocalLLMResult:
    """로컬 LLM 호출 결과(민감정보 및 원문 덤프 비노출)."""

    value: dict[str, Any] | str | None
    model: str
    success: bool
    latency_sec: float
    error_kind: str = ""
    status_code: int | None = None


class LocalLLMProvider:
    """로컬 Ollama(/api/chat) 기반 경량 Provider."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        num_ctx: int | None = None,
        keep_alive: str | None = None,
        health_ttl_sec: float = 60.0,
    ) -> None:
        self.enabled = _parse_bool_env("LOCAL_LLM_ENABLED", True) if enabled is None else bool(enabled)
        resolved_url = (base_url or os.getenv("LOCAL_LLM_BASE_URL") or DEFAULT_LOCAL_LLM_BASE_URL).strip()
        self.base_url = resolved_url.rstrip("/")
        self.model = (model or os.getenv("LOCAL_LLM_MODEL") or DEFAULT_LOCAL_LLM_MODEL).strip()
        self.timeout = (
            float(timeout)
            if timeout is not None
            else _parse_float_env("LOCAL_LLM_TIMEOUT_SEC", DEFAULT_LOCAL_LLM_TIMEOUT_SEC, minimum=2.0)
        )
        self.num_ctx = (
            int(num_ctx)
            if num_ctx is not None
            else _parse_int_env("LOCAL_LLM_NUM_CTX", DEFAULT_LOCAL_LLM_NUM_CTX, minimum=1024)
        )
        self.keep_alive = (keep_alive or os.getenv("LOCAL_LLM_KEEP_ALIVE") or DEFAULT_LOCAL_LLM_KEEP_ALIVE).strip()
        self.health_ttl_sec = max(5.0, float(health_ttl_sec))

        self._health_lock = threading.Lock()
        self._health_cached_ok: bool | None = None
        self._health_cached_at: float = 0.0

    def is_available(self, *, force_check: bool = False) -> bool:
        """Ollama 서버와 대상 모델의 가용 상태를 짧게 확인한다 (캐시 적용)."""
        if not self.enabled or not self.base_url or not self.model:
            return False

        now = time.monotonic()
        with self._health_lock:
            if (
                not force_check
                and self._health_cached_ok is not None
                and (now - self._health_cached_at) < self.health_ttl_sec
            ):
                return self._health_cached_ok

        ok = False
        try:
            res = requests.get(f"{self.base_url}/api/tags", timeout=1.5)
            if res.status_code == 200:
                payload = res.json()
                models = payload.get("models") if isinstance(payload, dict) else []
                names = {
                    str(item.get("name", "")).strip()
                    for item in (models or [])
                    if isinstance(item, dict)
                }
                # 태그 생략(예: qwen3.5:9b vs qwen3.5:9b-...) 호환 허용 (설치된 모델이 없으면 False)
                ok = bool(names) and ((self.model in names) or any(n.startswith(self.model) for n in names))
        except Exception as exc:
            logger.debug("로컬 Ollama 헬스체크 실패 (폴백 유지): %s", exc)
            ok = False

        with self._health_lock:
            self._health_cached_ok = ok
            self._health_cached_at = time.monotonic()
        return ok

    def _post_chat(
        self,
        prompt: str,
        *,
        system_instruction: str,
        fmt: dict[str, Any] | str | None,
        timeout: float,
        temperature: float,
        max_tokens: int | None,
    ) -> tuple[str | None, float, str, int | None]:
        started_at = time.monotonic()
        if not self.enabled:
            return None, 0.0, "DISABLED", None

        safe_prompt = _prepare_prompt(prompt)
        options: dict[str, Any] = {
            "num_ctx": self.num_ctx,
            "temperature": float(temperature),
        }
        if max_tokens is not None and max_tokens > 0:
            options["num_predict"] = int(max_tokens)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": safe_prompt},
            ],
            "stream": False,
            # Qwen 3.5 계열의 장시간 추론 토큰을 억제하여 JSON/요약 응답 속도와 형식을 안정화한다.
            "think": False,
            "keep_alive": self.keep_alive,
            "options": options,
        }
        if fmt is not None:
            payload["format"] = fmt

        url = f"{self.base_url}/api/chat"
        try:
            with _INFERENCE_SERIAL_LOCK:
                # 락 대기 시간을 제외하고 실제 추론 소요 시간만 측정한다.
                started_at = time.monotonic()
                res = requests.post(url, json=payload, timeout=timeout)
            elapsed = round(time.monotonic() - started_at, 3)
            if res.status_code != 200:
                return None, elapsed, f"HTTP_{res.status_code}", res.status_code
            data = res.json()
            message = data.get("message") if isinstance(data, dict) else None
            content = str(message.get("content", "")).strip() if isinstance(message, dict) else ""
            if not content:
                return None, elapsed, "EMPTY_RESPONSE", res.status_code
            return content, elapsed, "", res.status_code
        except requests.Timeout:
            elapsed = round(time.monotonic() - started_at, 3)
            return None, elapsed, "TIMEOUT", None
        except requests.RequestException as exc:
            elapsed = round(time.monotonic() - started_at, 3)
            logger.debug("로컬 Ollama 요청 실패 (%s): %s", self.model, exc)
            return None, elapsed, "CONNECTION_ERROR", None
        except (ValueError, KeyError) as exc:
            elapsed = round(time.monotonic() - started_at, 3)
            logger.debug("로컬 Ollama 응답 디코딩 실패 (%s): %s", self.model, exc)
            return None, elapsed, "DECODE_ERROR", None

    def get_monitoring_status(self, *, check_health: bool = False) -> dict[str, Any]:
        """대시보드 모니터링용 로컬 LLM 설정·가용 상태·일일 사용량 스냅샷을 반환한다."""
        available = self.is_available() if check_health else bool(self._health_cached_ok)
        snapshot = LocalLLMTelemetry.get_snapshot()
        return {
            **snapshot,
            "enabled": self.enabled,
            "model": self.model,
            "base_url": self.base_url,
            "num_ctx": self.num_ctx,
            "keep_alive": self.keep_alive,
            "timeout_sec": self.timeout,
            "available": bool(self.enabled and available),
            "health_checked": bool(check_health or self._health_cached_ok is not None),
        }

    def _record_telemetry(
        self,
        *,
        task: str,
        success: bool,
        latency_sec: float,
        error_kind: str = "",
        prompt_chars: int = 0,
        response_chars: int = 0,
    ) -> None:
        try:
            LocalLLMTelemetry.record_call(
                model=self.model,
                success=success,
                latency_sec=latency_sec,
                task=task,
                error_kind=error_kind,
                prompt_chars=prompt_chars,
                response_chars=response_chars,
            )
        except Exception:
            pass

    def complete_json(
        self,
        prompt: str,
        *,
        schema: dict[str, Any] | None = None,
        system_instruction: str = "당신은 한국어로 간결하고 정확하게 요약하는 시장 브리핑 분석가입니다. 반드시 유효한 JSON 객체로만 응답하세요.",
        timeout: float | None = None,
        temperature: float = 0.1,
        max_tokens: int | None = 512,
        task: str = "general",
    ) -> LocalLLMResult:
        """JSON 스키마를 강제해 로컬 Ollama에서 구조화된 JSON 객체를 생성한다."""
        req_timeout = float(timeout if timeout is not None else self.timeout)
        fmt: dict[str, Any] | str = schema if isinstance(schema, dict) else "json"
        safe_prompt = _prepare_prompt(prompt)
        content, elapsed, err_kind, status_code = self._post_chat(
            safe_prompt,
            system_instruction=system_instruction,
            fmt=fmt,
            timeout=req_timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if not content:
            err = err_kind or "EMPTY_RESPONSE"
            self._record_telemetry(
                task=task,
                success=False,
                latency_sec=elapsed,
                error_kind=err,
                prompt_chars=len(safe_prompt),
            )
            return LocalLLMResult(
                value=None,
                model=self.model,
                success=False,
                latency_sec=elapsed,
                error_kind=err,
                status_code=status_code,
            )

        parsed = _extract_json_object(content)
        if parsed is None or not _validate_required_schema(parsed, schema):
            self._record_telemetry(
                task=task,
                success=False,
                latency_sec=elapsed,
                error_kind="SCHEMA_VALIDATION_FAILED",
                prompt_chars=len(safe_prompt),
                response_chars=len(content),
            )
            return LocalLLMResult(
                value=None,
                model=self.model,
                success=False,
                latency_sec=elapsed,
                error_kind="SCHEMA_VALIDATION_FAILED",
                status_code=status_code,
            )

        self._record_telemetry(
            task=task,
            success=True,
            latency_sec=elapsed,
            prompt_chars=len(safe_prompt),
            response_chars=len(content),
        )
        return LocalLLMResult(
            value=parsed,
            model=self.model,
            success=True,
            latency_sec=elapsed,
            error_kind="",
            status_code=status_code,
        )

    def complete_text(
        self,
        prompt: str,
        *,
        system_instruction: str = "당신은 전문 퀀트 리포트 작성자입니다. 제공된 사실 데이터만 사용해 한국어 마크다운으로 작성하세요.",
        timeout: float | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = 2048,
        task: str = "general",
    ) -> LocalLLMResult:
        """일일 퀀트 리포트 및 수동 종목 분석 보고서용 한국어 텍스트를 생성한다."""
        req_timeout = float(timeout if timeout is not None else max(self.timeout, 45.0))
        safe_prompt = _prepare_prompt(prompt)
        content, elapsed, err_kind, status_code = self._post_chat(
            safe_prompt,
            system_instruction=system_instruction,
            fmt=None,
            timeout=req_timeout,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if not content:
            err = err_kind or "EMPTY_RESPONSE"
            self._record_telemetry(
                task=task,
                success=False,
                latency_sec=elapsed,
                error_kind=err,
                prompt_chars=len(safe_prompt),
            )
            return LocalLLMResult(
                value=None,
                model=self.model,
                success=False,
                latency_sec=elapsed,
                error_kind=err,
                status_code=status_code,
            )

        cleaned = strip_thinking_and_fences(content)
        if not cleaned:
            self._record_telemetry(
                task=task,
                success=False,
                latency_sec=elapsed,
                error_kind="EMPTY_AFTER_CLEANUP",
                prompt_chars=len(safe_prompt),
                response_chars=len(content),
            )
            return LocalLLMResult(
                value=None,
                model=self.model,
                success=False,
                latency_sec=elapsed,
                error_kind="EMPTY_AFTER_CLEANUP",
                status_code=status_code,
            )

        self._record_telemetry(
            task=task,
            success=True,
            latency_sec=elapsed,
            prompt_chars=len(safe_prompt),
            response_chars=len(cleaned),
        )
        return LocalLLMResult(
            value=cleaned,
            model=self.model,
            success=True,
            latency_sec=elapsed,
            error_kind="",
            status_code=status_code,
        )
