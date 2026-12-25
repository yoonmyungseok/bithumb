"""대시보드 및 거래소 웹 서버 공용 보안·경로 검증·요청 파싱·캐시 유틸리티."""

from __future__ import annotations

import ipaddress
import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlparse

MAX_JSON_BODY_BYTES = 1_048_576  # 1MB 상한
ALLOWED_REMOTE_ACTIONS = frozenset({"panic", "pause", "pause_buy", "resume", "resume_buy"})


def is_local_bind_host(host: str | None) -> bool:
    """로컬 루프백 인터페이스 바인딩 여부를 반환한다."""
    normalized = str(host or "").strip().lower()
    return normalized in {"127.0.0.1", "localhost", "::1"}


def is_tailscale_ip(host: str | None) -> bool:
    """Tailscale CGNAT 대역(100.64.0.0/10) IP 여부를 반환한다."""
    try:
        addr = ipaddress.ip_address(str(host or "").strip())
        return addr in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return False


def extract_auth_token(headers: Any) -> str:
    """요청 헤더에서 대시보드 인증 토큰(X-Dashboard-Action-Token 또는 Bearer)을 추출한다."""
    if headers is None:
        return ""
    direct = str(headers.get("X-Dashboard-Action-Token", "") or "").strip()
    if direct:
        return direct
    auth = str(headers.get("Authorization", "") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def send_security_headers(handler: Any, *, is_api: bool = True) -> None:
    """클릭재킹·MIME 스니핑·캐시 노출을 막는 기본 보안 응답 헤더를 전송한다."""
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")
    if is_api:
        handler.send_header("Cache-Control", "no-store")


def validate_post_request_security(headers: Any, bind_host: str | None = None) -> tuple[bool, int, str]:
    """CSRF·DNS Rebinding·비JSON Simple Request를 차단하기 위해 POST 헤더를 검증한다."""
    if headers is None:
        return True, 200, "OK"

    # 1. Host 헤더 검증 (DNS Rebinding 방어)
    host_header = str(headers.get("Host", "") or "").strip()
    if host_header:
        parsed_host = urlparse(f"http://{host_header}")
        req_hostname = (parsed_host.hostname or "").lower()
        allowed_hosts = {"127.0.0.1", "localhost", "::1"}
        if bind_host and bind_host not in ("0.0.0.0", ""):
            allowed_hosts.add(str(bind_host).strip().lower())
        env_host = os.getenv("DASHBOARD_HOST", "").strip().lower()
        if env_host and env_host != "0.0.0.0":
            allowed_hosts.add(env_host)
        allowed_origins_raw = os.getenv("DASHBOARD_ALLOWED_ORIGINS", "").strip()
        if allowed_origins_raw:
            for item in allowed_origins_raw.split(","):
                h = (urlparse(item.strip()).hostname or "").lower()
                if h:
                    allowed_hosts.add(h)
        if req_hostname and req_hostname not in allowed_hosts:
            return False, 403, "허용되지 않은 Host 헤더입니다."

    # 2. Sec-Fetch-Site 교차 사이트 요청 차단
    sec_fetch_site = str(headers.get("Sec-Fetch-Site", "") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return False, 403, "교차 사이트(cross-site) POST 요청이 차단되었습니다."

    # 3. Origin 검증 (존재 시 허용 화이트리스트 필수 통과)
    origin_header = str(headers.get("Origin", "") or "").strip()
    if origin_header and resolve_cors_origin(origin_header) is None:
        return False, 403, "허용되지 않은 Origin의 POST 요청입니다."

    # 4. Content-Type 검증 (브라우저 Simple Request CSRF 차단)
    content_type = str(headers.get("Content-Type", "") or "").strip().lower()
    raw_len = str(headers.get("Content-Length", "0") or "0").strip()
    try:
        content_len = int(raw_len or "0")
    except ValueError:
        content_len = 0
    if (content_len > 0 or bool(content_type)) and not content_type.startswith("application/json"):
        return False, 415, "POST 요청은 Content-Type: application/json 이어야 합니다."

    return True, 200, "OK"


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


def list_dated_markdown_reports(
    reports_dir: str,
    filename_pattern: Any,
    title_prefix: str,
) -> dict[str, Any]:
    """지정된 디렉터리에서 날짜 기반 마크다운 보고서 목록을 최신순으로 반환한다."""
    if not os.path.isdir(reports_dir):
        return {"success": True, "reports": [], "total": 0}

    reports: list[dict[str, Any]] = []
    try:
        entries = os.listdir(reports_dir)
    except OSError:
        return {"success": False, "reports": [], "total": 0, "error": "보고서 디렉터리 접근 실패"}

    for entry in entries:
        match = filename_pattern.match(entry)
        if not match:
            continue
        raw_date = match.group(1)
        formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
        file_path = os.path.join(reports_dir, entry)
        try:
            stat = os.stat(file_path)
            reports.append({
                "filename": entry,
                "date": formatted_date,
                "raw_date": raw_date,
                "title": f"{title_prefix} ({formatted_date})",
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            })
        except OSError:
            continue

    reports.sort(key=lambda r: r["raw_date"], reverse=True)
    return {"success": True, "reports": reports, "total": len(reports)}


def read_dated_markdown_report(
    reports_dir: str,
    filename_pattern: Any,
    date_pattern: Any,
    filename_prefix: str,
    title_prefix: str,
    empty_message: str,
    target: str | None = None,
) -> dict[str, Any]:
    """지정된 날짜 또는 파일명의 마크다운 보고서 내용을 경로 검증 후 반환한다."""
    if not os.path.isdir(reports_dir):
        return {"success": False, "message": "보고서 디렉터리가 존재하지 않습니다."}

    target_file = None
    if not target or not str(target).strip():
        list_res = list_dated_markdown_reports(reports_dir, filename_pattern, title_prefix)
        reports = list_res.get("reports", [])
        if not reports:
            return {"success": False, "message": empty_message}
        target_file = reports[0]["filename"]
    else:
        cleaned = str(target).strip()
        if filename_pattern.match(cleaned):
            target_file = cleaned
        elif date_pattern.match(cleaned):
            raw_digits = cleaned.replace("-", "")
            target_file = f"{filename_prefix}{raw_digits}.md"
        else:
            return {"success": False, "message": "유효하지 않은 보고서 파일명 또는 날짜 형식입니다."}

    norm_target = resolve_safe_path(reports_dir, target_file)
    if not norm_target or not os.path.isfile(norm_target):
        return {"success": False, "message": f"보고서 파일을 찾을 수 없습니다: {target_file}"}

    try:
        with open(norm_target, "r", encoding="utf-8") as f:
            content = f.read()
        stat = os.stat(norm_target)
        match = filename_pattern.match(target_file)
        raw_date = match.group(1) if match else ""
        formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}" if len(raw_date) == 8 else ""
        return {
            "success": True,
            "filename": target_file,
            "date": formatted_date,
            "raw_date": raw_date,
            "title": f"{title_prefix} ({formatted_date})" if formatted_date else target_file,
            "content": content,
            "size": stat.st_size,
            "mtime": stat.st_mtime,
        }
    except Exception as e:
        return {"success": False, "message": f"보고서 파일을 읽는 중 오류가 발생했습니다: {e}"}
