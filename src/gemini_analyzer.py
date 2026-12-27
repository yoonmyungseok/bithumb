import logging
import math
import os
import re
import threading
import time
from typing import Any, ClassVar

import requests


def _cache_market_snapshot(candles, orderbook):
    """거래량과 호가가 유효하지 않으면 안전하게 분석 캐시를 사용하지 않는다."""
    try:
        unit = orderbook["orderbook_units"][0]
        values = tuple(float(x) for x in (
            candles[0]["candle_acc_trade_volume"], orderbook["total_bid_size"],
            orderbook["total_ask_size"], unit["bid_price"], unit["ask_price"],
        ))
        return values if all(math.isfinite(x) and x > 0 for x in values) else None
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _cache_snapshot_matches(previous, current):
    """거래량·매수/매도 잔량 10%, 최우선 호가 0.5% 변화를 기준으로 재분석한다."""
    if previous is None or current is None:
        return False
    return all(abs(new / old - 1) < (0.10 if i < 3 else 0.005)
               for i, (old, new) in enumerate(zip(previous, current)))


def _rank_price_matches(previous, current):
    """가격 누락이나 0.5% 이상 변동은 순위 캐시를 무효화한다."""
    try:
        old, new = float(previous), float(current)
        return math.isfinite(old) and math.isfinite(new) and old > 0 and new > 0 and abs(new / old - 1) < 0.005
    except (TypeError, ValueError):
        return False


def _holding_eval_cache_matches(
    cached: dict[str, Any],
    *,
    current_price: float,
    dd_from_peak_pct: float,
    partial_tp_stage: int,
    market_snapshot: Any,
    max_price_change_ratio: float = 0.015,
    max_drawdown_worsen_pct: float = 1.5,
) -> bool:
    """보유 포지션 평가 캐시 재사용 시 가격·고점 대비 낙폭·분할익절 단계·호가/거래량 변화를 검증한다."""
    if not isinstance(cached, dict):
        return False
    if not _cache_snapshot_matches(cached.get("market_snapshot"), market_snapshot):
        return False
    try:
        cached_price = float(cached.get("price", 0.0) or 0.0)
        curr_price = float(current_price)
        if not (math.isfinite(cached_price) and math.isfinite(curr_price) and cached_price > 0 and curr_price > 0):
            return False
        if abs(curr_price / cached_price - 1.0) >= max_price_change_ratio:
            return False
    except (TypeError, ValueError):
        return False
    try:
        cached_dd = cached.get("dd_from_peak_pct")
        if cached_dd is None:
            return False
        cached_dd_f = float(cached_dd)
        if not (math.isfinite(cached_dd_f) and math.isfinite(dd_from_peak_pct)):
            return False
        # 고점 대비 낙폭이 1.5%p 이상 악화되면 급락 징후로 즉시 재평가한다.
        if dd_from_peak_pct <= (cached_dd_f - max_drawdown_worsen_pct):
            return False
    except (TypeError, ValueError):
        return False
    cached_stage = cached.get("partial_tp_stage")
    if cached_stage is not None and int(cached_stage) != int(partial_tp_stage or 0):
        return False
    return True


def _resolve_overheat_limits(candidate_type: str, btc_regime: str) -> dict[str, float]:
    """StrategyPolicy 단일 원천에서 AI 프롬프트와 사후 가드레일이 공유할 과열 임계값을 산출한다."""
    cand = str(candidate_type or "CONFIRMED").strip().upper()
    regime = str(btc_regime or "NORMAL").strip().upper()
    if cand == "MOMENTUM_BREAKOUT":
        return {
            "rsi_max": float(StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MAX),
            "pct_b_max": 0.95,
            "disp_max": 108.0,
        }
    if cand == "NEW_LISTING":
        return {
            "rsi_max": float(StrategyPolicy.NEW_LISTING_RSI_MAX),
            "pct_b_max": 0.95,
            "disp_max": 108.0,
        }
    if cand == "SWING":
        return {
            "rsi_max": float(StrategyPolicy.SWING_MAX_RSI),
            "pct_b_max": float(StrategyPolicy.SWING_MAX_PCT_B),
            "disp_max": 103.5 if regime == "RISK_OFF" else 105.0,
        }
    return {
        "rsi_max": float(StrategyPolicy.RSI_MAX_RISK_OFF if regime == "RISK_OFF" else StrategyPolicy.RSI_MAX_NORMAL),
        "pct_b_max": float(StrategyPolicy.PCT_B_MAX_RISK_OFF if regime == "RISK_OFF" else StrategyPolicy.PCT_B_MAX),
        "disp_max": 103.5 if regime == "RISK_OFF" else 105.0,
    }


def _safe_finite_float(value: Any, default: float = 0.0) -> float:
    """bool·NaN·Infinity를 차단하고 유한한 float만 반환한다."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _negative_cache_ttl_sec() -> float:
    """API 실패 음수 캐시 TTL(초) — 기본 60초, 10~300초 범위로 클램핑한다."""
    try:
        raw = float(os.getenv("GEMINI_NEGATIVE_CACHE_SEC", "60"))
    except (TypeError, ValueError):
        raw = 60.0
    return max(10.0, min(300.0, raw if math.isfinite(raw) else 60.0))

from ai_provider import AIProvider, AIProviderTelemetry, BaseGeminiProvider, GeminiProvider
from gemini_telemetry import GeminiTelemetry
from strategy_engine import (
    StrategyPolicy,
    get_alpha_buy_threshold,
    get_momentum_breakout_alpha_threshold,
    get_new_listing_alpha_threshold,
    get_shakeout_sweep_alpha_threshold,
    is_night_session,
)
from strategy_engine import (
    calculate_atr as se_calculate_atr,
)
from strategy_engine import (
    calculate_bollinger_bands as se_calculate_bollinger_bands,
)
from strategy_engine import (
    calculate_ema as se_calculate_ema,
)
from strategy_engine import (
    calculate_macd as se_calculate_macd,
)
from strategy_engine import (
    calculate_macd_acceleration as se_calculate_macd_acceleration,
)
from strategy_engine import (
    calculate_rsi as se_calculate_rsi,
)
from strategy_engine import (
    calculate_vwap as se_calculate_vwap,
)

logger = logging.getLogger(__name__)


# strict JSON Schema와 분석기 공통 응답 검증에 사용하는 계약이다.
ENTRY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["STATUS", "ACTION", "ENTRY_PRICE", "TARGET_PRICE", "STOP_LOSS", "ALLOC_PCT", "ALPHA_SCORE", "REASON"],
    "properties": {
        "STATUS": {"type": "string"}, "ACTION": {"type": "string", "enum": ["BUY", "SELL", "HOLD"]},
        "ENTRY_PRICE": {"type": "number"}, "TARGET_PRICE": {"type": "number"}, "STOP_LOSS": {"type": "number"},
        "ALLOC_PCT": {"type": "number"}, "ALPHA_SCORE": {"type": "integer"}, "REASON": {"type": "string"},
        "CONFIDENCE": {"type": "number"},
        "RED_FLAGS": {"type": "array", "items": {"type": "string"}},
    },
}
HOLDING_JSON_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["ACTION", "ADJUSTED_TARGET_PRICE", "ADJUSTED_STOP_LOSS", "CONFIDENCE", "REASON"],
    "properties": {
        "ACTION": {"type": "string", "enum": ["EMERGENCY_EXIT", "RUNNER_HOLD", "TIGHTEN_STOP", "HOLD"]},
        "ADJUSTED_TARGET_PRICE": {"type": "number"}, "ADJUSTED_STOP_LOSS": {"type": "number"},
        "CONFIDENCE": {"type": "integer"}, "REASON": {"type": "string"},
    },
}
# strict JSON Schema는 object 루트만 허용하므로 배열 응답은 래퍼 객체로 감싼다.
RANKING_JSON_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["rankings"],
    "properties": {
        "rankings": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["market", "rank", "tier", "score", "reason"],
                "properties": {
                    "market": {"type": "string"}, "rank": {"type": "integer"}, "tier": {"type": "string"},
                    "score": {"type": "number"}, "reason": {"type": "string"},
                },
            },
        },
    },
}
MACRO_JSON_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["regime", "risk_score", "recommended_cash_ratio", "summary", "action_guideline"],
    "properties": {
        "regime": {"type": "string", "enum": ["BULL_TREND", "NORMAL", "CAUTION_PULLBACK", "BEAR_REGIME", "CRASH"]},
        "risk_score": {"type": "integer"}, "recommended_cash_ratio": {"type": "number"},
        "summary": {"type": "string"}, "action_guideline": {"type": "string"},
    },
}


class GeminiAnalyzer:
    """
    AI Provider 연동 프로 퀀트 트레이딩 분석 엔진 v5.0
    - [7대 복합 팩터 앙상블]: MTF 1H + VWAP + MACD 가속도 + RSI + 볼린저 + 수급/오더북 + 볼륨 스파이크
    - [MTF 3중 정렬]: 1시간봉 대세 추세 + 5분봉 정밀 진입 타점 동시 분석
    - [VWAP 기관 수급 & MACD 가속도]: 스마트 머니 평단가 지지 및 모멘텀 확장 구간 정밀 포착
    - [호가창 & 체결강도 수급 분석]: 매수/매도 잔량비 + 실시간 매수체결강도(허매수벽 트랩 회피)
    - [ATR 변동성 & 이격도 퀀트]: MA5/MA20/MA60 이격도 + ATR 기반 동적 익절/손절선 산출
    - [대장주(BTC) 거시 환경 주입]: 비트코인 급락 위험 및 거시 추세 연동
    - [안정형 모델 라우터 & 무중단 로컬 퀀트 폴백]: Rate Limit 429 시 100% 로컬 앙상블 자율 전환
    """

    # 1. Fallback 기본 안정 모델 (503·타임아웃 전패 모델 배제 및 500 RPD Flash-Lite 순차 폴백 통일)
    FALLBACK_MODELS: ClassVar[list[str]] = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    # 하위 호환성을 위한 참조
    STABLE_MODELS = FALLBACK_MODELS

    # 브리핑 전용 Fallback 모델 (503·타임아웃 전패 모델 제거, 안정 Flash-Lite 2종 통일)
    BRIEFING_FALLBACK_MODELS: ClassVar[list[str]] = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    # 거시 레짐(Macro Regime) 정밀 진단 전용 Fallback 모델 (안정 Flash-Lite 2종 통일)
    MACRO_FALLBACK_MODELS: ClassVar[list[str]] = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    # 동적 감지된 모델 캐시 및 TTL (6시간)
    _CACHED_MODELS: ClassVar[list[str]] = []
    _CACHED_BRIEFING_MODELS: ClassVar[list[str]] = []
    _CACHED_MACRO_MODELS: ClassVar[list[str]] = []
    _MODELS_CACHED_AT: ClassVar[float] = 0.0
    _BRIEFING_MODELS_CACHED_AT: ClassVar[float] = 0.0
    _MACRO_MODELS_CACHED_AT: ClassVar[float] = 0.0
    _MODELS_CACHE_TTL: ClassVar[float] = 21600.0

    # 모델별 쿨다운(429/타임아웃) 및 블랙리스트(404/지원종료) 만료 시점 캐시 (전역 공유)
    _MODEL_COOLDOWNS: ClassVar[dict[str, float]] = {}
    _MODEL_BLACKLIST: ClassVar[dict[str, float]] = {}
    _CLASS_LOCK: ClassVar[threading.RLock] = threading.RLock()

    # 전역 인스턴스 간 공유되는 통합 AI 결과 캐시 (인스턴스 재생성 시에도 캐시 보존)
    _MACRO_DIAG_CACHE: ClassVar[dict[str, Any]] = {}
    _LAST_MACRO_DIAG_TS: ClassVar[float] = 0.0
    _MACRO_DIAG_LOCK: ClassVar[threading.RLock] = threading.RLock()
    _MACRO_DIAG_RUNNING: ClassVar[bool] = False
    _MACRO_DIAG_WORKER_THREAD: ClassVar[threading.Thread | None] = None
    _SCREENER_RANK_CACHE: ClassVar[dict[str, dict[str, Any]]] = {}
    _MARKET_AI_SCORE_CACHE: ClassVar[dict[str, dict[str, Any]]] = {}
    _HOLDING_EVAL_CACHE: ClassVar[dict[str, dict[str, Any]]] = {}
    _ANALYSIS_CACHE: ClassVar[dict[str, dict[str, Any]]] = {}
    # Session 커넥션 풀을 유지하기 위한 스코프·키별 공유 GroqProvider 캐시
    _GROQ_PROVIDERS: ClassVar[dict[str, tuple[str, Any]]] = {}

    @classmethod
    def clear_caches(cls) -> None:
        """단위 테스트 및 세션 재시작을 위한 AI 응답 캐시 초기화"""
        with cls._CLASS_LOCK:
            cls._CACHED_MODELS.clear()
            cls._CACHED_BRIEFING_MODELS.clear()
            cls._CACHED_MACRO_MODELS.clear()
            cls._MODELS_CACHED_AT = 0.0
            cls._BRIEFING_MODELS_CACHED_AT = 0.0
            cls._MACRO_MODELS_CACHED_AT = 0.0
            cls._MODEL_COOLDOWNS.clear()
            BaseGeminiProvider.clear_cooldowns()
            cls._MODEL_BLACKLIST.clear()
            cls._MACRO_DIAG_CACHE.clear()
            cls._LAST_MACRO_DIAG_TS = 0.0
            with cls._MACRO_DIAG_LOCK:
                cls._MACRO_DIAG_RUNNING = False
                cls._MACRO_DIAG_WORKER_THREAD = None
            cls._SCREENER_RANK_CACHE.clear()
            cls._MARKET_AI_SCORE_CACHE.clear()
            cls._HOLDING_EVAL_CACHE.clear()
            cls._ANALYSIS_CACHE.clear()
            for _, provider in list(cls._GROQ_PROVIDERS.values()):
                if hasattr(provider, "close"):
                    try:
                        provider.close()
                    except Exception:
                        pass
            cls._GROQ_PROVIDERS.clear()

    # 무료 티어 15 RPM(분당 15회) 준수를 위한 최소 호출 간격 제어 (최대 10 RPM으로 33% 안전 마진 확보)
    _LAST_CALL_TS: ClassVar[float] = 0.0
    _MIN_CALL_INTERVAL_SEC: ClassVar[float] = 6.0  # 최소 6.0초 간격 유지 (최대 10 RPM 수준으로 억제)

    # 전 모델 쿨다운 시 경고 로그 중복 폭발 억제 (3분당 최대 1회 경고)
    _LAST_ALL_COOLDOWN_LOG_TS: ClassVar[float] = 0.0
    _ALL_COOLDOWN_LOG_INTERVAL_SEC: ClassVar[float] = 180.0

    @classmethod
    def _wait_for_rate_limit(cls) -> None:
        """
        무료 티어 분당 호출 한도(15 RPM)를 안전하게 준수하기 위해 연속 호출 간격을 스로틀링합니다.
        락 점유 시간을 최소화하기 위해 대기 시간만 락 내부에서 계산하고 슬립은 락 외부에서 수행합니다.
        """
        sleep_needed = 0.0
        with cls._CLASS_LOCK:
            now = time.time()
            elapsed = now - cls._LAST_CALL_TS
            if elapsed < cls._MIN_CALL_INTERVAL_SEC:
                sleep_needed = cls._MIN_CALL_INTERVAL_SEC - elapsed
                cls._LAST_CALL_TS = now + sleep_needed
            else:
                cls._LAST_CALL_TS = now
        if sleep_needed > 0:
            time.sleep(sleep_needed)

    @staticmethod
    def _extract_text_from_response(res_json: dict[str, Any]) -> str | None:
        """Gemini API 응답 JSON에서 안전하게 텍스트를 추출 (IndexError/KeyError 방어)"""
        candidates = res_json.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return None
        content = candidates[0].get("content")
        if not isinstance(content, dict):
            return None
        parts = content.get("parts")
        if not isinstance(parts, list) or not parts:
            return None
        first_part = parts[0]
        if isinstance(first_part, dict) and "text" in first_part:
            return str(first_part["text"]).strip()
        return None

    @staticmethod
    def _record_http(
        model: str,
        context: str,
        endpoint: str = "generate_content",
        response: requests.Response | None = None,
        error_kind: str = "",
    ) -> None:
        """Google AI Studio와 동일하게 모든 HTTP 시도를 텔레메트리에 반영"""
        status_code = response.status_code if response is not None else None
        GeminiTelemetry.record_http_attempt(model, context, endpoint, status_code, error_kind)

    def _uses_upbit_gemini_telemetry(self) -> bool:
        """업비트 Gemini 쿼터·캐시 계측 사용 여부를 반환한다."""
        return getattr(self.provider, "exchange", "upbit") == "upbit"

    def _record_cache_hit(self, market: str, model: str = "cache") -> None:
        """업비트 캐시 계측을 GeminiTelemetry와 AIProviderTelemetry(설정된 경우)에 동기 기록한다."""
        if self._uses_upbit_gemini_telemetry():
            GeminiTelemetry.record_cache_hit(market)
            if getattr(AIProviderTelemetry, "_configured", False):
                try:
                    AIProviderTelemetry.record_cache_hit(
                        getattr(self.provider, "name", "gemini"),
                        getattr(self.provider, "exchange", "upbit"),
                        model,
                        market,
                    )
                except Exception:
                    pass

    @classmethod
    def _get_groq_provider(cls, exchange_scope: str = "upbit") -> Any | None:
        """업비트 전용 키(UPBIT_GROQ_API_KEY)가 설정된 경우 Session 풀이 유지되는 GroqProvider를 반환한다."""
        scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
        if scope != "upbit":
            return None
        api_key = os.getenv("UPBIT_GROQ_API_KEY", "").strip()
        if not api_key:
            return None
        with cls._CLASS_LOCK:
            cached = cls._GROQ_PROVIDERS.get(scope)
            if cached is not None and cached[0] == api_key:
                return cached[1]
            try:
                from groq_provider import GroqProvider
            except ImportError:
                from src.groq_provider import GroqProvider
            if cached is not None and hasattr(cached[1], "close"):
                try:
                    cached[1].close()
                except Exception:
                    pass
            provider = GroqProvider(api_key=api_key, exchange_scope=scope)
            cls._GROQ_PROVIDERS[scope] = (api_key, provider)
            return provider

    def _record_local_fallback(self, market: str, reason: str) -> None:
        """fail-closed 정책상 로컬 BUY 폴백이 허용된 경우에만 기록한다."""
        if self._uses_upbit_gemini_telemetry():
            GeminiTelemetry.record_local_fallback(market, reason)

    @classmethod
    def _is_supported_model_generation(cls, model_name: str) -> bool:
        """
        구형/종료 세대 모델(Gemini 2.5 이하)을 ListModels 탐색 단계에서 사전 배제합니다.
        버전 번호가 명시되지 않은 별칭(예: gemini-flash-lite-latest)은 허용합니다.
        """
        version_match = re.search(r"gemini-(\d+(?:\.\d+)?)", model_name.lower())
        if version_match:
            return float(version_match.group(1)) >= 3.0
        return True

    @classmethod
    def _model_priority_key(cls, name: str) -> tuple[int, float, int, int, str]:
        """
        Gemini 모델 우선순위 점수 산출 함수 (내림차순 정렬용)
        1순위(Tier 2): flash-lite 계열 (초고속, 최고 쿼터 효율)
        2순위(Tier 1): 일반 flash 계열
        3순위(Tier 0): 기타 계열
        세부 정렬: 최신 버전 번호(예: 3.8 > 3.7 > 3.5 > 3.1 > 2.5), latest 별칭, 정식 릴리스 우선
        """
        lower_name = name.lower()

        # 1. Tier 판별: flash-lite = 2, flash = 1, 기타 = 0
        if "flash-lite" in lower_name:
            tier = 2
        elif "flash" in lower_name:
            tier = 1
        else:
            tier = 0

        # 2. 버전 번호 파싱 (예: gemini-3.8-flash -> 3.8, gemini-3.1-flash -> 3.1)
        version_match = re.search(r"(\d+(?:\.\d+)?)", lower_name)
        version = float(version_match.group(1)) if version_match else 0.0

        # 'latest' 별칭 처리 (버전 명시 없는 latest는 안정적 최신으로 취급)
        is_latest = 1 if "latest" in lower_name else 0
        if is_latest and version == 0.0:
            version = 2.99

        # preview/experimental 모델 패널티 (안정 릴리스 우선)
        is_preview = 1 if ("preview" in lower_name or "exp" in lower_name) else 0
        stable_flag = 0 if is_preview else 1

        return (tier, version, stable_flag, is_latest, lower_name)

    @classmethod
    def _briefing_model_priority_key(cls, name: str) -> tuple[int, float, int, int, str]:
        """
        일일 브리핑용 Gemini 모델 우선순위 점수 산출 함수 (내림차순 정렬)
        1순위(Tier 2): flash-lite 계열 (3.5-flash-lite 등 안정 응답 최우선)
        2순위(Tier 1): 일반 flash 계열 (폴백용)
        3순위(Tier 0): hydrogen 계열 (503·타임아웃 빈발로 후순위)
        Pro 및 기타 모델: 완전 배제 (-1)
        세부 정렬: 최신 버전 번호(예: 3.8 > 3.7 > 3.5 > 3.1 > 2.5), latest 별칭, 정식 릴리스 우선
        """
        lower_name = name.lower()

        if "pro" in lower_name:
            tier = -1
        elif "flash-lite" in lower_name:
            tier = 2
        elif "flash" in lower_name:
            tier = 1
        elif "hydrogen" in lower_name:
            tier = 0
        else:
            tier = -1

        # 2. 버전 번호 파싱 (예: gemini-3.8-flash -> 3.8, gemini-3.1-flash -> 3.1)
        version_match = re.search(r"(\d+(?:\.\d+)?)", lower_name)
        version = float(version_match.group(1)) if version_match else 0.0

        # 'latest' 별칭 처리 (버전 명시 없는 latest는 안정적 최신으로 취급)
        is_latest = 1 if "latest" in lower_name else 0
        if is_latest and version == 0.0:
            version = 2.99

        # preview/experimental 모델 패널티 (안정 릴리스 우선)
        is_preview = 1 if ("preview" in lower_name or "exp" in lower_name) else 0
        stable_flag = 0 if is_preview else 1

        return (tier, version, stable_flag, is_latest, lower_name)

    @classmethod
    def _macro_model_priority_key(cls, name: str) -> tuple[int, float, int, int, str]:
        """
        거시 레짐 진단용 Gemini 모델 우선순위 점수 산출 함수 (내림차순 정렬)
        1순위(Tier 2): flash-lite 계열 (3.5-flash-lite 등 안정 응답 최우선)
        2순위(Tier 1): 일반 flash 계열 (폴백용)
        3순위(Tier 0): hydrogen 계열 (503·타임아웃 빈발로 후순위)
        Pro 및 기타 모델: 완전 배제 (-1)
        """
        return cls._briefing_model_priority_key(name)

    @classmethod
    def fetch_available_models(cls, api_key: str = "") -> list[str]:
        """
        Google Generative Language API(ListModels)로부터 실시간 지원 모델 목록을 조회하여
        flash-lite 최우선 및 최신 버전 순으로 자동 정렬합니다.
        (이미지·오디오·TTS 등 미디어 전용 모델은 엄격히 배제하고 순수 텍스트/추론 모델만 선별)
        """
        key = str(api_key or "").strip()
        if not key or key == "provider-configured":
            return list(cls.FALLBACK_MODELS)

        url = "https://generativelanguage.googleapis.com/v1beta/models"
        try:
            resp = requests.get(url, headers={"x-goog-api-key": key}, timeout=10)
            cls._record_http("", "trading_router", "list_models", resp)
            if resp.status_code == 200:
                data = resp.json()
                raw_models = data.get("models", [])
                valid_models = []
                for item in raw_models:
                    m_name = item.get("name", "").replace("models/", "").strip()
                    methods = item.get("supportedGenerationMethods", [])

                    # generateContent 지원 및 Flash-Lite 계열만 선별 (일반 Flash·503 빈발 Hydrogen 배제)
                    if "generateContent" in methods and "flash-lite" in m_name.lower():
                        # 트레이딩 부적합 모델(이미지/오디오/음성/임베딩/특수 목적) 엄격 배제
                        bad_keywords = [
                            "embedding", "aqa", "imagen", "image", "audio",
                            "tts", "stt", "omni", "vision", "high-res"
                        ]
                        if any(bad in m_name.lower() for bad in bad_keywords):
                            continue
                        if not cls._is_supported_model_generation(m_name):
                            continue
                        valid_models.append(m_name)

                if valid_models:
                    sorted_models = sorted(valid_models, key=cls._model_priority_key, reverse=True)
                    logger.info(
                        f"✨ [Gemini Dynamic Router] 지원 모델 {len(sorted_models)}개 자동 감지 및 정렬 완료 "
                        f"(1위: {sorted_models[0]}): {sorted_models[:5]}"
                    )
                    return sorted_models
                else:
                    logger.warning("Gemini ListModels 응답에 적합한 Flash-Lite 모델이 없어 기본 Fallback 목록을 사용합니다.")
            else:
                logger.warning(f"Gemini ListModels 조회 실패 (HTTP {resp.status_code}) ➜ 기본 Fallback 목록 사용")
        except Exception as e:
            cls._record_http("", "trading_router", "list_models", error_kind="exception")
            logger.warning(f"Gemini ListModels 조회 중 예외 발생: {e} ➜ 기본 Fallback 목록 사용")

        return list(cls.FALLBACK_MODELS)

    @classmethod
    def get_available_models(cls, api_key: str = "", force_refresh: bool = False) -> list[str]:
        """
        6시간 TTL 캐시를 적용하여 가용 모델 목록을 반환합니다. (영구/장기 블랙리스트 제외)
        """
        now = time.time()
        with cls._CLASS_LOCK:
            if force_refresh or not cls._CACHED_MODELS or (now - cls._MODELS_CACHED_AT > cls._MODELS_CACHE_TTL):
                models = cls.fetch_available_models(api_key)
                cls._CACHED_MODELS = models
                cls._MODELS_CACHED_AT = now

            # 블랙리스트 제외된 활성 모델만 반환
            active_models = [m for m in cls._CACHED_MODELS if cls._MODEL_BLACKLIST.get(m, 0.0) <= now]
            return active_models if active_models else list(cls.FALLBACK_MODELS)

    def get_candidate_models(self, limit: int = 2, for_emergency_exit: bool = False) -> list[str]:
        """
        현재 시점에 쿨다운이나 블랙리스트가 아니고, 모델별 일일 쿼터 여유가 있는 최우선 순위 모델 목록을 최대 limit개 반환합니다.
        - 모델별 일일 한도(95% 안전선) 도달 시 Google 429 에러 방지를 위해 빈 리스트 []를 반환합니다 (하드 컷오프).
        """
        now_ts = time.time()
        with self._CLASS_LOCK:
            all_models = self.get_available_models(self._effective_api_key)
            usable = [m for m in all_models if self._MODEL_COOLDOWNS.get(m, 0.0) <= now_ts]
            # 모델별 일일 쿼터(Flash-Lite 475회 / 일반 Flash 19회) 여유가 있는 모델만 선별
            quota_available = [m for m in usable if GeminiTelemetry.can_call_model(m, for_emergency_exit=for_emergency_exit)]
            return quota_available[:limit]

    @classmethod
    def fetch_available_briefing_models(cls, api_key: str = "") -> list[str]:
        """
        브리핑용 최신 고성능 모델 목록을 API(ListModels)로부터 조회하여
        최신 flash 계열 우선(3.8-flash 최우선)으로 자동 정렬합니다.
        (이미지·오디오·임베딩 등 미디어/특수 목적 모델은 제외)
        """
        key = str(api_key or "").strip()
        if not key or key == "provider-configured":
            return list(cls.BRIEFING_FALLBACK_MODELS)

        url = "https://generativelanguage.googleapis.com/v1beta/models"
        try:
            resp = requests.get(url, headers={"x-goog-api-key": key}, timeout=10)
            cls._record_http("", "briefing_router", "list_models", resp)
            if resp.status_code == 200:
                data = resp.json()
                raw_models = data.get("models", [])
                valid_models = []
                for item in raw_models:
                    m_name = item.get("name", "").replace("models/", "").strip()
                    methods = item.get("supportedGenerationMethods", [])

                    # generateContent 지원 모델 선별
                    if "generateContent" in methods:
                        # 브리핑 부적합 모델(Pro 모델 완전 배제, 이미지/오디오/음성/임베딩/특수 목적 배제)
                        bad_keywords = [
                            "pro", "embedding", "aqa", "imagen", "image", "audio",
                            "tts", "stt", "omni", "vision", "high-res"
                        ]
                        if any(bad in m_name.lower() for bad in bad_keywords):
                            continue
                        # Flash 또는 Hydrogen 계열 모델만 허용
                        if "flash" not in m_name.lower() and "hydrogen" not in m_name.lower():
                            continue
                        if not cls._is_supported_model_generation(m_name):
                            continue
                        valid_models.append(m_name)

                if valid_models:
                    sorted_models = sorted(valid_models, key=cls._briefing_model_priority_key, reverse=True)
                    logger.info(
                        f"✨ [Gemini Briefing Router] 브리핑 지원 모델 {len(sorted_models)}개 자동 감지 및 정렬 완료 "
                        f"(1위: {sorted_models[0]}): {sorted_models[:5]}"
                    )
                    return sorted_models
                else:
                    logger.warning("Gemini ListModels 응답에 적합한 브리핑 모델이 없어 기본 Fallback 목록을 사용합니다.")
            else:
                logger.warning(f"Gemini ListModels 브리핑 모델 조회 실패 (HTTP {resp.status_code}) ➜ 기본 Fallback 목록 사용")
        except Exception as e:
            cls._record_http("", "briefing_router", "list_models", error_kind="exception")
            logger.warning(f"Gemini ListModels 브리핑 모델 조회 중 예외 발생: {e} ➜ 기본 Fallback 목록 사용")

        return list(cls.BRIEFING_FALLBACK_MODELS)

    @classmethod
    def get_available_briefing_models(cls, api_key: str = "", force_refresh: bool = False) -> list[str]:
        """
        6시간 TTL 캐시를 적용하여 브리핑용 가용 모델 목록을 반환합니다. (영구/장기 블랙리스트 제외)
        """
        now = time.time()
        with cls._CLASS_LOCK:
            if force_refresh or not cls._CACHED_BRIEFING_MODELS or (now - cls._BRIEFING_MODELS_CACHED_AT > cls._MODELS_CACHE_TTL):
                models = cls.fetch_available_briefing_models(api_key)
                cls._CACHED_BRIEFING_MODELS = models
                cls._BRIEFING_MODELS_CACHED_AT = now

            # 블랙리스트 제외된 활성 모델만 반환 (Pro 모델 엄격 배제)
            active_models = [
                m for m in cls._CACHED_BRIEFING_MODELS
                if cls._MODEL_BLACKLIST.get(m, 0.0) <= now and "pro" not in m.lower()
            ]
            return active_models if active_models else list(cls.BRIEFING_FALLBACK_MODELS)

    def get_briefing_candidate_models(self, limit: int = 5) -> list[str]:
        """
        현재 시점에 쿨다운이나 블랙리스트가 아니고, 일일 쿼터 여유가 있는 브리핑 최우선 순위 모델 목록을 최대 limit개 반환합니다.
        (Pro 모델 완전 제외, 3.8-flash ➜ 3.7 ➜ 3.6 ➜ 3.5 ➜ 3-flash ➜ 3.5-flash-lite 순차 폴백)
        """
        now_ts = time.time()
        with self._CLASS_LOCK:
            all_models = self.get_available_briefing_models(self._effective_api_key)
            usable = [
                m for m in all_models
                if self._MODEL_COOLDOWNS.get(m, 0.0) <= now_ts
                and "pro" not in m.lower()
                and GeminiTelemetry.can_call_model(m, for_emergency_exit=False)
            ]
            if usable:
                return usable[:limit]
            # 쿨다운/블랙리스트가 아니고 쿼터가 남아있는 fallback 모델 반환
            fallback_usable = [
                m for m in self.BRIEFING_FALLBACK_MODELS
                if self._MODEL_BLACKLIST.get(m, 0.0) <= now_ts
                and "pro" not in m.lower()
                and GeminiTelemetry.can_call_model(m, for_emergency_exit=False)
            ]
            return fallback_usable[:limit]

    @classmethod
    def fetch_available_macro_models(cls, api_key: str = "") -> list[str]:
        """
        거시 레짐 진단용 최신 고성능 모델 목록을 API(ListModels)로부터 조회하여
        최신 flash 계열 우선(3.8-flash 최우선) ➜ flash-lite 순으로 자동 정렬합니다.
        (이미지·오디오·임베딩 등 미디어/특수 목적 모델 및 Pro 모델은 제외)
        """
        key = str(api_key or "").strip()
        if not key or key == "provider-configured":
            return list(cls.MACRO_FALLBACK_MODELS)

        url = "https://generativelanguage.googleapis.com/v1beta/models"
        try:
            resp = requests.get(url, headers={"x-goog-api-key": key}, timeout=10)
            cls._record_http("", "macro_router", "list_models", resp)
            if resp.status_code == 200:
                data = resp.json()
                raw_models = data.get("models", [])
                valid_models = []
                for item in raw_models:
                    m_name = item.get("name", "").replace("models/", "").strip()
                    methods = item.get("supportedGenerationMethods", [])

                    if "generateContent" in methods:
                        bad_keywords = [
                            "pro", "embedding", "aqa", "imagen", "image", "audio",
                            "tts", "stt", "omni", "vision", "high-res"
                        ]
                        if any(bad in m_name.lower() for bad in bad_keywords):
                            continue
                        if "flash" not in m_name.lower() and "hydrogen" not in m_name.lower():
                            continue
                        if not cls._is_supported_model_generation(m_name):
                            continue
                        valid_models.append(m_name)

                if valid_models:
                    sorted_models = sorted(valid_models, key=cls._macro_model_priority_key, reverse=True)
                    logger.info(
                        f"✨ [Gemini Macro Router] 거시 레짐 지원 모델 {len(sorted_models)}개 자동 감지 및 정렬 완료 "
                        f"(1위: {sorted_models[0]}): {sorted_models[:5]}"
                    )
                    return sorted_models
                else:
                    logger.warning("Gemini ListModels 응답에 적합한 거시 레짐 모델이 없어 기본 Fallback 목록을 사용합니다.")
            else:
                logger.warning(f"Gemini ListModels 거시 레짐 모델 조회 실패 (HTTP {resp.status_code}) ➜ 기본 Fallback 목록 사용")
        except Exception as e:
            cls._record_http("", "macro_router", "list_models", error_kind="exception")
            logger.warning(f"Gemini ListModels 거시 레짐 모델 조회 중 예외 발생: {e} ➜ 기본 Fallback 목록 사용")

        return list(cls.MACRO_FALLBACK_MODELS)

    @classmethod
    def get_available_macro_models(cls, api_key: str = "", force_refresh: bool = False) -> list[str]:
        """
        6시간 TTL 캐시를 적용하여 거시 레짐용 가용 모델 목록을 반환합니다. (영구/장기 블랙리스트 제외)
        """
        now = time.time()
        with cls._CLASS_LOCK:
            if force_refresh or not cls._CACHED_MACRO_MODELS or (now - cls._MACRO_MODELS_CACHED_AT > cls._MODELS_CACHE_TTL):
                models = cls.fetch_available_macro_models(api_key)
                cls._CACHED_MACRO_MODELS = models
                cls._MACRO_MODELS_CACHED_AT = now

            active_models = [
                m for m in cls._CACHED_MACRO_MODELS
                if cls._MODEL_BLACKLIST.get(m, 0.0) <= now and "pro" not in m.lower()
            ]
            return active_models if active_models else list(cls.MACRO_FALLBACK_MODELS)

    def get_macro_candidate_models(self, limit: int = 3) -> list[str]:
        """
        현재 시점에 쿨다운이나 블랙리스트가 아니고, 일일 쿼터 여유가 있는 거시 레짐 최우선 순위 모델 목록을 최대 limit개 반환합니다.
        (Pro 모델 완전 제외, 3.8-flash ➜ 3.7 ➜ 3.6 ➜ 3.5 ➜ 3-flash ➜ 3.5-flash-lite 순차 폴백)
        """
        now_ts = time.time()
        with self._CLASS_LOCK:
            all_models = self.get_available_macro_models(self._effective_api_key)
            usable = [
                m for m in all_models
                if self._MODEL_COOLDOWNS.get(m, 0.0) <= now_ts
                and "pro" not in m.lower()
                and GeminiTelemetry.can_call_model(m, for_emergency_exit=False)
            ]
            if usable:
                return usable[:limit]
            fallback_usable = [
                m for m in self.MACRO_FALLBACK_MODELS
                if self._MODEL_BLACKLIST.get(m, 0.0) <= now_ts
                and "pro" not in m.lower()
                and GeminiTelemetry.can_call_model(m, for_emergency_exit=False)
            ]
            return fallback_usable[:limit]

    @property
    def _effective_api_key(self) -> str:
        """Provider 또는 분석기 인스턴스에 설정된 실제 API 키를 반환합니다 ('provider-configured' 플레이스홀더 제외)."""
        provider_key = str(getattr(self.provider, "api_key", "")).strip()
        if provider_key and provider_key != "provider-configured":
            return provider_key
        raw_key = str(self.api_key).strip()
        if raw_key and raw_key != "provider-configured":
            return raw_key
        return ""

    @property
    def _analysis_cache(self) -> dict[str, dict[str, Any]]:
        return self.__class__._ANALYSIS_CACHE

    @property
    def _holding_eval_cache(self) -> dict[str, dict[str, Any]]:
        return self.__class__._HOLDING_EVAL_CACHE

    @property
    def _screener_rank_cache(self) -> dict[str, dict[str, Any]]:
        return self.__class__._SCREENER_RANK_CACHE

    @property
    def _macro_diag_cache(self) -> dict[str, Any]:
        return self.__class__._MACRO_DIAG_CACHE

    @_macro_diag_cache.setter
    def _macro_diag_cache(self, value: dict[str, Any]) -> None:
        self.__class__._MACRO_DIAG_CACHE = value

    @property
    def _last_macro_diag_ts(self) -> float:
        return self.__class__._LAST_MACRO_DIAG_TS

    @_last_macro_diag_ts.setter
    def _last_macro_diag_ts(self, value: float) -> None:
        self.__class__._LAST_MACRO_DIAG_TS = value

    def __init__(self, api_key: str = "", provider: AIProvider | None = None):
        # 기존 공개 생성자 계약은 유지하되, Provider가 자격증명을 내부에만 보관한다.
        self.provider: AIProvider = provider or GeminiProvider((api_key or os.getenv("GEMINI_API_KEY", "")).strip())
        self.api_key = "provider-configured" if provider is not None else (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
        self._lock = threading.RLock()

    @property
    def provider_label(self) -> str:
        """실행 로그는 실제 호출 Provider명을 표시해 거래소별 혼동을 막는다."""
        return "Gemini"

    @staticmethod
    def calculate_rsi(prices: list[float], period: int = 14) -> float:
        return se_calculate_rsi(prices, period)

    @staticmethod
    def calculate_bollinger_bands(
        prices: list[float], period: int = 20, num_std: float = 2.0
    ) -> dict[str, float]:
        return se_calculate_bollinger_bands(prices, period, num_std)

    @staticmethod
    def calculate_ema(prices: list[float], period: int) -> float:
        return se_calculate_ema(prices, period)

    def calculate_macd(
        self, prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9
    ) -> dict[str, Any]:
        return se_calculate_macd(prices, fast, slow, signal)

    @staticmethod
    def calculate_macd_acceleration(
        prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9
    ) -> dict[str, Any]:
        return se_calculate_macd_acceleration(prices, fast, slow, signal)

    @staticmethod
    def calculate_vwap(candles: list[dict[str, Any]]) -> dict[str, Any]:
        return se_calculate_vwap(candles)

    @staticmethod
    def calculate_atr(candles: list[dict[str, Any]], period: int = 14) -> dict[str, float]:
        return se_calculate_atr(candles, period)

    @staticmethod
    def analyze_trade_strength(candles: list[dict[str, Any]]) -> dict[str, Any]:
        """
        최근 6개봉 기준 매수 체결량 vs 매도 체결량 분석 (실질 체결강도 & 세력 순매수 판별)
        """
        if not candles:
            return {"trade_power_pct": 100.0, "desc": "체결 데이터 부족 (중립)"}

        buy_vol = 0.0
        sell_vol = 0.0
        for c in candles[:min(len(candles), 6)]:
            vol = float(c.get("candle_acc_trade_volume", 0.0))
            o = float(c.get("opening_price", 0.0))
            close_p = float(c.get("trade_price", 0.0))
            if close_p >= o:
                buy_vol += vol
            else:
                sell_vol += vol

        if sell_vol == 0:
            power = 200.0 if buy_vol > 0 else 100.0
        else:
            power = (buy_vol / sell_vol) * 100.0

        if power >= 130.0:
            desc = f"🟢 실질 매수세 압도적 (체결강도: {power:.1f}% - 순매수 유입)"
        elif power <= 70.0:
            desc = f"🔴 실질 매도세 우위 (체결강도: {power:.1f}% - 시장가 패대기 출회)"
        else:
            desc = f"⚪ 매수/매도 체결 균형 (체결강도: {power:.1f}%)"

        return {"trade_power_pct": round(power, 1), "desc": desc}

    @staticmethod
    def analyze_orderbook(orderbook: dict[str, Any] | None) -> dict[str, Any]:
        """
        실시간 호가창 매수/매도 총잔량 비율, 수급 강도 및 최우선 호가 스프레드(Gap) 분석
        """
        if not orderbook:
            return {"bid_ask_ratio": 1.0, "spread_pct": 0.0, "imbalance_desc": "호가창 데이터 없음 (중립)"}

        total_ask = float(orderbook.get("total_ask_size", 1.0))
        total_bid = float(orderbook.get("total_bid_size", 1.0))
        ratio = total_bid / total_ask if total_ask > 0 else 1.0

        # 최우선 호가 스프레드 및 구간별(근접 1~3호가 vs 원거리 10~15호가) 호가 깊이 분석 (허매수벽 판별)
        units = orderbook.get("orderbook_units", [])
        spread_pct = 0.0
        near_ratio = ratio
        far_ratio = ratio
        far_bid_share = 0.0
        spoofing_warning = False
        if units:
            top_ask = float(units[0].get("ask_price", 0.0))
            top_bid = float(units[0].get("bid_price", 0.0))
            spread_pct = ((top_ask - top_bid) / top_bid * 100.0) if top_bid > 0 else 0.0
            near_units = units[:3]
            near_bid = sum(float(u.get("bid_size", 0.0) or 0.0) for u in near_units if isinstance(u, dict))
            near_ask = sum(float(u.get("ask_size", 0.0) or 0.0) for u in near_units if isinstance(u, dict))
            near_ratio = near_bid / near_ask if near_ask > 0 else (2.0 if near_bid > 0 else 1.0)
            far_units = units[9:15] if len(units) >= 10 else units[5:]
            if far_units:
                far_bid = sum(float(u.get("bid_size", 0.0) or 0.0) for u in far_units if isinstance(u, dict))
                far_ask = sum(float(u.get("ask_size", 0.0) or 0.0) for u in far_units if isinstance(u, dict))
                far_ratio = far_bid / far_ask if far_ask > 0 else (2.0 if far_bid > 0 else 1.0)
                sum_all_bid = sum(float(u.get("bid_size", 0.0) or 0.0) for u in units if isinstance(u, dict))
                far_bid_share = (far_bid / sum_all_bid) if sum_all_bid > 0 else 0.0
                if ratio >= 1.3 and near_ratio < 0.85 and far_bid_share >= 0.65:
                    spoofing_warning = True

        depth_desc = (
            f" | 근접(1~3호가) 비={near_ratio:.2f} / 원거리(10~15호가) 비={far_ratio:.2f}"
            + (f" (⚠️ 허매수벽 의심: 원거리 매수 편중 {far_bid_share*100:.0f}%)" if spoofing_warning else "")
        )
        spread_desc = f" | 호가 갭(스프레드): {spread_pct:.2f}% ({'⚠️ 유동성 부족 갭 발생' if spread_pct > 0.5 else '🟢 촘촘한 유동성'})"

        if ratio >= 1.5:
            desc = f"🟢 강력한 매수 벽 받침 (매수/매도 잔량비: {ratio:.2f}배){spread_desc}{depth_desc}"
        elif ratio <= 0.6:
            desc = f"🔴 두터운 상단 매도 벽 저항 (매수/매도 잔량비: {ratio:.2f}배){spread_desc}{depth_desc}"
        else:
            desc = f"⚪ 매수/매도 잔량 균형 (비율: {ratio:.2f}배){spread_desc}{depth_desc}"

        return {
            "bid_ask_ratio": round(ratio, 2),
            "near_bid_ask_ratio": round(near_ratio, 2),
            "far_bid_ask_ratio": round(far_ratio, 2),
            "far_bid_share": round(far_bid_share, 3),
            "spoofing_warning": spoofing_warning,
            "spread_pct": round(spread_pct, 2),
            "total_bid": round(total_bid, 4),
            "total_ask": round(total_ask, 4),
            "imbalance_desc": desc,
        }

    def analyze_1h_trend(self, candles_1h: list[dict[str, Any]] | None) -> dict[str, Any]:
        """
        1시간봉(MTF) 대세 추세 분석 (상위 추세 정렬)
        """
        if not candles_1h or len(candles_1h) < 10:
            return {"trend": "NEUTRAL", "desc": "1시간봉 데이터 부족 (중립)", "ma20": 0.0, "rsi": 50.0}

        close_prices = [float(c.get("trade_price", 0)) for c in candles_1h if "trade_price" in c]
        current_p = close_prices[0]
        ma20_1h = sum(close_prices[:20]) / min(len(close_prices), 20) if close_prices else current_p
        rsi_1h = self.calculate_rsi(close_prices, 14)
        macd_1h = self.calculate_macd(close_prices, 12, 26, 9)

        if current_p > ma20_1h and macd_1h["trend"] == "BULLISH":
            trend = "BULLISH"
            desc = f"🟢 1시간봉 대세 상승장 (주가 > 1h MA20({ma20_1h:,.1f}), 1h MACD 강세)"
        elif current_p < ma20_1h and macd_1h["trend"] == "BEARISH":
            trend = "BEARISH"
            desc = f"🔴 1시간봉 대세 하락장 (주가 < 1h MA20({ma20_1h:,.1f}), 1h MACD 약세 - 단기 반등 속임수 주의)"
        else:
            trend = "SIDEWAYS"
            desc = f"⚪ 1시간봉 횡보/수렴 구간 (1h RSI: {rsi_1h})"

        return {
            "trend": trend,
            "desc": desc,
            "ma20": round(ma20_1h, 2),
            "rsi": rsi_1h,
        }

    @staticmethod
    def analyze_volume_spike(candles: list[dict[str, Any]]) -> dict[str, Any]:
        """거래량 급증(Volume Spike) 분석"""
        if not candles or len(candles) < 2:
            return {"current_vol": 0.0, "avg_vol_5": 0.0, "vol_ratio": 1.0, "is_spike": False}

        vols = [float(c.get("candle_acc_trade_volume", 0.0)) for c in candles]
        current_vol = vols[0]
        recent_vols = vols[1:min(len(vols), 6)]
        avg_vol = sum(recent_vols) / len(recent_vols) if recent_vols else current_vol

        vol_ratio = (current_vol / avg_vol) if avg_vol > 0 else 1.0
        is_spike = vol_ratio >= 1.8

        return {
            "current_vol": round(current_vol, 4),
            "avg_vol_5": round(avg_vol, 4),
            "vol_ratio": round(vol_ratio, 2),
            "is_spike": is_spike,
        }

    @staticmethod
    def analyze_support_resistance(candles: list[dict[str, Any]]) -> dict[str, float]:
        """최근 30개 캔들 기준 최고점(저항선) 및 최저점(지지선) 산출"""
        if not candles:
            return {"resistance_high": 0.0, "support_low": 0.0}

        highs = [float(c.get("high_price", 0.0)) for c in candles if "high_price" in c]
        lows = [float(c.get("low_price", 0.0)) for c in candles if "low_price" in c]

        res_high = max(highs) if highs else 0.0
        sup_low = min(lows) if lows else 0.0

        return {
            "resistance_high": round(res_high, 2),
            "support_low": round(sup_low, 2),
        }

    @staticmethod
    def analyze_candle_patterns(candles: list[dict[str, Any]]) -> str:
        """최근 캔들의 몸통(Body) 및 윗꼬리/밑꼬리(Wick) 형태를 정밀 분석"""
        if not candles:
            return "캔들 데이터 없음"

        latest = candles[0]
        o = float(latest.get("opening_price", 0.0))
        h = float(latest.get("high_price", 0.0))
        low_price = float(latest.get("low_price", 0.0))
        c = float(latest.get("trade_price", 0.0))

        total_range = h - low_price if h > low_price else 0.0001
        body = abs(c - o)
        upper_wick = h - max(c, o)
        lower_wick = min(c, o) - low_price

        upper_ratio = (upper_wick / total_range) * 100
        lower_ratio = (lower_wick / total_range) * 100
        body_ratio = (body / total_range) * 100

        is_bullish = c >= o

        pattern_desc = []
        if lower_ratio >= 45.0:
            pattern_desc.append("밑꼬리 긴 강력한 저가 매수 지지(망치형/핀바)")
        elif upper_ratio >= 45.0:
            pattern_desc.append("윗꼬리 긴 상단 매도 저항 출회(역망치형/설거지 주의)")
        elif body_ratio >= 65.0:
            pattern_desc.append("몸통이 꽉 찬 강력한 " + ("장대양봉 돌파" if is_bullish else "장대음봉 하락"))
        else:
            pattern_desc.append("상하 꼬리가 균형을 이룬 팽이형 횡보")

        return f"{'양봉' if is_bullish else '음봉'} ({', '.join(pattern_desc)}) | 윗꼬리: {upper_ratio:.1f}%, 몸통: {body_ratio:.1f}%, 밑꼬리: {lower_ratio:.1f}%"

    def _run_local_quant_engine(
        self,
        current_price: float,
        mtf_1h: dict[str, Any],
        disparity_ma20: float,
        rsi_val: float,
        bb: dict[str, float],
        vol_info: dict[str, Any],
        candle_pattern: str,
        trade_strength: dict[str, Any],
        ob_info: dict[str, Any],
        dynamic_tp: float,
        dynamic_sl: float,
        is_holding: bool,
        pnl_pct: float,
        vwap_info: dict[str, Any] | None = None,
        macd_acc: dict[str, Any] | None = None,
        btc_regime: str = "NORMAL",
        is_night: bool | None = None,
        candidate_type: str = "CONFIRMED",
    ) -> dict[str, Any]:
        """
        AI API 소진(429) 시 100% 자립 작동하는 7대 복합 팩터 앙상블 퀀트 엔진.
        참고: 업비트 실거래(GeminiProvider)는 is_entry_fail_closed=True로 미도달하며,
        비-fail-closed 테스트/커스텀 Provider 폴백 경로에서만 사용된다.
        """
        alpha_score = 0
        reasons = []

        # 1. MTF 1시간봉 추세 (15점)
        if mtf_1h.get("trend") != "BEARISH":
            alpha_score += 15
            reasons.append("1H 추세 양호(+15)")
        else:
            reasons.append("1H 하락장(+0)")

        # 2. VWAP 지지/돌파 (15점)
        if vwap_info and vwap_info.get("is_above", False):
            alpha_score += 15
            reasons.append("VWAP 상향 지지(+15)")
        else:
            alpha_score += 5
            reasons.append("VWAP 보통(+5)")

        # 3. MACD 히스토그램 가속도 (15점)
        if macd_acc and macd_acc.get("is_accelerating", False):
            alpha_score += 15
            reasons.append(f"MACD 가속({macd_acc.get('momentum_state', '')})(+15)")
        else:
            alpha_score += 5
            reasons.append("MACD 중립(+5)")

        # 4. 5분봉 모멘텀 RSI 38 ~ 72 (15점)
        if 42.0 <= rsi_val <= 65.0:
            alpha_score += 15
            reasons.append(f"RSI 골든존({rsi_val})(+15)")
        elif 38.0 <= rsi_val <= 72.0:
            alpha_score += 10
            reasons.append(f"RSI 적정({rsi_val})(+10)")
        else:
            reasons.append(f"RSI 이탈({rsi_val})(+0)")

        # 5. MA20 지지/모멘텀 이격도 & 볼린저 위치 (15점)
        pct_b = bb.get("pct_b", 0.5)
        if 97.5 <= disparity_ma20 <= 103.5 and pct_b <= 0.88:
            alpha_score += 15
            reasons.append(f"이격/볼린저 적정(%B {pct_b:.2f})(+15)")
        else:
            reasons.append(f"이격도 과열/이탈({disparity_ma20:.1f}%)(+0)")

        # 6. 수급 체결강도 & 호가 스프레드 (15점)
        spread = ob_info.get("spread_pct", 0.0)
        t_power = trade_strength.get("trade_power_pct", 100.0)
        if spread <= 0.6 and t_power >= 110.0:
            alpha_score += 15
            reasons.append(f"수급 압도(체결강도 {t_power}%)(+15)")
        elif spread <= 0.6 and t_power >= 90.0:
            alpha_score += 10
            reasons.append(f"수급 양호(체결강도 {t_power}%)(+10)")
        else:
            reasons.append(f"수급 미달({t_power}%)(+0)")

        # 7. 거래량 / 볼륨 스파이크 (10점)
        if vol_info.get("is_spike", False):
            alpha_score += 10
            reasons.append("볼륨 폭발(+10)")
        else:
            alpha_score += 5
            reasons.append("거래량 평이(+5)")

        # 판정: 레짐·경로별 StrategyPolicy 알파 기준을 따른다 (60점 고정 BUY 우회 방지)
        normalized_candidate_type = str(candidate_type or "CONFIRMED").upper()
        if normalized_candidate_type == "SWING":
            exchange_scope = str(getattr(getattr(self, "provider", None), "exchange", "default")).lower()
            use_swing_mtf_alpha = StrategyPolicy.is_swing_mtf_alpha_enabled(exchange_scope)
            if str(btc_regime or "NORMAL").upper() == "RISK_OFF":
                buy_threshold = (
                    StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF
                    if use_swing_mtf_alpha
                    else StrategyPolicy.SWING_MIN_ALPHA_SCORE_RISK_OFF
                )
            else:
                buy_threshold = (
                    StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE
                    if use_swing_mtf_alpha
                    else StrategyPolicy.SWING_MIN_ALPHA_SCORE
                )
        elif normalized_candidate_type == "MOMENTUM_BREAKOUT":
            buy_threshold = get_momentum_breakout_alpha_threshold(btc_regime, is_night)
        elif normalized_candidate_type == "NEW_LISTING":
            buy_threshold = get_new_listing_alpha_threshold(btc_regime, is_night)
        else:
            buy_threshold = get_alpha_buy_threshold(btc_regime, is_night)

        if not is_holding:
            if alpha_score >= buy_threshold:
                action = "BUY"
                alloc_pct = 0.5
                reason = (
                    f"⚡ [로컬 퀀트 앙상블 BUY] 알파 스코어 {alpha_score}/{buy_threshold}점 이상: "
                    f"{', '.join(reasons[:3])}"
                )
            else:
                action = "HOLD"
                alloc_pct = 0.0
                reason = f"⚪ [로컬 퀀트 앙상블 HOLD] 알파 스코어 미달({alpha_score}/100점): {', '.join(reasons[:2])}"
        else:
            # 보유 중일 때
            if rsi_val >= 75.0 or disparity_ma20 >= 105.0:
                action = "SELL"
                alloc_pct = 0.5
                reason = f"🚨 [로컬 퀀트 알고리즘 SELL] 과열 감지(RSI {rsi_val}, 이격 {disparity_ma20:.1f}%)"
            else:
                action = "HOLD"
                alloc_pct = 0.0
                reason = f"🔒 [로컬 퀀트 알고리즘 포지션 유지] 수익률 {pnl_pct:+.2f}%"

        return {
            "status": "ACTIVE",
            "action": action,
            "entry_price": current_price,
            "target_price": dynamic_tp,
            "stop_loss": dynamic_sl,
            "alloc_pct": alloc_pct,
            "reason": reason,
            "alpha_score": alpha_score,
        }

    @staticmethod
    def _format_compressed_candles(candles: list[dict[str, Any]] | None, label: str, limit: int = 6) -> str:
        """다중 타임프레임(5m/1H/4H) 최근 캔들을 간결한 시퀀스 문자열로 압축한다."""
        if not candles:
            return f"{label}: 미제공"
        rows: list[str] = []
        for idx, c in enumerate(candles[:limit]):
            if not isinstance(c, dict):
                continue
            o = float(c.get("opening_price", c.get("trade_price", 0.0)) or 0.0)
            h = float(c.get("high_price", o) or o)
            lo = float(c.get("low_price", o) or o)
            cl = float(c.get("trade_price", o) or o)
            v = float(c.get("candle_acc_trade_volume", 0.0) or 0.0)
            chg = ((cl - o) / o * 100.0) if o > 0 else 0.0
            rows.append(f"t-{idx}(O:{o:,.2f} H:{h:,.2f} L:{lo:,.2f} C:{cl:,.2f} {chg:+.2f}% V:{v:,.1f})")
        return f"{label}: " + (" | ".join(rows) if rows else "미제공")

    @staticmethod
    def _format_real_trade_flow_desc(real_trade_flow: dict[str, Any] | None, fallback_desc: str) -> str:
        """WS 실체결 CVD가 유효하면 우선 표시하고 없으면 5분봉 근사로 폴백한다."""
        if isinstance(real_trade_flow, dict) and real_trade_flow.get("is_live_ws"):
            cvd5 = float(real_trade_flow.get("cvd_5m_krw", 0.0) or 0.0) / 100_000_000.0
            cvd15 = float(real_trade_flow.get("cvd_15m_krw", 0.0) or 0.0) / 100_000_000.0
            tp5 = float(real_trade_flow.get("trade_power_5m_pct", 100.0) or 100.0)
            tp15 = float(real_trade_flow.get("trade_power_15m_pct", 100.0) or 100.0)
            cnt5 = int(real_trade_flow.get("sample_count_5m", 0) or 0)
            return (
                f"[WS 실체결] 5m 체결강도 {tp5:.1f}%(CVD {cvd5:+.2f}억, {cnt5}건) | "
                f"15m 체결강도 {tp15:.1f}%(CVD {cvd15:+.2f}억)"
            )
        return f"[5분봉 근사] {fallback_desc}"

    def analyze(
        self,
        market: str,
        current_price: float,
        candles: list[dict[str, Any]],
        krw_balance: float,
        coin_balance: float,
        avg_buy_price: float,
        candles_1h: list[dict[str, Any]] | None = None,
        orderbook: dict[str, Any] | None = None,
        trade_memory_context: str = "",
        btc_context: str = "비트코인(BTC): 🟢 정상 안정세",
        whale_context: str = "최근 5분간 고래 대량 체결 없음 (수급 평온)",
        rs_context: str = "",
        btc_regime: str = "NORMAL",
        is_night: bool | None = None,
        candidate_type: str = "CONFIRMED",
        entry_policy_mode: str = "STANDARD",
        momentum_phase: str = "CONFIRMED",
        candles_4h: list[dict[str, Any]] | None = None,
        real_trade_flow: dict[str, Any] | None = None,
        portfolio_context: dict[str, Any] | None = None,
        macro_event_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        [7대 팩터 앙상블 + VWAP + MACD 가속도 + MTF + 상대강도(RS) + 호가수급 + ATR 변동성] 퀀트 분석 엔진 v5.1
        """
        if not self.api_key:
            logger.warning("%s API 키가 설정되지 않았습니다.", self.provider_label)
            return {"status": "PAUSE", "action": "HOLD", "reason": "API Key 누락"}

        # 동일 봉에서도 BUY는 재분석하고 HOLD는 짧은 시간과 가격 변동 조건에서만 재사용한다.
        time_slot = int(time.time() // 300)  # 5분 타임블록
        candle_ts = ""
        if candles:
            candle_ts = str(candles[0].get("candle_date_time_utc") or candles[0].get("timestamp") or "")
        # 같은 확정봉이라도 BTC 레짐·세션·후보 경로가 바뀌면 매수 기준이 달라지므로
        # 이전 AI 판단을 재사용하지 않는다.
        regime_upper = str(btc_regime or "NORMAL").upper()
        night_active = is_night if is_night is not None else is_night_session()
        normalized_candidate_type = str(candidate_type or "CONFIRMED").upper()
        normalized_policy_mode = str(entry_policy_mode or "STANDARD").upper()
        normalized_momentum_phase = str(momentum_phase or "CONFIRMED").upper()
        exchange_scope = str(getattr(self.provider, "exchange", "default")).lower()
        cache_key = (
            f"{exchange_scope}:{market}:{candle_ts or time_slot}:{regime_upper}:"
            f"{int(night_active)}:{normalized_candidate_type}:{normalized_policy_mode}:{normalized_momentum_phase}"
        )
        # 확정봉이 바뀌어도 레짐·후보 경로가 같고 가격 변동이 작으면 최근 판단을 재사용한다.
        # 급격한 가격 변화, 레짐·세션·후보 유형 변화는 이 키와 가격 검증을 통과하지 못해 즉시 재분석한다.
        stable_cache_key = (
            f"ENTRY:{exchange_scope}:{market}:{regime_upper}:{int(night_active)}:"
            f"{normalized_candidate_type}:{normalized_policy_mode}:{normalized_momentum_phase}"
        )
        market_snapshot = _cache_market_snapshot(candles, orderbook)
        negative_cache_ttl = _negative_cache_ttl_sec()
        if hasattr(self, "_analysis_cache") and cache_key in self._analysis_cache:
            cached_entry = self._analysis_cache[cache_key]
            # 실패 HOLD는 정상 캐시와 분리해 짧은 음수 캐시(기본 60초)로만 재시도 폭주를 막는다.
            if cached_entry.get("failure"):
                if (time.time() - float(cached_entry.get("cached_at", 0))) < negative_cache_ttl:
                    self._record_cache_hit(market)
                    return dict(cached_entry["result"])
            elif (str(cached_entry.get("result", {}).get("action", "HOLD")).upper() == "HOLD"
                and (time.time() - float(cached_entry.get("cached_at", 0))) < min(300.0, max(60.0, float(os.getenv("GEMINI_ENTRY_CACHE_SEC", "600"))))
                and _cache_snapshot_matches(cached_entry.get("market_snapshot"), market_snapshot)
                and float(cached_entry.get("price", 0) or 0) > 0
                and abs(current_price / float(cached_entry["price"]) - 1) < 0.005):
                logger.info(f"⚡ [{market}] 동일 5분봉 AI 분석 캐시 재사용 ({self.provider_label} 중복 호출 생략, 쿼터 보존)")
                self._record_cache_hit(market)
                return dict(cached_entry["result"])
        if hasattr(self, "_analysis_cache") and stable_cache_key in self._analysis_cache:
            cached_entry = self._analysis_cache[stable_cache_key]
            cached_price = float(cached_entry.get("price", 0.0) or 0.0)
            price_change = abs(current_price - cached_price) / cached_price if cached_price > 0 else float("inf")
            # 5분(300초) 매매 사이클 경계에서 1~5초 차이로 매번 만료되지 않도록 기본 TTL을 600초(10분)로 설정한다.
            entry_cache_ttl = max(60.0, float(os.getenv("GEMINI_ENTRY_CACHE_SEC", "600")))
            cached_action = str(cached_entry.get("result", {}).get("action", "HOLD")).upper()
            # 이전 BUY 판단과 실패 음수 캐시는 장기 stable 캐시에서 재사용하지 않는다.
            if (
                not cached_entry.get("failure")
                and cached_action == "HOLD"
                and _cache_snapshot_matches(cached_entry.get("market_snapshot"), market_snapshot)
                and (time.time() - float(cached_entry.get("cached_at", 0))) < entry_cache_ttl
                and price_change < 0.005
            ):
                logger.info(f"⚡ [{market}] 안정 구간 AI 분석 캐시 재사용 ({int(entry_cache_ttl // 60)}분/0.5%% 가격변화 이내, 쿼터 보존)")
                self._record_cache_hit(market)
                return dict(cached_entry["result"])

        currency = market.split("-")[-1] if "-" in market else market
        close_prices = [float(c.get("trade_price", 0)) for c in candles if "trade_price" in c]

        # 1. 종합 기술 지표 및 신규 알파 팩터 연산
        rsi_val = self.calculate_rsi(close_prices, 14) if close_prices else 50.0
        bb = self.calculate_bollinger_bands(close_prices, 20, 2.0)
        macd_acc = self.calculate_macd_acceleration(close_prices, 12, 26, 9)
        vwap_info = self.calculate_vwap(candles)
        vol_info = self.analyze_volume_spike(candles)
        sr_levels = self.analyze_support_resistance(candles)
        candle_pattern = self.analyze_candle_patterns(candles)
        atr_info = self.calculate_atr(candles, 14)
        trade_strength = self.analyze_trade_strength(candles)

        # 2. 이동평균선 & 이격도 연산
        ma5 = sum(close_prices[:5]) / min(len(close_prices), 5) if close_prices else current_price
        ma20 = bb["middle"]
        ma60 = sum(close_prices[:60]) / min(len(close_prices), 60) if close_prices else current_price
        disparity_ma20 = (current_price / ma20 * 100.0) if ma20 > 0 else 100.0

        # 3. MTF 1시간봉 상위 추세 및 호가창 수급 연산
        mtf_1h = self.analyze_1h_trend(candles_1h)
        ob_info = self.analyze_orderbook(orderbook)

        coin_value = coin_balance * current_price
        is_holding = coin_value >= 4000.0
        pnl_pct = ((current_price - avg_buy_price) / avg_buy_price) * 100 if (avg_buy_price > 0 and is_holding) else 0.0

        # 최근 5개 캔들 요약
        recent_summary = []
        for c in candles[:5]:
            recent_summary.append(
                f"- 시가: {c.get('opening_price'):,.2f} | 고가: {c.get('high_price'):,.2f} | 저가: {c.get('low_price'):,.2f} | 종가: {c.get('trade_price'):,.2f} | 거래량: {c.get('candle_acc_trade_volume', 0):.4f}"
            )
        candles_text = "\n".join(recent_summary)

        # 4. 코인 고유 변동성(ATR %)에 따른 맞춤형 동적 손익비 가이드라인 (최소 손익비 1.5:1 보장)
        atr_pct = atr_info["atr_pct"]
        if atr_pct < 2.0:  # 저변동성 메이저
            tp_delta = max(current_price * 0.025, atr_info["atr"] * 1.8)
            sl_delta = max(current_price * 0.012, atr_info["atr"] * 1.0)
        elif atr_pct <= 4.0:  # 일반 알트코인
            tp_delta = max(current_price * 0.040, atr_info["atr"] * 2.0)
            sl_delta = max(current_price * 0.015, atr_info["atr"] * 1.1)
        else:  # 고변동성 급등주
            tp_delta = max(current_price * 0.060, atr_info["atr"] * 2.2)
            sl_delta = max(current_price * 0.020, atr_info["atr"] * 1.2)

        dynamic_tp = current_price + tp_delta
        support_sl = sr_levels["support_low"] * 0.992
        atr_sl = current_price - sl_delta
        dynamic_sl = min(support_sl, atr_sl, current_price * 0.985)

        # 5. 일일 쿼터 예산 가드: 신규 BUY는 닫고 기존 포지션 보호만 로컬 규칙을 유지한다.
        if self._uses_upbit_gemini_telemetry() and self.provider.name == "gemini" and hasattr(GeminiTelemetry, "can_make_api_call") and not GeminiTelemetry.can_make_api_call(for_emergency_exit=False):
            if not is_holding:
                logger.warning("[%s] Gemini AI 쿼터 예산 도달로 신규 BUY를 fail-closed 차단합니다.", market)
                return {"status": "PAUSE", "action": "HOLD", "entry_price": current_price, "target_price": dynamic_tp,
                        "stop_loss": dynamic_sl, "alloc_pct": 0.0, "reason": "Gemini AI 쿼터 도달 신규 BUY 차단", "alpha_score": 0}

        # Provider의 모델 목록이 비어도 업비트 동적 모델 탐색은 유지하되 로컬 BUY 폴백은 허용하지 않는다.
        provider_models = self.provider.models_for("trading", for_emergency_exit=False)
        candidate_models = provider_models or self.get_candidate_models(limit=3, for_emergency_exit=False)

        if not candidate_models:
            if self.provider.is_entry_fail_closed:
                AIProviderTelemetry.record_entry_safety(self.provider.exchange, blocked=True, reason="no_model", context="trading")
                return {"status": "PAUSE", "action": "HOLD", "entry_price": current_price, "target_price": dynamic_tp,
                        "stop_loss": dynamic_sl, "alloc_pct": 0.0, "reason": f"{self.provider_label} 가용 모델 없음으로 신규 BUY 차단", "alpha_score": 0}
            now_ts = time.time()
            with self._CLASS_LOCK:
                should_log_warning = (now_ts - self._LAST_ALL_COOLDOWN_LOG_TS) > self._ALL_COOLDOWN_LOG_INTERVAL_SEC
                if should_log_warning:
                    self.__class__._LAST_ALL_COOLDOWN_LOG_TS = now_ts

            if should_log_warning:
                logger.warning(f"[{market}] 모든 Gemini AI Lite 모델이 쿨다운/블랙리스트 상태입니다 ➜ [로컬 퀀트 알고리즘 엔진]으로 즉시 자동 전환")
            else:
                logger.debug(f"[{market}] Gemini AI Lite 모델 쿨다운 지속 중 ➜ [로컬 퀀트 알고리즘 엔진] 전환")

            self._record_local_fallback(market, "all models cooling down")
            return self._run_local_quant_engine(
                current_price, mtf_1h, disparity_ma20, rsi_val, bb, vol_info, candle_pattern,
                trade_strength, ob_info, dynamic_tp, dynamic_sl, is_holding, pnl_pct,
                vwap_info=vwap_info, macd_acc=macd_acc,
                btc_regime=btc_regime, is_night=night_active, candidate_type=normalized_candidate_type,
            )

        # StrategyPolicy 단일 원천에서 프롬프트와 사후 과열 가드레일 임계값을 동일하게 산출한다.
        overheat_limits = _resolve_overheat_limits(normalized_candidate_type, regime_upper)
        rsi_overheat_limit = overheat_limits["rsi_max"]
        pct_b_overheat_limit = overheat_limits["pct_b_max"]
        disp_overheat_limit = overheat_limits["disp_max"]

        # 6. 현재 StrategyPolicy를 AI 요청에도 그대로 주입해 정책 불일치를 방지한다.
        if normalized_candidate_type == "SWING":
            # entry_signal()과 동일하게 MTF 알파 토글(롤백 시 55/60 복귀) 기준으로 프롬프트 승인선을 맞춘다.
            use_swing_mtf_alpha = StrategyPolicy.is_swing_mtf_alpha_enabled(exchange_scope)
            if regime_upper == "RISK_OFF":
                current_alpha_threshold = (
                    StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF
                    if use_swing_mtf_alpha
                    else StrategyPolicy.SWING_MIN_ALPHA_SCORE_RISK_OFF
                )
            else:
                current_alpha_threshold = (
                    StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE
                    if use_swing_mtf_alpha
                    else StrategyPolicy.SWING_MIN_ALPHA_SCORE
                )
            policy_details = (
                "중기/추세추종 스윙(SWING) 전용 경로입니다. 대형 메이저 및 24h 거래대금 100억 원 이상 우량 알트코인을 대상으로 하며, "
                "4시간봉 확정 EMA20 상단 지지(>= +0.5%)와 1시간봉 EMA20/EMA50 정배열·추세 지지를 필수 검증합니다. "
                f"RISK_OFF 약세장에서는 비쇼크 구간에 한해 BTC 대비 상대강도(RS +{StrategyPolicy.SWING_RISK_OFF_MIN_RS_PCT:.1f}% 이상) 주도주만 제한 허용합니다. "
                f"5분봉 단기 과열 및 꼭짓점 추격을 막기 위해 5분봉 RSI <= {StrategyPolicy.SWING_MAX_RSI:.0f}, "
                f"%B <= {StrategyPolicy.SWING_MAX_PCT_B:.2f}, 직전 12봉 고점 대비 최소 "
                f"{StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH * 100:.1f}% 눌림 이격을 필수로 확인합니다. "
                f"목표 수익률은 4H Wilder ATR 동적 손절(1R = clamp(2.0*ATR_4H%, 메이저 2.0%~3.5% / 알트 3.5%~6.5%)) 기반 R-배수(1차 +2.0R 40%, 2차 +3.5R 30%, 본전 트리거 +1.5R, 트레일링 2.0*ATR_4H%)를 따르며(레거시 폴백 시 목표 +{StrategyPolicy.SWING_TARGET_PCT * 100:.1f}%, 손절 -{StrategyPolicy.SWING_STOP_LOSS_PCT * 100:.1f}%), "
                f"스윙 전용 MTF 알파(4H 구조·ADX 30점 + 1H ATR 정규화 눌림 25점 + 롤링 24H/72H RS·거래대금 Z-score 25점 + 5m 타이밍 20점, 기준 {StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE}점/RISK_OFF {StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF}점)로 평가합니다. "
                "시간 기반 타임스탑을 면제하고 4H 확정 종가 이탈 또는 4H 장중 이탈+1H 확정 EMA20 이탈 동시 확인 시에만 추세 청산합니다. "
                f"단일 종목 배분 상한은 리스크 패리티 기준 메이저 {StrategyPolicy.SWING_MAJOR_MAX_SINGLE_POS_PCT * 100:.0f}% / 알트 {StrategyPolicy.SWING_ALT_MAX_SINGLE_POS_PCT * 100:.0f}%이며, "
                f"포트폴리오 72H 유효 BTC 베타 상한({StrategyPolicy.get_portfolio_max_btc_beta():.2f}x), 시장 폭(BTC_DOMINANCE 알트 75% / BROAD_WEAKNESS RISK_OFF 격상), "
                f"미국장 변동성 시간대(18~05h KST: 눌림 지지 정상 허용, 돌파/확장 추격 알파 +{StrategyPolicy.SWING_US_SESSION_CHASE_ALPHA_PENALTY}점·비중 {int(StrategyPolicy.SWING_US_SESSION_CHASE_ALLOC_RATIO*100)}%) 필터를 따릅니다. "
                f"거시 레짐 스위치(BTC 일봉 확정 EMA{StrategyPolicy.MACRO_BTC_EMA_PERIOD})가 MACRO_BEAR/MACRO_UNKNOWN이면 신규 추세 스윙은 차단됩니다."
            )
        elif normalized_candidate_type == "MOMENTUM_BREAKOUT":
            current_alpha_threshold = get_momentum_breakout_alpha_threshold(regime_upper, night_active)
            policy_details = (
                f"모멘텀 돌파 전용입니다. 최신 확정 5분봉이 직전 {StrategyPolicy.MOMENTUM_BREAKOUT_LOOKBACK_BARS}봉 고점을 돌파(RS 주도주는 99.2% 이상 근접 지지 허용)하고, "
                f"거래량이 최근 20봉 평균의 {StrategyPolicy.MOMENTUM_BREAKOUT_VOLUME_RATIO_MIN:.1f}배 이상, 양봉, "
                f"RSI {StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MIN:.0f}~{StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MAX:.0f}, "
                f"1시간 EMA20의 {StrategyPolicy.MOMENTUM_BREAKOUT_MTF_EMA20_RATIO:.3f}배 이상을 모두 충족해야 합니다. "
                f"초입 주문 비중은 최대 종목 비중의 {StrategyPolicy.MOMENTUM_BREAKOUT_ALLOC_RATIO * 100:.0f}%를 넘지 않습니다. "
                f"현재 단계는 {normalized_momentum_phase}이며, 신규 BUY는 EARLY 단계에서만 가능합니다(일반 당일 변동률 +{StrategyPolicy.MOMENTUM_EARLY_MAX_CHANGE_RATE * 100:.1f}% 이하, RS 주도주는 최대 +{StrategyPolicy.RS_LEADER_EARLY_MAX_CHANGE_RATE * 100:.1f}% 이하). "
                f"(EXTENDED 단계는 로컬 퀀트 통과 및 AI 알파 {StrategyPolicy.MOMENTUM_EXTENDED_ALPHA_THRESHOLD_RISK_OFF}점 이상"
                f"(심야 {StrategyPolicy.MOMENTUM_EXTENDED_ALPHA_THRESHOLD_NIGHT_RISK_OFF}점), 최대 종목 비중의 {StrategyPolicy.MOMENTUM_EXTENDED_ALLOC_RATIO * 100:.0f}% 제한 추격 진입을 허용합니다.)"
            )
        elif normalized_candidate_type == "NEW_LISTING":
            current_alpha_threshold = get_new_listing_alpha_threshold(regime_upper, night_active)
            max_age_hours = StrategyPolicy.get_new_listing_max_age_hours()
            policy_details = (
                f"신규 상장 단타(NEW_LISTING) 전용 경로입니다. 4H/1H MTF 게이트는 면제되며 확정 5분봉 최소 "
                f"{StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED}개만 필요합니다. "
                f"상장 후 {max_age_hours}시간 이내 종목만 대상이며, 24시간 거래대금은 일반 "
                f"{StrategyPolicy.NEW_LISTING_MIN_TRADE_VALUE_24H / 100_000_000:.0f}억 원 / RISK_OFF "
                f"{StrategyPolicy.NEW_LISTING_MIN_TRADE_VALUE_24H_RISK_OFF / 100_000_000:.0f}억 원 이상, "
                f"당일 상승률은 일반 {StrategyPolicy.NEW_LISTING_MIN_CHANGE_RATE * 100:.1f}%~"
                f"{StrategyPolicy.NEW_LISTING_MAX_CHANGE_RATE * 100:.0f}% / RISK_OFF "
                f"{StrategyPolicy.NEW_LISTING_MIN_CHANGE_RATE_RISK_OFF * 100:.1f}%~"
                f"{StrategyPolicy.NEW_LISTING_MAX_CHANGE_RATE_RISK_OFF * 100:.1f}%, "
                f"BTC 대비 RS는 일반 +{StrategyPolicy.NEW_LISTING_MIN_RS * 100:.1f}% / RISK_OFF "
                f"+{StrategyPolicy.NEW_LISTING_MIN_RS_RISK_OFF * 100:.1f}% 이상이어야 합니다. "
                f"BTC 레짐이 CRASH이면 신규 진입이 차단되며, RISK_OFF에서는 위 엄격 기준을 적용합니다. "
                "스크리너 단계에서도 동일 SSOT(`classify_listing_maturity` + `is_new_listing_eligible`)로 "
                "자격 미충족 NEW_LISTING 후보는 AI 랭킹 입력 전에 제외됩니다. "
                f"1차 퀀트 new_listing_entry_signal() 통과 후에만 AI 분석이 호출되며, AI BUY 확인이 필수입니다"
                "기본 관찰 모드이며, 해당 거래소의 NEW_LISTING_ENFORCEMENT=true 명시 설정 전에는 실주문이 금지됩니다. "
                f"초기 주문 비중은 최대 종목 비중의 {StrategyPolicy.NEW_LISTING_ALLOC_RATIO * 100:.0f}%를 넘지 않습니다. "
                f"목표 수익률은 +{StrategyPolicy.NEW_LISTING_TARGET_PCT * 100:.1f}%, 손절선은 -"
                f"{StrategyPolicy.NEW_LISTING_STOP_LOSS_PCT * 100:.1f}% 기준이며, "
                f"청산은 하드스탑 -{StrategyPolicy.NEW_LISTING_HARD_STOP_PCT * 100:.0f}%, "
                f"분할익절 +{StrategyPolicy.NEW_LISTING_PARTIAL_TP_PCT * 100:.1f}%"
                f"({StrategyPolicy.NEW_LISTING_PARTIAL_TP_RATIO * 100:.0f}%), "
                f"트레일링 +{StrategyPolicy.NEW_LISTING_TRAILING_START_PCT * 100:.0f}%/드롭 "
                f"{StrategyPolicy.NEW_LISTING_TRAILING_DROP_PCT * 100:.0f}%, "
                f"{StrategyPolicy.NEW_LISTING_EARLY_EXIT_SECONDS // 60}분 조기탈출, "
                f"{StrategyPolicy.NEW_LISTING_TIME_STOP_SECONDS // 60}분 타임스탑을 적용합니다. "
                "MOMENTUM_BREAKOUT/RECOVERY_REBOUND/CONFIRMED 근거로 NEW_LISTING 조건을 대체하지 마세요."
            )
        elif normalized_candidate_type == "SHAKEOUT_SWEEP" or normalized_policy_mode == "SHAKEOUT_SWEEP":
            current_alpha_threshold = get_shakeout_sweep_alpha_threshold(regime_upper, night_active)
            policy_details = (
                "개미털기 유동성 스윕(SHAKEOUT_SWEEP) 역이용 전용 경로입니다. 세력의 스탑 헌팅(전저점·지지선 일시 이탈) 후 "
                f"긴 아랫꼬리(캔들 진폭의 {StrategyPolicy.SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO * 100:.0f}% 이상)를 달고 "
                f"전저점을 강력히 재탈환(Reclaim, {StrategyPolicy.SHAKEOUT_SWEEP_RECLAIM_BUFFER_RATIO:.3f}배 이상 복귀)한 저점 반등 셋업을 평가합니다. "
                f"손절선은 스윕 최저점 바로 아래(최대 -{StrategyPolicy.SHAKEOUT_SWEEP_MAX_STOP_PCT * 100:.1f}%), 목표가는 최소 +{StrategyPolicy.SHAKEOUT_SWEEP_TARGET_PCT * 100:.1f}% 이상이며 "
                f"초기 주문 비중은 최대 종목 비중의 {StrategyPolicy.SHAKEOUT_SWEEP_ALLOC_RATIO * 100:.0f}%입니다. "
                "BTC CRASH 또는 장대 음봉 추가 폭락 중에는 절대 진입하지 않으며, 스윕 저점 지지선을 엄격히 확인하세요."
            )
        elif normalized_policy_mode == "RECOVERY_REBOUND":
            current_alpha_threshold = max(
                StrategyPolicy.RECOVERY_REBOUND_ALPHA_THRESHOLD,
                get_alpha_buy_threshold(regime_upper, night_active),
            )
            policy_details = (
                "급락 후 반등 전용 경로입니다. RISK_OFF에서만 사용하며, 확정 5분봉 반등과 핵심 하드 게이트, "
                f"BTC 대비 RS +{StrategyPolicy.RECOVERY_REBOUND_RS_MIN * 100:.1f}% 이상, 24시간 거래대금 "
                f"{StrategyPolicy.MIN_TRADE_VALUE_RISK_OFF / 100_000_000:.0f}억 원 이상, 1시간 EMA20의 "
                f"{StrategyPolicy.RECOVERY_REBOUND_MTF_EMA20_RATIO:.3f}배 이상을 모두 충족해야 합니다. "
                f"초기 주문 비중은 일반 슬롯의 {StrategyPolicy.RECOVERY_REBOUND_ALLOC_RATIO * 100:.0f}%입니다."
            )
        else:
            current_alpha_threshold = get_alpha_buy_threshold(regime_upper, night_active)
            policy_details = (
                "일반 확인형 경로입니다. 로컬 하드 게이트(확정봉·MTF·RSI·볼린저·MA 정렬·이격·윗꼬리·"
                "저점권 반등)를 모두 통과한 후보만 AI 분석 대상입니다."
            )

        if regime_upper == "RISK_OFF":
            if normalized_candidate_type == "NEW_LISTING":
                risk_off_instruction = (
                    f"약세장 신규 상장 단타(NEW_LISTING) 경로입니다. 24시간 거래대금 "
                    f"{StrategyPolicy.NEW_LISTING_MIN_TRADE_VALUE_24H_RISK_OFF / 100_000_000:.0f}억 원 이상, "
                    f"당일 상승률 {StrategyPolicy.NEW_LISTING_MIN_CHANGE_RATE_RISK_OFF * 100:.1f}%~"
                    f"{StrategyPolicy.NEW_LISTING_MAX_CHANGE_RATE_RISK_OFF * 100:.1f}%, "
                    f"BTC 대비 RS +{StrategyPolicy.NEW_LISTING_MIN_RS_RISK_OFF * 100:.1f}% 이상, "
                    f"알파 승인선 {current_alpha_threshold}점 이상 및 자체 수급이 확인되면 독립적으로 BUY를 검토하세요."
                )
            elif normalized_policy_mode == "RECOVERY_REBOUND":
                risk_off_instruction = (
                    f"반등 전용 경로이므로 BTC 대비 RS +{StrategyPolicy.RECOVERY_REBOUND_RS_MIN * 100:.1f}% 이상과 "
                    "독자 수급이 확인되지 않으면 HOLD를 반환하세요."
                )
            elif normalized_candidate_type == "SWING":
                risk_off_instruction = (
                    f"약세장 유연형 스윙(SWING) 경로입니다. 매크로 쇼크나 CRASH가 아닌 일반 RISK_OFF에서는 "
                    f"BTC 대비 상대강도(RS +{StrategyPolicy.SWING_RISK_OFF_MIN_RS_PCT:.1f}% 이상)가 확인된 독자 강세 주도주이면서 "
                    f"4H EMA20 지지, 1H 추세, 5분봉 비과열(RSI <= {StrategyPolicy.SWING_MAX_RSI:.0f}, %B <= {StrategyPolicy.SWING_MAX_PCT_B:.2f}, 전고점 대비 {StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH * 100:.1f}% 이상 눌림)이 살아있을 때만 BUY를 검토하고, 그 외 역배열·약세·고점 추격 종목은 HOLD를 반환하세요."
                )
            else:
                risk_off_instruction = (
                    f"약세장(RISK_OFF) 구간입니다. 스윙 전용 모드에서는 4H EMA20(+0.5% 이상) 및 1H 정배열, "
                    f"BTC 대비 상대강도(RS +1.5% 이상), 5분봉 비과열(RSI <= {StrategyPolicy.SWING_MAX_RSI:.0f}, %B <= {StrategyPolicy.SWING_MAX_PCT_B:.2f}, 전고점 대비 {StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH * 100:.1f}% 이상 눌림)이 확인된 주도주만 선별적으로 검토하고 그 외 약세 종목은 HOLD를 반환하세요."
                )
        else:
            risk_off_instruction = "비트코인 15분 대폭락(CRASH)이거나 시장 데이터가 불확실한 경우에만 신규 매수를 차단하고 HOLD를 반환하세요. 그 외에는 개별 종목의 기술적 지표와 수급을 최우선 평가하여 독립적으로 승인하세요."

        # 7. 기관 퀀트 헤지펀드 시스템 프롬프트 v5.2
        memory_section = f"\n{trade_memory_context}\n" if trade_memory_context else ""
        rs_line = f"- 비트코인 대비 상대 강도(RS): {rs_context}\n" if rs_context else ""

        # 다중 타임프레임 압축 시퀀스, WS 실체결 CVD, 보유 포트폴리오 노출도·베타, 김프·거시 이벤트 참고 블록 구성
        mtf_4h_seq = self._format_compressed_candles(candles_4h, "4H 최근 6봉", limit=6)
        mtf_1h_seq = self._format_compressed_candles(candles_1h, "1H 최근 6봉", limit=6)
        trade_flow_desc = self._format_real_trade_flow_desc(real_trade_flow, trade_strength["desc"])
        if isinstance(portfolio_context, dict) and portfolio_context:
            held_list = portfolio_context.get("held_markets") or []
            exp_pct = float(portfolio_context.get("total_exposure_pct", 0.0) or 0.0)
            eff_beta = float(portfolio_context.get("effective_beta", 0.0) or 0.0)
            max_beta = float(portfolio_context.get("max_beta", 1.35) or 1.35)
            portfolio_extra_line = (
                f"\n- 포트폴리오 노출도: {exp_pct:.1f}% | 보유 종목({len(held_list)}개): "
                f"{', '.join(held_list) if held_list else '없음'} | 72H 유효 BTC 베타: {eff_beta:.2f}x / {max_beta:.2f}x"
            )
        else:
            portfolio_extra_line = ""
        if isinstance(macro_event_context, dict) and macro_event_context:
            kimp = macro_event_context.get("kimchi_premium_pct")
            kimp_label = str(macro_event_context.get("kimchi_label") or "")
            ev_active = bool(macro_event_context.get("event_window_active", False))
            next_ev = str(macro_event_context.get("next_event_desc") or "없음")
            kimp_str = f"{float(kimp):+.2f}% ({kimp_label})" if isinstance(kimp, (int, float)) else "미산출"
            macro_event_section = (
                f"\n- 김치 프리미엄/거시 일정(참고): 김프 {kimp_str} | "
                f"FOMC/CPI/NFP 이벤트 주의구간={'예' if ev_active else '아니오'} | 다음 일정: {next_ev}"
            )
        else:
            macro_event_section = ""

        prompt = f"""당신은 월스트리트 헤지펀드 출신의 수석 암호화폐 퀀트 트레이더이자 리스크 관리·반증(Red-Team) 심사관입니다.
Python 정량 엔진이 산출한 기준선(동적 손절·R-배수 목표·리스크 패리티)을 전제로, 설거지 윗꼬리·쌍봉 저항·허매수벽·김프 과열·거시 이벤트 리스크 등 구조적 반증(Veto)에 집중하고 제공된 {market}의 모든 시그널을 종합해 JSON으로 제시하세요.

### [0. 대장주(BTC) 거시 시장 환경 & 코인 상대 강도(RS)]
- 비트코인 시장 상태: {btc_context}
{rs_line}※ 알트코인은 비트코인의 단기 급락세에 취약합니다. {risk_off_instruction}

### [0-1. 이번 요청의 실행 정책 — AI가 절대 우회할 수 없음]
- BTC 레짐: {regime_upper} | 심야 세션(00:00~07:00 KST): {'예' if night_active else '아니오'}
- 후보 유형: {normalized_candidate_type} | 모멘텀 단계: {normalized_momentum_phase} | 정책 경로: {normalized_policy_mode}
- 현재 알파 승인 기준: {current_alpha_threshold}점 이상
- 경로 조건: {policy_details}
- AI의 판단은 주문 권한이 아닙니다. 로컬 하드 게이트, 주문 REST 대사 완료, WebSocket 정상, 종목별 쿨다운, 미해결 주문 부재, 리스크 한도, 호가 영향 검증 중 하나라도 불충족하면 시스템은 BUY를 제출하지 않습니다.
- 데이터가 누락·모순되거나 위 조건의 충족 여부를 확인할 수 없으면 추정하지 말고 반드시 HOLD를 반환하세요. ACK는 체결이 아니며 체결·포지션·손익 상태를 가정하지 마세요.

### [0-2. 증거 우선 의사결정 절차 — 결론보다 검증을 먼저 수행]
아래 순서를 생략하거나 임의의 외부 정보·추측으로 보완하지 마세요.
1. 제공된 수치만 사용해 7대 팩터 각각을 `충족`, `미충족`, `판정불가`로 분류하세요. 수치가 없거나 서로 모순되면 `판정불가`이며 해당 팩터는 0점입니다.
2. 각 충족 판정에는 이 요청에 포함된 수치 또는 상태를 하나씩 근거로 사용하세요.
3. 후보 유형과 정책 경로에 맞는 경로 조건을 확인하세요. `MOMENTUM_BREAKOUT`은 돌파 추격을 일반 눌림목 근거로, `RECOVERY_REBOUND`는 반등 기대를 일반 상승장 근거로, `NEW_LISTING`은 신규상장 초기 수급을 일반 확인형·모멘텀·반등 근거로 바꾸어 해석하지 마세요.
4. `ALPHA_SCORE`는 위 7대 팩터의 검증 결과만 반영한 0~100 정수입니다. BUY는 현재 알파 승인 기준 이상이고, 핵심 안전 조건(손익비 확보 및 과열 미발생)이 충족될 때 선택하세요.
5. 결론을 내리기 전에 가장 강한 반대 근거 1개와 매수 가설의 무효화 조건 1개를 확인하세요. REASON에 기록하는 가설 무효화 조건은 분석 근거이며 별도 자동 청산 조건을 설정하지 않습니다. 단, 손절선과 손익비(1:1.3 이상)가 명확히 확보되어 리스크 관리가 가능한 통제된 위험인 경우 과도하게 방어적인 HOLD를 지양하고 BUY를 승인하세요.

### [1. MTF 상위 추세 & VWAP 기관 수급 & 호가창 수급 데이터]
- 1시간봉 대세 방향: {mtf_1h['desc']}
- {mtf_4h_seq}
- {mtf_1h_seq}
- VWAP(거래량가중평균가): {vwap_info['vwap']:,.2f} KRW (현재가 대비 이격: {vwap_info['disparity_pct']:+.2f}%, {'🟢 VWAP 상단 지지' if vwap_info['is_above'] else '🔴 VWAP 하단 저항'})
- 실시간 호가창 잔량: {ob_info['imbalance_desc']}
- 실시간 체결강도/CVD: {trade_flow_desc}
- 실시간 고래(3,000만 원↑) 수급 흐름: {whale_context}{macro_event_section}
- 코인 고유 변동폭(ATR 14): {atr_info['atr']:,.2f} KRW ({atr_info['atr_pct']}% - {'🔥 고변동성 급등주' if atr_info['atr_pct'] >= 3.0 else '평온한 변동성'})

### [2. 5분봉 정밀 퀀트 지표 데이터]
- 현재 체결가: {current_price:,.2f} KRW
- 캔들 패턴: {candle_pattern}
- 이동평균선: MA5={ma5:,.2f} | MA20={ma20:,.2f} | MA60={ma60:,.2f}
- MA20 이격도(Disparity): {disparity_ma20:.2f}% ({'⚠️ 과열 이격' if disparity_ma20 >= 106.0 else ('🟢 추세/눌림 적정' if 98.0 <= disparity_ma20 <= 104.5 else '과매도 이격')})
- 모멘텀(RSI 14): {rsi_val}
- MACD 가속도: 상태={macd_acc['momentum_state']} | Slope={macd_acc['slope']} | Hist={macd_acc['hist']} ({'🟢 모멘텀 확장 가속' if macd_acc['is_accelerating'] else '모멘텀 둔화/하락'})
- 볼린저 밴드(20, 2.0): 상단={bb['upper']:,.2f} | 중심={bb['middle']:,.2f} | 하단={bb['lower']:,.2f} | 위치(%B)={bb['pct_b']}
- 거래량 상태: 현재={vol_info['current_vol']} | 5봉평균={vol_info['avg_vol_5']} ({vol_info['vol_ratio']}배 {'🚨 급증 폭발' if vol_info['is_spike'] else '평이'})
- 최근 주요 레벨: 전고점 저항={sr_levels['resistance_high']:,.2f} | 전저점 지지={sr_levels['support_low']:,.2f}
- 최근 캔들 흐름:
{candles_text}

### [3. 현재 계좌 포트폴리오 상태]
- 보유 여부: {'🔒 [보유 중]' if is_holding else '⚪ [미보유 (현금)]'} | 가용 원화: {krw_balance:,.0f} KRW
- 보유 수량: {coin_balance:.8f} {currency} (평가: {coin_value:,.0f} KRW) | 평단가: {avg_buy_price:,.2f} KRW (손익률: {pnl_pct:+.2f}%){portfolio_extra_line}

### [4. 7대 복합 팩터 앙상블 매수 승인 규칙]
신규 매수(BUY) 승인을 내리기 위해서는 아래 7대 팩터 종합 점수가 **이번 요청의 현재 알파 승인 기준({current_alpha_threshold}점) 이상**이어야 합니다:
1. [MTF 1H 추세] 1시간봉 대세 하락장이 아니거나, 1시간봉이 약세/조정이더라도 5분봉 지지선 안착 및 기술적 반등 시그널이 확보될 것 (단, 약세장 RISK_OFF 시 1H EMA20 대비 -2.0% 초과 이탈한 극심한 역추세는 배제).
2. [VWAP 기관 수급] 현재가가 VWAP 상단에 안착 지지 또는 돌파할 것.
3. [MACD 가속도] 히스토그램 기울기가 양의 방향으로 가속 확장 중이거나, 음의 모멘텀이 둔화되어 반등 전환 조짐일 것 (단, 약세장 RISK_OFF 시 히스토그램 기울기(Slope) > 0 양수(POSITIVE) 필수, NEUTRAL/NEGATIVE는 매수 승인 절대 금지).
4. [RSI 골든존] 5분봉 RSI가 35 ~ {rsi_overheat_limit:.0f} 사이일 것 (현재 경로/레짐 상한 {rsi_overheat_limit:.1f}).
5. [볼린저 밴드 & 이격] MA20 이격도 97.0%~{disp_overheat_limit:.1f}% 및 %B <= {pct_b_overheat_limit:.2f} (StrategyPolicy 동일 기준).
6. [수급 & 호가창] 호가 갭 <= 0.50%, 호가 잔량비 >= 0.95 (약세장 RISK_OFF 시 >= 1.00), 비메이저 알트 변동성 ATR% >= 0.25%, 체결강도 75% 이상 또는 고래 유입.
7. [기대 손익비 & 수수료 완충] (목표가 - 진입가) >= 1.3 * (진입가 - 손절가) 수학적 보장. 특히 단가 10원 미만 초저가 코인은 수수료·슬리피지 방어를 위해 최소 +0.55% 이상의 완충 마진을 확보할 것.

※ [상투 추격 방지] 이미 최근 캔들이 급등하여 볼린저 밴드 상단 이탈(%B > {pct_b_overheat_limit:.2f}) 및 윗꼬리(50% 이상)가 길게 달린 상투 추격(Chasing the Top)은 주의(HOLD)하되, 5분봉 VWAP/MA20 지지 또는 거래량이 실린 강력한 추세 돌파/반등 파동은 손익비 1:1.3 이상 확보 시 적극적으로 BUY를 승인하세요.

### [5. 목표가/손절가 수학적 유효성 규칙]
- BUY 시: 반드시 '손절가 < 진입가 <= 현재가 < 목표가' 관계를 만족해야 하며, 진입가(ENTRY_PRICE)는 시장가 추격을 지양하고 현재가 이하의 5분봉 VWAP, MA20, 또는 전저점 지지선 부근의 **저점 눌림목 지정가**로 산출하여 안전마진과 손익비 1:1.5 이상을 유지하세요. 매수 주문은 계획 진입가 상한(스윙/고확신 및 스프레드 0.50% 이내일 때만 제한적 추격 버퍼 허용)을 초과하여 추격하지 않으며 미체결될 수 있습니다.
- HOLD 시: 0을 적지 말고, **"5분봉 MA20 부근 눌림목 지지선(ENTRY_PRICE)"**, **"직전 지지선 손절가(STOP_LOSS)"**, **"목표가(TARGET_PRICE)"**를 기재하여 향후 진입 기준선을 제시하세요.
{memory_section}
### [JSON 출력 필수 스키마]
반드시 마크다운 백틱 없는 순수 JSON 포맷으로만 응답하세요:
{{
  "STATUS": "ACTIVE",
  "ACTION": "BUY", "SELL", 또는 "HOLD",
  "ENTRY_PRICE": {int(current_price) if current_price >= 100 else round(current_price, 2)},
  "TARGET_PRICE": {int(dynamic_tp) if dynamic_tp >= 100 else round(dynamic_tp, 2)},
  "STOP_LOSS": {int(dynamic_sl) if dynamic_sl >= 100 else round(dynamic_sl, 2)},
  "ALLOC_PCT": 0.5,
  "ALPHA_SCORE": 0,
  "CONFIDENCE": 0.85,
  "RED_FLAGS": [],
  "REASON": "반드시 한국어로 1~2줄 작성: 충족/미충족 핵심 팩터, 가장 강한 반대 근거(설거지 윗꼬리·쌍봉·허매수벽·김프·거시 이벤트 등), 진입 가설 무효화 조건을 제공된 수치로만 요약"
}}
"""

        # Provider 응답 검증 및 로컬 2단계 검증을 적용한다.
        provider_result = self.provider.complete_json(
            prompt, candidate_models, ENTRY_JSON_SCHEMA, context=market, timeout=25.0, max_tokens=4000, strict=False,
        )
        parsed = provider_result.value
        if isinstance(parsed, dict):
            model = provider_result.model
            status = str(parsed.get("STATUS", "ACTIVE")).upper()
            action = str(parsed.get("ACTION", "HOLD")).upper()
            entry_p = _safe_finite_float(parsed.get("ENTRY_PRICE"), current_price)
            target_p = _safe_finite_float(parsed.get("TARGET_PRICE"), 0.0)
            stop_l = _safe_finite_float(parsed.get("STOP_LOSS"), 0.0)
            alloc_p = _safe_finite_float(parsed.get("ALLOC_PCT"), 0.3)
            reason_t = str(parsed.get("REASON", "AI 퀀트 분석"))
            entry_p = entry_p if entry_p > 0 else current_price
            target_p = target_p if target_p > 0 else dynamic_tp
            stop_l = stop_l if stop_l > 0 else dynamic_sl
            if action == "BUY":
                # Provider와 무관한 과열 하드 가드는 프롬프트와 동일한 StrategyPolicy 임계값을 사용한다.
                overheat_reasons = []
                if rsi_val > rsi_overheat_limit:
                    overheat_reasons.append(f"RSI과열({rsi_val:.1f}>{rsi_overheat_limit:.1f})")
                if float(bb.get("pct_b", 0.5)) > pct_b_overheat_limit:
                    overheat_reasons.append(f"볼린저상단이탈(%B {float(bb.get('pct_b', 0.5)):.2f}>{pct_b_overheat_limit:.2f})")
                if disparity_ma20 > disp_overheat_limit:
                    overheat_reasons.append(f"MA20이격과열({disparity_ma20:.1f}%>{disp_overheat_limit:.1f}%)")
                tp_pct = float(trade_strength.get("trade_power_pct", 100.0))
                if normalized_candidate_type != "MOMENTUM_BREAKOUT" and tp_pct > 2500.0:
                    overheat_reasons.append(f"체결강도비정상과열({tp_pct:.0f}%>2500%)")
                if overheat_reasons:
                    action, alloc_p = "HOLD", 0.0
                    reason_t = f"[과열 가드레일 작동: HOLD 강제 전환 ({', '.join(overheat_reasons)})] {reason_t}"
                else:
                    # 고점 추격 방지: 진입가가 현재가보다 높으면 현재가 이하로 클램핑
                    if entry_p > current_price:
                        entry_p = current_price
                    target_p = target_p if target_p > current_price else dynamic_tp
                    stop_l = stop_l if 0 < stop_l < current_price else dynamic_sl
                    if current_price - stop_l > 0 and (target_p - current_price) / (current_price - stop_l) < 1.3:
                        target_p = current_price + ((current_price - stop_l) * 1.5)
            alloc_p = alloc_p / 100.0 if alloc_p > 1.0 else alloc_p
            alloc_p = 0.0 if action == "HOLD" else (max(0.1, min(alloc_p, 1.0)) if alloc_p > 0 else (0.5 if action == "BUY" else 1.0))
            raw_conf = parsed.get("CONFIDENCE")
            confidence = None
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                c_val = float(raw_conf)
                c_val = c_val / 100.0 if c_val > 1.0 else c_val
                if math.isfinite(c_val):
                    confidence = round(max(0.5, min(1.0, c_val)), 3)
            raw_flags = parsed.get("RED_FLAGS")
            red_flags = [str(f).strip()[:64] for f in (raw_flags if isinstance(raw_flags, list) else []) if str(f).strip()][:5]
            res = {"status": status, "action": action, "entry_price": entry_p, "target_price": target_p,
                   "stop_loss": stop_l, "alloc_pct": alloc_p, "reason": f"[{model}] {reason_t}",
                   "alpha_score": int(parsed.get("ALPHA_SCORE") or parsed.get("alpha_score", 0) or 0),
                   "confidence": confidence if confidence is not None else 1.0,
                   "red_flags": red_flags}
            if hasattr(self, "_analysis_cache") and cache_key:
                self._analysis_cache[cache_key] = {"cached_at": time.time(), "price": current_price, "market_snapshot": market_snapshot, "result": res}
                self._analysis_cache[stable_cache_key] = {
                    "cached_at": time.time(), "price": current_price, "market_snapshot": market_snapshot, "result": res,
                }
            return res

        last_error = provider_result.error_kind or "api_failure"
        if self.provider.is_entry_fail_closed:
            logger.warning("[%s] %s 호출 실패(%s)로 신규 BUY를 fail-closed 차단합니다.", market, self.provider_label, last_error)
            fail_res = {
                "status": "PAUSE", "action": "HOLD", "entry_price": current_price, "target_price": dynamic_tp,
                "stop_loss": dynamic_sl, "alloc_pct": 0.0, "reason": f"{self.provider_label} 실패({last_error}) 신규 BUY 차단", "alpha_score": 0,
            }
            # [네거티브 캐싱] 실패 응답은 정상 장기 캐시(stable_cache_key)와 분리해 cache_key에만 짧은 TTL(기본 60초)로 저장한다.
            if hasattr(self, "_analysis_cache") and cache_key:
                self._analysis_cache[cache_key] = {
                    "cached_at": time.time(),
                    "price": current_price,
                    "market_snapshot": market_snapshot,
                    "result": fail_res,
                    "failure": True,
                }
            return fail_res

        logger.warning(f"{self.provider_label} API 호출 제한({last_error}) ➜ [로컬 퀀트 알고리즘 엔진]으로 즉시 자동 전환합니다.")
        self._record_local_fallback(market, last_error)
        local_res = self._run_local_quant_engine(
            current_price, mtf_1h, disparity_ma20, rsi_val, bb, vol_info, candle_pattern,
            trade_strength, ob_info, dynamic_tp, dynamic_sl, is_holding, pnl_pct,
            vwap_info=vwap_info, macd_acc=macd_acc,
            btc_regime=btc_regime, is_night=night_active, candidate_type=normalized_candidate_type,
        )
        if hasattr(self, "_analysis_cache") and cache_key:
            self._analysis_cache[cache_key] = {"cached_at": time.time(), "price": current_price, "market_snapshot": market_snapshot, "result": local_res}
            self._analysis_cache[stable_cache_key] = {
                "cached_at": time.time(), "price": current_price, "market_snapshot": market_snapshot, "result": local_res,
            }
        return local_res

    def _call_gemini_json(
        self,
        prompt: str,
        candidate_models: list[str] | None = None,
        timeout: float = 15.0,
        max_tokens: int = 2000,
        schema: dict[str, Any] | None = None,
        *,
        context: str = "macro_or_batch",
        schema_name: str | None = None,
        strict: bool | None = None,
    ) -> dict[str, Any] | list[Any] | None:
        """Provider를 통해 JSON 응답을 받고 공통 호출 계약을 유지합니다."""
        if not self.api_key:
            return None

        ex = getattr(self.provider, "exchange", "upbit")
        resolved_schema_name = schema_name or f"{ex}_batch_result"

        is_emergency = "holding" in context or "emergency" in context
        provider_models = candidate_models or self.provider.models_for("trading", for_emergency_exit=is_emergency)
        # 동적 모델 탐색은 분석 호출 수단일 뿐 BUY fallback이 아니므로 fail-closed와 병행한다.
        models = provider_models or self.get_candidate_models(limit=3, for_emergency_exit=is_emergency)
        if not models:
            return None
        resolved_schema = schema or {"type": "object", "additionalProperties": False, "required": [], "properties": {}}
        use_strict = True if strict is None else strict
        result = self.provider.complete_json(
            prompt,
            models,
            resolved_schema,
            context=context,
            timeout=timeout,
            max_tokens=max_tokens,
            schema_name=resolved_schema_name,
            strict=use_strict,
        )
        return result.value if isinstance(result.value, (dict, list)) else None

    def evaluate_holding_position(
        self,
        market: str,
        current_price: float,
        avg_buy_price: float,
        candles: list[dict[str, Any]],
        candles_1h: list[dict[str, Any]] | None = None,
        orderbook: dict[str, Any] | None = None,
        hold_duration_sec: float = 0.0,
        btc_context: str = "",
        candles_4h: list[dict[str, Any]] | None = None,
        strategy_mode: str = "SCALP",
        entry_reason: str = "",
        peak_price: float = 0.0,
        partial_tp_stage: int = 0,
        real_trade_flow: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        [1순위] 기보유 포지션 동적 청산 및 러너(Runner) 추세 추종 평가
        - EMERGENCY_EXIT: 세력 덤핑/대량 매도/윗꼬리 거래량 폭증 감지 시 조기 전량 탈출
        - RUNNER_HOLD: 강력한 장대양봉 돌파 지속 시 기계적 익절 보류 및 목표가 상향
        - TIGHTEN_STOP: 단기 지지선 안착 시 손절가 상향(수익 보존)
        - HOLD: 정상 유지
        """
        fallback_res = {
            "action": "HOLD",
            "reason": "로컬 지표 감시 유지 (기본)",
            "adjusted_target_price": None,
            "adjusted_stop_loss": None,
            "confidence": 50,
        }
        if not candles or avg_buy_price <= 0:
            return fallback_res

        exchange_scope = str(getattr(self.provider, "exchange", "default")).lower()
        groq_provider = self._get_groq_provider(exchange_scope)
        if not self.api_key and groq_provider is None:
            return fallback_res

        # 로컬 손절·트레일링은 AI와 독립적으로 즉시 실행된다. AI 보유 평가 캐시는
        # 가격(1.5%), 고점 대비 낙폭(1.5%p 악화), 호가/거래량 스냅샷, 분할익절 단계 변화 시 즉시 무효화한다.
        pnl_pct = ((current_price - avg_buy_price) / avg_buy_price) * 100.0 if avg_buy_price > 0 else 0.0
        eff_peak = max(float(peak_price or 0.0), current_price, avg_buy_price)
        dd_from_peak_pct = ((current_price - eff_peak) / eff_peak * 100.0) if eff_peak > 0 else 0.0
        market_snapshot = _cache_market_snapshot(candles, orderbook)
        pnl_band = "LOSS_ALERT" if pnl_pct <= -2.0 else ("PROFIT_PROTECT" if pnl_pct >= 2.0 else "NORMAL")
        adaptive_ttl = 300.0 if pnl_band == "LOSS_ALERT" else max(300.0, float(os.getenv("GEMINI_HOLDING_CACHE_SEC", "900")))
        negative_cache_ttl = _negative_cache_ttl_sec()

        # 거래소와 손익 구간을 키에 포함해 거래소 혼합을 막고 급락·스냅샷 변화 시 즉시 재평가한다.
        cache_key = f"HOLDING:{exchange_scope}:{market}:{pnl_band}"
        legacy_key = f"HOLDING:{market}"
        lookup_key = cache_key if (hasattr(self, "_holding_eval_cache") and cache_key in self._holding_eval_cache) else legacy_key
        if hasattr(self, "_holding_eval_cache") and lookup_key in self._holding_eval_cache:
            cached = self._holding_eval_cache[lookup_key]
            cached_age = time.time() - float(cached.get("cached_at", 0))
            if cached.get("failure"):
                if cached_age < negative_cache_ttl and _holding_eval_cache_matches(
                    cached,
                    current_price=current_price,
                    dd_from_peak_pct=dd_from_peak_pct,
                    partial_tp_stage=partial_tp_stage,
                    market_snapshot=market_snapshot,
                ):
                    self._record_cache_hit(market)
                    return dict(cached["result"])
            elif cached_age < adaptive_ttl and _holding_eval_cache_matches(
                cached,
                current_price=current_price,
                dd_from_peak_pct=dd_from_peak_pct,
                partial_tp_stage=partial_tp_stage,
                market_snapshot=market_snapshot,
            ):
                self._record_cache_hit(market)
                return dict(cached["result"])

        try:
            close_prices = [float(c.get("trade_price", 0)) for c in candles if "trade_price" in c]
            pnl_pct = ((current_price - avg_buy_price) / avg_buy_price) * 100.0
            hold_min = hold_duration_sec / 60.0

            rsi_val = self.calculate_rsi(close_prices, 14) if close_prices else 50.0
            bb = self.calculate_bollinger_bands(close_prices, 20, 2.0)
            vwap_info = self.calculate_vwap(candles)
            trade_strength = self.analyze_trade_strength(candles)
            trade_flow_desc = self._format_real_trade_flow_desc(real_trade_flow, trade_strength["desc"])
            ob_info = self.analyze_orderbook(orderbook)
            vol_info = self.analyze_volume_spike(candles)
            candle_pattern = self.analyze_candle_patterns(candles)
            mtf_1h = self.analyze_1h_trend(candles_1h)
            mtf_4h_seq = self._format_compressed_candles(candles_4h, "4H 최근 6봉", limit=6)
            eff_peak = max(float(peak_price or 0.0), current_price, avg_buy_price)
            dd_from_peak_pct = ((current_price - eff_peak) / eff_peak * 100.0) if eff_peak > 0 else 0.0
            mode_label = str(strategy_mode or "SCALP").upper()
            entry_reason_line = f"\n- 진입 근거: {str(entry_reason)[:140]}" if entry_reason else ""

            prompt = f"""당신은 암호화폐 퀀트 펀드의 수석 포지션 관리자(Risk Manager)입니다.
현재 보유 중인 포지션 [{market}]의 실시간 수급과 차트를 정밀 분석하여 다음 중 단 하나의 행동을 결정하세요:

1. "EMERGENCY_EXIT": 거래량 실린 윗꼬리 장대음봉, 대량 매도벽 출회, VWAP 이탈, 직전 저점 붕괴 등 돌이킬 수 없는 세력 덤핑/급락 징후 시 기계적 손절 전에 "즉시 시장가 전량 탈출" (※ 주의: 진입 초기 10분 이내의 단순 호가 흔들림, 손실률 -0.8% 이내의 미세 조정, 지지선 유지 상태에서는 절대 남발하지 말고 HOLD 선택)
2. "RUNNER_HOLD": 거래량 급증 장대양봉 돌파, 신고가 랠리 강력 지속 시 "기계적 소액 익절을 보류하고 목표가를 상향하여 추세 최대 향유"
3. "TIGHTEN_STOP": 현재 손익률이 최소 +{StrategyPolicy.BREAKEVEN_MIN_PROFIT_PCT * 100:.1f}% 이상 확보된 안정적 수익권에서만 선택 가능하며, 수익 보전을 위해 손절가를 평단가 이상(안전 마진 확보)으로 상향 (※ 주의: 손익률 +{StrategyPolicy.BREAKEVEN_MIN_PROFIT_PCT * 100:.1f}% 미만의 보합/미세수익 구간에서는 호가 노이즈 조기 털림 방지를 위해 절대 TIGHTEN_STOP을 선택하지 말고 HOLD 유지)
4. "HOLD": 정상적인 추세 유지/건강한 숨고르기 상태

### [판단 가이드라인]
- 손익률이 -0.8% 이내이거나 보유 시간이 짧은 경우, 단순 체결강도 저하나 일시적 매도벽만으로 EMERGENCY_EXIT을 선택하지 마십시오. 이는 정상적인 시장 노이즈일 수 있습니다.
- 진짜 덤핑(장대음봉 + 거래량 급증 + 지지선 이탈)이 명백한 경우에만 높은 확신(CONFIDENCE 80 이상)으로 EMERGENCY_EXIT을 결정하십시오.
- TIGHTEN_STOP은 반드시 현재 손익률이 +{StrategyPolicy.BREAKEVEN_MIN_PROFIT_PCT * 100:.1f}% 이상일 때만 선택하십시오. 미미한 수익 상태에서 조급하게 손절선을 평단가로 바짝 붙이면 정상적인 호가 흔들림에 털려 추세를 놓치게 되므로, 이 구간의 건강한 숨고르기는 반드시 HOLD로 대응하십시오.
- RUNNER_HOLD와 TIGHTEN_STOP에는 같은 손절 보호 기준이 적용됩니다. 현재 수익률이 +{StrategyPolicy.BREAKEVEN_MIN_PROFIT_PCT * 100:.1f}% 이상이고, 평단가 대비 +{StrategyPolicy.BREAKEVEN_STOP_PCT * 100:.1f}%와 현재가 대비 최소 {StrategyPolicy.MIN_TRAILING_GAP_PCT * 100:.1f}%의 여유를 동시에 충족할 수 있을 때만 제안하십시오. 그 외에는 HOLD를 선택하십시오.

### [현재 포지션 상태]
- 마켓: {market} | 전략 모드: {mode_label} | 보유 시간: {hold_min:.1f}분 | 분할익절 단계: {int(partial_tp_stage or 0)}차 완료
- 평단가: {avg_buy_price:,.2f} KRW | 현재가: {current_price:,.2f} KRW | 최고점: {eff_peak:,.2f} KRW (고점 대비 낙폭: {dd_from_peak_pct:+.2f}%)
- 현재 손익률: {pnl_pct:+.2f}%{entry_reason_line}
- 대장주(BTC) 시황: {btc_context or '정상 안정세'}

### [상위 타임프레임(1H/4H) 및 실시간 퀀트 데이터]
- 1시간봉 추세: {mtf_1h['desc']}
- {mtf_4h_seq}
- 체결강도/CVD: {trade_flow_desc}
- VWAP: {vwap_info['vwap']:,.2f} KRW ({'🟢 VWAP 상단 지지' if vwap_info['is_above'] else '🔴 VWAP 하단 저항'})
- RSI(14): {rsi_val:.1f} | 볼린저 위치(%B): {bb['pct_b']:.2f}
- 거래량: {vol_info['vol_ratio']}배 ({'🚨 거래량 급증' if vol_info['is_spike'] else '평이'})
- 캔들 패턴: {candle_pattern}
- 호가창 잔량: {ob_info['imbalance_desc']} (매수/매도비: {ob_info['bid_ask_ratio']:.2f})

### [JSON 출력 필수 스키마]
반드시 마크다운 백틱 없이 순수 JSON으로만 응답하세요:
{{
  "ACTION": "HOLD" | "EMERGENCY_EXIT" | "RUNNER_HOLD" | "TIGHTEN_STOP",
  "REASON": "반드시 한국어로 결정 사유 1줄 요약",
  "ADJUSTED_TARGET_PRICE": {round(current_price * 1.05, 2)},
  "ADJUSTED_STOP_LOSS": {round(avg_buy_price * 1.015, 2)},
  "CONFIDENCE": 85
}}
"""
            parsed: dict[str, Any] | None = None
            used_provider_label = self.provider_label

            # 1순위: 초저지연 Groq 우선 호출 (긴급 탈출 응답 속도 확보 및 Gemini 503·쿼터 절감)
            if groq_provider is not None:
                try:
                    groq_res = groq_provider.complete_json(
                        prompt,
                        system_instruction=(
                            "당신은 업비트 전용 AI 포지션 리스크 분석 보조자입니다. "
                            "제공된 수치만 근거로 판단하고, 마크다운 없이 유효한 JSON 객체만 응답하세요."
                        ),
                        schema=HOLDING_JSON_SCHEMA,
                        timeout=8.0,
                        max_tokens=1024,
                        temperature=0.1,
                        for_emergency=True,
                        task="holding_eval",
                    )
                    if groq_res.success and isinstance(groq_res.value, dict):
                        parsed = groq_res.value
                        used_provider_label = f"Groq/{groq_res.model}"
                except Exception as groq_exc:
                    logger.debug("[%s] Groq 보유 포지션 평가 우선 호출 실패 -> Gemini 폴백: %s", market, groq_exc)

            # 2순위: Groq 미사용 또는 실패 시 Gemini 폴백 (비상 쿼터 가드 준수)
            if parsed is None and self.api_key:
                if (
                    self._uses_upbit_gemini_telemetry()
                    and self.provider.name == "gemini"
                    and hasattr(GeminiTelemetry, "can_make_api_call")
                    and not GeminiTelemetry.can_make_api_call(for_emergency_exit=True)
                ):
                    logger.info(f"[{market}] 🛑 Gemini AI 일일 비상 쿼터 한도 도달 ➜ 기보유 포지션 로컬 룰 유지")
                    return fallback_res

                provider_models = self.provider.models_for("trading", for_emergency_exit=True)
                holding_models = provider_models or self.get_candidate_models(limit=2, for_emergency_exit=True)
                if not holding_models:
                    logger.info(f"[{market}] 🛑 Gemini AI 가용 모델(쿼터 여유) 없음 ➜ 기보유 포지션 로컬 룰 유지")
                    return fallback_res

                gemini_parsed = self._call_gemini_json(
                    prompt, candidate_models=holding_models, timeout=12.0, schema=HOLDING_JSON_SCHEMA,
                    context=f"holding_eval:{market}",
                    schema_name=f"{getattr(self.provider, 'exchange', 'upbit')}_holding_result",
                )
                if isinstance(gemini_parsed, dict):
                    parsed = gemini_parsed

            if isinstance(parsed, dict):
                act = str(parsed.get("ACTION", "HOLD")).upper()
                if act not in ("HOLD", "EMERGENCY_EXIT", "RUNNER_HOLD", "TIGHTEN_STOP"):
                    act = "HOLD"

                adj_tp = _safe_finite_float(parsed.get("ADJUSTED_TARGET_PRICE"), 0.0)
                adj_sl = _safe_finite_float(parsed.get("ADJUSTED_STOP_LOSS"), 0.0)
                conf = int(_safe_finite_float(parsed.get("CONFIDENCE"), 70.0))
                reason_txt = str(parsed.get("REASON", "AI 보유 포지션 평가 완료"))

                res = {
                    "action": act,
                    "reason": f"[AI 포지션 관리] {reason_txt}",
                    "adjusted_target_price": adj_tp if adj_tp > current_price else None,
                    "adjusted_stop_loss": adj_sl if 0 < adj_sl < current_price else None,
                    "confidence": conf,
                }
                if hasattr(self, "_holding_eval_cache") and cache_key:
                    self._holding_eval_cache[cache_key] = {
                        "cached_at": time.time(),
                        "price": current_price,
                        "peak_price": eff_peak,
                        "dd_from_peak_pct": dd_from_peak_pct,
                        "partial_tp_stage": int(partial_tp_stage or 0),
                        "market_snapshot": market_snapshot,
                        "result": res,
                    }
                logger.info(f"🤖 [{market}] AI 포지션 진단 ({used_provider_label}): {act} ({reason_txt}) | 현재 손익: {pnl_pct:+.2f}%")
                return res
        except Exception as e:
            logger.warning(f"[{market}] evaluate_holding_position 예외: {e}")
            if hasattr(self, "_holding_eval_cache") and cache_key:
                self._holding_eval_cache[cache_key] = {
                    "cached_at": time.time(),
                    "price": current_price,
                    "peak_price": eff_peak,
                    "dd_from_peak_pct": dd_from_peak_pct,
                    "partial_tp_stage": int(partial_tp_stage or 0),
                    "market_snapshot": market_snapshot,
                    "failure": True,
                    "result": fallback_res,
                }

        return fallback_res

    def rank_candidate_markets(
        self,
        candidates: list[dict[str, Any]],
        btc_regime: str = "NORMAL",
        btc_change_rate: float = 0.0,
    ) -> list[dict[str, Any]]:
        """
        [2순위] 1차 스크리닝 통과 종목들을 1회 배치(Batch) 프롬프트로 AI Provider에게 전달하여
        세력 덤핑/설거지 여부를 여과하고 우선순위 랭킹(Tier 1, 2, 3)을 부여
        """
        if not candidates or len(candidates) <= 1:
            return candidates

        # 후보 순서·경미한 가격 변동은 재랭킹 사유가 아니므로 거래소별 정렬된 마켓 집합을 사용한다.
        # 캐시 시간은 설정값을 따르며 레짐이 달라지면 별도로 분석한다.
        exchange_scope = str(getattr(self.provider, "exchange", "default")).lower()
        groq_provider = self._get_groq_provider(exchange_scope)
        if not self.api_key and groq_provider is None:
            return candidates
        cand_keys = ",".join(sorted(str(c.get("market", "")).upper() for c in candidates))
        regime_scope = str(btc_regime or "NORMAL").upper()
        # 레짐 변경 시 이전 후보 점수와 순위를 재사용하지 않는다.
        score_scope = f"{exchange_scope}:{regime_scope}"
        cache_key = f"RANK:{score_scope}:{cand_keys}"
        rank_cache_ttl = max(300.0, float(os.getenv("GEMINI_RANK_CACHE_SEC", "900")))
        now_ts = time.time()
        current_prices = {str(c.get("market", "")).upper(): c.get("trade_price") for c in candidates}
        if hasattr(self, "_screener_rank_cache") and cache_key in self._screener_rank_cache:
            cached = self._screener_rank_cache[cache_key]
            if ((now_ts - float(cached.get("cached_at", 0))) < rank_cache_ttl
                and all(_rank_price_matches(cached.get("prices", {}).get(m), price) for m, price in current_prices.items())):
                self._record_cache_hit("RANK")
                # 순위 정보만 재사용하고 가격 등 후보 데이터는 현재 값을 유지한다.
                current = {str(c.get("market", "")).upper(): c for c in candidates}
                return [dict(current[str(c.get("market", "")).upper()], **{
                    k: c[k] for k in ("ai_rank", "ai_tier", "ai_score", "ai_reason") if k in c
                }) for c in cached["result"] if str(c.get("market", "")).upper() in current]

        # 개별 종목 점수 캐시(_MARKET_AI_SCORE_CACHE) 활용: 거래소 스코프별로 격리해 교차 오염 방지
        if hasattr(self, "_MARKET_AI_SCORE_CACHE"):
            score_prefix = f"{score_scope}:"
            valid_cached = {
                k[len(score_prefix):]: meta
                for k, meta in self._MARKET_AI_SCORE_CACHE.items()
                if str(k).startswith(score_prefix) and (now_ts - float(meta.get("cached_at", 0))) < rank_cache_ttl
            }
            top_candidates = candidates[:8]
            cached_count = sum(1 for c in top_candidates if c.get("market", "").upper() in valid_cached)
            uncached_markets = [c.get("market", "").upper() for c in top_candidates if c.get("market", "").upper() not in valid_cached]
            if (len(top_candidates) >= 2 and cached_count > 0 and (cached_count / len(top_candidates)) >= 0.4
                and not uncached_markets and all(m in valid_cached for m in current_prices)
                and all(_rank_price_matches(valid_cached[m].get("price"), price)
                        for m, price in current_prices.items() if m in valid_cached)):
                # 모든 후보에 유효한 가격 기준이 있는 경우에만 점수를 합성한다.
                self._record_cache_hit("RANK")
                logger.info(f"⚡ [{self.provider_label} AI 랭킹] 개별 종목 캐시 재사용 (미평가 {len(uncached_markets)}개 ➜ API 호출 생략, 쿼터 보존)")
                tier_order = {"TIER_1": 1, "TIER_2": 2, "TIER_3": 3, "REJECT": 9}
                ranked_candidates = []
                for c in candidates:
                    m = c.get("market", "").upper()
                    meta = valid_cached.get(m, {"ai_rank": 50, "ai_tier": "TIER_2", "ai_score": 50.0, "ai_reason": "기본"})
                    c_copy = dict(c)
                    c_copy.update({
                        "ai_rank": meta.get("ai_rank", 50),
                        "ai_tier": meta.get("ai_tier", "TIER_2"),
                        "ai_score": meta.get("ai_score", 50.0),
                        "ai_reason": meta.get("ai_reason", "캐시 재사용"),
                    })
                    ranked_candidates.append(c_copy)
                ranked_candidates.sort(
                    key=lambda x: (
                        tier_order.get(x.get("ai_tier", "TIER_2"), 5),
                        x.get("ai_rank", 50),
                        -x.get("ai_score", 50),
                    )
                )
                self._screener_rank_cache[cache_key] = {"cached_at": min(valid_cached[m]["cached_at"] for m in current_prices), "result": ranked_candidates, "prices": {m: valid_cached[m]["price"] for m in current_prices}}
                return ranked_candidates

        try:
            reset_desc = "09:00 KST(업비트 기준)"
            cand_rows = []
            for i, c in enumerate(candidates[:10], 1):
                m = c.get("market", "")
                p = float(c.get("trade_price", 0.0))
                chg = float(c.get("change_rate", 0.0)) * 100.0
                tb_krw = float(c.get("acc_trade_price_24h", 0.0)) / 100_000_000.0
                rs = float(c.get("relative_strength", 0.0)) * 100.0
                c_type = c.get("candidate_type", "CONFIRMED")
                cand_rows.append(
                    f"{i}. {m} | 현재가: {p:,.2f}원 | 당일변동({reset_desc} 리셋): {chg:+.2f}% | RS: {rs:+.2f}% | 24h거래대금: {tb_krw:,.0f}억원 | 유형: {c_type}"
                )
            cand_summary = "\n".join(cand_rows)

            prompt = f"""당신은 월가 수석 암호화폐 퀀트 트레이더입니다.
아래는 실시간 1차 수량/거래대금/스프레드 필터를 통과한 후보 암호화폐 목록입니다.
비트코인 시장 상태: {btc_regime} (BTC 당일 변동: {btc_change_rate*100:+.2f}%, {reset_desc} 리셋)
거래소: {exchange_scope.upper()} (일봉 및 당일변동률 초기화 기준: {reset_desc})

각 종목의 [상대강도(RS)], [24h 거래대금 유동성], [당일 상승률 및 모멘텀 건전성]을 종합 평가하여,
진짜 세력 수급 주도주와 가짜 펌핑/설거지 종목을 선별하고 최우선순위 랭킹을 지정하세요.
(주의: 변동률은 거래소 공식 당일 전일대비 기준이며, 리셋 직후에는 변동률이 낮을 수 있으니 24h 거래대금과 RS를 함께 고려하세요.)

### [스크리너 단계 신규상장 사전 필터]
이 목록은 이미 `classify_listing_maturity()` + `is_new_listing_eligible()` SSOT로 NEW_LISTING 자격 미충족(과열·RS·거래대금·CRASH 등) 종목이 제외된 shortlist입니다.
MATURE 종목은 신규상장 상한을 적용하지 않으며, NEW_LISTING 후보는 RISK_OFF에서 당일 상승률·RS·거래대금 엄격 기준을 통과한 종목만 포함됩니다.

### [후보 종목 목록]
{cand_summary}

### [평가 가이드]
- TIER_1: 비트코인 대비 초과 수급(RS > 0), 풍부한 거래대금, 건강한 상승 초입 주도주 (최우선 매수 검토)
- TIER_2: 거래대금 충분한 안정적 추세 종목
- TIER_3: 상대강도 약하거나 변동성 큰 후발주
- REJECT: 무거래량 가짜 반등, 고점 피로도 극심, 설거지성 덤핑 의심 종목

### [JSON 출력 필수 스키마]
반드시 마크다운 백틱 없이 순수 JSON 객체로만 응답하세요:
{{
  "rankings": [
    {{"market": "KRW-XXX", "rank": 1, "tier": "TIER_1", "score": 92, "reason": "반드시 한국어로 선정 사유 1줄 작성"}}
  ]
}}
"""
            parsed: dict[str, Any] | list[Any] | None = None
            ranking_provider_label = self.provider_label

            # 1순위: 초저지연 Groq 우선 호출 (스크리너 랭킹 지연 단축 및 Gemini 쿼터 보존)
            if groq_provider is not None:
                try:
                    groq_res = groq_provider.complete_json(
                        prompt,
                        system_instruction=(
                            "당신은 업비트 전용 AI 후보 종목 랭킹 분석 보조자입니다. "
                            "제공된 종목 수치만 비교해 마크다운 없이 유효한 JSON 객체만 응답하세요."
                        ),
                        schema=RANKING_JSON_SCHEMA,
                        timeout=8.0,
                        max_tokens=1536,
                        temperature=0.1,
                        task="screener_rank",
                    )
                    if (
                        groq_res.success
                        and isinstance(groq_res.value, dict)
                        and isinstance(groq_res.value.get("rankings"), list)
                        and any(isinstance(item, dict) and "market" in item for item in groq_res.value["rankings"])
                    ):
                        parsed = groq_res.value
                        ranking_provider_label = f"Groq/{groq_res.model}"
                except Exception as groq_exc:
                    logger.debug("Groq 후보 종목 랭킹 우선 호출 실패 -> Gemini 폴백: %s", groq_exc)

            # 2순위: Groq 미사용 또는 실패 시 Gemini 폴백
            if parsed is None and self.api_key:
                parsed = self._call_gemini_json(
                    prompt, timeout=15.0, schema=RANKING_JSON_SCHEMA, context="screener_rank",
                    schema_name=f"{getattr(self.provider, 'exchange', 'upbit')}_ranking_result",
                )

            rank_items: list[Any] = []
            if isinstance(parsed, dict) and isinstance(parsed.get("rankings"), list):
                rank_items = parsed["rankings"]
            elif isinstance(parsed, list):
                rank_items = parsed
            if rank_items:
                rank_map = {}
                for item in rank_items:
                    if isinstance(item, dict) and "market" in item:
                        m_code = str(item["market"]).upper()
                        r_info = {
                            "ai_rank": int(item.get("rank", 99)),
                            "ai_tier": str(item.get("tier", "TIER_2")).upper(),
                            "ai_score": float(item.get("score", 50)),
                            "ai_reason": str(item.get("reason", "")),
                        }
                        rank_map[m_code] = r_info
                        if hasattr(self, "_MARKET_AI_SCORE_CACHE"):
                            if len(self._MARKET_AI_SCORE_CACHE) > 500:
                                oldest_key = next(iter(self._MARKET_AI_SCORE_CACHE))
                                self._MARKET_AI_SCORE_CACHE.pop(oldest_key, None)
                            self._MARKET_AI_SCORE_CACHE[f"{score_scope}:{m_code}"] = dict(r_info, cached_at=now_ts, price=current_prices.get(m_code))

                ranked_candidates = []
                for c in candidates:
                    m = c.get("market", "").upper()
                    meta = rank_map.get(m, {"ai_rank": 50, "ai_tier": "TIER_2", "ai_score": 50, "ai_reason": "기본"})
                    c_copy = dict(c)
                    c_copy.update(meta)
                    ranked_candidates.append(c_copy)

                # REJECT가 아닌 종목 우선 및 AI 랭킹 순 정렬
                tier_order = {"TIER_1": 1, "TIER_2": 2, "TIER_3": 3, "REJECT": 9}
                ranked_candidates.sort(
                    key=lambda x: (
                        tier_order.get(x.get("ai_tier", "TIER_2"), 5),
                        x.get("ai_rank", 50),
                        -x.get("ai_score", 50),
                    )
                )

                if hasattr(self, "_screener_rank_cache") and cache_key:
                    self._screener_rank_cache[cache_key] = {"cached_at": now_ts, "result": ranked_candidates, "prices": current_prices}

                logger.info("✨ [%s AI 후보 종목 랭킹 완료]", ranking_provider_label)
                for rk, item in enumerate(ranked_candidates[:5], 1):
                    logger.info(
                        f"  #{rk} {item.get('market')} [{item.get('ai_tier')}] 점수: {item.get('ai_score')}점 - {item.get('ai_reason')}"
                    )
                return ranked_candidates
        except Exception as e:
            logger.warning(f"rank_candidate_markets 예외 발생: {e} ➜ 기존 퀀트 순위 유지")
            if hasattr(self, "_screener_rank_cache") and cache_key:
                self._screener_rank_cache[cache_key] = {"cached_at": now_ts, "result": candidates}

        return candidates

    def _trigger_macro_regime_background(
        self,
        btc_candles_1h: list[dict[str, Any]],
        btc_candles_4h: list[dict[str, Any]] | None = None,
        fng_index: dict[str, Any] | None = None,
    ) -> bool:
        """백그라운드 스레드에서 거시 레짐 진단을 비동기로 실행한다. 이미 실행 중이면 False를 반환한다."""
        with self.__class__._MACRO_DIAG_LOCK:
            if getattr(self.__class__, "_MACRO_DIAG_RUNNING", False):
                return False
            self.__class__._MACRO_DIAG_RUNNING = True

        # 스레드 안전을 위해 리스트 및 딕셔너리 얕은 복사
        safe_candles_1h = list(btc_candles_1h) if btc_candles_1h else []
        safe_candles_4h = list(btc_candles_4h) if btc_candles_4h else None
        safe_fng = dict(fng_index) if fng_index else None

        def _worker():
            try:
                logger.info("🌍 [%s AI 거시 시황] 백그라운드 비동기 진단 시작", self.provider_label)
                self._sync_diagnose_macro_regime(
                    btc_candles_1h=safe_candles_1h,
                    btc_candles_4h=safe_candles_4h,
                    fng_index=safe_fng,
                    force_refresh=True,
                )
            except Exception as exc:
                logger.warning("백그라운드 거시 레짐 진단 예외 발생: %s", exc)
            finally:
                with self.__class__._MACRO_DIAG_LOCK:
                    self.__class__._MACRO_DIAG_RUNNING = False

        thread = threading.Thread(
            target=_worker,
            daemon=True,
            name=f"{self.provider_label}_MacroRegimeWorker",
        )
        self.__class__._MACRO_DIAG_WORKER_THREAD = thread
        thread.start()
        return True

    def _sync_diagnose_macro_regime(
        self,
        btc_candles_1h: list[dict[str, Any]],
        btc_candles_4h: list[dict[str, Any]] | None = None,
        fng_index: dict[str, Any] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """거시 레짐 정밀 진단 실제 동기 실행 엔진 (2시간 캐시 및 Flash 우선 라우팅)"""
        now_ts = time.time()
        if (
            not force_refresh
            and hasattr(self, "_macro_diag_cache")
            and self._macro_diag_cache
            and (now_ts - getattr(self, "_last_macro_diag_ts", 0.0) < 7200.0)
        ):
            self._record_cache_hit("MACRO")
            return dict(self._macro_diag_cache)

        fallback_diag = {
            "regime": "NORMAL",
            "risk_score": 40,
            "recommended_cash_ratio": 0.3,
            "summary": "BTC 정상 안정세 (로컬 규칙)",
            "action_guideline": "정상적인 퀀트 분할 매매 진행",
        }
        # AI 장애 시 레짐 표기까지 정상으로 보이면 운영 판단을 흐린다.
        ai_unavailable_diag = {
            "regime": "CAUTION_PULLBACK",
            "risk_score": 70,
            "recommended_cash_ratio": 0.7,
            "summary": "AI 거시 진단 불가: 로컬 방어 규칙만 적용하고 신규 BUY는 차단",
            "action_guideline": "기존 포지션 보호를 유지하고 AI 정상 응답 전까지 신규 진입 금지",
            "provider_status": "AI_UNAVAILABLE",
        }
        if not self.api_key or not btc_candles_1h or len(btc_candles_1h) < 10:
            return fallback_diag

        try:
            prices_1h = [float(c.get("trade_price", 0.0)) for c in btc_candles_1h]
            cur_btc = prices_1h[0]
            ema20 = self.calculate_ema(prices_1h, min(len(prices_1h), 20))
            ema50 = self.calculate_ema(prices_1h, min(len(prices_1h), 50))
            chg_1h = ((cur_btc - prices_1h[1]) / prices_1h[1] * 100.0) if len(prices_1h) > 1 else 0.0
            chg_24h = (
                ((cur_btc - prices_1h[min(24, len(prices_1h) - 1)]) / prices_1h[min(24, len(prices_1h) - 1)] * 100.0)
                if len(prices_1h) > 5
                else 0.0
            )

            # 4시간봉 중기 추세 및 변동폭 정밀 계산 (Flash 전용 고차원 팩터)
            btc_4h_desc = "4시간봉 데이터 없음"
            if btc_candles_4h and len(btc_candles_4h) >= 10:
                prices_4h = [float(c.get("trade_price", 0.0)) for c in btc_candles_4h]
                ema20_4h = self.calculate_ema(prices_4h, min(len(prices_4h), 20))
                ema60_4h = self.calculate_ema(prices_4h, min(len(prices_4h), 60))
                chg_4h = ((cur_btc - prices_4h[1]) / prices_4h[1] * 100.0) if len(prices_4h) > 1 else 0.0
                high_7d = max(prices_4h[:min(len(prices_4h), 42)])
                low_7d = min(prices_4h[:min(len(prices_4h), 42)])
                dd_7d = ((cur_btc - high_7d) / high_7d * 100.0) if high_7d > 0 else 0.0
                rebound_7d = ((cur_btc - low_7d) / low_7d * 100.0) if low_7d > 0 else 0.0
                trend_4h = "🟢 중기 정배열(상승세)" if ema20_4h >= ema60_4h else "🔴 중기 역배열(하락세)"
                btc_4h_desc = (
                    f"EMA20={ema20_4h:,.0f} | EMA60={ema60_4h:,.0f} ({trend_4h}) | 직전 4H {chg_4h:+.2f}% | "
                    f"최근 7일 고점 대비 {dd_7d:+.2f}%, 저점 대비 반등 {rebound_7d:+.2f}%"
                )

            fng_desc = fng_index.get("desc", "50점 (중립)") if fng_index else "중립"

            prompt = f"""당신은 매크로 크립토 헤지펀드 CIO입니다.
비트코인(BTC) 1시간봉/4시간봉 복합 지표와 크립토 시장 심리를 진단하여 거시 레짐과 리스크 수준을 판정하세요:

- BTC 현재가: {cur_btc:,.0f} KRW
- 1시간 단기 추세: EMA20={ema20:,.0f} | EMA50={ema50:,.0f} ({'🟢 단기 정배열(상승세)' if ema20 >= ema50 else '🔴 단기 역배열(하락세)'})
- 최근 등락률: 1시간 {chg_1h:+.2f}% | 24시간 {chg_24h:+.2f}%
- 4시간 중기 추세: {btc_4h_desc}
- 공포/탐욕 심리 지수: {fng_desc}

### [레짐 분류 옵션]
- "BULL_TREND": 강력한 상승 추세, 알트코인 적극 매수
- "NORMAL": 안정적 박스권/완만한 상승, 표준 매매
- "CAUTION_PULLBACK": 단기 과열 후 눌림목/조정 경계
- "BEAR_REGIME": 지속적 하락 추세, 방어적 매매 및 비중 축소
- "CRASH": 급락/패닉 셀 진행 중, 신규 매수 전면 차단

### [JSON 출력 필수 스키마]
반드시 마크다운 백틱 없이 순수 JSON으로만 응답하세요:
{{
  "regime": "BULL_TREND" | "NORMAL" | "CAUTION_PULLBACK" | "BEAR_REGIME" | "CRASH",
  "risk_score": 35,
  "recommended_cash_ratio": 0.3,
  "summary": "반드시 한국어로 거시 시장 진단 핵심 요약 1줄",
  "action_guideline": "반드시 한국어로 봇 자금 운용 지침 1줄"
}}
"""
            provider_models = self.provider.models_for("macro")
            macro_models = provider_models or self.get_macro_candidate_models(limit=3)
            parsed = self._call_gemini_json(
                prompt,
                candidate_models=macro_models,
                # 단일 모델 타임아웃을 8초로 제한해 28초 폴백 예산 내 3~4순위 모델까지 도달하도록 보장한다.
                timeout=8.0,
                schema=MACRO_JSON_SCHEMA,
                context="macro_regime",
                schema_name=f"{getattr(self.provider, 'exchange', 'upbit')}_macro_result",
            )
            if isinstance(parsed, dict) and "regime" in parsed:
                rg = str(parsed.get("regime", "NORMAL")).upper()
                if rg not in ("BULL_TREND", "NORMAL", "CAUTION_PULLBACK", "BEAR_REGIME", "CRASH"):
                    rg = "NORMAL"

                res = {
                    "regime": rg,
                    "risk_score": int(parsed.get("risk_score", 40)),
                    "recommended_cash_ratio": float(parsed.get("recommended_cash_ratio", 0.3)),
                    "summary": str(parsed.get("summary", "AI 매크로 진단 완료")),
                    "action_guideline": str(parsed.get("action_guideline", "정상 운용")),
                }
                self._macro_diag_cache = res
                self._last_macro_diag_ts = now_ts
                logger.info(
                    f"🌍 [{self.provider_label} 거시 시황 진단] 레짐: {rg} (위험도: {res['risk_score']}/100) ➜ {res['summary']}"
                )
                return res
        except Exception as e:
            logger.warning(f"diagnose_macro_regime 예외: {e}")

        if AIProviderTelemetry.get_entry_block_reason("upbit"):
            return ai_unavailable_diag
        return fallback_diag

    def diagnose_macro_regime(
        self,
        btc_candles_1h: list[dict[str, Any]],
        btc_candles_4h: list[dict[str, Any]] | None = None,
        fng_index: dict[str, Any] | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """
        [3순위] BTC 1시간봉/4시간봉 및 공포탐욕 지수를 종합 진단하여 매크로 레짐 및 권장 현금 비중 산출
        - 일반 Flash(gemini-3.8-flash) 최우선 라우팅 (소진/에러 시 Flash-Lite 순차 폴백)
        - 2시간(7200초) 캐시 적용 (무료 티어 20 RPD 예산 철저 보호, 1H/4H 캔들 기반이므로 2시간 갱신 적정)
        - background=True: Stale-While-Revalidate 패턴으로 백그라운드 스레드에서 비동기 갱신,
          호출자는 0ms로 기존 캐시(또는 fallback)를 즉시 반환받아 메인 트레이딩 사이클 블로킹 방지
        """
        now_ts = time.time()
        cached_ts = getattr(self, "_last_macro_diag_ts", 0.0)
        has_cache = bool(hasattr(self, "_macro_diag_cache") and self._macro_diag_cache)
        cache_age = (now_ts - cached_ts) if has_cache else float("inf")

        # 1. 캐시가 2시간 이내로 신선하면 동기/비동기 무관하게 즉시 반환
        #    (1H/4H 캔들 기반 거시 판단이므로 2시간 간격이 적정 — 무료 티어 20 RPD 예산 보호)
        if has_cache and cache_age < 7200.0:
            self._record_cache_hit("MACRO")
            return dict(self._macro_diag_cache)

        # 2. background=True 모드 (메인 트레이딩 사이클 전용)
        if background:
            # 백그라운드 비동기 갱신 트리거 (이미 실행 중이면 내부에서 무시)
            self._trigger_macro_regime_background(
                btc_candles_1h=btc_candles_1h,
                btc_candles_4h=btc_candles_4h,
                fng_index=fng_index,
            )
            # 기존 캐시가 있으면(설령 2시간이 지났더라도 백그라운드 갱신 전까지) 즉시 캐시 재사용 (최대 4시간)
            if has_cache and cache_age < 14400.0:
                self._record_cache_hit("MACRO")
                return dict(self._macro_diag_cache)

            # 캐시가 전혀 없는 콜드 스타트 시점: 0ms로 fallback 즉시 반환하여 메인 사이클 블로킹 방지
            if AIProviderTelemetry.get_entry_block_reason("upbit"):
                return {
                    "regime": "CAUTION_PULLBACK",
                    "risk_score": 70,
                    "recommended_cash_ratio": 0.7,
                    "summary": "AI 거시 진단 비동기 초기화 중: 로컬 방어 규칙 적용",
                    "action_guideline": "기존 포지션 보호를 유지하고 AI 정상 응답 전까지 신규 진입 대기",
                    "provider_status": "AI_UNAVAILABLE",
                }
            return {
                "regime": "NORMAL",
                "risk_score": 40,
                "recommended_cash_ratio": 0.3,
                "summary": "AI 거시 진단 비동기 시작 (로컬 기본 규칙 적용)",
                "action_guideline": "정상적인 퀀트 분할 매매 진행 (백그라운드 진단 갱신 중)",
            }

        # 3. background=False (일일 결산 브리핑 등 명시적 동기 대기 필요 시)
        return self._sync_diagnose_macro_regime(
            btc_candles_1h=btc_candles_1h,
            btc_candles_4h=btc_candles_4h,
            fng_index=fng_index,
        )

    def generate_market_briefing(
        self,
        exchange_name: str,
        total_equity: float,
        daily_pnl_krw: float,
        daily_pnl_pct: float,
        held_positions_desc: str,
        macro_diag: dict[str, Any],
        fng_desc: str,
    ) -> str:
        """
        [3순위] 텔레그램 모닝/정기 브리핑용 AI Provider 3줄 종합 해설 생성 (Groq 우선, 실패 시 Gemini 폴백)
        """
        default_comment = f"현재 {exchange_name} 계좌는 {held_positions_desc} 상태이며, 리스크 안전선 내에서 정상 운용 중입니다."

        def _is_valid_briefing(raw_text: str) -> tuple[bool, str]:
            clean = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", str(raw_text or "").strip()).strip()
            has_bullets = (
                clean.count("•") >= 2
                or len(re.findall(r"(?:^|\n)\s*(?:[•\-\*]|\d+[\.\)])\s+", clean)) >= 2
                or ("거시" in clean and "전략" in clean)
                or ("거시" in clean and "계좌" in clean)
            )
            return bool(has_bullets and len(clean) >= 40), clean

        try:
            prompt = f"""당신은 {exchange_name} 전담 AI 퀀트 트레이딩 비서입니다.
아래의 실시간 봇 운용 및 시장 데이터를 바탕으로, 트레이더가 한눈에 시장 흐름과 계좌 상태를 파악할 수 있는 **친절하고 전문적인 3줄 시황 브리핑**을 작성하세요:

- 거래소: {exchange_name}
- 총 평가 자산: {total_equity:,.0f} KRW
- 금일 손익: {daily_pnl_krw:+,.0f} KRW ({daily_pnl_pct:+.2f}%)
- 보유 포지션: {held_positions_desc}
- BTC 거시 레짐: {macro_diag.get('regime', 'NORMAL')} (위험도: {macro_diag.get('risk_score', 40)}/100, 요약: {macro_diag.get('summary', '')})
- 공포/탐욕 심리: {fng_desc}

### [작성 규칙]
1. 불필요한 서론/인사말 생략.
2. 반드시 정확히 아래 3개의 글머리 기호(•)와 태그 형식으로 작성 (JSON이나 번호 목록이 아닌 텍스트로 작성):
   • [거시 시황]: BTC 추세와 시장 심리 핵심 요약
   • [계좌 진단]: 현재 포트폴리오 상태 및 손익 평가
   • [전략 제언]: 향후 몇 시간 동안의 안전 운용 지침
3. 반드시 한국어로 정중하고 명확하게 작성.
"""
            # 1단계: Groq 우선 시도 (Gemini RPD 절감 및 Session 커넥션 풀 재사용)
            try:
                groq_provider = self._get_groq_provider("upbit")
                if groq_provider is not None and groq_provider.is_available:
                    groq_res = groq_provider.complete_text(
                        prompt,
                        system_instruction=f"당신은 {exchange_name} 전담 AI 퀀트 트레이딩 비서입니다. 지시된 3줄 한국어 브리핑 형식만 정확히 출력하세요.",
                        timeout=10.0,
                        max_tokens=1024,
                        temperature=0.3,
                        task="market_briefing",
                    )
                    if groq_res.success and isinstance(groq_res.value, str):
                        ok_groq, clean_groq = _is_valid_briefing(groq_res.value)
                        if ok_groq:
                            logger.info("✨ [%s] 09:00 종합 시황 브리핑 생성 성공 (Provider: Groq, 모델: %s)", exchange_name, groq_res.model)
                            return clean_groq
            except Exception as groq_exc:
                logger.debug("[%s] Groq 브리핑 우선 호출 폴백: %s", exchange_name, groq_exc)

            if not self.api_key:
                return default_comment

            # 2단계: Gemini 폴백 (동적 라우터 및 캐시된 가용 모델 순차 호출)
            briefing_models = self.get_briefing_candidate_models(limit=5)
            provider_models = self.provider.models_for("briefing")
            models = briefing_models or provider_models
            if not models:
                return default_comment
            result = self.provider.complete_text(
                prompt, models, context=f"{exchange_name}_briefing", timeout=12.0, max_tokens=3000,
            )
            text = result.value if isinstance(result.value, str) else ""
            ok_gemini, clean_text = _is_valid_briefing(text)
            if ok_gemini:
                logger.info("✨ [%s] 09:00 종합 시황 브리핑 생성 성공 (Provider: %s, 모델: %s)", exchange_name, self.provider.name, result.model)
                return clean_text
            if clean_text:
                logger.warning(
                    "[%s] AI 브리핑 품질 검증 실패로 기본 브리핑을 사용합니다. (모델: %s, 길이: %d, 응답: %s)",
                    exchange_name,
                    result.model or "unknown",
                    len(clean_text),
                    repr(clean_text[:120]),
                )
        except Exception as e:
            logger.debug(f"generate_market_briefing 예외: {e}")

        return default_comment
