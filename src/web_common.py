"""대시보드 및 거래소 웹 서버 공용 보안·경로 검증·요청 파싱·캐시 유틸리티."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlparse

MAX_JSON_BODY_BYTES = 1_048_576  # 1MB 상한


def resolve_safe_path(base_dir: str, relative_path: str) -> str | None:
    """base_dir 외부(형제 디렉터리 포함) 및 심볼릭 링크 탈출을 차단하고 안전 경로를 반환한다."""
    if not base_dir or not relative_path:
        return None
    cleaned = unquote(str(relative_path)).lstrip("/\\")
    if not cleaned or "\x00" in cleaned:
        return None
    real_base = os.path.realpath(os.path.abspath(base_dir))
    real_target = os.path.realpath(os.path.abspath(os.path.join(real_base, cleaned)))
    try:
        if os.path.commonpath([real_base, real_target]) != real_base:
            return None
    except ValueError:
        return None
    return real_target


def read_json_body(rfile: Any, headers: Any, max_bytes: int = MAX_JSON_BODY_BYTES) -> tuple[bool, dict[str, Any], int]:
    """Content-Length를 검증하고 최대 크기(1MB) 이내의 JSON 객체를 안전하게 파싱한다."""
    raw_len = headers.get("Content-Length", "0") if headers is not None else "0"
    try:
        content_len = int(str(raw_len).strip() or "0")
    except (ValueError, TypeError):
        return False, {}, 400
    if content_len < 0:
        return False, {}, 400
    if content_len > max_bytes:
        return False, {}, 413
    if content_len == 0:
        return True, {}, 200
    raw_bytes = rfile.read(content_len)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return False, {}, 400
    return True, (parsed if isinstance(parsed, dict) else {}), 200


def resolve_cors_origin(origin_header: str | None) -> str | None:
    """로컬호스트 및 DASHBOARD_ALLOWED_ORIGINS 환경변수 화이트리스트에 포함된 Origin만 허용한다."""
    if not origin_header:
        return None
    origin = str(origin_header).strip()
    if not origin:
        return None
    parsed = urlparse(origin)
    hostname = (parsed.hostname or "").lower()
    if hostname in {"127.0.0.1", "localhost", "::1"}:
        return origin
    allowed_raw = os.getenv("DASHBOARD_ALLOWED_ORIGINS", "").strip()
    if allowed_raw:
        allowed = {item.strip().rstrip("/") for item in allowed_raw.split(",") if item.strip()}
        if origin.rstrip("/") in allowed:
            return origin
    dash_host = os.getenv("DASHBOARD_HOST", "").strip().lower()
    if dash_host and hostname == dash_host:
        return origin
    return None


class TTLCache:
    """스레드 안전한 경량 TTL 캐시."""

    def __init__(self, ttl_sec: float = 60.0) -> None:
        self._ttl_sec = float(ttl_sec)
        self._lock = threading.Lock()
        self._expires_at = 0.0
        self._value: Any = None
        self._has_value = False

    def get_or_compute(self, compute_fn: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            if self._has_value and now < self._expires_at:
                return self._value
        val = compute_fn()
        with self._lock:
            self._value = val
            self._has_value = True
            self._expires_at = time.monotonic() + self._ttl_sec
        return val

    def invalidate(self) -> None:
        with self._lock:
            self._has_value = False
            self._expires_at = 0.0
