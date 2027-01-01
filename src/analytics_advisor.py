"""대시보드 [전략 분석] 퍼널·KPI 데이터 기반 읽기 전용 AI 진단 및 백테스트 파라미터 제안기입니다.

- AnalyticsService의 읽기 전용 집계(진입 필터 퍼널, 장기 KPI)와 현재 설정값만 입력으로 사용합니다.
- 실거래 설정(.env, StrategyPolicy), 주문, DB를 절대 수정하지 않습니다.
- BacktestRunner.CONFIG_TO_POLICY_MAP 및 COMMON_CONFIG_SCHEMA 양쪽에 모두 등록된
  5개 안전 파라미터만 candidate_params로 제안하며, 범위 및 상호 제약을 엄격 검증합니다.
- 관찰용 Gemini Flash-Lite(GeminiObserverProvider) 전용으로 동작하며,
  쿼터 부족·오류·스키마 불일치 시 결정론적 수치 기반 요약으로 폴백합니다(Fail-Open).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

from analytics_service import AnalyticsService
from backtest_runner import CONFIG_TO_POLICY_MAP
from gemini_observer import GeminiObserverProvider
from runtime_config import COMMON_CONFIG_SCHEMA
from strategy_engine import StrategyPolicy

logger = logging.getLogger(__name__)

# BacktestRunner와 COMMON_CONFIG_SCHEMA 양쪽에서 지원하는 제안 허용 파라미터(화이트리스트)
ADVISOR_ALLOWED_KEYS: tuple[str, ...] = tuple(
    key for key in CONFIG_TO_POLICY_MAP.keys() if key in COMMON_CONFIG_SCHEMA
)

ADVISOR_CACHE_TTL_SEC = 300.0
ADVISOR_REFRESH_COOLDOWN_SEC = 30.0
ADVISOR_MIN_SCANS = 20
ADVISOR_MIN_TRADES = 3
ADVISOR_TIMEOUT_SEC = 25.0

MAX_SUMMARY_CHARS = 200
MAX_BOTTLENECKS = 3
MAX_PROPOSALS = 3
MAX_HINTS = 3

VALID_AREAS: tuple[str, ...] = ("entry", "exit", "regime", "time")
VALID_CONFIDENCE: tuple[str, ...] = ("HIGH", "MEDIUM", "LOW")
_CONFIDENCE_RANK = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}

ADVISOR_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summary", "bottlenecks", "proposed_changes", "observation_only_hints"],
    "properties": {
        "summary": {"type": "string"},
        "bottlenecks": {"type": "array"},
        "proposed_changes": {"type": "array"},
        "observation_only_hints": {"type": "array"},
    },
}

SYSTEM_INSTRUCTION = (
    "당신은 암호화폐 퀀트 전략 진단 분석가입니다. "
    "제공된 퍼널·KPI 통계와 현재 파라미터 범위만 근거로 진단하고, "
    "실거래 변경이 아닌 7일 비교 백테스트용 제안 JSON 객체 하나만 한국어로 반환하세요. "
    "없는 수치를 지어내거나 허용 범위 밖의 파라미터를 제안하지 마세요."
)

DATA_NOTICE_KO = "읽기 전용 기록 기반 AI 진단이며 실거래 설정을 변경하지 않습니다."


def _sanitize_text(value: Any, max_len: int) -> str:
    cleaned = str(value or "")
    cleaned = cleaned.replace("```", " ")
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def get_current_backtest_params() -> dict[str, float]:
    """실제 런타임 설정(CommonConfigManager) 우선, 미조회 시 StrategyPolicy/기본값으로 허용 5개 파라미터를 반환한다."""
    params: dict[str, float] = {}
    live_settings: dict[str, Any] = {}
    try:
        from runtime_config import CommonConfigManager
        live_settings = CommonConfigManager().get_all_settings() or {}
    except Exception:
        live_settings = {}
    for cfg_key in ADVISOR_ALLOWED_KEYS:
        field_def = COMMON_CONFIG_SCHEMA[cfg_key]
        policy_attr = CONFIG_TO_POLICY_MAP[cfg_key]
        live_item = live_settings.get(cfg_key)
        raw = (
            live_item.get("value")
            if isinstance(live_item, dict) and live_item.get("value") is not None
            else getattr(StrategyPolicy, policy_attr, field_def.default)
        )
        val = _safe_float(raw)
        if val is None:
            val = float(field_def.default)
        params[cfg_key] = round(val, 4)
    return params


def build_sanitized_advisor_payload(
    *,
    exchange: str,
    days: int,
    funnel: dict[str, Any],
    kpi: dict[str, Any],
    current_params: dict[str, float],
) -> dict[str, Any]:
    """민감·절대 금액을 제외하고 LLM 진단에 필요한 핵심 통계 요약만 추출한다."""
    stages = [
        {
            "label": str(s.get("label") or s.get("key") or ""),
            "count": int(s.get("count") or 0),
            "pct": round(float(s.get("pct") or 0.0), 2),
        }
        for s in (funnel.get("stages") or [])[:8]
        if isinstance(s, dict)
    ]
    top_reasons = [
        {
            "label": str(r.get("label") or ""),
            "count": int(r.get("count") or 0),
            "pct": round(float(r.get("pct") or 0.0), 2),
            "hint": str(r.get("hint") or ""),
        }
        for r in (funnel.get("top_block_reasons") or [])[:6]
        if isinstance(r, dict)
    ]
    summary = kpi.get("summary") if isinstance(kpi.get("summary"), dict) else {}

    def _slim_group(items: Any, limit: int = 5) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in (items or [])[:limit]:
            if not isinstance(item, dict):
                continue
            out.append({
                "label": str(item.get("label") or ""),
                "count": int(item.get("count") or 0),
                "win_rate_pct": round(float(item.get("win_rate_pct") or 0.0), 1),
                "avg_pnl_pct": round(float(item.get("avg_pnl_pct") or 0.0), 2),
            })
        return out

    allowed_ranges = {
        key: {
            "label": COMMON_CONFIG_SCHEMA[key].label,
            "current": current_params.get(key),
            "min": COMMON_CONFIG_SCHEMA[key].min_val,
            "max": COMMON_CONFIG_SCHEMA[key].max_val,
        }
        for key in ADVISOR_ALLOWED_KEYS
    }

    return {
        "exchange": exchange,
        "days": days,
        "funnel": {
            "total_scans": int(funnel.get("total_scans") or 0),
            "buy_executed": int(funnel.get("buy_executed") or 0),
            "stages": stages,
            "top_block_reasons": top_reasons,
        },
        "kpi": {
            "total_trades": int(summary.get("total_trades") or 0),
            "win_rate_pct": round(float(summary.get("win_rate_pct") or 0.0), 1),
            "avg_pnl_pct": round(float(summary.get("avg_pnl_pct") or 0.0), 2),
            "profit_factor": summary.get("profit_factor"),
            "by_exit_reason": _slim_group(kpi.get("by_exit_reason"), 6),
            "by_regime": _slim_group(kpi.get("by_regime"), 5),
            "by_hold_duration": _slim_group(kpi.get("by_hold_duration"), 5),
            "by_hour_block": _slim_group(kpi.get("by_hour_block"), 6),
        },
        "allowed_backtest_params": allowed_ranges,
    }


def build_advisor_prompt(payload: dict[str, Any]) -> str:
    """정제된 퍼널·KPI 페이로드를 로컬 LLM 프롬프트로 변환한다."""
    data_json = json.dumps(payload, ensure_ascii=False)
    allowed_keys = ", ".join(ADVISOR_ALLOWED_KEYS)
    return (
        "아래 전략 진단 통계를 분석해 7일 비교 백테스트용 파라미터 변경안을 JSON 객체 하나로만 응답하세요.\n\n"
        f"[진단 데이터]\n{data_json}\n\n"
        "[응답 JSON 규칙]\n"
        f"- summary: 핵심 진단 요약 ({MAX_SUMMARY_CHARS}자 이내)\n"
        f"- bottlenecks: 최대 {MAX_BOTTLENECKS}개 배열. 각 원소: "
        '{"area":"entry|exit|regime|time","title":"제목","evidence":"수치 근거"}\n'
        f"- proposed_changes: 최대 {MAX_PROPOSALS}개 배열. 반드시 다음 허용 키만 사용: {allowed_keys}\n"
        '  각 원소: {"key":"키명","proposed_value":숫자,"reason":"제안 근거","confidence":"HIGH|MEDIUM|LOW"}\n'
        "  허용 범위(min~max) 밖 값, 현재 값과 동일한 값, MIN_ALT_ALLOC_PCT > MAX_ALT_ALLOC_PCT 충돌은 금지.\n"
        f"- observation_only_hints: 최대 {MAX_HINTS}개 문자열 배열. 백테스트 미지원 진입 필터 등 참고 관측 사항.\n"
        "- 제공된 수치만 사용하고 없는 수치는 지어내지 마세요.\n"
    )


def validate_advisor_output(
    raw: Any,
    current_params: dict[str, float],
) -> dict[str, Any] | None:
    """LLM 진단 결과를 화이트리스트·허용 범위·상호 제약·길이 상한 기준으로 검증한다."""
    if not isinstance(raw, dict):
        return None
    summary = _sanitize_text(raw.get("summary"), MAX_SUMMARY_CHARS)
    if not summary:
        return None

    bottlenecks: list[dict[str, str]] = []
    for item in (raw.get("bottlenecks") or []):
        if not isinstance(item, dict):
            continue
        area = str(item.get("area") or "entry").strip().lower()
        if area not in VALID_AREAS:
            area = "entry"
        title = _sanitize_text(item.get("title"), 80)
        evidence = _sanitize_text(item.get("evidence"), 140)
        if title:
            bottlenecks.append({"area": area, "title": title, "evidence": evidence})
        if len(bottlenecks) >= MAX_BOTTLENECKS:
            break

    proposals_by_key: dict[str, dict[str, Any]] = {}
    for item in (raw.get("proposed_changes") or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip().upper()
        if key not in ADVISOR_ALLOWED_KEYS:
            continue
        field_def = COMMON_CONFIG_SCHEMA[key]
        proposed_val = _safe_float(item.get("proposed_value"))
        if proposed_val is None:
            continue
        min_v = float(field_def.min_val) if field_def.min_val is not None else float("-inf")
        max_v = float(field_def.max_val) if field_def.max_val is not None else float("inf")
        if proposed_val < min_v or proposed_val > max_v:
            continue
        current_val = float(current_params.get(key, field_def.default))
        if abs(proposed_val - current_val) < 1e-6:
            continue
        confidence = str(item.get("confidence") or "LOW").strip().upper()
        if confidence not in VALID_CONFIDENCE:
            confidence = "LOW"
        reason = _sanitize_text(item.get("reason"), 140)
        if not reason:
            continue
        proposals_by_key[key] = {
            "key": key,
            "label": field_def.label,
            "current_value": round(current_val, 4),
            "proposed_value": round(proposed_val, 4),
            "reason": reason,
            "confidence": confidence,
        }
        if len(proposals_by_key) >= MAX_PROPOSALS:
            break

    # 상호 제약: MIN_ALT_ALLOC_PCT <= MAX_ALT_ALLOC_PCT
    eff_min = proposals_by_key["MIN_ALT_ALLOC_PCT"]["proposed_value"] if "MIN_ALT_ALLOC_PCT" in proposals_by_key else current_params.get("MIN_ALT_ALLOC_PCT", 0.0)
    eff_max = proposals_by_key["MAX_ALT_ALLOC_PCT"]["proposed_value"] if "MAX_ALT_ALLOC_PCT" in proposals_by_key else current_params.get("MAX_ALT_ALLOC_PCT", 1.0)
    if eff_min > eff_max:
        if "MIN_ALT_ALLOC_PCT" in proposals_by_key and "MAX_ALT_ALLOC_PCT" in proposals_by_key:
            min_rank = _CONFIDENCE_RANK[proposals_by_key["MIN_ALT_ALLOC_PCT"]["confidence"]]
            max_rank = _CONFIDENCE_RANK[proposals_by_key["MAX_ALT_ALLOC_PCT"]["confidence"]]
            drop_key = "MIN_ALT_ALLOC_PCT" if min_rank <= max_rank else "MAX_ALT_ALLOC_PCT"
            proposals_by_key.pop(drop_key, None)
        elif "MIN_ALT_ALLOC_PCT" in proposals_by_key:
            proposals_by_key.pop("MIN_ALT_ALLOC_PCT", None)
        elif "MAX_ALT_ALLOC_PCT" in proposals_by_key:
            proposals_by_key.pop("MAX_ALT_ALLOC_PCT", None)

    hints: list[str] = []
    for raw_hint in (raw.get("observation_only_hints") or []):
        text = _sanitize_text(raw_hint, 140)
        if text:
            hints.append(text)
        if len(hints) >= MAX_HINTS:
            break

    return {
        "summary": summary,
        "bottlenecks": bottlenecks,
        "proposed_changes": list(proposals_by_key.values()),
        "observation_only_hints": hints,
    }


def build_rule_fallback_diagnosis(
    *,
    funnel: dict[str, Any],
    kpi: dict[str, Any],
    current_params: dict[str, float],
) -> dict[str, Any]:
    """관찰 Gemini 미가동·오류 시 결정론적 수치 기반 폴백 진단을 생성한다."""
    total_scans = int(funnel.get("total_scans") or 0)
    buy_executed = int(funnel.get("buy_executed") or 0)
    top_reasons = funnel.get("top_block_reasons") or []
    summary_kpi = kpi.get("summary") if isinstance(kpi.get("summary"), dict) else {}
    total_trades = int(summary_kpi.get("total_trades") or 0)
    win_rate = float(summary_kpi.get("win_rate_pct") or 0.0)
    avg_pnl = float(summary_kpi.get("avg_pnl_pct") or 0.0)

    pass_rate = (buy_executed / total_scans * 100.0) if total_scans > 0 else 0.0
    summary_text = (
        f"관찰 Gemini 미응답으로 수치 요약으로 대체합니다. "
        f"스캔 {total_scans}건 중 매수 승인 {buy_executed}건({pass_rate:.2f}%), "
        f"완료 거래 {total_trades}건 승률 {win_rate:.1f}%·평균 {avg_pnl:+.2f}%입니다."
    )
    bottlenecks: list[dict[str, str]] = []
    hints: list[str] = []

    if top_reasons and isinstance(top_reasons[0], dict):
        r0 = top_reasons[0]
        bottlenecks.append({
            "area": "entry",
            "title": f"상위 차단 사유: {_sanitize_text(r0.get('label'), 40)}",
            "evidence": f"{int(r0.get('count') or 0)}건 ({float(r0.get('pct') or 0.0):.1f}%)",
        })
        hints.append(
            f"차단 TOP 1({_sanitize_text(r0.get('label'), 40)})은 BacktestRunner 직접 비교 범위 외이므로 표본을 지속 관측하세요."
        )

    by_exit = kpi.get("by_exit_reason") or []
    if by_exit and isinstance(by_exit[0], dict):
        e0 = by_exit[0]
        bottlenecks.append({
            "area": "exit",
            "title": f"최다 청산 사유: {_sanitize_text(e0.get('label'), 40)}",
            "evidence": f"{int(e0.get('count') or 0)}건 · 승률 {float(e0.get('win_rate_pct') or 0.0):.1f}%",
        })

    by_regime = kpi.get("by_regime") or []
    if by_regime:
        worst = min(
            (g for g in by_regime if isinstance(g, dict)),
            key=lambda g: float(g.get("avg_pnl_pct") or 0.0),
            default=None,
        )
        if worst:
            bottlenecks.append({
                "area": "regime",
                "title": f"저성과 레짐: {_sanitize_text(worst.get('label'), 30)}",
                "evidence": f"{int(worst.get('count') or 0)}건 · 평균 {float(worst.get('avg_pnl_pct') or 0.0):+.2f}%",
            })

    hints.append("Gemini 쿼터 여유 확보 후 재진단하면 허용 5개 파라미터의 비교 백테스트 제안을 받을 수 있습니다.")
    return {
        "summary": _sanitize_text(summary_text, MAX_SUMMARY_CHARS),
        "bottlenecks": bottlenecks[:MAX_BOTTLENECKS],
        "proposed_changes": [],
        "observation_only_hints": hints[:MAX_HINTS],
        "current_params": current_params,
    }


class StrategyAnalyticsAdvisor:
    """퍼널·KPI 통계 기반 읽기 전용 로컬 LLM 전략 진단기."""

    def __init__(
        self,
        *,
        local_provider: Any = None,
        cache_ttl_sec: float = ADVISOR_CACHE_TTL_SEC,
        refresh_cooldown_sec: float = ADVISOR_REFRESH_COOLDOWN_SEC,
    ) -> None:
        self._local_provider = local_provider
        self.cache_ttl_sec = max(10.0, float(cache_ttl_sec))
        self.refresh_cooldown_sec = max(0.0, float(refresh_cooldown_sec))
        self._lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._last_refresh_at: dict[tuple[str, int], float] = {}

    def _get_provider(self) -> Any:
        if self._local_provider is None:
            self._local_provider = GeminiObserverProvider(timeout=ADVISOR_TIMEOUT_SEC)
        return self._local_provider

    def _build_response(
        self,
        *,
        status: str,
        exchange: str,
        days: int,
        source: str,
        model: str,
        cached: bool,
        current_params: dict[str, float],
        diagnosis: dict[str, Any],
        generated_at: float | None = None,
    ) -> dict[str, Any]:
        proposed_changes = diagnosis.get("proposed_changes") or []
        candidate_params = {
            item["key"]: item["proposed_value"]
            for item in proposed_changes
            if isinstance(item, dict) and "key" in item and "proposed_value" in item
        }
        return {
            "success": True,
            "status": status,
            "exchange": exchange,
            "days": days,
            "source": source,
            "model": model,
            "cached": cached,
            "generated_at": float(generated_at if generated_at is not None else time.time()),
            "data_notice": DATA_NOTICE_KO,
            "summary": diagnosis.get("summary", ""),
            "bottlenecks": diagnosis.get("bottlenecks", []),
            "current_params": current_params,
            "proposed_changes": proposed_changes,
            "candidate_params": candidate_params,
            "observation_only_hints": diagnosis.get("observation_only_hints", []),
            "backtest_payload_preview": {
                "exchange": exchange,
                "entry_type": "CONFIRMED",
                "days": 7,
                "current_params": current_params,
                "candidate_params": candidate_params,
            },
        }

    def diagnose(
        self,
        analytics_service: AnalyticsService,
        *,
        exchange: str = "upbit",
        days: int = 14,
        refresh: bool = False,
        current_params: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """퍼널·KPI를 조회해 캐시 또는 로컬 LLM으로 읽기 전용 진단을 반환한다."""
        ex = str(exchange or "upbit").strip().lower()
        days_val = int(days)
        funnel = analytics_service.get_entry_funnel(days=days_val)
        kpi = analytics_service.get_kpi_matrix(days=days_val)
        resolved_params = dict(current_params) if isinstance(current_params, dict) else get_current_backtest_params()

        total_scans = int(funnel.get("total_scans") or 0)
        kpi_summary = kpi.get("summary") if isinstance(kpi.get("summary"), dict) else {}
        total_trades = int(kpi_summary.get("total_trades") or 0)

        if total_scans < ADVISOR_MIN_SCANS and total_trades < ADVISOR_MIN_TRADES:
            return self._build_response(
                status="insufficient_data",
                exchange=ex,
                days=days_val,
                source="insufficient_data",
                model="",
                cached=False,
                current_params=resolved_params,
                diagnosis={
                    "summary": (
                        f"진단 표본이 부족합니다 (스캔 {total_scans}/{ADVISOR_MIN_SCANS}건, "
                        f"거래 {total_trades}/{ADVISOR_MIN_TRADES}건). 기간을 넓히거나 데이터 축적 후 다시 실행하세요."
                    ),
                    "bottlenecks": [],
                    "proposed_changes": [],
                    "observation_only_hints": ["표본이 충분하지 않아 로컬 LLM 추론을 생략했습니다."],
                },
            )

        cache_key = (
            ex,
            days_val,
            round(float(funnel.get("generated_at") or 0.0), 1),
            round(float(kpi.get("generated_at") or 0.0), 1),
        )
        refresh_key = (ex, days_val)
        now_mono = time.monotonic()

        with self._lock:
            cached_entry = self._cache.get(cache_key)
            if cached_entry is not None:
                cached_at, cached_payload = cached_entry
                age = now_mono - cached_at
                last_ref = self._last_refresh_at.get(refresh_key, 0.0)
                if age < self.cache_ttl_sec and (not refresh or (now_mono - last_ref) < self.refresh_cooldown_sec):
                    hit = dict(cached_payload)
                    hit["cached"] = True
                    return hit
            if refresh:
                self._last_refresh_at[refresh_key] = now_mono

        payload = build_sanitized_advisor_payload(
            exchange=ex,
            days=days_val,
            funnel=funnel,
            kpi=kpi,
            current_params=resolved_params,
        )
        prompt = build_advisor_prompt(payload)

        provider = self._get_provider()
        diagnosis: dict[str, Any] | None = None
        status = "fallback"
        source = "rule_fallback"
        model_name = ""

        try:
            avail_attr = getattr(provider, "is_available", None)
            is_avail = bool(avail_attr()) if callable(avail_attr) else bool(avail_attr if avail_attr is not None else True)
            if is_avail:
                result = provider.complete_json(
                    prompt,
                    schema=ADVISOR_RESPONSE_SCHEMA,
                    system_instruction=SYSTEM_INSTRUCTION,
                    timeout=ADVISOR_TIMEOUT_SEC,
                    task="analytics_advisor",
                )
                if getattr(result, "success", False):
                    validated = validate_advisor_output(getattr(result, "value", None), resolved_params)
                    if validated is not None:
                        diagnosis = validated
                        status = "ok"
                        source = "gemini"
                        model_name = str(getattr(result, "model", "") or "")
        except Exception as exc:
            logger.debug("전략 분석 AI 진단 호출 예외 (폴백 유지): %s", exc)

        if diagnosis is None:
            diagnosis = build_rule_fallback_diagnosis(
                funnel=funnel,
                kpi=kpi,
                current_params=resolved_params,
            )

        response = self._build_response(
            status=status,
            exchange=ex,
            days=days_val,
            source=source,
            model=model_name,
            cached=False,
            current_params=resolved_params,
            diagnosis=diagnosis,
        )
        with self._lock:
            # generated_at 기반 캐시 키가 무한 누적되지 않도록 최대 32건만 유지한다.
            if len(self._cache) >= 32:
                oldest_key = min(self._cache.items(), key=lambda item: item[1][0])[0]
                self._cache.pop(oldest_key, None)
            self._cache[cache_key] = (time.monotonic(), response)
        return response
