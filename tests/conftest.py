"""테스트 스위트 전역 격리 픽스처: .env 유입·Groq 실호출·전역 텔레메트리/캐시 누수 차단."""

from __future__ import annotations

import copy
import functools
import os
import sys
import weakref
from typing import Any

import pytest

# 테스트 중 실제 외부 API(Groq·업비트 실계좌)로 새지 않도록 기본 차단할 민감 환경변수 목록.
# 개별 테스트가 patch.dict / monkeypatch로 모의 키를 주입하는 것은 허용한다.
_SENSITIVE_LIVE_ENV_KEYS = (
    "UPBIT_GROQ_API_KEY",
    "GROQ_API_KEY",
    "UPBIT_ACCESS_KEY",
    "UPBIT_SECRET_KEY",
    "UPBIT_GEMINI_API_KEY",
    "GEMINI_API_KEY",
)

_CLEAN_BASE_ENV: dict[str, str] = {}

_GEMINI_TELEMETRY_ATTRS = (
    "_current_date",
    "_api_calls",
    "_api_success",
    "_rate_limited",
    "_http_errors",
    "_list_models_calls",
    "_local_fallback",
    "_cache_hits",
    "_last_event_at",
    "_last_event",
    "_quota_limit",
    "_storage_path",
    "_configured",
    "_by_model",
    "_by_context",
)

_AI_TELEMETRY_ATTRS = (
    "_stats",
    "_persisted_stats",
    "_storage_path",
    "_configured",
    "_current_date",
    "_reset_at",
    "_reset_remaining_raw",
    "_reset_header_at",
    "_force_new_window",
    "_entry_safety",
    "_observability",
    "_last_root_incident_signature",
)


def _capture_clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _SENSITIVE_LIVE_ENV_KEYS:
        env.pop(key, None)
    # 테스트 중 거래 복기 백그라운드 워커가 실제 로컬 LLM/외부 API를 호출하며
    # 데몬 스레드를 누수시키지 않도록 기본 비활성화한다(필요한 테스트는 명시적으로 override).
    env["TRADE_MEMORY_AI_REVIEW_ENABLED"] = "false"
    return env


def pytest_configure(config: pytest.Config) -> None:
    """수집(import) 시점의 load_dotenv() 오염을 되돌리기 위해 초기 환경을 기록한다."""
    global _CLEAN_BASE_ENV
    _CLEAN_BASE_ENV = _capture_clean_env()
    os.environ.clear()
    os.environ.update(_CLEAN_BASE_ENV)


def pytest_collection_finish(session: pytest.Session) -> None:
    """임포트 시 load_dotenv()를 실행하는 모듈(daily_quant_reporter 등)의 오염을 수집 직후 복원한다."""
    if _CLEAN_BASE_ENV:
        os.environ.clear()
        os.environ.update(_CLEAN_BASE_ENV)


def _iter_loaded_modules(*names: str):
    """src.* 별칭과 직접 임포트 모듈명을 함께 순회해 동일 전역 상태 누수를 막는다."""
    seen: set[int] = set()
    for base in names:
        for mod_name in (base, f"src.{base}"):
            mod = sys.modules.get(mod_name)
            if mod is not None and id(mod) not in seen:
                seen.add(id(mod))
                yield mod


def _close_groq_providers(providers_map: dict[str, Any]) -> None:
    for entry in providers_map.values():
        provider = entry[1] if isinstance(entry, tuple) and len(entry) >= 2 else entry
        close_fn = getattr(provider, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _snapshot_attrs(target: Any, attrs: tuple[str, ...]) -> dict[str, Any]:
    saved: dict[str, Any] = {}
    for attr in attrs:
        if hasattr(target, attr):
            saved[attr] = copy.deepcopy(getattr(target, attr))
    return saved


def _restore_attrs(target: Any, saved: dict[str, Any]) -> None:
    for attr, val in saved.items():
        setattr(target, attr, val)


# 테스트 종료 시 stop()이 누락된 백그라운드 데몬 스레드가 다음 테스트의 mock(requests.post 등)을
# 간섭하지 않도록 생성/시작된 워커 인스턴스를 추적한다.
_ACTIVE_WORKER_INSTANCES: weakref.WeakSet[Any] = weakref.WeakSet()
_WRAPPED_WORKER_METHODS: set[tuple[int, str]] = set()


def _install_worker_tracker(cls: Any, method_name: str) -> None:
    """대상 클래스의 워커 시작 메서드를 1회 래핑해 인스턴스를 추적한다."""
    key = (id(cls), method_name)
    if key in _WRAPPED_WORKER_METHODS:
        return
    orig = getattr(cls, method_name, None)
    if not callable(orig):
        return

    @functools.wraps(orig)
    def _tracked(self, *args: Any, **kwargs: Any):
        result = orig(self, *args, **kwargs)
        try:
            _ACTIVE_WORKER_INSTANCES.add(self)
        except TypeError:
            pass
        return result

    setattr(cls, method_name, _tracked)
    _WRAPPED_WORKER_METHODS.add(key)


def _install_loaded_worker_trackers() -> None:
    for mod in _iter_loaded_modules("telegram_alert"):
        cls = getattr(mod, "TelegramAlert", None)
        if cls is not None:
            _install_worker_tracker(cls, "__init__")
    for mod in _iter_loaded_modules("trade_lesson_reviewer"):
        cls = getattr(mod, "TradeLessonReviewer", None)
        if cls is not None:
            _install_worker_tracker(cls, "_ensure_worker_started")


def _stop_tracked_workers() -> None:
    # 테스트가 새로 로드한 모듈도 다음 테스트부터 추적되도록 함께 설치한다.
    _install_loaded_worker_trackers()
    instances = list(_ACTIVE_WORKER_INSTANCES)
    _ACTIVE_WORKER_INSTANCES.clear()
    for inst in instances:
        stop_fn = getattr(inst, "stop", None)
        if callable(stop_fn):
            try:
                stop_fn(timeout=0.5)
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _isolate_global_test_state(tmp_path):
    """각 테스트 실행 전후로 env·전략 상태·AI 캐시·모델 쿨다운·Groq 프로바이더·텔레메트리를 격리·복원한다."""
    env_backup = dict(os.environ)

    # 0) 이미 로드된 백그라운드 워커 클래스 추적 훅 설치(미종료 데몬 스레드의 mock 간섭 방지)
    _install_loaded_worker_trackers()

    # 1) 전략 전역 매크로 쇼크 상태 백업 및 초기화
    macro_backups: list[tuple[Any, dict[str, Any]]] = []
    for mod in _iter_loaded_modules("strategy_engine"):
        sp = getattr(mod, "StrategyPolicy", None)
        state = getattr(sp, "_MACRO_SHOCK_STATE", None)
        if isinstance(state, dict):
            macro_backups.append((state, copy.deepcopy(state)))
            state.clear()

    # 2) GeminiAnalyzer 클래스 공유 캐시 및 GroqProvider 캐시 백업 및 초기화
    gemini_backups: list[tuple[Any, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for mod in _iter_loaded_modules("gemini_analyzer"):
        cls = getattr(mod, "GeminiAnalyzer", None)
        if cls is None:
            continue
        cache_attrs = (
            "_CACHED_MODELS",
            "_CACHED_BRIEFING_MODELS",
            "_CACHED_MACRO_MODELS",
            "_MODELS_CACHED_AT",
            "_BRIEFING_MODELS_CACHED_AT",
            "_MACRO_MODELS_CACHED_AT",
            "_MODEL_COOLDOWNS",
            "_MACRO_DIAG_CACHE",
            "_SCREENER_RANK_CACHE",
            "_MARKET_AI_SCORE_CACHE",
            "_HOLDING_EVAL_CACHE",
            "_ANALYSIS_CACHE",
        )
        saved_caches = _snapshot_attrs(cls, cache_attrs)
        providers_map = getattr(cls, "_GROQ_PROVIDERS", None)
        saved_providers: dict[str, Any] = {}
        if isinstance(providers_map, dict):
            saved_providers = dict(providers_map)
            providers_map.clear()
        gemini_backups.append((cls, saved_caches, saved_providers, providers_map if isinstance(providers_map, dict) else {}))
        for attr in ("_MODEL_COOLDOWNS", "_MACRO_DIAG_CACHE", "_SCREENER_RANK_CACHE", "_MARKET_AI_SCORE_CACHE", "_HOLDING_EVAL_CACHE", "_ANALYSIS_CACHE"):
            obj = getattr(cls, attr, None)
            if isinstance(obj, dict):
                obj.clear()
        for attr in ("_CACHED_MODELS", "_CACHED_BRIEFING_MODELS", "_CACHED_MACRO_MODELS"):
            obj = getattr(cls, attr, None)
            if isinstance(obj, list):
                obj.clear()
        for attr in ("_MODELS_CACHED_AT", "_BRIEFING_MODELS_CACHED_AT", "_MACRO_MODELS_CACHED_AT"):
            if hasattr(cls, attr):
                setattr(cls, attr, 0.0)

    # 3) AIProviderTelemetry / BaseGeminiProvider / GroqProvider / GeminiTelemetry / GroqTelemetry 스냅샷 백업
    ai_tel_backups: list[tuple[Any, dict[str, Any]]] = []
    gemini_cd_backups: list[tuple[Any, dict[str, Any]]] = []
    for mod in _iter_loaded_modules("ai_provider"):
        cls = getattr(mod, "AIProviderTelemetry", None)
        if cls is not None:
            ai_tel_backups.append((cls, _snapshot_attrs(cls, _AI_TELEMETRY_ATTRS)))
        base_cls = getattr(mod, "BaseGeminiProvider", None)
        if base_cls is not None:
            cd_attrs = (
                "_COOLDOWNS_BY_EXCHANGE",
                "_COOLDOWN_REASONS_BY_EXCHANGE",
                "_CONSECUTIVE_FAILURES_BY_EXCHANGE",
                "_COOLDOWN_LOADED_PATH",
                "_COOLDOWN_STORE_PATH_OVERRIDE",
            )
            gemini_cd_backups.append((base_cls, _snapshot_attrs(base_cls, cd_attrs)))
            # 테스트가 실제 운영 data/upbit/gemini_model_cooldowns.json을 읽거나 오염시키지 않도록 격리
            for attr in ("_COOLDOWNS_BY_EXCHANGE", "_COOLDOWN_REASONS_BY_EXCHANGE", "_CONSECUTIVE_FAILURES_BY_EXCHANGE"):
                obj = getattr(base_cls, attr, None)
                if isinstance(obj, dict):
                    obj.clear()
            base_cls._COOLDOWN_LOADED_PATH = ""
            base_cls._COOLDOWN_STORE_PATH_OVERRIDE = str(tmp_path / "gemini_model_cooldowns.json")

    groq_cd_backups: list[tuple[Any, dict[str, Any]]] = []
    for mod in _iter_loaded_modules("groq_provider"):
        g_cls = getattr(mod, "GroqProvider", None)
        if g_cls is not None:
            cd_attrs = (
                "_COOLDOWNS_BY_EXCHANGE",
                "_COOLDOWN_REASONS_BY_EXCHANGE",
                "_CONSECUTIVE_FAILURES_BY_EXCHANGE",
                "_COOLDOWN_LOADED_PATHS",
                "_COOLDOWN_STORE_PATH_OVERRIDE",
            )
            groq_cd_backups.append((g_cls, _snapshot_attrs(g_cls, cd_attrs)))
            # 테스트가 실제 운영 data/upbit/groq_model_cooldowns.json을 읽거나 오염시키지 않도록 격리
            for attr in ("_COOLDOWNS_BY_EXCHANGE", "_COOLDOWN_REASONS_BY_EXCHANGE", "_CONSECUTIVE_FAILURES_BY_EXCHANGE"):
                obj = getattr(g_cls, attr, None)
                if isinstance(obj, dict):
                    obj.clear()
            loaded_paths = getattr(g_cls, "_COOLDOWN_LOADED_PATHS", None)
            if isinstance(loaded_paths, set):
                loaded_paths.clear()
            g_cls._COOLDOWN_STORE_PATH_OVERRIDE = str(tmp_path / "groq_model_cooldowns.json")

    gem_tel_backups: list[tuple[Any, dict[str, Any]]] = []
    for mod in _iter_loaded_modules("gemini_telemetry"):
        cls = getattr(mod, "GeminiTelemetry", None)
        if cls is not None:
            gem_tel_backups.append((cls, _snapshot_attrs(cls, _GEMINI_TELEMETRY_ATTRS)))
            # 테스트가 실제 운영 data/gemini_telemetry.json 쿼터(90%/95% 임계선)를 읽거나 오염시키지 않도록 격리
            cls._api_calls = 0
            cls._api_success = 0
            cls._rate_limited = 0
            cls._http_errors = 0
            cls._list_models_calls = 0
            cls._local_fallback = 0
            cls._cache_hits = 0
            cls._last_event_at = 0.0
            cls._last_event = ""
            cls._by_model = {}
            cls._by_context = {}
            cls._storage_path = str(tmp_path / "gemini_telemetry.json")
            cls._configured = True

    groq_tel_backups: list[tuple[Any, dict[str, Any]]] = []
    for mod in _iter_loaded_modules("groq_telemetry"):
        cls = getattr(mod, "GroqTelemetry", None)
        states = getattr(cls, "_states", None)
        if isinstance(states, dict):
            groq_tel_backups.append((states, copy.deepcopy(states)))

    try:
        yield
    finally:
        # 테스트 중 시작되고 stop()이 호출되지 않은 백그라운드 워커 스레드 정리
        _stop_tracked_workers()

        # GroqProvider 캐시에 테스트 중 새로 생성된 세션 정리 및 원복
        for cls, saved_caches, saved_providers, live_providers in gemini_backups:
            _close_groq_providers({k: v for k, v in live_providers.items() if k not in saved_providers})
            live_providers.clear()
            live_providers.update(saved_providers)
            _restore_attrs(cls, saved_caches)

        for states, saved in groq_tel_backups:
            states.clear()
            states.update(saved)

        for cls, saved in gem_tel_backups:
            _restore_attrs(cls, saved)

        for g_cls, saved in groq_cd_backups:
            _restore_attrs(g_cls, saved)

        for base_cls, saved in gemini_cd_backups:
            _restore_attrs(base_cls, saved)

        for cls, saved in ai_tel_backups:
            _restore_attrs(cls, saved)

        for state, saved in macro_backups:
            state.clear()
            state.update(saved)

        os.environ.clear()
        os.environ.update(env_backup)
