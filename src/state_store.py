"""Crash-safe JSON state persistence shared by stateful domain services."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)
_FILE_WRITE_LOCK = threading.RLock()


@contextlib.contextmanager
def _cross_process_file_lock(path: str):
    """POSIX 환경에서 크로스 프로세스 파일 락(fcntl.flock)으로 동시 쓰기 경합을 차단한다."""
    if sys.platform == "win32":
        yield
        return
    import fcntl

    lock_path = f"{path}.flock"
    directory = os.path.dirname(lock_path) or "."
    os.makedirs(directory, exist_ok=True)
    lock_file = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


def _atomic_replace_json(target_path: str, payload: Any, directory: str) -> None:
    """임시 파일에 기록 + fsync 후 os.replace로 원자 교체한다. 실패 시 비원자 덮어쓰기 없이 예외를 전파한다."""
    fd, temporary_path = tempfile.mkstemp(prefix="state_", suffix=".tmp", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                os.replace(temporary_path, target_path)
                return
            except (PermissionError, OSError) as exc:
                last_exc = exc
                if attempt < 4:
                    time.sleep(0.02 * (2 ** attempt))
        if last_exc is not None:
            raise last_exc
    finally:
        if os.path.exists(temporary_path):
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def write_json_atomically(path: str, payload: Any) -> None:
    """Write JSON and its recovery copy without exposing a partial main file."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    backup_path = f"{path}.bak"
    with _FILE_WRITE_LOCK:
        with _cross_process_file_lock(path):
            _atomic_replace_json(path, payload, directory)
            try:
                _atomic_replace_json(backup_path, payload, directory)
            except OSError as exc:
                logger.debug("Backup write failed for %s: %s", path, exc)


def load_json_with_backup_recovery(
    path: str,
    default: Any = None,
    *,
    allow_repair: bool = True,
) -> Any:
    """Load JSON, recovering from the adjacent backup when necessary.

    읽기 전용 프로세스(대시보드·리포터 등)는 반드시 allow_repair=False로 호출해
    라이브 상태 파일을 구형 .bak으로 역덮어쓰기(Split-Brain)하지 않도록 해야 한다.
    """
    backup_path = f"{path}.bak"
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError, OSError) as main_error:
        try:
            with open(backup_path, "r", encoding="utf-8") as backup:
                recovered = json.load(backup)
            if allow_repair:
                logger.warning("State recovery from backup for %s: %s", path, main_error)
                write_json_atomically(path, recovered)
            else:
                logger.warning("Read-only fallback to backup for %s (repair suppressed): %s", path, main_error)
            return recovered
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return default


def load_json_readonly(path: str, default: Any = None) -> Any:
    """디스크에 어떤 쓰기·복구도 수행하지 않는 순수 읽기 전용 JSON 로더."""
    return load_json_with_backup_recovery(path, default=default, allow_repair=False)
