"""진입 후보 병행 평가의 환경 설정 및 실험 전용 자격 증명 검증 모듈."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from . import MAX_DAILY_REQUEST_LIMIT, PROMPT_VERSION, SCHEMA_VERSION, SELECTION_RULE_VERSION


def _parse_bool(value: str | None, default: bool = False) -> bool:
    """문자열 환경 변수를 보수적으로 bool로 변환한다."""
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _sha256_prefix(value: str) -> str:
    """민감 키 원문을 저장하거나 비교 로그에 남기지 않도록 해시 지문만 생성한다."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class ParallelEvalConfig:
    """병행 평가 독립 실행 프로세스 설정.

    실거래 키·프로젝트·모델 폴백을 자동 상속하지 않으며,
    기본적으로 비활성화(enabled=False) 상태를 유지한다.
    """

    enabled: bool = False
    exchange: str = "upbit"
    decision_db_path: str = ""
    eval_db_path: str = ""
    gemini_api_key: str = ""
    gemini_project_id: str = ""
    gemini_model: str = ""
    live_gemini_key_fingerprint: str = ""
    live_gemini_project_id: str = ""
    daily_request_limit: int = MAX_DAILY_REQUEST_LIMIT
    min_interval_seconds: float = 1800.0
    request_timeout_seconds: float = 20.0
    fee_rate_per_side: float = 0.0005
    slippage_rate_per_side: float = 0.0010
    selection_rule_version: str = SELECTION_RULE_VERSION
    prompt_version: str = PROMPT_VERSION
    schema_version: str = SCHEMA_VERSION

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ParallelEvalConfig:
        """환경 변수에서 병행 평가 설정을 읽는다.

        전용 변수(PARALLEL_EVAL_*)만 사용하며 공용 GEMINI_API_KEY나
        UPBIT_GEMINI_API_KEY는 폴백으로 읽지 않는다.
        """
        source = os.environ if env is None else env
        root = _default_project_root()
        default_decision_db = str(root / "data" / "upbit" / "trading_data.db")
        default_eval_db = str(root / "data" / "upbit" / "parallel_entry_eval.db")

        raw_limit = int(source.get("PARALLEL_EVAL_DAILY_LIMIT", str(MAX_DAILY_REQUEST_LIMIT)) or MAX_DAILY_REQUEST_LIMIT)
        # 일일 20회 상한은 설정값으로 완화할 수 없도록 하드캡을 적용한다.
        clamped_limit = max(0, min(MAX_DAILY_REQUEST_LIMIT, raw_limit))

        min_interval = max(0.0, float(source.get("PARALLEL_EVAL_MIN_INTERVAL_SECONDS", "1800") or 1800.0))
        timeout_sec = max(1.0, float(source.get("PARALLEL_EVAL_REQUEST_TIMEOUT_SECONDS", "20") or 20.0))
        fee_rate = max(0.0, float(source.get("PARALLEL_EVAL_FEE_RATE_PER_SIDE", "0.0005") or 0.0005))
        slippage_rate = max(0.0, float(source.get("PARALLEL_EVAL_SLIPPAGE_RATE_PER_SIDE", "0.0010") or 0.0010))

        # 실거래 키와 동일 여부만 판별하기 위해 지문만 보관하고 원문은 보유하지 않는다.
        live_key = str(source.get("UPBIT_GEMINI_API_KEY", "") or "").strip()
        live_project = str(
            source.get("UPBIT_GEMINI_PROJECT_ID", "")
            or source.get("GOOGLE_CLOUD_PROJECT", "")
            or ""
        ).strip()

        return cls(
            enabled=_parse_bool(source.get("PARALLEL_EVAL_ENABLED"), default=False),
            exchange=str(source.get("PARALLEL_EVAL_EXCHANGE", "upbit") or "upbit").strip().lower(),
            decision_db_path=str(source.get("PARALLEL_EVAL_DECISION_DB_PATH", default_decision_db) or default_decision_db),
            eval_db_path=str(source.get("PARALLEL_EVAL_DB_PATH", default_eval_db) or default_eval_db),
            gemini_api_key=str(source.get("PARALLEL_EVAL_GEMINI_API_KEY", "") or "").strip(),
            gemini_project_id=str(source.get("PARALLEL_EVAL_GEMINI_PROJECT_ID", "") or "").strip(),
            gemini_model=str(source.get("PARALLEL_EVAL_GEMINI_MODEL", "") or "").strip(),
            live_gemini_key_fingerprint=_sha256_prefix(live_key),
            live_gemini_project_id=live_project,
            daily_request_limit=clamped_limit,
            min_interval_seconds=min_interval,
            request_timeout_seconds=timeout_sec,
            fee_rate_per_side=fee_rate,
            slippage_rate_per_side=slippage_rate,
        )

    def validate_gemini_config(self) -> tuple[bool, str]:
        """실험 전용 Gemini 호출 자격 증명과 단일 모델 설정을 검증한다."""
        if not self.enabled:
            return False, "DISABLED"
        if not self.gemini_api_key:
            return False, "MISSING_PARALLEL_EVAL_GEMINI_API_KEY"
        if not self.gemini_project_id:
            return False, "MISSING_PARALLEL_EVAL_GEMINI_PROJECT_ID"
        if not self.gemini_model:
            return False, "MISSING_PARALLEL_EVAL_GEMINI_MODEL"
        if "," in self.gemini_model or " " in self.gemini_model:
            return False, "MULTIPLE_OR_INVALID_GEMINI_MODEL"
        if (
            self.live_gemini_key_fingerprint
            and _sha256_prefix(self.gemini_api_key) == self.live_gemini_key_fingerprint
        ):
            return False, "GEMINI_KEY_MATCHES_LIVE_KEY"
        if (
            self.live_gemini_project_id
            and self.gemini_project_id == self.live_gemini_project_id
        ):
            return False, "GEMINI_PROJECT_MATCHES_LIVE_PROJECT"
        if self.daily_request_limit <= 0 or self.daily_request_limit > MAX_DAILY_REQUEST_LIMIT:
            return False, "INVALID_DAILY_REQUEST_LIMIT"
        return True, "OK"
