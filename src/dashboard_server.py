"""
통합 퀀트 트레이딩 대시보드 게이트웨이 서버 (v5.0)
- 업비트(127.0.0.1:17980) 트레이딩 코어와 통신
- 단일 포트(기본 7979)에서 통합 자산/포지션 및 거래소별 개별 모니터링 제공
- 트레이딩 엔진과 UI 프로세스의 완전한 물리적/논리적 분리 보장
- 트레이딩 코어가 오프라인이어도 무중단 안전 서빙 및 상태 표시
"""

import argparse
import hmac
import json
import logging
import math
import mimetypes
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import TimedRotatingFileHandler
from typing import Any

import requests
from dotenv import load_dotenv

from analytics_advisor import StrategyAnalyticsAdvisor
from analytics_service import AnalyticsService, resolve_exchange_db_path
from backtest_runner import BacktestRunner
from confirmed_fill_performance import merge_exchange_reports, recover_recent_completed_trades
from external_macro_briefing import ExternalMacroBriefingService
from market_intelligence import MarketIntelligenceService
from runtime_config import COMMON_CONFIG_SCHEMA, CommonConfigManager, ConfigPresetStore
from web_common import (
    ALLOWED_REMOTE_ACTIONS,
    TTLCache,
    extract_auth_token,
    is_local_bind_host,
    list_dated_markdown_reports,
    read_dated_markdown_report,
    read_json_body,
    resolve_cors_origin,
    resolve_safe_path,
    send_security_headers,
    validate_post_request_security,
)

# UTF-8 표준 출력 보장
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        pass

# 로깅 설정 (logs/dashboard.log)
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 환경 변수 로드 (.env)
load_dotenv(os.path.join(project_root, ".env"))

log_dir = os.path.join(project_root, "logs")
os.makedirs(log_dir, exist_ok=True)
log_file = os.path.join(log_dir, "dashboard.log")

file_handler = TimedRotatingFileHandler(
    filename=log_file, when="midnight", interval=1, backupCount=14, encoding="utf-8"
)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] [DASHBOARD] %(message)s")
)

logger = logging.getLogger("DashboardServer")
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(file_handler)
if sys.stdout is not None:
    stream_handler = logging.StreamHandler(sys.stdout)
    # 포그라운드 콘솔은 운영 중 확인이 필요한 경고 이상만 출력한다.
    stream_handler.setLevel(logging.WARNING)
    stream_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] [DASHBOARD] %(message)s")
    )
    logger.addHandler(stream_handler)
logger.propagate = False

# 대시보드에서 조회할 운영 로그를 고정한다. 요청값으로 파일 경로를 받지 않아
# 경로 조작을 통한 임의 파일 노출을 원천 차단한다.
ALERT_LOG_SOURCES = {
    "trading_upbit.log": ("업비트 봇", "upbit"),
    "watchdog_upbit.log": ("업비트 워치독", "upbit"),
    "dashboard.log": ("대시보드", "combined"),
}
ALERT_LEVEL_PATTERN = re.compile(r"\[(WARNING|ERROR|CRITICAL)\]", re.IGNORECASE)
ALERT_TIMESTAMP_PATTERN = re.compile(r"^\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
ALERT_TAIL_BYTES = 256 * 1024
ALERT_SCAN_CHUNK_BYTES = 256 * 1024
ALERT_MAX_SCAN_BYTES = 10 * 1024 * 1024  # 파일당 최대 역방향 탐색 바이트 (10MB)
ALERT_TARGET_PER_SOURCE = 20  # 소스당 최소 확보 목표 경고 건수

# 일일 퀀트 보고서 패턴 및 경로 설정
default_reports_dir = os.path.join(project_root, "reports")
DAILY_REPORT_FILENAME_PATTERN = re.compile(r"^daily_quant_report_(\d{8})\.md$")
MARKET_CONTEXT_REPORT_FILENAME_PATTERN = re.compile(r"^market_context_report_(\d{8})\.md$")
DAILY_REPORT_DATE_PATTERN = re.compile(r"^\d{4}-?\d{2}-?\d{2}$")

# 24h 종목 시세 흐름 분석 보고서 패턴 및 경로 설정
default_analysis_24h_dir = os.path.join(project_root, "24h")
ANALYSIS_24H_FILENAME_PATTERN = re.compile(r"^([A-Za-z0-9_]+)_24h_(\d{8})(?:_(BITHUMB|UPBIT))?\.md$")

try:
    from src.drive_sync import DriveAnalysis24hSyncer
except ImportError:
    try:
        from drive_sync import DriveAnalysis24hSyncer
    except ImportError:
        DriveAnalysis24hSyncer = None

try:
    from src.local_llm_provider import LocalLLMProvider
except ImportError:
    try:
        from local_llm_provider import LocalLLMProvider
    except ImportError:
        LocalLLMProvider = None

ALERT_LIMIT = 100


def _merge_gemini_report_contexts(*gemini_payloads: dict[str, Any]) -> dict[str, Any]:
    """거래소별 Gemini 용도별 집계를 합산해 결합 카드용으로 반환한다 (구 페이로드 호환)."""
    merged: dict[str, Any] = {}
    for ctx in ("daily_report", "market_context_report"):
        label = ""
        calls = 0
        success = 0
        rate_limited = 0
        errors = 0
        for payload in gemini_payloads:
            stat = ((payload or {}).get("contexts", {}) or {}).get(ctx, {}) or {}
            label = str(stat.get("label", "") or label)
            calls += int(stat.get("calls", 0) or 0)
            success += int(stat.get("success", 0) or 0)
            rate_limited += int(stat.get("rate_limited", 0) or 0)
            errors += int(stat.get("errors", 0) or 0)
        failed = max(0, calls - success)
        merged[ctx] = {
            "label": label,
            "calls": calls,
            "success": success,
            "failed": failed,
            "rate_limited": rate_limited,
            "errors": errors,
            "failure_rate_pct": round((failed / calls) * 100.0, 1) if calls else 0.0,
        }
    return merged


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """클라이언트 연결 조기 종료 시 불필요한 스택트레이스 억제"""
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc_type, exc_val, _ = sys.exc_info()
        if exc_type in (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ConnectionError):
            logger.debug(f"클라이언트({client_address}) 연결 조기 종료: {exc_val}")
            return
        super().handle_error(request, client_address)


class UnifiedDashboardServer:
    """
    업비트 퀀트 트레이딩 대시보드 서버
    """

    def __init__(
        self,
        port: int | None = None,
        host: str | None = None,
        upbit_api_url: str = "http://127.0.0.1:17980",
        static_dir: str | None = None,
        alert_log_dir: str | None = None,
        reports_dir: str | None = None,
        analysis_24h_dir: str | None = None,
        enabled_exchanges: list[str] | tuple[str, ...] | None = None,
        **kwargs,
    ):
        self.port = port if port is not None else int(os.getenv("DASHBOARD_PORT", "7979"))
        # 개인 Tailscale IP 하드코딩 대신 안전한 로컬 루프백을 기본값으로 사용한다.
        self.host = host if host is not None else os.getenv("DASHBOARD_HOST", "127.0.0.1")
        self.upbit_api_url = upbit_api_url.rstrip("/")
        self._explicit_enabled_exchanges = (
            [str(x).strip().lower() for x in enabled_exchanges if str(x).strip().lower() == "upbit"]
            if enabled_exchanges is not None
            else None
        )
        self.static_dir = static_dir or self._resolve_static_dir()
        # 설정된 경우 원격 제어에 토큰을 요구하며, 비로컬(Tailscale 등) 바인딩 시 토큰 미설정은 Fail-Closed 차단한다.
        self.action_token = os.getenv("DASHBOARD_ACTION_TOKEN", "").strip()
        if not is_local_bind_host(self.host) and not self.action_token:
            logger.warning(
                "🔒 비로컬 호스트(%s)에 바인딩되었으나 DASHBOARD_ACTION_TOKEN이 미설정되어 API 접근 및 원격 제어가 Fail-Closed로 차단됩니다.",
                self.host,
            )
        # 테스트에서는 임시 경로를 주입할 수 있지만 운영에서는 프로젝트 logs만 읽는다.
        self.alert_log_dir = os.path.abspath(alert_log_dir or log_dir)
        self.reports_dir = os.path.abspath(reports_dir or default_reports_dir)
        self.analysis_24h_dir = os.path.abspath(analysis_24h_dir or default_analysis_24h_dir)
        # 기본 24h 디렉터리를 사용하는 경우에만 자동 동기화 활성화 (단위 테스트 등 임시 디렉터리 분리 보장)
        is_default_dir = os.path.normpath(self.analysis_24h_dir) == os.path.normpath(default_analysis_24h_dir)
        self._drive_syncer = DriveAnalysis24hSyncer(local_dir=self.analysis_24h_dir) if (DriveAnalysis24hSyncer and is_default_dir) else None
        self.server: QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._running = False
        self._cached_status: dict[str, Any] = {}
        self._cache_lock = threading.Lock()
        self._alert_cache: dict[str, tuple[float, dict[str, Any], dict[str, float]]] = {}
        self._alert_cache_lock = threading.Lock()
        self._analytics_services: dict[str, AnalyticsService] = {}
        self.analytics_advisor = StrategyAnalyticsAdvisor()
        self._preset_stores: dict[str, ConfigPresetStore] = {}
        self._analysis_24h_cache = TTLCache(ttl_sec=60.0)
        self._drive_sync_cache = TTLCache(ttl_sec=60.0)
        self._held_symbols_cache = TTLCache(ttl_sec=60.0)
        self.backtest_runner = BacktestRunner()
        self._last_known_good: dict[str, dict[str, Any]] = {}
        self._last_success_ts: dict[str, float] = {}
        self._last_success_monotonic: dict[str, float] = {}
        self._status_collection_lock = threading.Lock()
        self._local_llm_monitor = LocalLLMProvider(health_ttl_sec=60.0) if LocalLLMProvider else None
        self.http_session = requests.Session()
        self.http_session.trust_env = False

    def get_enabled_exchanges(self) -> list[str]:
        """활성화된 거래소 목록을 반환한다 (업비트 전용)."""
        return ["upbit"]

    def get_default_exchange(self) -> str:
        """활성 거래소가 1개뿐이면 해당 거래소를, 2개 이상이면 combined를 기본 탭으로 반환한다."""
        enabled = self.get_enabled_exchanges()
        return enabled[0] if len(enabled) == 1 else "combined"

    def _get_analytics_service(self, exchange: str | None = None) -> AnalyticsService:
        enabled = self.get_enabled_exchanges()
        ex = str(exchange or "").strip().lower()
        if ex not in ("bithumb", "upbit") or ex not in enabled:
            ex = enabled[0] if enabled else "upbit"
        svc = self._analytics_services.get(ex)
        if svc is None:
            svc = AnalyticsService(exchange=ex)
            self._analytics_services[ex] = svc
        return svc

    def get_analytics_funnel(self, exchange: str | None = None, days: int = 14) -> dict[str, Any]:
        return self._get_analytics_service(exchange).get_entry_funnel(days=days)

    def get_analytics_kpi(self, exchange: str | None = None, days: int = 90) -> dict[str, Any]:
        return self._get_analytics_service(exchange).get_kpi_matrix(days=days)

    def get_analytics_advisor(
        self,
        exchange: str | None = None,
        days: int = 14,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """퍼널·KPI 통계 기반 읽기 전용 로컬 LLM 전략 진단을 반환한다."""
        enabled = self.get_enabled_exchanges()
        ex = str(exchange or "").strip().lower()
        if ex not in ("bithumb", "upbit") or ex not in enabled:
            ex = enabled[0] if enabled else "upbit"
        svc = self._get_analytics_service(ex)
        return self.analytics_advisor.diagnose(svc, exchange=ex, days=days, refresh=refresh)

    def start_backtest_comparison(self, payload: dict[str, Any]) -> dict[str, Any]:
        """설정 모달에서 전달한 후보 파라미터로 비교 백테스트 비동기 잡을 시작한다."""
        enabled = self.get_enabled_exchanges()
        req_ex = str(payload.get("exchange", "") or "").strip().lower()
        ex = req_ex if req_ex in enabled else (enabled[0] if enabled else "upbit")

        current_params = payload.get("current_params")
        if not isinstance(current_params, dict):
            raw_settings = CommonConfigManager().get_all_settings()
            current_params = {k: v.get("value") for k, v in raw_settings.items() if isinstance(v, dict)}

        candidate_params = payload.get("candidate_params")
        if not isinstance(candidate_params, dict):
            candidate_params = dict(current_params)

        days = int(payload.get("days", 7) or 7)
        markets = payload.get("markets") if isinstance(payload.get("markets"), list) else None
        return self.backtest_runner.start_comparison_job(
            exchange=ex,
            current_params=current_params,
            candidate_params=candidate_params,
            entry_type=payload.get("entry_type", "CONFIRMED"),
            days=days,
            markets=markets,
        )

    def get_local_llm_status(self) -> dict[str, Any]:
        """로컬 Ollama LLM 가용 상태 및 일일 사용량 스냅샷을 반환한다."""
        if not self._local_llm_monitor:
            return {
                "enabled": False,
                "available": False,
                "model": "",
                "base_url": "",
                "total_calls": 0,
                "success_calls": 0,
                "failed_calls": 0,
                "success_rate_pct": 0.0,
                "avg_latency_sec": 0.0,
                "last_latency_sec": 0.0,
                "max_latency_sec": 0.0,
                "by_task": {},
                "by_error": {},
                "last_event": "-",
                "last_event_time_kst": "-",
            }
        try:
            return self._local_llm_monitor.get_monitoring_status(check_health=True)
        except Exception as exc:
            logger.debug("로컬 LLM 모니터링 상태 조회 실패: %s", exc)
            return {"enabled": True, "available": False, "total_calls": 0, "last_event": "-"}

    def get_backtest_status(self, job_id: str) -> dict[str, Any]:
        return self.backtest_runner.get_job_status(job_id)

    def _get_preset_store(self, exchange: str | None = None) -> ConfigPresetStore:
        enabled = self.get_enabled_exchanges()
        ex = str(exchange or "").strip().lower()
        if ex not in ("bithumb", "upbit") or ex not in enabled:
            ex = enabled[0] if enabled else "upbit"
        store = self._preset_stores.get(ex)
        if store is None:
            store = ConfigPresetStore(exchange=ex)
            self._preset_stores[ex] = store
        return store

    def get_config_presets(self, exchange: str | None = None) -> dict[str, Any]:
        store = self._get_preset_store(exchange)
        return {"success": True, "exchange": store.exchange, "presets": store.list_presets()}

    def get_config_history(self, exchange: str | None = None, limit: int = 50) -> dict[str, Any]:
        store = self._get_preset_store(exchange)
        return {"success": True, "exchange": store.exchange, "history": store.get_history(limit=limit)}

    def handle_config_preset_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action", "") or "").strip().lower()
        ex = str(payload.get("exchange", "") or "").strip().lower() or None
        store = self._get_preset_store(ex)

        if action == "save":
            name = str(payload.get("name", "") or "").strip()
            settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
            try:
                saved = store.save_custom_preset(name=name, settings=settings)
                return {"success": True, "message": f"프리셋 '{saved['name']}' 저장 완료", "preset": saved}
            except ValueError as exc:
                return {"success": False, "message": str(exc)}

        if action == "apply":
            preset_id = str(payload.get("preset_id", "") or "").strip()
            preset = store.get_preset(preset_id)
            if not preset:
                return {"success": False, "message": "선택한 프리셋을 찾을 수 없습니다."}
            res = self.update_common_config(preset.get("settings", {}), source="preset", label=preset.get("name", preset_id))
            res["preset"] = preset
            return res

        return {"success": False, "message": f"지원되지 않는 프리셋 액션입니다: {action}"}

    @staticmethod
    def is_direct_local_request(client_ip: str | None, headers: Any = None) -> bool:
        """프록시·Tailscale 경유 없는 직접 루프백(localhost/127.0.0.1/::1) 접속인지 판별한다."""
        ip = str(client_ip or "").strip().lower()
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        if ip not in ("127.0.0.1", "::1"):
            return False
        if headers is not None:
            for h in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "Tailscale-User-Login", "Tailscale-App-Capabilities"):
                val = headers.get(h) if hasattr(headers, "get") else None
                if val:
                    return False
        return True

    def is_action_authorized(
        self,
        supplied_token: str,
        *,
        client_ip: str | None = None,
        headers: Any = None,
    ) -> bool:
        """직접 로컬 접속은 제어 토큰을 면제하고, 원격·프록시 접속은 토큰을 필수로 검증한다."""
        if client_ip is not None and self.is_direct_local_request(client_ip, headers):
            return True
        if not self.action_token:
            return is_local_bind_host(self.host) if client_ip is None else False
        return hmac.compare_digest(supplied_token or "", self.action_token)

    def is_read_authorized(
        self,
        supplied_token: str,
        *,
        client_ip: str | None = None,
        headers: Any = None,
    ) -> bool:
        """읽기(GET) API는 직접 로컬·원격 모두 토큰을 면제한다."""
        return True

    @staticmethod
    def _mask_sensitive_log_text(text: str) -> str:
        """로그에 우연히 포함된 인증 값이 브라우저로 전달되지 않게 마스킹한다."""
        # 키 이름 뒤의 값만 가려 진단에 필요한 메시지 구조는 보존한다.
        return re.sub(
            r"(?i)(access[_ -]?key|secret|token|password|authorization)(\s*[:=]\s*)([^\s,}\]\"']+)",
            r"\1\2***",
            text,
        )

    @staticmethod
    def _read_recent_lines(
        path: str,
        max_bytes: int = ALERT_MAX_SCAN_BYTES,
        chunk_size: int = ALERT_SCAN_CHUNK_BYTES,
        min_alert_matches: int = ALERT_TARGET_PER_SOURCE,
    ) -> list[str]:
        """대용량 로그도 끝에서부터 역방향으로 청크 단위 스캔하여,
        경고(WARNING 이상) 로그를 최소 min_alert_matches건 확보하거나
        최대 max_bytes까지 거슬러 올라가며 최근 라인들을 반환한다.
        """
        try:
            with open(path, "rb") as log_stream:
                log_stream.seek(0, os.SEEK_END)
                size = log_stream.tell()
                if size == 0:
                    return []

                collected_lines: list[str] = []
                alert_count = 0
                pos = size
                remainder = b""

                while pos > 0 and (size - pos) < max_bytes and alert_count < min_alert_matches:
                    read_size = min(chunk_size, pos)
                    pos -= read_size
                    log_stream.seek(pos)
                    raw_chunk = log_stream.read(read_size) + remainder
                    chunk_lines = raw_chunk.split(b"\n")

                    if pos > 0:
                        # 첫 번째 조각은 앞선 청크의 줄과 합쳐질 수 있으므로 다음 청크의 remainder로 보관
                        remainder = chunk_lines[0]
                        valid_chunk_lines = chunk_lines[1:]
                    else:
                        remainder = b""
                        valid_chunk_lines = chunk_lines

                    decoded_chunk: list[str] = []
                    for raw_line in valid_chunk_lines:
                        line_str = raw_line.decode("utf-8", errors="replace").rstrip("\r")
                        if not line_str.strip():
                            continue
                        decoded_chunk.append(line_str)
                        if ALERT_LEVEL_PATTERN.search(line_str):
                            alert_count += 1

                    # collected_lines의 앞쪽에 누적하여 시간 순서 보존
                    collected_lines = decoded_chunk + collected_lines

                return collected_lines
        except (OSError, ValueError):
            return []

    @staticmethod
    def _filter_alert_items(
        alerts: list[dict[str, str]],
        level_filter: str = "ALL",
        keyword: str = "",
    ) -> list[dict[str, str]]:
        """이미 WARNING 이상으로 정제된 로그 목록에 수준·키워드 필터만 적용한다."""
        lvl = str(level_filter or "ALL").strip().upper()
        kw = str(keyword or "").strip().lower()
        out: list[dict[str, str]] = []
        for item in alerts:
            item_lvl = str(item.get("level", "")).upper()
            if lvl == "ERROR" and item_lvl not in {"ERROR", "CRITICAL"}:
                continue
            if lvl == "CRITICAL" and item_lvl != "CRITICAL":
                continue
            if lvl == "WARNING" and item_lvl != "WARNING":
                continue
            if kw:
                haystack = f"{item.get('source', '')} {item.get('level', '')} {item.get('message', '')}".lower()
                if kw not in haystack:
                    continue
            out.append(item)
        return out

    def get_alert_logs(
        self,
        exchange_target: str = "combined",
        level_filter: str = "ALL",
        keyword: str = "",
    ) -> dict[str, Any]:
        """선택한 거래소 범위의 WARNING 이상 로그만 최신순으로 반환한다 (2.0초 TTL 및 mtime 캐싱)."""
        target = exchange_target.lower()
        if target not in {"combined", "upbit"}:
            target = "combined"

        now = time.time()
        enabled_set = set(self.get_enabled_exchanges())
        if target != "combined" and target not in enabled_set:
            return {"alerts": [], "exchange": target, "updated_at": now, "level_filter": str(level_filter or "ALL").upper(), "keyword": keyword}
        with self._alert_cache_lock:
            cached_entry = self._alert_cache.get(target)
            if cached_entry:
                cached_ts, cached_data, cached_mtimes = cached_entry
                # 2.0초 미만이면 디스크 I/O 없이 즉시 캐시 반환
                if now - cached_ts < 2.0:
                    filtered = self._filter_alert_items(cached_data.get("alerts", []), level_filter, keyword)
                    return {**cached_data, "alerts": filtered, "level_filter": level_filter.upper(), "keyword": keyword}

                # 2.0초 경과 시 파일들의 mtime 검사
                files_changed = False
                current_mtimes = {}
                for filename, (_, exchange) in ALERT_LOG_SOURCES.items():
                    if exchange not in enabled_set and exchange != "combined":
                        continue
                    if target != "combined" and exchange != target:
                        continue
                    path = os.path.join(self.alert_log_dir, filename)
                    try:
                        mtime = os.path.getmtime(path)
                    except OSError:
                        mtime = 0.0
                    current_mtimes[filename] = mtime
                    if cached_mtimes.get(filename, 0.0) != mtime:
                        files_changed = True

                if not files_changed:
                    # 파일 변경이 없으면 캐시 타임스탬프만 갱신하고 즉시 반환
                    self._alert_cache[target] = (now, cached_data, current_mtimes)
                    filtered = self._filter_alert_items(cached_data.get("alerts", []), level_filter, keyword)
                    return {**cached_data, "alerts": filtered, "level_filter": level_filter.upper(), "keyword": keyword}

        alerts: list[dict[str, str]] = []
        scan_mtimes: dict[str, float] = {}
        for filename, (source, exchange) in ALERT_LOG_SOURCES.items():
            # 비활성화된 거래소 로그는 통합 탭에서도 제외한다.
            if exchange not in enabled_set and exchange != "combined":
                continue
            # 통합 탭은 활성 거래소와 통합 게이트웨이 로그만 포함한다.
            if target != "combined" and exchange != target:
                continue
            path = os.path.join(self.alert_log_dir, filename)
            try:
                scan_mtimes[filename] = os.path.getmtime(path)
            except OSError:
                scan_mtimes[filename] = 0.0
            for line in self._read_recent_lines(path):
                level_match = ALERT_LEVEL_PATTERN.search(line)
                if not level_match:
                    continue
                timestamp_match = ALERT_TIMESTAMP_PATTERN.search(line)
                alerts.append({
                    "source": source,
                    "level": level_match.group(1).upper(),
                    "timestamp": timestamp_match.group(1) if timestamp_match else "",
                    "message": self._mask_sensitive_log_text(line.strip()),
                })

        # 로그 포맷의 날짜 문자열은 ISO 순서이므로 문자열 정렬로 최신순을 보장한다.
        alerts.sort(key=lambda item: item["timestamp"], reverse=True)
        result = {"alerts": alerts[:ALERT_LIMIT], "exchange": target, "updated_at": now}
        with self._alert_cache_lock:
            self._alert_cache[target] = (now, result, scan_mtimes)
        filtered = self._filter_alert_items(result["alerts"], level_filter, keyword)
        return {**result, "alerts": filtered, "level_filter": str(level_filter or "ALL").upper(), "keyword": keyword}

    def get_daily_reports(self) -> dict[str, Any]:
        """일일 퀀트 성과 분석 보고서 파일 목록을 최신순으로 반환"""
        if not os.path.isdir(self.reports_dir):
            return {"success": True, "reports": [], "total": 0}

        reports: list[dict[str, Any]] = []
        try:
            entries = os.listdir(self.reports_dir)
        except OSError as e:
            logger.warning(f"보고서 디렉터리 접근 오류: {e}")
            return {"success": False, "reports": [], "total": 0, "error": "보고서 디렉터리 접근 실패"}

        for entry in entries:
            match = DAILY_REPORT_FILENAME_PATTERN.match(entry)
            if not match:
                continue
            raw_date = match.group(1)
            formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            file_path = os.path.join(self.reports_dir, entry)
            try:
                stat = os.stat(file_path)
                reports.append({
                    "filename": entry,
                    "date": formatted_date,
                    "raw_date": raw_date,
                    "title": f"암호화폐 퀀트 매매 성과 분석 보고서 ({formatted_date})",
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                })
            except OSError:
                continue

        # 최신 날짜 역순 정렬
        reports.sort(key=lambda r: r["raw_date"], reverse=True)
        return {"success": True, "reports": reports, "total": len(reports)}

    def get_daily_report_content(self, target: str | None = None) -> dict[str, Any]:
        """지정된 날짜 또는 파일명의 일일 퀀트 보고서 마크다운 내용을 안전하게 반환"""
        if not os.path.isdir(self.reports_dir):
            return {"success": False, "message": "보고서 디렉터리가 존재하지 않습니다."}

        target_file = None
        if not target or not str(target).strip():
            # 타깃이 지정되지 않은 경우 가장 최신 보고서 자동 선택
            list_res = self.get_daily_reports()
            reports = list_res.get("reports", [])
            if not reports:
                return {"success": False, "message": "생성된 일일 퀀트 보고서가 없습니다."}
            target_file = reports[0]["filename"]
        else:
            cleaned = str(target).strip()
            # 1. 파일명 직접 전달 (예: daily_quant_report_20261016.md)
            if DAILY_REPORT_FILENAME_PATTERN.match(cleaned):
                target_file = cleaned
            # 2. 날짜 전달 (예: 2026-10-16 또는 20261016)
            elif DAILY_REPORT_DATE_PATTERN.match(cleaned):
                raw_digits = cleaned.replace("-", "")
                target_file = f"daily_quant_report_{raw_digits}.md"
            else:
                return {"success": False, "message": "유효하지 않은 보고서 파일명 또는 날짜 형식입니다."}

        # 디렉터리 트래버설 및 형제 디렉터리 우회 방어
        norm_target = resolve_safe_path(self.reports_dir, target_file)
        if not norm_target or not os.path.isfile(norm_target):
            return {"success": False, "message": f"보고서 파일을 찾을 수 없습니다: {target_file}"}

        try:
            with open(norm_target, "r", encoding="utf-8") as f:
                content = f.read()
            stat = os.stat(norm_target)
            match = DAILY_REPORT_FILENAME_PATTERN.match(target_file)
            raw_date = match.group(1) if match else ""
            formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}" if len(raw_date) == 8 else ""

            return {
                "success": True,
                "filename": target_file,
                "date": formatted_date,
                "raw_date": raw_date,
                "title": f"암호화폐 퀀트 매매 성과 분석 보고서 ({formatted_date})" if formatted_date else target_file,
                "content": content,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            }
        except Exception as e:
            logger.error(f"보고서 파일 읽기 실패 ({target_file}): {e}")
            return {"success": False, "message": f"보고서 파일을 읽는 중 오류가 발생했습니다: {e}"}

    def get_market_context_reports(self) -> dict[str, Any]:
        """통합형 외부 시장 환경 + 봇 대응 복기 보고서 파일 목록을 최신순으로 반환"""
        return list_dated_markdown_reports(
            self.reports_dir,
            MARKET_CONTEXT_REPORT_FILENAME_PATTERN,
            "통합형 외부 시장 환경 + 봇 대응 복기 리포트",
        )

    def get_market_context_report_content(self, target: str | None = None) -> dict[str, Any]:
        """지정된 날짜 또는 파일명의 통합형 외부 시장 환경 + 봇 대응 복기 보고서 내용 반환"""
        return read_dated_markdown_report(
            self.reports_dir,
            MARKET_CONTEXT_REPORT_FILENAME_PATTERN,
            DAILY_REPORT_DATE_PATTERN,
            "market_context_report_",
            "통합형 외부 시장 환경 + 봇 대응 복기 리포트",
            "생성된 외부 시장 + 봇 대응 복기 보고서가 없습니다.",
            target=target,
        )

    def get_analysis_24h_reports(self, only_latest: bool = True, auto_sync: bool = False) -> dict[str, Any]:
        """24h 종목 시세 흐름 분석 보고서 파일 목록 반환 (기본값: Drive 자동 동기화 비활성, 60초 TTL 캐시 사용)"""
        if only_latest and not auto_sync:
            return self._analysis_24h_cache.get_or_compute(
                lambda: self._compute_analysis_24h_reports(only_latest=True, auto_sync=False)
            )
        return self._compute_analysis_24h_reports(only_latest=only_latest, auto_sync=auto_sync)

    def _compute_analysis_24h_reports(self, only_latest: bool = True, auto_sync: bool = True) -> dict[str, Any]:
        if auto_sync and getattr(self, "_drive_syncer", None) is not None:
            def _sync_drive() -> bool:
                try:
                    self._drive_syncer.sync()
                    return True
                except Exception as e:
                    logger.debug(f"24h 보고서 드라이브 자동 동기화 예외 (무시됨): {e}")
                    return False

            self._drive_sync_cache.get_or_compute(_sync_drive)

        if not os.path.isdir(self.analysis_24h_dir):
            return {"success": True, "reports": [], "total": 0}

        reports: list[dict[str, Any]] = []
        try:
            entries = os.listdir(self.analysis_24h_dir)
        except OSError as e:
            logger.warning(f"24h 보고서 디렉터리 접근 오류: {e}")
            return {"success": False, "reports": [], "total": 0, "error": "24h 보고서 디렉터리 접근 실패"}

        for entry in entries:
            match = ANALYSIS_24H_FILENAME_PATTERN.match(entry)
            if not match:
                continue
            symbol = match.group(1)
            raw_date = match.group(2)
            formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            file_path = os.path.join(self.analysis_24h_dir, entry)
            try:
                stat = os.stat(file_path)
                title = f"{symbol} 24시간 시세 분석 보고서 ({formatted_date})"
                # 파일 첫 줄 헤더 제목 추출 시도
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        for line in f:
                            sline = line.strip()
                            if sline.startswith("#"):
                                cleaned_title = re.sub(r"^[#\s]+", "", sline).strip()
                                cleaned_title = re.sub(r"^\*\*|\*\*$", "", cleaned_title).strip()
                                if cleaned_title:
                                    title = cleaned_title
                                    break
                except Exception:
                    pass

                reports.append({
                    "filename": entry,
                    "symbol": symbol,
                    "date": formatted_date,
                    "raw_date": raw_date,
                    "title": title,
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                })
            except OSError:
                continue

        # 현재 보유 중인 종목만 필터링 (미보유 종목 제외, 60초 TTL 캐시로 반복 REST 조회 방지)
        try:
            def _fetch_held_symbols() -> set[str]:
                from sheets.manual_position_collector import ManualPositionCollector
                collector = ManualPositionCollector(min_eval_krw=1000.0)
                held_positions = collector.collect_all_manual_positions()
                return {p["currency"].upper() for p in held_positions} if held_positions else set()

            held_symbols = self._held_symbols_cache.get_or_compute(_fetch_held_symbols)
            # 보유 중인 종목이 정상 조회된 경우에만 필터링 적용 (API 장애 등으로 빈 목록일 땐 보고서 보존)
            if held_symbols:
                reports = [r for r in reports if r["symbol"].upper() in held_symbols]
        except Exception as e:
            logger.debug(f"24h 보고서 보유 종목 필터링 예외 (전체 표시): {e}")

        # 가장 최신 날짜의 보고서만 유지
        if only_latest and reports:
            latest_date = max(r["raw_date"] for r in reports)
            reports = [r for r in reports if r["raw_date"] == latest_date]

        # 최신 날짜 내림차순, 날짜 동일 시 종목 심볼 오름차순
        reports.sort(key=lambda r: (-int(r["raw_date"]) if r["raw_date"].isdigit() else 0, r["symbol"]))
        return {"success": True, "reports": reports, "total": len(reports)}

    def get_analysis_24h_content(self, target: str | None = None) -> dict[str, Any]:
        """지정된 파일명 또는 종목명의 24h 분석 보고서 마크다운 내용을 안전하게 반환"""
        if not os.path.isdir(self.analysis_24h_dir):
            return {"success": False, "message": "24h 보고서 디렉터리가 존재하지 않습니다."}

        target_file = None
        if not target or not str(target).strip():
            list_res = self.get_analysis_24h_reports()
            reports = list_res.get("reports", [])
            if not reports:
                return {"success": False, "message": "생성된 24h 종목 분석 보고서가 없습니다."}
            target_file = reports[0]["filename"]
        else:
            cleaned = str(target).strip()
            # 1. 파일명 직접 전달 (예: HOLO_24h_20261017.md)
            if ANALYSIS_24H_FILENAME_PATTERN.match(cleaned):
                target_file = cleaned
            else:
                # 2. 심볼명 또는 심볼 검색
                list_res = self.get_analysis_24h_reports()
                reports = list_res.get("reports", [])
                matching = [r for r in reports if r["symbol"].upper() == cleaned.upper()]
                # 동일 종목의 거래소가 둘 이상이면 임의의 보고서를 선택하지 않는다.
                if len(matching) > 1:
                    return {"success": False, "message": "동일 종목의 보고서가 여러 개입니다. 파일명을 지정해 주세요."}
                if matching:
                    target_file = matching[0]["filename"]
                else:
                    return {"success": False, "message": f"유효하지 않은 24h 보고서 파일명 또는 종목명입니다: {cleaned}"}

        # 디렉터리 트래버설 및 형제 디렉터리 우회 방어
        norm_target = resolve_safe_path(self.analysis_24h_dir, target_file)
        if not norm_target or not os.path.isfile(norm_target):
            return {"success": False, "message": f"24h 보고서 파일을 찾을 수 없습니다: {target_file}"}

        try:
            with open(norm_target, "r", encoding="utf-8") as f:
                content = f.read()
            stat = os.stat(norm_target)
            match = ANALYSIS_24H_FILENAME_PATTERN.match(target_file)
            symbol = match.group(1) if match else ""
            raw_date = match.group(2) if match else ""
            formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}" if len(raw_date) == 8 else ""

            title = f"{symbol} 24시간 시세 분석 보고서 ({formatted_date})"
            for line in content.splitlines():
                sline = line.strip()
                if sline.startswith("# "):
                    title = sline.lstrip("# ").strip()
                    break

            return {
                "success": True,
                "filename": target_file,
                "symbol": symbol,
                "date": formatted_date,
                "raw_date": raw_date,
                "title": title,
                "content": content,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            }
        except Exception as e:
            logger.error(f"24h 보고서 파일 읽기 실패 ({target_file}): {e}")
            return {"success": False, "message": f"24h 보고서 파일을 읽는 중 오류가 발생했습니다: {e}"}

    def _resolve_static_dir(self) -> str | None:
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard"))
        dist_dir = os.path.join(base_dir, "dist")
        if os.path.isdir(dist_dir) and os.path.isfile(os.path.join(dist_dir, "index.html")):
            return dist_dir
        if os.path.isdir(base_dir) and os.path.isfile(os.path.join(base_dir, "index.html")):
            return base_dir
        return None

    def _build_offline_exchange_status(self, exchange_name: str, message: str = "봇 프로세스 미구동 또는 응답 없음", status_code: str = "OFFLINE") -> dict[str, Any]:
        """오프라인 또는 비활성 거래소에 대한 fail-closed 기본 상태 객체를 생성한다."""
        fb_mi: dict[str, Any] = {}
        if status_code != "DISABLED":
            try:
                fb_mi = MarketIntelligenceService.get_instance(exchange_scope=exchange_name).get_latest_intelligence(max_age_sec=3600.0) or {}
            except Exception:
                fb_mi = {}

        return {
            "online": False,
            "status": status_code,
            "exchange": exchange_name,
            "title": f"{exchange_name.capitalize()} 트레이딩 봇",
            "total_equity": 0.0,
            "bot_equity": 0.0,
            "manual_isolated_equity": 0.0,
            "krw_available": 0.0,
            "daily_start_equity": 0.0,
            "daily_pnl_krw": 0.0,
            "daily_pnl_pct": 0.0,
            "realized_pnl_krw": 0.0,
            "total_trades": 0,
            "win_trades": 0,
            "win_rate": 0.0,
            "positions": [],
            "candidates": [],
            "recent_trades": [],
            "recent_orders": [],
            "recent_decisions": [],
            "decision_summary": {},
            "daily_stats_history": [],
            "confirmed_fill_performance": {},
            "message": message,
            "safety": {
                "entry_ready": False,
                "entry_block_reasons": [message],
                "entry_blocking_markets": [],
                "reconciliation_state": "PENDING",
                "order_status_counts": {},
                "feed": {"is_healthy": False, "status": status_code},
                "private_ws": {"is_connected": False, "is_running": False, "status": status_code, "pending_order_events": 0},
            },
            "api_usage": {
                "exchange": {},
                "gemini": {},
                "gemini_bithumb": {},
                "gemini_upbit": {},
                "ai_provider_bithumb": {},
                "groq": {},
                "groq_upbit": {},
            },
            "market_intelligence": fb_mi,
            "market_intelligence_bithumb": fb_mi if exchange_name == "bithumb" else {},
            "market_intelligence_upbit": fb_mi if exchange_name == "upbit" else {},
        }

    def fetch_exchange_status(self, api_url: str, exchange_name: str) -> dict[str, Any]:
        """거래소 상태 수집 결과와 반환한 데이터의 출처를 함께 전달한다."""
        try:
            res = self.http_session.get(f"{api_url}/api/status", timeout=5.0)
            if res.status_code == 200:
                data = res.json()
                equity = data.get("total_equity") if isinstance(data, dict) else None
                # 자산이 0원이어도 정상일 수 있다. 출처와 화면 필수 필드의 형식으로 검증한다.
                if (
                    isinstance(equity, (int, float)) and not isinstance(equity, bool) and math.isfinite(equity)
                    and isinstance(data.get("positions"), list) and isinstance(data.get("recent_orders"), list)
                    and data.get("exchange", exchange_name) == exchange_name
                    and data.get("title", f"{exchange_name.capitalize()} Trading Core API")
                    != ("Upbit Trading Core API" if exchange_name == "bithumb" else "Bithumb Trading Core API")
                ):
                    received_at = time.time()
                    data = {**data, "online": True, "exchange": exchange_name}
                    recent_trades = data.get("recent_trades")
                    if exchange_name == "upbit" and isinstance(recent_trades, list):
                        journal_path = os.path.join(os.path.dirname(resolve_exchange_db_path(exchange_name)), "order_journal.json")
                        data["recent_trades"] = recover_recent_completed_trades(
                            journal_path, recent_trades, data["recent_orders"], now=received_at,
                        )
                    self._last_known_good[exchange_name] = data
                    self._last_success_ts[exchange_name] = received_at
                    self._last_success_monotonic[exchange_name] = time.monotonic()
                    return {**data, "status_observation": {
                        "result": "success", "source": "bot_response",
                        "last_success_at": received_at, "attempt_completed_at": received_at,
                    }}
        except Exception as exc:
            logger.debug("[%s] 상태 조회 실패 (%s)", exchange_name, type(exc).__name__)

        last_good = self._last_known_good.get(exchange_name)
        last_ts = self._last_success_ts.get(exchange_name)
        age = time.monotonic() - self._last_success_monotonic.get(exchange_name, -math.inf)
        if last_good is not None and age < 60.0:
            data = {**last_good, "online": age < 20.0}
            if not data["online"]:
                data.update(status="UPDATING", bot_state="⏳ 데이터 동기화 중")
            source = "gateway_cache"
        else:
            data = self._build_offline_exchange_status(exchange_name)
            source = "unavailable"
        return {**data, "status_observation": {
            "result": "failure", "source": source,
            "last_success_at": last_ts, "attempt_completed_at": time.time(),
        }}

    def get_aggregated_status(self) -> dict[str, Any]:
        """활성 거래소의 상태를 수집하여 통합 지표 산출"""
        enabled = self.get_enabled_exchanges()
        default_exchange = self.get_default_exchange()
        bithumb_data = (
            self.fetch_exchange_status(self.bithumb_api_url, "bithumb")
            if "bithumb" in enabled
            else self._build_offline_exchange_status("bithumb", "비활성화된 거래소 (ENABLED_EXCHANGES 설정)", status_code="DISABLED")
        )
        upbit_data = (
            self.fetch_exchange_status(self.upbit_api_url, "upbit")
            if "upbit" in enabled
            else self._build_offline_exchange_status("upbit", "비활성화된 거래소 (ENABLED_EXCHANGES 설정)", status_code="DISABLED")
        )

        # 종합 자산 및 손익 지표 산출
        bt_eq = float(bithumb_data.get("total_equity", 0.0) or 0.0)
        up_eq = float(upbit_data.get("total_equity", 0.0) or 0.0)
        total_equity = bt_eq + up_eq

        bt_bot_eq = float(bithumb_data.get("bot_equity", bt_eq) or 0.0)
        up_bot_eq = float(upbit_data.get("bot_equity", up_eq) or 0.0)
        total_bot_equity = bt_bot_eq + up_bot_eq

        bt_manual_eq = float(bithumb_data.get("manual_isolated_equity", 0.0) or 0.0)
        up_manual_eq = float(upbit_data.get("manual_isolated_equity", 0.0) or 0.0)
        total_manual_equity = bt_manual_eq + up_manual_eq

        bt_krw = float(bithumb_data.get("krw_available", 0.0) or 0.0)
        up_krw = float(upbit_data.get("krw_available", 0.0) or 0.0)
        total_krw = bt_krw + up_krw

        bt_start_eq = float(bithumb_data.get("daily_start_equity", 0.0) or 0.0)
        up_start_eq = float(upbit_data.get("daily_start_equity", 0.0) or 0.0)
        total_start_equity = bt_start_eq + up_start_eq

        bt_daily_pnl = float(bithumb_data.get("daily_pnl_krw", 0.0) or 0.0)
        up_daily_pnl = float(upbit_data.get("daily_pnl_krw", 0.0) or 0.0)
        total_daily_pnl = bt_daily_pnl + up_daily_pnl

        total_daily_pnl_pct = (
            (total_daily_pnl / total_start_equity * 100.0)
            if total_start_equity > 0.0
            else 0.0
        )

        bt_realized_pnl = float(bithumb_data.get("realized_pnl_krw", 0.0) or 0.0)
        up_realized_pnl = float(upbit_data.get("realized_pnl_krw", 0.0) or 0.0)
        total_realized_pnl = bt_realized_pnl + up_realized_pnl

        bt_trades = int(bithumb_data.get("total_trades", 0) or 0)
        up_trades = int(upbit_data.get("total_trades", 0) or 0)
        total_trades = bt_trades + up_trades

        bt_wins = int(bithumb_data.get("win_trades", 0) or 0)
        up_wins = int(upbit_data.get("win_trades", 0) or 0)
        total_wins = bt_wins + up_wins
        win_rate = (total_wins / total_trades * 100.0) if total_trades > 0 else 0.0

        # 통합 일일 자산 변동 및 성과 이력 (날짜별 집계)
        daily_map: dict[str, dict[str, Any]] = {}
        for row in bithumb_data.get("daily_stats_history", []):
            if isinstance(row, dict) and row.get("date"):
                d = str(row["date"])
                daily_map[d] = {
                    "date": d,
                    "exchange": "combined",
                    "start_equity": float(row.get("start_equity", 0.0) or 0.0),
                    "realized_pnl_krw": float(row.get("realized_pnl_krw", 0.0) or 0.0),
                    "total_trades": int(row.get("total_trades", 0) or 0),
                    "win_trades": int(row.get("win_trades", 0) or 0),
                    "kill_switch_active": bool(row.get("kill_switch_active")),
                }

        for row in upbit_data.get("daily_stats_history", []):
            if isinstance(row, dict) and row.get("date"):
                d = str(row["date"])
                if d in daily_map:
                    daily_map[d]["start_equity"] += float(row.get("start_equity", 0.0) or 0.0)
                    daily_map[d]["realized_pnl_krw"] += float(row.get("realized_pnl_krw", 0.0) or 0.0)
                    daily_map[d]["total_trades"] += int(row.get("total_trades", 0) or 0)
                    daily_map[d]["win_trades"] += int(row.get("win_trades", 0) or 0)
                    daily_map[d]["kill_switch_active"] = daily_map[d]["kill_switch_active"] or bool(row.get("kill_switch_active"))
                else:
                    daily_map[d] = {
                        "date": d,
                        "exchange": "combined",
                        "start_equity": float(row.get("start_equity", 0.0) or 0.0),
                        "realized_pnl_krw": float(row.get("realized_pnl_krw", 0.0) or 0.0),
                        "total_trades": int(row.get("total_trades", 0) or 0),
                        "win_trades": int(row.get("win_trades", 0) or 0),
                        "kill_switch_active": bool(row.get("kill_switch_active")),
                    }

        combined_daily_history: list[dict[str, Any]] = []
        for d, item in sorted(daily_map.items(), key=lambda x: x[0], reverse=True):
            st_eq = item["start_equity"]
            pnl_k = item["realized_pnl_krw"]
            t_tr = item["total_trades"]
            w_tr = item["win_trades"]
            item["start_equity"] = int(st_eq)
            item["realized_pnl_krw"] = int(pnl_k)
            item["pnl_pct"] = round((pnl_k / st_eq * 100.0), 2) if st_eq > 0 else 0.0
            item["win_rate"] = round((w_tr / t_tr * 100.0), 1) if t_tr > 0 else 0.0
            combined_daily_history.append(item)

        # 통합 포지션 목록 (거래소 태깅)
        combined_positions = []
        for p in bithumb_data.get("positions", []):
            if isinstance(p, dict):
                item = dict(p)
                item["exchange"] = "bithumb"
                item["exchange_label"] = "빗썸"
                combined_positions.append(item)

        for p in upbit_data.get("positions", []):
            if isinstance(p, dict):
                item = dict(p)
                item["exchange"] = "upbit"
                item["exchange_label"] = "업비트"
                combined_positions.append(item)

        # 통합 후보군 목록
        combined_candidates = []
        for c in bithumb_data.get("candidates", []):
            if isinstance(c, dict):
                item = dict(c)
                item["exchange"] = "bithumb"
                item["exchange_label"] = "빗썸"
                combined_candidates.append(item)

        for c in upbit_data.get("candidates", []):
            if isinstance(c, dict):
                item = dict(c)
                item["exchange"] = "upbit"
                item["exchange_label"] = "업비트"
                combined_candidates.append(item)

        def candidate_alpha_score(candidate: dict[str, Any]) -> float:
            """통합 Watchlist 정렬에 사용할 유효한 7대 알파 점수를 반환한다."""
            try:
                score = float(candidate.get("alpha_score", 0) or 0)
                # 누락·비수치·무한대 점수는 최하위 기본값으로 처리해 화면 정렬을 안정화한다.
                return score if math.isfinite(score) else 0.0
            except (TypeError, ValueError):
                return 0.0

        # 통합 탭은 거래소별 수집 순서가 아닌 7대 알파 점수 높은 순으로 후보를 보여준다.
        combined_candidates.sort(key=candidate_alpha_score, reverse=True)

        # 통합 최근 완료 거래 내역 (최신순 정렬)
        combined_recent_trades = []
        for t in bithumb_data.get("recent_trades", []):
            if isinstance(t, dict):
                item = dict(t)
                item["exchange"] = "bithumb"
                combined_recent_trades.append(item)

        for t in upbit_data.get("recent_trades", []):
            if isinstance(t, dict):
                item = dict(t)
                item["exchange"] = "upbit"
                combined_recent_trades.append(item)

        combined_recent_trades.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
        combined_recent_trades = combined_recent_trades[:20]

        # 통합 최근 주문 저널 (최신순 정렬)
        combined_orders = []
        for o in bithumb_data.get("recent_orders", []):
            if isinstance(o, dict):
                item = dict(o)
                item["exchange"] = "bithumb"
                combined_orders.append(item)

        for o in upbit_data.get("recent_orders", []):
            if isinstance(o, dict):
                item = dict(o)
                item["exchange"] = "upbit"
                combined_orders.append(item)

        combined_orders.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
        combined_orders = combined_orders[:20]

        # 공포탐욕지수 (둘 중 정상인 것 우선)
        fng = bithumb_data.get("fear_and_greed") or upbit_data.get("fear_and_greed") or "50점 (중립)"

        # 봇 상태 (온라인 여부 기반)
        bt_status = "ONLINE" if bithumb_data.get("online") else "OFFLINE"
        up_status = "ONLINE" if upbit_data.get("online") else "OFFLINE"
        bot_state = "🟢 정상 가동 중" if (bithumb_data.get("online") or upbit_data.get("online")) else "⚪ 봇 미가동 (오프라인)"

        # 통합 신규 매수 상태는 활성 거래소의 봇 상태와 안전 게이트를 기준으로 집계한다.
        safety_by_exchange = {
            "bithumb": bithumb_data.get("safety") if isinstance(bithumb_data.get("safety"), dict) else {},
            "upbit": upbit_data.get("safety") if isinstance(upbit_data.get("safety"), dict) else {},
        }
        combined_block_reasons = [] if enabled else ["활성화된 거래소 없음"]
        combined_blocking_markets: set[str] = set()
        combined_counts: dict[str, int] = {}
        feed_by_exchange: dict[str, dict[str, Any]] = {}
        for exchange, data in (("bithumb", bithumb_data), ("upbit", upbit_data)):
            if exchange not in enabled:
                continue
            safety = safety_by_exchange[exchange]
            label = "빗썸" if exchange == "bithumb" else "업비트"
            raw_feed = safety.get("feed")
            feed_by_exchange[exchange] = dict(raw_feed) if isinstance(raw_feed, dict) else {
                "is_healthy": False,
                "status": "DATA_UNAVAILABLE",
                "message": "시세 스트림 상태 미전달",
            }
            if not data.get("online", False):
                combined_block_reasons.append(f"{label} 봇 오프라인")
            if not bool(safety.get("entry_ready", False)):
                for reason in safety.get("entry_block_reasons", []) or ["매수 준비 상태 확인 불가"]:
                    combined_block_reasons.append(f"{label}: {reason}")
            combined_blocking_markets.update(safety.get("entry_blocking_markets") or [])
            for status, count in (safety.get("order_status_counts", {}) or {}).items():
                try:
                    combined_counts[str(status)] = combined_counts.get(str(status), 0) + int(count)
                except (TypeError, ValueError):
                    continue
        healthy_feed_count = sum(1 for feed in feed_by_exchange.values() if feed.get("is_healthy") is True)
        combined_feed = {
            # 활성화된 거래소 기준으로만 통합 시세 스트림 정상 여부를 판정한다.
            "is_healthy": bool(feed_by_exchange) and healthy_feed_count == len(feed_by_exchange),
            "status": "DATA_AVAILABLE" if (feed_by_exchange and healthy_feed_count == len(feed_by_exchange)) else (
                "DEGRADED" if healthy_feed_count > 0 else "DATA_UNAVAILABLE"
            ),
            "by_exchange": feed_by_exchange,
        }
        private_ws_by_exchange = {
            ex: (
                dict(safety_by_exchange[ex].get("private_ws"))
                if isinstance(safety_by_exchange[ex].get("private_ws"), dict)
                else {"is_connected": False, "is_running": False, "status": "UNAVAILABLE", "pending_order_events": 0}
            )
            for ex in enabled
            if ex in safety_by_exchange
        }
        connected_private_count = sum(1 for p in private_ws_by_exchange.values() if p.get("is_connected") is True)
        combined_private_ws = {
            "is_connected": bool(private_ws_by_exchange) and connected_private_count == len(private_ws_by_exchange),
            "status": "CONNECTED" if (private_ws_by_exchange and connected_private_count == len(private_ws_by_exchange)) else (
                "DEGRADED" if connected_private_count > 0 else "DISCONNECTED"
            ),
            "pending_order_events": sum(int(p.get("pending_order_events", 0) or 0) for p in private_ws_by_exchange.values()),
            "by_exchange": private_ws_by_exchange,
        }
        combined_safety = {
            "entry_ready": len(combined_block_reasons) == 0,
            "entry_block_reasons": combined_block_reasons,
            "entry_blocking_markets": sorted(combined_blocking_markets),
            "order_status_counts": combined_counts,
            "by_exchange": safety_by_exchange,
            "feed": combined_feed,
            "private_ws": combined_private_ws,
        }
        combined_new_listing_used = int(bithumb_data.get("new_listing_slot_used", 0) or 0) + int(
            upbit_data.get("new_listing_slot_used", 0) or 0
        )
        combined_new_listing_max = int(bithumb_data.get("new_listing_slot_max", 0) or 0) + int(
            upbit_data.get("new_listing_slot_max", 0) or 0
        )
        combined_new_listing_markets = list(bithumb_data.get("new_listing_markets", []) or []) + list(
            upbit_data.get("new_listing_markets", []) or []
        )
        combined_safety["new_listing_slot_used"] = combined_new_listing_used
        combined_safety["new_listing_slot_max"] = combined_new_listing_max
        combined_safety["new_listing_markets"] = combined_new_listing_markets
        combined_safety["new_listing_enabled"] = bool(
            bithumb_data.get("new_listing_enabled") or upbit_data.get("new_listing_enabled")
        )
        combined_safety["new_listing_enforcement"] = bool(
            bithumb_data.get("new_listing_enforcement") or upbit_data.get("new_listing_enforcement")
        )

        # 거시 시장 인텔리전스 (내부 API 응답 우선, 필드 누락/None 시 crash-safe 로컬 캐시 폴백)
        bt_mi = bithumb_data.get("market_intelligence")
        if bt_mi is None:
            try:
                bt_mi = MarketIntelligenceService.get_instance(exchange_scope="bithumb").get_latest_intelligence(max_age_sec=3600.0) or {}
            except Exception:
                bt_mi = {}
        if "market_intelligence" not in bithumb_data or bithumb_data.get("market_intelligence") is None:
            bithumb_data["market_intelligence"] = bt_mi

        up_mi = upbit_data.get("market_intelligence")
        if up_mi is None:
            try:
                up_mi = MarketIntelligenceService.get_instance(exchange_scope="upbit").get_latest_intelligence(max_age_sec=3600.0) or {}
            except Exception:
                up_mi = {}
        if "market_intelligence" not in upbit_data or upbit_data.get("market_intelligence") is None:
            upbit_data["market_intelligence"] = up_mi

        combined_mi = bt_mi or up_mi or {}

        # 읽기 전용 외부 거시·김치 프리미엄 브리핑 (거래소별 격리 캐시 0ms 조회, 실매매 미반영)
        bt_ext_brief = bithumb_data.get("external_macro_briefing")
        if bt_ext_brief is None:
            try:
                bt_ext_brief = ExternalMacroBriefingService.get_instance(exchange_scope="bithumb").get_latest_briefing(max_age_sec=3600.0) or {}
            except Exception:
                bt_ext_brief = {}
        bithumb_data["external_macro_briefing"] = bt_ext_brief

        up_ext_brief = upbit_data.get("external_macro_briefing")
        if up_ext_brief is None:
            try:
                up_ext_brief = ExternalMacroBriefingService.get_instance(exchange_scope="upbit").get_latest_briefing(max_age_sec=3600.0) or {}
            except Exception:
                up_ext_brief = {}
        upbit_data["external_macro_briefing"] = up_ext_brief

        base_ext_brief = bt_ext_brief if bt_ext_brief else up_ext_brief
        combined_ext_brief: dict[str, Any] = dict(base_ext_brief) if isinstance(base_ext_brief, dict) and base_ext_brief else {}
        if combined_ext_brief:
            combined_ext_brief["bithumb_kimchi_premium_pct"] = bt_ext_brief.get("kimchi_premium_pct") if isinstance(bt_ext_brief, dict) else None
            combined_ext_brief["upbit_kimchi_premium_pct"] = up_ext_brief.get("kimchi_premium_pct") if isinstance(up_ext_brief, dict) else None

        bt_fill_report = bithumb_data.get("confirmed_fill_performance") or {}
        up_fill_report = upbit_data.get("confirmed_fill_performance") or {}
        combined_fill_report = merge_exchange_reports(bt_fill_report, up_fill_report) if (
            bt_fill_report or up_fill_report
        ) else {}

        # 최근 전략/AI 의사결정 피드 병합 (거래소 태그 유지)
        combined_decisions: list[dict[str, Any]] = []
        for ex_key, ex_data in (("bithumb", bithumb_data), ("upbit", upbit_data)):
            for dec in ex_data.get("recent_decisions", []) or []:
                if isinstance(dec, dict):
                    item = dict(dec)
                    item.setdefault("exchange", ex_key)
                    combined_decisions.append(item)
        combined_decisions.sort(key=lambda x: float(x.get("decision_ts", 0.0) or 0.0), reverse=True)
        combined_decisions = combined_decisions[:40]

        bt_dec_sum = bithumb_data.get("decision_summary") if isinstance(bithumb_data.get("decision_summary"), dict) else {}
        up_dec_sum = upbit_data.get("decision_summary") if isinstance(upbit_data.get("decision_summary"), dict) else {}
        combined_total_dec = int(bt_dec_sum.get("total_count", 0) or 0) + int(up_dec_sum.get("total_count", 0) or 0)
        combined_entered_dec = int(bt_dec_sum.get("entered_count", 0) or 0) + int(up_dec_sum.get("entered_count", 0) or 0)
        combined_blocked_dec = int(bt_dec_sum.get("blocked_count", 0) or 0) + int(up_dec_sum.get("blocked_count", 0) or 0)
        combined_hold_dec = int(bt_dec_sum.get("hold_count", 0) or 0) + int(up_dec_sum.get("hold_count", 0) or 0)
        merged_reason_counts: dict[str, int] = {}
        for ds in (bt_dec_sum, up_dec_sum):
            for item in ds.get("top_block_reasons", []) or []:
                if isinstance(item, dict) and item.get("policy_mode"):
                    mode = str(item["policy_mode"])
                    merged_reason_counts[mode] = merged_reason_counts.get(mode, 0) + int(item.get("count", 0) or 0)
        non_enter_combined = max(1, combined_blocked_dec + combined_hold_dec)
        combined_decision_summary = {
            "total_count": combined_total_dec,
            "entered_count": combined_entered_dec,
            "blocked_count": combined_blocked_dec,
            "hold_count": combined_hold_dec,
            "top_block_reasons": [
                {
                    "policy_mode": mode,
                    "count": cnt,
                    "pct": round(cnt / non_enter_combined * 100.0, 1),
                }
                for mode, cnt in sorted(merged_reason_counts.items(), key=lambda x: x[1], reverse=True)[:3]
            ],
        }

        local_llm_status = self.get_local_llm_status()
        combined = {
            "title": "Upbit AI 퀀트 트레이딩 Pro",
            "total_equity": total_bot_equity,
            "account_total_equity": total_equity,
            "bot_equity": total_bot_equity,
            "manual_isolated_equity": total_manual_equity,
            "krw_available": total_krw,
            "daily_start_equity": total_start_equity,
            "daily_pnl_krw": total_daily_pnl,
            "daily_pnl_pct": round(total_daily_pnl_pct, 2),
            "realized_pnl_krw": total_realized_pnl,
            "total_trades": total_trades,
            "win_trades": total_wins,
            "win_rate": round(win_rate, 1),
            "bot_state": bot_state,
            "safety": combined_safety,
            # 전략 정책은 양 거래소가 공유하므로 정상 응답을 우선 사용한다.
            "policy": bithumb_data.get("policy") or upbit_data.get("policy") or {},
            "new_listing_markets": combined_new_listing_markets,
            "new_listing_slot_used": combined_new_listing_used,
            "new_listing_slot_max": combined_new_listing_max,
            "new_listing_enabled": combined_safety["new_listing_enabled"],
            "new_listing_enforcement": combined_safety["new_listing_enforcement"],
            "positions": combined_positions,
            "candidates": combined_candidates,
            "recent_trades": combined_recent_trades,
            "recent_orders": combined_orders,
            "recent_decisions": combined_decisions,
            "decision_summary": combined_decision_summary,
            "daily_stats_history": combined_daily_history,
            "confirmed_fill_performance": combined_fill_report,
            "fear_and_greed": fng,
            "bithumb_online": bithumb_data.get("online", False),
            "upbit_online": upbit_data.get("online", False),
            "bithumb_status": bt_status,
            "upbit_status": up_status,
            "active_positions_count": len(combined_positions),
            "market_intelligence": combined_mi,
            "market_intelligence_bithumb": bt_mi,
            "market_intelligence_upbit": up_mi,
            "external_macro_briefing": combined_ext_brief,
            "external_macro_briefing_bithumb": bt_ext_brief,
            "external_macro_briefing_upbit": up_ext_brief,
            "api_usage": {
                "bithumb": bithumb_data.get("api_usage", {}).get("exchange", {}),
                "upbit": upbit_data.get("api_usage", {}).get("exchange", {}),
                "gemini_bithumb": bithumb_data.get("api_usage", {}).get("gemini", {}),
                "gemini_upbit": upbit_data.get("api_usage", {}).get("gemini", {}),
                "groq_upbit": upbit_data.get("api_usage", {}).get("groq", {}),
                "groq": (
                    upbit_data.get("api_usage", {}).get("groq")
                    or bithumb_data.get("api_usage", {}).get("groq")
                    or {}
                ),
                # 기존 Gemini API 키는 유지하고 빗썸 Provider 계측만 표시 전용으로 추가한다.
                "ai_provider_bithumb": bithumb_data.get("api_usage", {}).get("ai_provider", {}),
                "gemini": {
                    "date": bithumb_data.get("api_usage", {}).get("gemini", {}).get("date") or upbit_data.get("api_usage", {}).get("gemini", {}).get("date", ""),
                    "api_calls": (
                        bithumb_data.get("api_usage", {}).get("gemini", {}).get("api_calls", 0) +
                        upbit_data.get("api_usage", {}).get("gemini", {}).get("api_calls", 0)
                    ),
                    "api_success": (
                        bithumb_data.get("api_usage", {}).get("gemini", {}).get("api_success", 0) +
                        upbit_data.get("api_usage", {}).get("gemini", {}).get("api_success", 0)
                    ),
                    "rate_limited": (
                        bithumb_data.get("api_usage", {}).get("gemini", {}).get("rate_limited", 0) +
                        upbit_data.get("api_usage", {}).get("gemini", {}).get("rate_limited", 0)
                    ),
                    "local_fallback": (
                        bithumb_data.get("api_usage", {}).get("gemini", {}).get("local_fallback", 0) +
                        upbit_data.get("api_usage", {}).get("gemini", {}).get("local_fallback", 0)
                    ),
                    "cache_hits": (
                        bithumb_data.get("api_usage", {}).get("gemini", {}).get("cache_hits", 0) +
                        upbit_data.get("api_usage", {}).get("gemini", {}).get("cache_hits", 0)
                    ),
                    "quota_limit": (
                        (int(bithumb_data.get("api_usage", {}).get("gemini", {}).get("quota_limit", 1000) or 1000) if "bithumb" in enabled else 0) +
                        (int(upbit_data.get("api_usage", {}).get("gemini", {}).get("quota_limit", 1000) or 1000) if "upbit" in enabled else 0)
                    ),
                    "quota_used_pct": round(
                        (
                            ((bithumb_data.get("api_usage", {}).get("gemini", {}).get("api_calls", 0) if "bithumb" in enabled else 0) +
                             (upbit_data.get("api_usage", {}).get("gemini", {}).get("api_calls", 0) if "upbit" in enabled else 0)) /
                            max(1, (
                                (int(bithumb_data.get("api_usage", {}).get("gemini", {}).get("quota_limit", 1000) or 1000) if "bithumb" in enabled else 0) +
                                (int(upbit_data.get("api_usage", {}).get("gemini", {}).get("quota_limit", 1000) or 1000) if "upbit" in enabled else 0)
                            )) * 100.0
                        ), 1
                    ),
                    "models": {
                        m: {
                            "calls": (
                                (bithumb_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("calls", 0) if "bithumb" in enabled else 0) +
                                (upbit_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("calls", 0) if "upbit" in enabled else 0)
                            ),
                            "quota_limit": (
                                (bithumb_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("quota_limit", 500) if "bithumb" in enabled else 0) +
                                (upbit_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("quota_limit", 500) if "upbit" in enabled else 0)
                            ),
                            "quota_used_pct": round(
                                (
                                    ((bithumb_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("calls", 0) if "bithumb" in enabled else 0) +
                                     (upbit_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("calls", 0) if "upbit" in enabled else 0)) /
                                    max(1, (
                                        (bithumb_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("quota_limit", 500) if "bithumb" in enabled else 0) +
                                        (upbit_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("quota_limit", 500) if "upbit" in enabled else 0)
                                    )) * 100.0
                                ), 1
                            ),
                            "success": (
                                (bithumb_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("success", 0) if "bithumb" in enabled else 0) +
                                (upbit_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("success", 0) if "upbit" in enabled else 0)
                            ),
                            "rate_limited": (
                                (bithumb_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("rate_limited", 0) if "bithumb" in enabled else 0) +
                                (upbit_data.get("api_usage", {}).get("gemini", {}).get("models", {}).get(m, {}).get("rate_limited", 0) if "upbit" in enabled else 0)
                            ),
                        }
                        for m in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
                    },
                    "reset_info": (
                        bithumb_data.get("api_usage", {}).get("gemini", {}).get("reset_info") or
                        upbit_data.get("api_usage", {}).get("gemini", {}).get("reset_info") or {}
                    ),
                    "contexts": _merge_gemini_report_contexts(
                        bithumb_data.get("api_usage", {}).get("gemini", {}),
                        upbit_data.get("api_usage", {}).get("gemini", {}),
                    ),
                },
                "local_llm": local_llm_status,
            },
        }

        return {
            "enabled_exchanges": enabled,
            "default_exchange": default_exchange,
            "combined": combined,
            "bithumb": bithumb_data,
            "upbit": upbit_data,
            "local_llm": local_llm_status,
            "market_intelligence": combined.get("market_intelligence", {}),
            "market_intelligence_bithumb": combined.get("market_intelligence_bithumb", {}),
            "market_intelligence_upbit": combined.get("market_intelligence_upbit", {}),
            "external_macro_briefing": combined.get("external_macro_briefing", {}),
            "external_macro_briefing_bithumb": combined.get("external_macro_briefing_bithumb", {}),
            "external_macro_briefing_upbit": combined.get("external_macro_briefing_upbit", {}),
            "timestamp": time.time(),
        }

    def forward_action(self, action: str, exchange_target: str = "all") -> dict[str, Any]:
        """지정된 활성 거래소로 허용된 제어 명령만 전달한다."""
        action_norm = str(action or "").strip().lower()
        if action_norm not in ALLOWED_REMOTE_ACTIONS:
            return {
                "success": False,
                "action": action_norm,
                "target": str(exchange_target or "").lower(),
                "results": {},
                "message": f"허용되지 않은 원격 제어 액션입니다: {action_norm}",
            }
        results = {}
        target = str(exchange_target or "all").lower()
        enabled = set(self.get_enabled_exchanges())

        if target in ("upbit", "all") and "upbit" in enabled:
            try:
                headers = {"Content-Type": "application/json"}
                if self.action_token:
                    headers["X-Dashboard-Action-Token"] = self.action_token
                res = self.http_session.post(f"{self.upbit_api_url}/api/action/{action_norm}", timeout=2.0, headers=headers)
                results["upbit"] = res.json() if res.status_code == 200 else {"success": False, "message": f"HTTP {res.status_code}"}
            except Exception as e:
                results["upbit"] = {"success": False, "message": f"업비트 연결 실패: {e}"}

        overall_ok = bool(results) and all(bool(r.get("success")) for r in results.values())
        return {
            "success": overall_ok,
            "action": action_norm,
            "target": target,
            "results": results,
            "message": f"[{action_norm.upper()}] 명령 전달 {'완료' if overall_ok else '실패'} ({target})",
        }

    def get_common_config(self) -> dict[str, Any]:
        """통합 공통 설정 조회 (영구 설정 + 활성 거래소 실시간 상태 병합)"""
        manager = CommonConfigManager()
        settings = manager.get_all_settings()

        # 활성 거래소 코어에서 인메모리 런타임 설정이 있다면 병합
        headers = {"X-Dashboard-Action-Token": self.action_token} if self.action_token else None
        enabled = set(self.get_enabled_exchanges())
        active_api_urls = [
            url for name, url in (("upbit", self.upbit_api_url),)
            if name in enabled
        ]
        for api_url in active_api_urls:
            try:
                res = self.http_session.get(f"{api_url}/api/config", timeout=1.5, headers=headers)
                if res.status_code == 200:
                    remote_data = res.json()
                    if isinstance(remote_data, dict) and "settings" in remote_data:
                        remote_settings = remote_data["settings"]
                        for k, v in remote_settings.items():
                            # 슬롯 수 및 그에 연동된 자동 합산/계산 필드는 로컬 .env 및 슬롯 무결성을 보호
                            if k in ("MAX_OPEN_POSITIONS", "MAX_POSITION_PCT"):
                                continue
                            if k in settings and isinstance(v, dict):
                                settings[k]["value"] = v.get("value", settings[k]["value"])
                                settings[k]["display_value"] = v.get("display_value", settings[k]["display_value"])
                        break
            except Exception:
                pass

        # 슬롯 3종이 응답에 온전히 포함되도록 보장
        for slot_key, default_val in [
            ("MAX_SCALP_POSITIONS", 3),
            ("MAX_SWING_POSITIONS", 1),
            ("MAX_NEW_LISTING_POSITIONS", 1),
        ]:
            if slot_key not in settings and slot_key in COMMON_CONFIG_SCHEMA:
                try:
                    env_val = int(float(os.getenv(slot_key, str(default_val))))
                except (ValueError, TypeError):
                    env_val = default_val
                field_def = COMMON_CONFIG_SCHEMA[slot_key]
                settings[slot_key] = {
                    "key": slot_key,
                    "name": field_def.label,
                    "label": field_def.label,
                    "category": "portfolio",
                    "type": "int",
                    "value": env_val,
                    "display_value": env_val,
                    "min": field_def.min_val,
                    "max": field_def.max_val,
                    "step": 1,
                    "unit": "개",
                    "description": field_def.description,
                    "default": field_def.default,
                }

        # 슬롯 3종 기반 MAX_OPEN_POSITIONS 및 MAX_POSITION_PCT 자동 계산 정합성 보장
        scalp = settings.get("MAX_SCALP_POSITIONS", {}).get("value", 3)
        swing = settings.get("MAX_SWING_POSITIONS", {}).get("value", 1)
        nl = settings.get("MAX_NEW_LISTING_POSITIONS", {}).get("value", 1)
        auto_total = max(1, int(scalp) + int(swing) + int(nl))
        auto_pct = round(min(0.50, max(0.15, 1.0 / auto_total + 0.05)), 2)

        if "MAX_OPEN_POSITIONS" in settings:
            settings["MAX_OPEN_POSITIONS"]["value"] = auto_total
            settings["MAX_OPEN_POSITIONS"]["display_value"] = auto_total

        if "MAX_POSITION_PCT" in settings:
            settings["MAX_POSITION_PCT"]["value"] = auto_pct
            settings["MAX_POSITION_PCT"]["display_value"] = round(auto_pct * 100.0, 1)

        return {
            "success": True,
            "settings": settings,
        }

    def update_common_config(
        self,
        payload: dict[str, Any],
        source: str = "manual",
        label: str = "",
    ) -> dict[str, Any]:
        """통합 공통 설정 검증, .env 영구 저장 및 활성 거래소 봇 핫 리로드 전파"""
        manager = CommonConfigManager()
        before_raw = manager.get_all_settings()
        before_values = {k: v.get("value") for k, v in before_raw.items() if isinstance(v, dict)}
        ok, normalized, errors = manager.update_settings(payload)
        if not ok:
            return {
                "success": False,
                "message": "설정 유효성 검증 실패",
                "errors": errors,
            }

        try:
            self._get_preset_store().record_change(before_values, normalized, source=source, label=label)
        except Exception as exc:
            logger.debug(f"설정 변경 이력 기록 스킵: {exc}")

        # 대시보드 프로세스 환경 변수 동기화
        for k, v in normalized.items():
            if isinstance(v, bool):
                os.environ[k] = "true" if v else "false"
            else:
                os.environ[k] = str(v)

        # 거래소 코어로 핫 리로드 전파 (활성화된 거래소만 대상)
        broadcast_results = {}
        headers = {"X-Dashboard-Action-Token": self.action_token} if self.action_token else None
        enabled = set(self.get_enabled_exchanges())

        for name, api_url in [("upbit", self.upbit_api_url)]:
            if name not in enabled:
                continue
            try:
                res = self.http_session.post(
                    f"{api_url}/api/config",
                    json=normalized,
                    timeout=2.5,
                    headers=headers,
                )
                if res.status_code == 200:
                    broadcast_results[name] = res.json()
                else:
                    broadcast_results[name] = {"success": False, "message": f"HTTP {res.status_code}"}
            except Exception as e:
                broadcast_results[name] = {"success": False, "message": f"연결 불가 (오프라인): {e}"}

        return {
            "success": True,
            "message": "공통 설정이 영구 저장되고 활성 봇에 즉시 반영되었습니다.",
            "applied": normalized,
            "broadcast": broadcast_results,
        }

    def get_cached_status(self) -> dict[str, Any]:
        """메모리에 캐시된 최신 통합 지표를 즉각 반환하며, 캐시가 비어있으면 즉시 조회"""
        with self._cache_lock:
            if self._cached_status:
                return self._cached_status

        # 콜드 스타트의 HTTP 요청과 배경 수집이 동시에 거래소 캐시를 갱신하지 않게 한다.
        with self._status_collection_lock:
            with self._cache_lock:
                if self._cached_status:
                    return self._cached_status
            return self._collect_and_publish_status()

    def _collect_and_publish_status(self) -> dict[str, Any]:
        """수집 잠금 안에서 완성 스냅샷만 공개한다."""
        data = self.get_aggregated_status()
        with self._cache_lock:
            self._cached_status = data
        return data

    def _poll_loop(self):
        """백그라운드에서 1.5초마다 거래소 상태를 폴링하여 캐시 유지"""
        while self._running:
            try:
                with self._status_collection_lock:
                    self._collect_and_publish_status()
            except Exception as e:
                logger.debug(f"대시보드 캐시 갱신 예외: {e}")
            time.sleep(1.5)

    def start(self, block: bool = False):
        """웹 대시보드 서버 가동"""
        handler_cls = self._create_handler()
        self._running = True

        for attempt in range(5):
            try:
                QuietThreadingHTTPServer.allow_reuse_address = True
                self.server = QuietThreadingHTTPServer((self.host, self.port), handler_cls)
                display_host = self.host if self.host not in ("0.0.0.0", "") else "localhost"
                logger.info(f"🌐 [업비트 퀀트 트레이딩 대시보드 가동] 접속 주소: http://{display_host}:{self.port}")
                logger.info(f"   • 업비트 내부 API 연동: {self.upbit_api_url}")

                # 백그라운드 캐시 폴링 워커 가동
                self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True, name="DashboardPoller")
                self._poll_thread.start()

                # 읽기 전용 외부 거시·김치 프리미엄 브리핑 백그라운드 업데이터 (거래소별 격리, 15분 주기)
                for ex_scope in self.get_enabled_exchanges():
                    try:
                        ExternalMacroBriefingService.get_instance(exchange_scope=ex_scope).start_periodic_updater(interval_sec=900.0)
                    except Exception as ext_exc:
                        logger.debug("외부 거시 브리핑 업데이터 시작 예외 (%s, 무시): %s", ex_scope, ext_exc)

                if block:
                    self.server.serve_forever()
                else:
                    self._thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="UnifiedDashboard")
                    self._thread.start()
                return
            except OSError as e:
                if attempt < 4:
                    time.sleep(1.0)
                else:
                    logger.error(f"통합 대시보드 포트 {self.port} 바인딩 실패: {e}")

    def stop(self):
        """서버 안전 종료"""
        self._running = False
        for ex_scope in ("upbit",):
            try:
                ExternalMacroBriefingService.get_instance(exchange_scope=ex_scope).stop_periodic_updater()
            except Exception:
                pass
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
                logger.info("🌐 [통합 웹 대시보드 서버 종료 완료]")
            except Exception as e:
                logger.debug(f"대시보드 종료 예외: {e}")

    def _create_handler(self):
        server_self = self

        class DashboardHandler(BaseHTTPRequestHandler):
            def log_message(self, format_str, *args):
                pass

            def _send_cors_headers(self, *, is_api: bool = True):
                allowed_origin = resolve_cors_origin(self.headers.get("Origin"))
                if allowed_origin:
                    self.send_header("Access-Control-Allow-Origin", allowed_origin)
                    self.send_header("Vary", "Origin")
                send_security_headers(self, is_api=is_api)

            def do_OPTIONS(self):
                self.close_connection = True
                try:
                    self.send_response(204)
                    self._send_cors_headers()
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Authorization, X-Dashboard-Action-Token")
                    self.send_header("Access-Control-Max-Age", "86400")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except Exception:
                    pass

            def do_GET(self):
                self.close_connection = True
                try:
                    parsed_url = urllib.parse.urlparse(self.path)
                    path = parsed_url.path

                    # 읽기(GET) API는 직접 로컬·원격 모두 토큰을 면제한다.
                    if path.startswith("/api/") and not server_self.is_read_authorized(
                        extract_auth_token(self.headers),
                        client_ip=self.client_address[0],
                        headers=self.headers,
                    ):
                        body = json.dumps({"success": False, "message": "대시보드 API 인증 토큰이 필요합니다."}, ensure_ascii=False).encode("utf-8")
                        self.send_response(401)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 1. API Status 반환 (즉각 캐시 응답)
                    if path == "/api/status":
                        data = {**server_self.get_cached_status(), "status_served_at": time.time()}
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2. WARNING 이상 운영 로그만 별도 조회한다.
                    if path == "/api/alerts":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        target = qs.get("exchange", ["combined"])[0]
                        level_filter = qs.get("level", ["ALL"])[0]
                        keyword = qs.get("keyword", [""])[0]
                        body = json.dumps(
                            server_self.get_alert_logs(target, level_filter=level_filter, keyword=keyword),
                            ensure_ascii=False,
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2-1. 공통 설정 조회 API
                    if path == "/api/config":
                        body = json.dumps(server_self.get_common_config(), ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/config/presets":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        ex = qs.get("exchange", [""])[0]
                        body = json.dumps(server_self.get_config_presets(exchange=ex), ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/config/history":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        ex = qs.get("exchange", [""])[0]
                        try:
                            limit = int(qs.get("limit", ["50"])[0])
                        except (TypeError, ValueError):
                            limit = 50
                        body = json.dumps(server_self.get_config_history(exchange=ex, limit=limit), ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2-5. 전략 진단 분석 API (진입 필터 병목 퍼널 & 장기 KPI)
                    if path == "/api/analytics/funnel":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        ex = qs.get("exchange", [""])[0]
                        try:
                            days = int(qs.get("days", ["14"])[0])
                        except (TypeError, ValueError):
                            days = 14
                        data = server_self.get_analytics_funnel(exchange=ex, days=days)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/analytics/kpi":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        ex = qs.get("exchange", [""])[0]
                        try:
                            days = int(qs.get("days", ["90"])[0])
                        except (TypeError, ValueError):
                            days = 90
                        data = server_self.get_analytics_kpi(exchange=ex, days=days)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/analytics/advisor":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        ex = qs.get("exchange", [""])[0]
                        try:
                            days = int(qs.get("days", ["14"])[0])
                        except (TypeError, ValueError):
                            days = 14
                        refresh_raw = str(qs.get("refresh", ["false"])[0]).strip().lower()
                        refresh = refresh_raw in {"1", "true", "yes", "on"}
                        data = server_self.get_analytics_advisor(exchange=ex, days=days, refresh=refresh)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/backtest/status":
                        qs = urllib.parse.parse_qs(parsed_url.query)
                        job_id = qs.get("job_id", [""])[0]
                        data = server_self.get_backtest_status(job_id)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200 if data.get("status") != "not_found" else 404)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2-2. 일일 퀀트 보고서 목록 조회 API
                    if path == "/api/reports":
                        data = server_self.get_daily_reports()
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2-3. 일일 퀀트 보고서 내용 조회 API
                    if path == "/api/report":
                        query_params = urllib.parse.parse_qs(parsed_url.query)
                        target = query_params.get("date", query_params.get("filename", [""]))[0]
                        data = server_self.get_daily_report_content(target)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200 if data.get("success") else 404)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2-3b. 통합형 외부 시장 환경 + 봇 대응 복기 보고서 목록/내용 조회 API
                    if path == "/api/market-context-reports":
                        data = server_self.get_market_context_reports()
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/market-context-report":
                        query_params = urllib.parse.parse_qs(parsed_url.query)
                        target = query_params.get("date", query_params.get("filename", [""]))[0]
                        data = server_self.get_market_context_report_content(target)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200 if data.get("success") else 404)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 2-4. 24h 종목 분석 보고서 목록 및 내용 조회 API
                    if path in ("/api/analysis-24h", "/api/analysis_24h", "/api/reports-24h"):
                        query_params = urllib.parse.parse_qs(parsed_url.query)
                        target = query_params.get("file", query_params.get("filename", query_params.get("symbol", query_params.get("target", [""]))))[0]
                        if target:
                            data = server_self.get_analysis_24h_content(target)
                            status_code = 200 if data.get("success") else 404
                        else:
                            all_param = query_params.get("all", ["false"])[0].lower() in ("true", "1")
                            data = server_self.get_analysis_24h_reports(only_latest=not all_param)
                            status_code = 200
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(status_code)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path in ("/api/analysis-24h/content", "/api/analysis_24h/content", "/api/report-24h"):
                        query_params = urllib.parse.parse_qs(parsed_url.query)
                        target = query_params.get("file", query_params.get("filename", query_params.get("symbol", query_params.get("target", [""]))))[0]
                        data = server_self.get_analysis_24h_content(target)
                        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        self.send_response(200 if data.get("success") else 404)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 3. 정적 SPA 파일 서빙
                    if server_self.static_dir:
                        rel_path = path.lstrip("/")
                        if not rel_path or rel_path == "index.html":
                            rel_target = "index.html"
                        elif rel_path in ("favicon.ico", "favicon.svg"):
                            rel_target = "favicon.svg"
                        else:
                            rel_target = rel_path

                        norm_target = resolve_safe_path(server_self.static_dir, rel_target)
                        if norm_target and os.path.isfile(norm_target):
                            mime_type, _ = mimetypes.guess_type(norm_target)
                            if not mime_type or norm_target.endswith(".svg"):
                                if norm_target.endswith(".js"):
                                    mime_type = "text/javascript"
                                elif norm_target.endswith(".css"):
                                    mime_type = "text/css"
                                elif norm_target.endswith(".html"):
                                    mime_type = "text/html"
                                elif norm_target.endswith(".svg"):
                                    mime_type = "image/svg+xml"
                                else:
                                    mime_type = "application/octet-stream"
                            if "text/" in mime_type or mime_type in ("application/javascript", "application/json"):
                                mime_type += "; charset=utf-8"

                            with open(norm_target, "rb") as f:
                                body = f.read()

                            self.send_response(200)
                            self.send_header("Content-Type", mime_type)
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return

                    # 3. 폴백: 통합 내장 HTML 렌더링
                    body = server_self._render_unified_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self._send_cors_headers()
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as e:
                    logger.debug(f"대시보드 GET 예외: {e}")

            def do_POST(self):
                self.close_connection = True
                try:
                    parsed_url = urllib.parse.urlparse(self.path)
                    path = parsed_url.path
                    query = urllib.parse.parse_qs(parsed_url.query)

                    # CSRF·DNS Rebinding·비JSON Simple Request 공통 차단
                    sec_ok, sec_code, sec_msg = validate_post_request_security(self.headers, server_self.host)
                    if not sec_ok:
                        body = json.dumps({"success": False, "message": sec_msg}, ensure_ascii=False).encode("utf-8")
                        self.send_response(sec_code)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/config/presets":
                        if not server_self.is_action_authorized(
                            extract_auth_token(self.headers),
                            client_ip=self.client_address[0],
                            headers=self.headers,
                        ):
                            body = json.dumps({"success": False, "message": "프리셋 변경 인증이 필요합니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(401)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return

                        ok_body, payload, body_err = read_json_body(self.rfile, self.headers)
                        if not ok_body:
                            body = json.dumps({"success": False, "message": "요청 본문이 너무 크거나 JSON 형식이 올바르지 않습니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(body_err)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        res = server_self.handle_config_preset_action(payload)
                        body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                        self.send_response(200 if res.get("success") else 400)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path == "/api/backtest/run":
                        if not server_self.is_action_authorized(
                            extract_auth_token(self.headers),
                            client_ip=self.client_address[0],
                            headers=self.headers,
                        ):
                            body = json.dumps({"success": False, "message": "백테스트 실행 인증이 필요합니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(401)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return

                        ok_body, payload, body_err = read_json_body(self.rfile, self.headers)
                        if not ok_body:
                            body = json.dumps({"success": False, "message": "요청 본문이 너무 크거나 JSON 형식이 올바르지 않습니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(body_err)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        res = server_self.start_backtest_comparison(payload)
                        status_code = 200 if res.get("success") else (409 if res.get("status") == "busy" else 400)
                        body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                        self.send_response(status_code)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if path.startswith("/api/action/"):
                        if not server_self.is_action_authorized(
                            extract_auth_token(self.headers),
                            client_ip=self.client_address[0],
                            headers=self.headers,
                        ):
                            body = json.dumps({"success": False, "message": "원격 제어 인증이 필요합니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(401)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        action_name = urllib.parse.unquote(path.split("/")[-1]).strip().lower()
                        if action_name not in ALLOWED_REMOTE_ACTIONS:
                            body = json.dumps({"success": False, "message": f"허용되지 않은 원격 제어 액션입니다: {action_name}"}, ensure_ascii=False).encode("utf-8")
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        exchange_target = query.get("exchange", ["all"])[0]

                        # Request body 지원 (크기·형식 검증 포함)
                        ok_body, json_body, body_err = read_json_body(self.rfile, self.headers)
                        if not ok_body:
                            body = json.dumps({"success": False, "message": "요청 본문이 너무 크거나 JSON 형식이 올바르지 않습니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(body_err)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        if "exchange" in json_body:
                            exchange_target = json_body["exchange"]

                        res = server_self.forward_action(action_name, exchange_target)
                        body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # 공통 설정 갱신 엔드포인트 (.env 저장 및 양 거래소 봇 핫 리로드)
                    if path == "/api/config":
                        if not server_self.is_action_authorized(
                            extract_auth_token(self.headers),
                            client_ip=self.client_address[0],
                            headers=self.headers,
                        ):
                            body = json.dumps({"success": False, "message": "원격 제어 인증이 필요합니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(401)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return

                        ok_body, payload, body_err = read_json_body(self.rfile, self.headers)
                        if not ok_body:
                            body = json.dumps({"success": False, "message": "요청 본문이 너무 크거나 JSON 형식이 올바르지 않습니다."}, ensure_ascii=False).encode("utf-8")
                            self.send_response(body_err)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self._send_cors_headers()
                            self.send_header("Content-Length", str(len(body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(body)
                            return

                        res = server_self.update_common_config(payload)
                        status_code = 200 if res.get("success") else 400
                        body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                        self.send_response(status_code)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self._send_cors_headers()
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    self.send_response(404)
                    self.end_headers()
                except Exception as e:
                    logger.debug(f"대시보드 POST 예외: {e}")

        return DashboardHandler

    def _render_unified_html(self) -> str:
        """정적 SPA(dashboard/) 디렉터리가 없을 때 사용하는 경량 폴백 안내 HTML"""
        return """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Upbit AI 퀀트 트레이딩 Pro</title>
    <link rel="icon" type="image/svg+xml" href="/favicon.svg">
    <style>
        body { background-color: #0b0e14; color: #e2e8f0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 32px 16px; }
        .wrap { max-width: 640px; margin: 0 auto; background: #151923; border: 1px solid #232a3b; border-radius: 14px; padding: 24px; }
        h1 { font-size: 1.25rem; margin: 0 0 8px; color: #f8fafc; }
        p { font-size: 0.9rem; color: #94a3b8; line-height: 1.6; margin: 0 0 16px; }
        .links { display: flex; flex-wrap: wrap; gap: 8px; }
        a { color: #93c5fd; text-decoration: none; font-size: 0.85rem; padding: 8px 12px; border: 1px solid #334155; border-radius: 8px; background: #0f172a; }
        a:hover { border-color: #60a5fa; }
    </style>
</head>
<body>
    <main class="wrap">
        <h1>AI 퀀트 트레이딩 Pro 대시보드 (경량 폴백)</h1>
        <p>정적 대시보드 파일(dashboard/index.html)을 찾을 수 없어 최소 안내 화면을 표시합니다. 백엔드 API는 정상 동작 중입니다.</p>
        <div class="links">
            <a href="/api/status">상태 JSON (/api/status)</a>
            <a href="/api/alerts">이상 로그 (/api/alerts)</a>
            <a href="/reports.html">일일 퀀트 리포트</a>
            <a href="/analysis_24h.html">24h 종목 분석</a>
        </div>
    </main>
</body>
</html>
"""


def main():
    load_dotenv(os.path.join(project_root, ".env"))

    parser = argparse.ArgumentParser(description="Upbit Quant Trading Dashboard Server")
    parser.add_argument("--host", type=str, default=os.getenv("DASHBOARD_HOST", "127.0.0.1"), help="대시보드 바인딩 호스트 IP (기본: 127.0.0.1, Tailscale 원격 접속 시 DASHBOARD_HOST 설정)")
    parser.add_argument("--port", type=int, default=int(os.getenv("DASHBOARD_PORT", "7979")), help="Dashboard Port (default: 7979)")
    parser.add_argument("--upbit-url", type=str, default=os.getenv("UPBIT_API_URL", "http://127.0.0.1:17980"), help="Upbit Internal API URL")
    args = parser.parse_args()

    pid_file = os.path.join(project_root, "data", ".dashboard.pid.json")
    os.makedirs(os.path.dirname(pid_file), exist_ok=True)
    try:
        with open(pid_file, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "exchange": "dashboard", "created_at": time.time()}, f)
    except Exception:
        pass

    display_host = args.host if args.host not in ("0.0.0.0", "") else "localhost"
    logger.info("======================================================")
    logger.info("  통합 퀀트 트레이딩 대시보드 게이트웨이 서버 가동")
    logger.info("  접속 URL: http://%s:%d", display_host, args.port)
    logger.info("======================================================")

    server = UnifiedDashboardServer(
        port=args.port,
        host=args.host,
        upbit_api_url=args.upbit_url,
    )
    server.start(block=False)

    def _handle_sigterm(signum, _frame):
        logger.info("👋 대시보드 서버 종료 시그널(%s)을 수신했습니다.", signum)
        server._running = False

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        while server._running:
            time.sleep(0.5)
    except KeyboardInterrupt:
        logger.info("👋 대시보드 서버 종료 신호를 수신했습니다.")
    finally:
        server.stop()
        if os.path.exists(pid_file):
            try:
                os.remove(pid_file)
            except OSError:
                pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            with open(os.path.join(project_root, "logs", "dashboard_crash.log"), "w", encoding="utf-8") as f:
                import traceback
                traceback.print_exc(file=f)
        except Exception:
            pass
