"""Groq API를 활용한 초저지연 거시 시장 분석 Provider 경계입니다.

- 외부 추가 라이브러리 없이 requests를 통해 Groq의 OpenAI 호환 엔드포인트를 호출합니다.
- API 키 및 비밀정보는 로그와 결과 객체에 절대 노출하지 않습니다.
- JSON 모드와 스키마 검증, 그리고 모델 순차 폴백(gpt-oss-120b -> qwen3.8-27b -> gpt-oss-20b)을 지원합니다.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import requests

try:
    from groq_telemetry import GroqTelemetry
except ImportError:
    from src.groq_telemetry import GroqTelemetry

logger = logging.getLogger(__name__)

DEFAULT_GROQ_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
]

MAX_GROQ_PROMPT_CHARS = 18000


def _prepare_groq_prompt(prompt: str, max_chars: int = MAX_GROQ_PROMPT_CHARS) -> str:
    """컨텍스트 길이 초과(HTTP 400) 방지를 위해 과도하게 긴 프롬프트를 앞뒤 보존 방식으로 축약한다."""
    text = str(prompt or "")
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.6)
    tail_len = max(0, max_chars - head_len - 64)
    return text[:head_len] + "\n\n... [중략: 컨텍스트 길이 제한 보호] ...\n\n" + text[-tail_len:]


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

    def __init__(
        self,
        api_key: str | None = None,
        exchange_scope: str = "bithumb",
        models: list[str] | None = None,
        timeout: float = 8.0,
    ) -> None:
        self.exchange_scope = str(exchange_scope).lower()
        self.timeout = float(timeout)
        
        custom_model = os.getenv("GROQ_MODEL", "").strip()
        if models:
            self.models = list(models)
        elif custom_model:
            self.models = [custom_model] + [m for m in DEFAULT_GROQ_MODELS if m != custom_model]
        else:
            self.models = list(DEFAULT_GROQ_MODELS)

        # 거래소별 전용 키 엄격 조회 (공용 키 폴백 금지 - 키 격리 준수)
        resolved_key = (api_key or "").strip()
        if not resolved_key:
            if self.exchange_scope == "upbit":
                resolved_key = os.getenv("UPBIT_GROQ_API_KEY", "").strip()
            else:
                resolved_key = os.getenv("BITHUMB_GROQ_API_KEY", "").strip()
        self._api_key = resolved_key

        # 운영 통계 (메모리)
        self.total_calls = 0
        self.success_calls = 0
        self.failed_calls = 0
        self.last_call_ts = 0.0
        self.last_latency_sec = 0.0
        self.last_error = ""

    @staticmethod
    def _validate_schema(data: Any, schema: dict[str, Any]) -> bool:
        """필수 키, 타입 및 enum 제약을 로컬에서 검증한다."""
        if not isinstance(data, dict):
            return False
        for field in schema.get("required", []):
            if field not in data or data[field] is None:
                return False
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, spec in properties.items():
                if key not in data or not isinstance(spec, dict):
                    continue
                val = data[key]
                expected_type = spec.get("type")
                if expected_type == "string" and not isinstance(val, str):
                    return False
                if expected_type == "number" and not isinstance(val, (int, float)):
                    return False
                if expected_type == "integer" and (not isinstance(val, int) or isinstance(val, bool)):
                    return False
                if expected_type == "boolean" and not isinstance(val, bool):
                    return False
                if expected_type == "array" and not isinstance(val, list):
                    return False
                enum_vals = spec.get("enum")
                if isinstance(enum_vals, list) and val not in enum_vals:
                    return False
        return True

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

        for idx, model in enumerate(candidate_models):
            if idx > 0 and time.monotonic() >= deadline:
                logger.warning("Groq API 폴백 시간 예산 초과로 잔여 모델 시도 중단")
                break
            start_ts = time.time()
            self.total_calls += 1
            self.last_call_ts = start_ts

            payload: dict[str, Any] = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": safe_prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
                "max_tokens": 2048,
            }

            try:
                resp = requests.post(
                    self.API_URL,
                    headers=headers,
                    json=payload,
                    timeout=req_timeout,
                )
                latency = time.time() - start_ts
                self.last_latency_sec = latency
                last_status = resp.status_code

                if resp.status_code == 200:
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
                        parsed_json = json.loads(raw_content)
                    except json.JSONDecodeError:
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
                elif resp.status_code == 404:
                    last_error_kind = "MODEL_NOT_FOUND"
                    # 미지원 모델 감지 시 차순위 모델로 자동 폴백되므로 INFO 기록 (WARNING 도배 방지)
                    logger.info(f"Groq API 404 Model Not Found (모델 '{model}' 미지원/종료) -> 다음 모델 폴백")
                elif resp.status_code == 429:
                    last_error_kind = "RATE_LIMIT_EXCEEDED"
                    # 429 발생 시 다음 순위 모델로 자동 폴백되므로 정상 failover로 간주하여 INFO 기록 (WARNING 도배 방지)
                    logger.info(f"Groq API 429 Rate Limit (모델: {model}) -> 다음 모델 폴백")
                else:
                    last_error_kind = f"HTTP_{resp.status_code}"
                    err_detail = ""
                    try:
                        err_payload = resp.json().get("error", {})
                        err_code = err_payload.get("code") or err_payload.get("type") or ""
                        raw_msg = str(err_payload.get("message") or "")[:80]
                        err_detail = f" ({err_code}: {raw_msg})" if err_code or raw_msg else ""
                    except Exception:
                        pass
                    logger.warning(f"Groq API 오류 HTTP {resp.status_code}{err_detail} (모델: {model})")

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
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    task=task,
                    error_kind=last_error_kind,
                )
                logger.warning(f"Groq API 타임아웃 ({req_timeout}s, 모델: {model})")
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
                logger.warning(f"Groq API 호출 예외 ({model}): {exc}")

        self.last_error = last_error_kind
        return GroqResult(
            value=None,
            model=candidate_models[-1] if candidate_models else "",
            success=False,
            latency_sec=time.time() - self.last_call_ts,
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

        for idx, model in enumerate(candidate_models):
            if idx > 0 and time.monotonic() >= deadline:
                logger.warning("Groq API 폴백 시간 예산 초과로 잔여 모델 시도 중단")
                break
            start_ts = time.time()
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

            try:
                resp = requests.post(
                    self.API_URL,
                    headers=headers,
                    json=payload,
                    timeout=req_timeout,
                )
                latency = time.time() - start_ts
                self.last_latency_sec = latency
                last_status = resp.status_code

                if resp.status_code == 200:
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
                elif resp.status_code == 404:
                    last_error_kind = "MODEL_NOT_FOUND"
                    logger.info(f"Groq API 404 Model Not Found (모델 '{model}' 미지원/종료) -> 다음 모델 폴백")
                elif resp.status_code == 429:
                    last_error_kind = "RATE_LIMIT_EXCEEDED"
                    logger.info(f"Groq API 429 Rate Limit (모델: {model}) -> 다음 모델 폴백")
                else:
                    last_error_kind = f"HTTP_{resp.status_code}"
                    err_detail = ""
                    try:
                        err_payload = resp.json().get("error", {})
                        err_code = err_payload.get("code") or err_payload.get("type") or ""
                        raw_msg = str(err_payload.get("message") or "")[:80]
                        err_detail = f" ({err_code}: {raw_msg})" if err_code or raw_msg else ""
                    except Exception:
                        pass
                    logger.warning(f"Groq API 오류 HTTP {resp.status_code}{err_detail} (모델: {model})")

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
                self.failed_calls += 1
                self._record_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    task=task,
                    error_kind=last_error_kind,
                )
                logger.warning(f"Groq API 타임아웃 ({req_timeout}s, 모델: {model})")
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
                logger.warning(f"Groq API 호출 예외 ({model}): {exc}")

        self.last_error = last_error_kind
        return GroqResult(
            value=None,
            model=candidate_models[-1] if candidate_models else "",
            success=False,
            latency_sec=time.time() - self.last_call_ts,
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
