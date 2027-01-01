"""읽기 전용 관찰 작업용 Gemini Flash-Lite 어댑터입니다.

- 실매매 의사결정 경로(진입·청산·주문·리스크 게이트)에서는 사용하지 않는 관찰자 전용 경계입니다.
- 트레이딩 경로와 동일한 Flash-Lite 2종과 쿼터 가드(`GeminiTelemetry`)를 재사용합니다.
- 관찰 호출은 총 쿼터가 `is_tight`(70%) 구간에 들어서면 자발적으로 건너뛰어
  실매매 분석용 헤드룸(95% 게이트)을 보호하고, Groq·수치 템플릿 폴백으로 넘깁니다.
- 모든 HTTP 시도는 호출자별 `task`를 컨텍스트로 `GeminiTelemetry`에 기록되어
  트레이딩 호출과 분리 집계됩니다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import requests

try:
    from src.gemini_telemetry import GeminiTelemetry
except ImportError:
    from gemini_telemetry import GeminiTelemetry

logger = logging.getLogger(__name__)

GEMINI_OBSERVER_CANDIDATE_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)
GEMINI_OBSERVER_ENV_KEYS: tuple[str, ...] = ("UPBIT_GEMINI_API_KEY", "GEMINI_API_KEY")
GEMINI_OBSERVER_GENERATE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
MAX_OBSERVER_PROMPT_CHARS = 18000


@dataclass(frozen=True)
class ObserverResult:
    """관찰용 Gemini 호출 결과(키·원문 전체는 보관하지 않음)."""

    value: dict[str, Any] | str | None
    model: str
    success: bool
    latency_sec: float
    error_kind: str = ""
    status_code: int | None = None


def get_observer_api_key() -> str:
    """관찰 작업용 Gemini API 키를 반환한다(업비트 전용 우선)."""
    for name in GEMINI_OBSERVER_ENV_KEYS:
        raw = os.getenv(name, "").strip()
        if raw:
            return raw
    return ""


DEFAULT_OBSERVER_MAX_QUOTA_PCT = 0.70
MIN_OBSERVER_MAX_QUOTA_PCT = 0.05
MAX_OBSERVER_MAX_QUOTA_PCT = 0.90


def observer_max_quota_pct() -> float:
    """관찰 호출이 멈추는 총 쿼터 사용률 상한을 반환한다.

    2026-12-25~31 운영 주간 실측 기준(평시 합산 약 12%, 스파이크 약 23%,
    Gemini 429 제로)에 맞춘 기본 70%이며, `GEMINI_OBSERVER_MAX_QUOTA_PCT`
    환경변수로 독립 조정한다. 트레이딩 `is_tight`(70% 압축)·`is_critical`
    (90% 차단)선과 결합하지 않도록 5%~90%로 클램프한다.
    """
    raw = os.getenv("GEMINI_OBSERVER_MAX_QUOTA_PCT", "").strip()
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_OBSERVER_MAX_QUOTA_PCT
    if val != val:  # NaN 방어
        return DEFAULT_OBSERVER_MAX_QUOTA_PCT
    return min(MAX_OBSERVER_MAX_QUOTA_PCT, max(MIN_OBSERVER_MAX_QUOTA_PCT, val))


def observer_quota_relaxed() -> bool:
    """관찰 호출을 허용할 만큼 총 쿼터에 여유가 있는지 확인한다.

    총 사용률이 `observer_max_quota_pct()` 이상이면 관찰 호출을 생략하고
    폴백으로 넘겨 실매매 분석 쿼터를 보호한다. 텔레메트리 조회 실패 시에는
    모델별 `can_call_model` 가드에 판단을 위임하므로 True를 반환한다.
    """
    try:
        budget = GeminiTelemetry.get_daily_quota_budget()
    except Exception as exc:
        logger.debug("관찰 쿼터 여유 조회 실패 (모델별 가드로 위임): %s", exc)
        return True
    if not isinstance(budget, dict):
        return True
    try:
        calls = float(budget.get("api_calls", 0) or 0)
        limit = float(budget.get("quota_limit", 0) or 0)
    except (TypeError, ValueError):
        return True
    if limit <= 0:
        return True
    return (calls / limit) < observer_max_quota_pct()


def _prepare_prompt(prompt: str, max_chars: int = MAX_OBSERVER_PROMPT_CHARS) -> str:
    """과도하게 긴 프롬프트를 앞뒤 보존 방식으로 축약한다."""
    text = str(prompt or "")
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.6)
    tail_len = max(0, max_chars - head_len - 64)
    return text[:head_len] + "\n\n... [중략: 관찰 프롬프트 길이 보호] ...\n\n" + text[-tail_len:]


def _extract_response_text(payload: Any) -> tuple[str | None, str]:
    """generateContent 응답에서 본문 텍스트와 종료 사유를 추출한다."""
    if not isinstance(payload, dict):
        return None, ""
    candidates = payload.get("candidates", [])
    if not candidates or not isinstance(candidates[0], dict):
        return None, ""
    first = candidates[0]
    finish_reason = str(first.get("finishReason") or "STOP").upper()
    parts = first.get("content", {}).get("parts", []) if isinstance(first.get("content"), dict) else []
    if not parts or not isinstance(parts[0], dict):
        return None, finish_reason
    text = str(parts[0].get("text", "") or "").strip()
    if not text:
        return None, finish_reason
    return text, finish_reason


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """응답 텍스트에서 첫 번째 유효 JSON 객체를 추출한다."""
    text = str(raw_text or "").strip()
    if not text:
        return None
    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _post_generate(
    *,
    model: str,
    api_key: str,
    system_instruction: str,
    user_text: str,
    timeout: float,
    temperature: float,
    max_tokens: int | None,
    task: str,
) -> tuple[str | None, float, str, int | None]:
    """단일 후보 모델로 generateContent를 호출한다."""
    started_at = time.monotonic()
    url = GEMINI_OBSERVER_GENERATE_URL.format(model=model)
    body: dict[str, Any] = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"parts": [{"text": user_text}]}],
        "generationConfig": {"temperature": float(temperature)},
    }
    if max_tokens is not None and max_tokens > 0:
        body["generationConfig"]["maxOutputTokens"] = int(max_tokens)
    try:
        res = requests.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=body,
            timeout=timeout,
        )
    except requests.Timeout:
        elapsed = round(time.monotonic() - started_at, 3)
        try:
            GeminiTelemetry.record_http_attempt(model, task, "generate_content", None, "exception")
        except Exception:
            pass
        return None, elapsed, "TIMEOUT", None
    except requests.RequestException as exc:
        elapsed = round(time.monotonic() - started_at, 3)
        logger.debug("관찰 Gemini 요청 실패 (%s): %s", model, exc)
        try:
            GeminiTelemetry.record_http_attempt(model, task, "generate_content", None, "exception")
        except Exception:
            pass
        return None, elapsed, "CONNECTION_ERROR", None
    elapsed = round(time.monotonic() - started_at, 3)
    try:
        GeminiTelemetry.record_http_attempt(model, task, "generate_content", res.status_code)
    except Exception as exc:
        logger.debug("관찰 Gemini 시도 기록 예외 (%s): %s", model, exc)
    if res.status_code != 200:
        if res.status_code == 429:
            return None, elapsed, "RATE_LIMIT_EXCEEDED", res.status_code
        return None, elapsed, f"HTTP_{res.status_code}", res.status_code
    try:
        payload = res.json()
    except ValueError:
        return None, elapsed, "DECODE_ERROR", res.status_code
    text, _finish_reason = _extract_response_text(payload)
    if not text:
        return None, elapsed, "EMPTY_RESPONSE", res.status_code
    return text, elapsed, "", res.status_code


def _call_observer_models(
    *,
    prompt: str,
    system_instruction: str,
    timeout: float,
    temperature: float,
    max_tokens: int | None,
    task: str,
    models: tuple[str, ...] = GEMINI_OBSERVER_CANDIDATE_MODELS,
) -> tuple[str | None, str, float, str, int | None]:
    """쿼터 가드를 통과한 후보 모델을 순서대로 시도한다."""
    api_key = get_observer_api_key()
    if not api_key:
        return None, "", 0.0, "NO_API_KEY", None
    if not observer_quota_relaxed():
        return None, "", 0.0, "QUOTA_TIGHT_OBSERVER_SKIP", None
    safe_prompt = _prepare_prompt(prompt)
    last_error = "GEMINI_OBSERVER_FAILED"
    for model in models:
        try:
            if not GeminiTelemetry.can_call_model(model, for_emergency_exit=False):
                last_error = "QUOTA_GUARDED"
                continue
        except Exception as exc:
            logger.debug("관찰 Gemini 쿼터 가드 조회 예외 (%s): %s", model, exc)
        text, elapsed, err_kind, status_code = _post_generate(
            model=model,
            api_key=api_key,
            system_instruction=system_instruction,
            user_text=safe_prompt,
            timeout=timeout,
            temperature=temperature,
            max_tokens=max_tokens,
            task=task,
        )
        if text:
            return text, model, elapsed, "", status_code
        last_error = err_kind or last_error
    return None, "", 0.0, last_error, None


def complete_text(
    prompt: str,
    *,
    system_instruction: str = "당신은 암호화폐 퀀트 수석 분석가입니다. 제공된 팩트 수치만 바탕으로 한국어 마크다운 보고서를 작성하세요.",
    timeout: float = 20.0,
    temperature: float = 0.2,
    max_tokens: int | None = 3072,
    task: str = "general",
) -> ObserverResult:
    """관찰용 리포트 문장을 Gemini Flash-Lite로 생성한다."""
    text, model, elapsed, err_kind, status_code = _call_observer_models(
        prompt=prompt,
        system_instruction=system_instruction,
        timeout=max(2.0, float(timeout)),
        temperature=temperature,
        max_tokens=max_tokens,
        task=task,
    )
    if not text or len(text.strip()) < 200:
        return ObserverResult(
            value=None,
            model=model,
            success=False,
            latency_sec=elapsed,
            error_kind=err_kind or "EMPTY_OR_SHORT_CONTENT",
            status_code=status_code,
        )
    return ObserverResult(
        value=text.strip(),
        model=model,
        success=True,
        latency_sec=elapsed,
        error_kind="",
        status_code=status_code,
    )


def complete_json(
    prompt: str,
    *,
    schema: dict[str, Any] | None = None,
    system_instruction: str = "당신은 한국어로 간결하고 정확하게 요약하는 시장 브리핑 분석가입니다. 반드시 유효한 JSON 객체로만 응답하세요.",
    timeout: float = 20.0,
    temperature: float = 0.1,
    max_tokens: int | None = 512,
    task: str = "general",
) -> ObserverResult:
    """관찰용 구조화 JSON을 Gemini Flash-Lite로 생성한다.

    스키마 강제·상호 제약 검증은 각 호출자의 기존 검증 함수가 담당하며,
    여기서는 JSON 객체 추출까지만 수행한다.
    """
    del schema  # 스키마 검증은 호출자(`validate_*`)가 수행한다.
    text, model, elapsed, err_kind, status_code = _call_observer_models(
        prompt=prompt,
        system_instruction=system_instruction,
        timeout=max(2.0, float(timeout)),
        temperature=temperature,
        max_tokens=max_tokens,
        task=task,
    )
    if not text:
        return ObserverResult(
            value=None,
            model=model,
            success=False,
            latency_sec=elapsed,
            error_kind=err_kind or "EMPTY_RESPONSE",
            status_code=status_code,
        )
    parsed = _extract_json_object(text)
    if parsed is None:
        return ObserverResult(
            value=None,
            model=model,
            success=False,
            latency_sec=elapsed,
            error_kind="JSON_PARSE_FAILED",
            status_code=status_code,
        )
    return ObserverResult(
        value=parsed,
        model=model,
        success=True,
        latency_sec=elapsed,
        error_kind="",
        status_code=status_code,
    )


class GeminiObserverProvider:
    """관찰 작업용 Gemini Provider.

    `complete_json`·`complete_text`·`is_available` 계약을 동일하게 제공해
    기존 호출부의 변경 범위를 최소화한다.
    """

    def __init__(self, *, timeout: float = 20.0) -> None:
        self.timeout = max(2.0, float(timeout))

    def is_available(self) -> bool:
        """API 키와 관찰 쿼터 여유가 있으면 True를 반환한다."""
        if not get_observer_api_key():
            return False
        if not observer_quota_relaxed():
            return False
        for model in GEMINI_OBSERVER_CANDIDATE_MODELS:
            try:
                if GeminiTelemetry.can_call_model(model, for_emergency_exit=False):
                    return True
            except Exception:
                continue
        return False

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
    ) -> ObserverResult:
        """구조화 JSON 생성을 모듈 함수에 위임한다."""
        return complete_json(
            prompt,
            schema=schema,
            system_instruction=system_instruction,
            timeout=float(timeout) if timeout is not None else self.timeout,
            temperature=temperature,
            max_tokens=max_tokens,
            task=task,
        )

    def complete_text(
        self,
        prompt: str,
        *,
        system_instruction: str = "당신은 암호화폐 퀀트 수석 분석가입니다. 제공된 팩트 수치만 바탕으로 한국어 마크다운 보고서를 작성하세요.",
        timeout: float | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = 3072,
        task: str = "general",
    ) -> ObserverResult:
        """리포트 문장 생성을 모듈 함수에 위임한다."""
        return complete_text(
            prompt,
            system_instruction=system_instruction,
            timeout=float(timeout) if timeout is not None else max(self.timeout, 20.0),
            temperature=temperature,
            max_tokens=max_tokens,
            task=task,
        )
