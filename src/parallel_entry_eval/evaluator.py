"""단일 모델 Gemini 병행 평가 호출기 및 엄격한 응답 스키마 검증기."""

from __future__ import annotations

import json
import time
from typing import Any, Callable

import requests

from . import PROMPT_VERSION, SCHEMA_VERSION
from .config import ParallelEvalConfig
from .selector import FORBIDDEN_PRIVATE_KEYS
from .store import ParallelEvalStore

ALLOWED_VERDICTS = frozenset({"진입 우호", "관망", "정보 부족"})

SYSTEM_INSTRUCTION = (
    "너는 암호화폐 현물 매매 후보의 연구용 병행 평가 보조기다. "
    "실거래 주문이나 잔고에는 접근하지 않으며, 제공된 공개 시장 확정봉 데이터와 파생 지표만 사용해 판단한다. "
    "반드시 JSON 객체만 출력하고, verdict는 '진입 우호', '관망', '정보 부족' 중 하나만 사용한다. "
    "근거 코드(reason_codes)와 입력에 존재하는 근거 값(evidence_values)을 함께 제시한다. "
    "미래 가격이나 외부 정보를 추측하지 말고, 정보가 부족하면 '정보 부족'을 반환한다."
)


def _assert_no_private_keys(obj: Any, path: str = "") -> None:
    """프롬프트 페이로드에 비공개/민감 키가 섞이지 않았는지 재귀 검사한다."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k) in FORBIDDEN_PRIVATE_KEYS:
                raise ValueError(f"FORBIDDEN_PRIVATE_KEY:{path}{k}")
            _assert_no_private_keys(v, f"{path}{k}.")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_private_keys(item, f"{path}[{idx}].")


def build_eval_prompt(input_snapshot: dict[str, Any]) -> str:
    """공개 시장 데이터와 확정봉 지표만으로 구성된 평가 프롬프트를 생성한다."""
    _assert_no_private_keys(input_snapshot)
    body = json.dumps(input_snapshot, ensure_ascii=False, sort_keys=True)
    return (
        f"[PROMPT_VERSION={PROMPT_VERSION} SCHEMA_VERSION={SCHEMA_VERSION}]\n"
        "아래는 판단 시각까지 확정된 업비트 공개 시장 데이터와 지표 스냅샷이다.\n"
        "반드시 다음 JSON 스키마로만 응답하라:\n"
        '{"verdict": "진입 우호" | "관망" | "정보 부족", "reason_codes": ["CODE_1"], "evidence_values": {"지표명": 값}}\n'
        f"INPUT_SNAPSHOT={body}"
    )


def validate_eval_response(raw_text: str) -> tuple[bool, dict[str, Any], str]:
    """Gemini 응답을 엄격히 검증한다. 잘못된 응답은 절대 '관망'으로 변환하지 않는다."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return False, {}, "EMPTY_RESPONSE"
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False, {}, "INVALID_JSON"
    if not isinstance(data, dict):
        return False, {}, "RESPONSE_NOT_OBJECT"

    verdict = data.get("verdict")
    if not isinstance(verdict, str) or verdict not in ALLOWED_VERDICTS:
        return False, {}, "INVALID_VERDICT"

    reason_codes = data.get("reason_codes")
    if not isinstance(reason_codes, list) or not reason_codes or not all(isinstance(x, str) and x.strip() for x in reason_codes):
        return False, {}, "INVALID_REASON_CODES"

    evidence_values = data.get("evidence_values")
    if not isinstance(evidence_values, dict):
        return False, {}, "INVALID_EVIDENCE_VALUES"

    return True, {
        "verdict": verdict,
        "reason_codes": [str(x).strip()[:64] for x in reason_codes[:10]],
        "evidence_values": evidence_values,
    }, "OK"


def _extract_gemini_text(response_json: dict[str, Any]) -> str:
    candidates = response_json.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    content = candidates[0].get("content", {}) if isinstance(candidates[0], dict) else {}
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list) or not parts:
        return ""
    text = parts[0].get("text", "") if isinstance(parts[0], dict) else ""
    return text if isinstance(text, str) else ""


def evaluate_pending_candidates(
    *,
    config: ParallelEvalConfig,
    store: ParallelEvalStore,
    max_items: int = 20,
    now_fn: Callable[[], float] = time.time,
    http_post: Callable[..., Any] = requests.post,
) -> dict[str, Any]:
    """선정된 EVAL 후보를 단일 모델 Gemini로 평가하고 영속 기록한다.

    - 모델 목록 조회, 자동 재시도, 다른 모델 폴백 없음.
    - HTTP 호출 직전에 PT 기준 원자적 예산 차감.
    - 429 발생 시 해당 PT 날짜의 추가 호출 즉시 중단.
    """
    ok, cfg_reason = config.validate_gemini_config()
    if not ok:
        return {"ok": False, "reason": cfg_reason, "processed": 0, "results": []}

    candidates = store.get_pending_eval_candidates(limit=max(1, int(max_items)))
    results: list[dict[str, Any]] = []
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{config.gemini_model}:generateContent"

    for cand in candidates:
        candidate_key = cand["candidate_key"]
        prompt = build_eval_prompt(cand["input_snapshot"])
        now_ts = float(now_fn())

        # 예산 저장소 오류 시 호출을 중단(fail-closed).
        reservation = store.reserve_request_slot(
            candidate_key=candidate_key,
            now_ts=now_ts,
            daily_limit=config.daily_request_limit,
            min_interval_seconds=config.min_interval_seconds,
        )
        if not reservation.allowed:
            results.append({"candidate_key": candidate_key, "status": "SKIPPED_QUOTA", "reason": reservation.reason})
            # 429 차단/일일 소진이면 루프를 즉시 종료한다.
            if reservation.reason in ("QUOTA_BLOCKED_429", "QUOTA_EXHAUSTED"):
                break
            continue

        started = time.monotonic()
        status = "FAILED_HTTP"
        verdict = None
        reason_codes: list[str] = []
        evidence_values: dict[str, Any] = {}
        raw_schema_valid = False
        http_status: int | None = None
        error_code = ""

        try:
            payload = {
                "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "responseMimeType": "application/json",
                    "maxOutputTokens": 512,
                },
            }
            resp = http_post(
                endpoint,
                headers={
                    "x-goog-api-key": config.gemini_api_key,
                    "x-goog-user-project": config.gemini_project_id,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=config.request_timeout_seconds,
            )
            http_status = int(getattr(resp, "status_code", 0) or 0)
            if http_status == 429:
                status = "FAILED_429"
                error_code = "HTTP_429"
                store.mark_429_blocked(pt_date=reservation.pt_date, reason="HTTP_429_RATE_LIMITED", now_ts=float(now_fn()))
            elif http_status != 200:
                status = "FAILED_HTTP"
                error_code = f"HTTP_{http_status}"
            else:
                body = resp.json()
                raw_text = _extract_gemini_text(body if isinstance(body, dict) else {})
                valid, parsed, err = validate_eval_response(raw_text)
                if valid:
                    status = "SUCCESS"
                    verdict = parsed["verdict"]
                    reason_codes = parsed["reason_codes"]
                    evidence_values = parsed["evidence_values"]
                    raw_schema_valid = True
                else:
                    status = "FAILED_INVALID"
                    error_code = err
        except requests.Timeout:
            status = "FAILED_TIMEOUT"
            error_code = "TIMEOUT"
        except Exception as exc:
            status = "FAILED_HTTP"
            error_code = type(exc).__name__
        finally:
            latency_ms = round((time.monotonic() - started) * 1000.0, 2)
            completed_ts = float(now_fn())
            store.finalize_attempt(
                attempt_id=reservation.attempt_id,
                status=status,
                http_status=http_status,
                error_code=error_code,
                completed_at=completed_ts,
            )
            store.record_judgment({
                "candidate_key": candidate_key,
                "attempt_id": reservation.attempt_id,
                "model_id": config.gemini_model,
                "prompt_version": config.prompt_version,
                "schema_version": config.schema_version,
                "status": status,
                "verdict": verdict,
                "reason_codes": reason_codes,
                "evidence_values": evidence_values,
                "raw_schema_valid": raw_schema_valid,
                "http_status": http_status,
                "latency_ms": latency_ms,
                "error_code": error_code,
                "judged_at": completed_ts,
            })

        results.append({
            "candidate_key": candidate_key,
            "status": status,
            "verdict": verdict,
            "error_code": error_code,
            "http_status": http_status,
        })
        if status == "FAILED_429":
            break

    return {"ok": True, "reason": "DONE", "processed": len(results), "results": results}
