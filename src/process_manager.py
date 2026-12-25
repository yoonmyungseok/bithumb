import argparse
import json
import os
import signal
import subprocess
import sys
import time

# UTF-8 출력 보장
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _project_root() -> str:
    """프로세스 상태 파일과 실행 스크립트가 공통으로 사용하는 프로젝트 루트를 반환한다."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_project_root(), ".env"))
except ImportError:
    pass


DEFAULT_ENABLED_EXCHANGES = ("upbit",)


def get_enabled_exchanges() -> list[str]:
    """ENABLED_EXCHANGES 환경변수를 파싱해 활성 거래소 목록을 반환한다 (미설정 시 양쪽 모두 활성)."""
    raw = str(os.getenv("ENABLED_EXCHANGES", "") or "").strip()
    if not raw:
        return list(DEFAULT_ENABLED_EXCHANGES)
    parsed: list[str] = []
    for token in raw.split(","):
        ex = token.strip().lower()
        if ex in DEFAULT_ENABLED_EXCHANGES and ex not in parsed:
            parsed.append(ex)
    return parsed if parsed else list(DEFAULT_ENABLED_EXCHANGES)


def _runtime_paths(exchange: str) -> tuple[str, str]:
    """거래소별 워치독 PID 파일과 봇 하트비트 파일 위치를 반환한다."""
    ex = exchange.lower()
    if ex == "upbit":
        subdir = "upbit"
    elif ex == "dashboard":
        subdir = ""
        runtime_dir = os.path.join(_project_root(), "data")
        return os.path.join(runtime_dir, ".dashboard.pid.json"), ""
    else:
        subdir = ""
    runtime_dir = os.path.join(_project_root(), "data", subdir)
    return os.path.join(runtime_dir, ".watchdog.pid.json"), os.path.join(runtime_dir, ".heartbeat")


def _console_pid_path(exchange: str) -> str:
    """거래소별 또는 대시보드의 콘솔 창(CMD/PowerShell) PID 파일 위치를 반환한다."""
    ex = exchange.lower()
    if ex == "upbit":
        subdir = "upbit"
    elif ex == "dashboard":
        return os.path.join(_project_root(), "data", ".dashboard.console.pid")
    else:
        subdir = ""
    return os.path.join(_project_root(), "data", subdir, ".console.pid")


def _get_my_ancestor_pids() -> set[int]:
    """현재 프로세스 및 모든 부모/조상 프로세스 PID 집합을 반환한다."""
    ancestors = set()
    try:
        import psutil
        curr = psutil.Process()
        while curr:
            ancestors.add(curr.pid)
            curr = curr.parent()
    except Exception:
        ancestors.add(os.getpid())
        ancestors.add(os.getppid())
    return ancestors


def _get_console_ancestor_pid() -> int:
    """조상 프로세스 중에서 실제 콘솔 창(cmd.exe 등)의 PID를 찾는다."""
    try:
        import psutil
        curr = psutil.Process()
        while curr:
            curr = curr.parent()
            if not curr:
                break
            name = (curr.name() or "").lower()
            if any(sh in name for sh in ("cmd.exe", "powershell.exe", "windowsterminal.exe")):
                return curr.pid
    except Exception:
        pass
    return os.getppid()


def _close_console_pid(pid: int | None, protected_pids: set[int] | None = None) -> bool:
    """주어진 콘솔 창 PID가 현재 프로세스나 조상 프로세스가 아닐 때 안전하게 종료한다."""
    if not pid or pid <= 0:
        return False
    if protected_pids is None:
        protected_pids = _get_my_ancestor_pids()
    if pid in protected_pids:
        return False

    success = False
    if sys.platform == "win32":
        try:
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                check=False,
                creationflags=0x08000000,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                success = True
        except Exception:
            pass
    try:
        import psutil
        if psutil.pid_exists(pid):
            p = psutil.Process(pid)
            p.kill()
            success = True
    except Exception:
        pass
    return success


def _find_and_kill_console_windows(bat_filename: str, script_patterns: list[str]) -> int:
    """해당 배치 파일 또는 스크립트를 실행했던 이전 콘솔 창(cmd.exe)을 찾아 모두 종료한다."""
    ancestors = _get_my_ancestor_pids()
    closed_pids: set[int] = set()

    try:
        import psutil
        for p in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                pid = p.info['pid']
                if pid in ancestors or pid in closed_pids:
                    continue
                cmdline = ' '.join(p.info['cmdline'] or []).lower()
                name = (p.info['name'] or '').lower()

                # 1. cmd.exe 프로세스 중 해당 배치 파일을 실행했던 창인 경우
                if 'cmd.exe' in name and bat_filename.lower() in cmdline:
                    if _close_console_pid(pid, ancestors):
                        closed_pids.add(pid)
                    continue

                # 2. 실행 중인 스크립트 프로세스를 발견한 경우, 그 부모/조상 cmd.exe 창까지 추적하여 종료
                if any(sp.lower() in cmdline for sp in script_patterns):
                    curr = p
                    while curr and curr.pid not in ancestors:
                        try:
                            parent = curr.parent()
                            if not parent or parent.pid in ancestors:
                                break
                            pname = (parent.name() or '').lower()
                            if 'cmd.exe' in pname:
                                if _close_console_pid(parent.pid, ancestors):
                                    closed_pids.add(parent.pid)
                                break
                            curr = parent
                        except Exception:
                            break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception:
        pass
    return len(closed_pids)


def record_console_action(exchange: str):
    """현재 배치 파일 창(조상 CMD)의 PID를 기록하여 다음 재시작 시 이전 창을 닫을 수 있게 한다."""
    console_pid = _get_console_ancestor_pid()
    pid_path = _console_pid_path(exchange)
    os.makedirs(os.path.dirname(pid_path), exist_ok=True)
    try:
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(console_pid))
    except Exception:
        pass


def _read_pid_file(path: str) -> int | None:
    """손상되었거나 과거 형식인 PID 파일도 안전하게 무시한다."""
    try:
        with open(path, "r", encoding="utf-8") as file:
            payload = json.load(file)
        pid = int(payload.get("pid", 0))
        return pid if pid > 0 else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _is_pid_alive(pid: int | None) -> bool:
    """PID 프로세스의 생존 여부를 안전하게 확인한다."""
    if not pid or pid <= 0:
        return False
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        pass
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _write_pid_file(path: str, pid: int, exchange: str) -> None:
    """백그라운드 워치독 PID를 원자적으로 보관해 다음 실행의 중복 기동을 막는다."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary_path = f"{path}.{os.getpid()}.tmp"
    payload = {"pid": pid, "exchange": exchange.lower(), "created_at": time.time()}
    with open(temporary_path, "w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary_path, path)


def find_bot_processes(exchange: str = "upbit") -> list[str]:
    """PID 파일, 워치독 소유자 파일, 하트비트로 관리되는 워치독 및 봇 PID를 반환한다."""
    ex = exchange.lower()
    if ex == "dashboard":
        pid_path, _ = _runtime_paths("dashboard")
        pid = _read_pid_file(pid_path)
        return [str(pid)] if _is_pid_alive(pid) else []

    pid_path, hb_path = _runtime_paths(exchange)
    owner_path = os.path.join(os.path.dirname(hb_path), ".watchdog.lock.owner.json")

    candidates = [pid_path, owner_path, hb_path]
    live_pids: list[str] = []
    for cand in candidates:
        pid = _read_pid_file(cand)
        if pid and _is_pid_alive(pid) and str(pid) not in live_pids:
            live_pids.append(str(pid))
    return live_pids


def _get_heartbeat_age(heartbeat_path: str) -> float | None:
    """정상적으로 읽힌 하트비트의 경과 시간을 반환하고 오류는 미확인 상태로 구분한다."""
    try:
        with open(heartbeat_path, "r", encoding="utf-8") as file:
            timestamp = float(json.load(file).get("timestamp", 0.0))
        return max(0.0, time.time() - timestamp) if timestamp > 0.0 else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def inspect_runtime_status(exchange: str, *, now: float | None = None) -> dict[str, object]:
    """상태 파일을 읽기만 하여 워치독 PID와 하트비트를 독립적으로 판정한다."""
    pid_file, heartbeat_file = _runtime_paths(exchange)
    owner_file = os.path.join(os.path.dirname(heartbeat_file), ".watchdog.lock.owner.json")
    watchdog_pid = _read_pid_file(pid_file)
    owner_pid = _read_pid_file(owner_file)
    heartbeat_age = _get_heartbeat_age(heartbeat_file)
    timestamp_now = time.time() if now is None else now
    # heartbeat_age는 실제 파일의 timestamp 기준이며, status는 어떤 파일도 삭제·보정하지 않는다.
    heartbeat_fresh = heartbeat_age is not None and heartbeat_age < 600.0
    return {
        "watchdog_pid": watchdog_pid,
        "watchdog_alive": _is_pid_alive(watchdog_pid),
        "owner_pid": owner_pid,
        "owner_alive": _is_pid_alive(owner_pid),
        "heartbeat_age": heartbeat_age,
        "heartbeat_fresh": heartbeat_fresh,
        "checked_at": timestamp_now,
        "pid_file_exists": os.path.exists(pid_file),
        "heartbeat_file_exists": os.path.exists(heartbeat_file),
    }


def status_action(exchange: str = "upbit"):
    ex = exchange.lower()
    if ex == "all":
        for active_ex in get_enabled_exchanges():
            status_action(active_ex)
        status_action("dashboard")
        return

    if ex == "dashboard":
        print("======================================================")
        print(" [통합 퀀트 트레이딩 대시보드 게이트웨이 서버 상태] ")
        print("======================================================")
        pids = find_bot_processes("dashboard")
        if pids:
            for pid in pids:
                print(f"🟢 [대시보드 서버 가동 중] PID: {pid}")
        else:
            print("⚪ [중지됨] 실행 중인 통합 대시보드 프로세스가 없습니다.")
        dashboard_host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
        display_host = dashboard_host if dashboard_host not in ("0.0.0.0", "") else "localhost"
        dashboard_port = int(os.getenv("DASHBOARD_PORT", "7979"))
        print(f"🌐 [통합 대시보드 접속 URL] http://{display_host}:{dashboard_port}")
        print()
        return

    ex_name = "업비트 (Upbit)" if ex == "upbit" else ex
    internal_port = 17980 if ex == "upbit" else 17979
    pid_file, hb_file = _runtime_paths(exchange)

    print("======================================================")
    print(f" [{ex_name} AI Pro Quant Trading Bot 실행 및 진단 상태] ")
    print("======================================================")

    runtime_status = inspect_runtime_status(exchange)
    if runtime_status["watchdog_alive"]:
        print(f"🟢 [{ex_name} 워치독 가동 확인] PID: {runtime_status['watchdog_pid']}")
    elif runtime_status["owner_alive"]:
        print(
            f"🟡 [{ex_name} 워치독 잠금 소유자만 확인] PID: {runtime_status['owner_pid']} "
            "(정식 PID 파일 부재로 봇 가동은 미확인)"
        )
    elif runtime_status["heartbeat_fresh"]:
        print(f"⚪ [{ex_name} 봇 가동 미확인] 신선한 하트비트만 있으며 실행 중인 PID가 없습니다.")
    else:
        print(f"⚪ [중지됨] PID 파일에서 실행 중인 {ex_name} 워치독을 확인하지 못했습니다.")

    # 하트비트 파일 진단
    if os.path.exists(hb_file):
        try:
            with open(hb_file, "r", encoding="utf-8") as f:
                hb_data = json.load(f)
            hb_age = time.time() - float(hb_data.get("timestamp", 0.0))
            hb_status = "🟢 신선 (정상)" if hb_age < 600 else f"🔴 지연 ({hb_age/60:.1f}분 전 갱신)"
            print(f"💓 [하트비트 상태] {hb_status} (최근 갱신: {hb_data.get('datetime', 'N/A')})")
        except Exception:
            print("💓 [하트비트 상태] 파일 읽기 실패")
    else:
        print("💓 [하트비트 상태] ⚠️ 하트비트 파일 없음")

    print(f"🔌 [내부 코어 API 포트] http://127.0.0.1:{internal_port}")
    print()


def _is_pid_matching_patterns(pid: int | None, expected_patterns: list[str] | tuple[str, ...] | None) -> bool:
    """POSIX 환경에서 PID 재사용으로 인한 타 프로세스 오사살을 막기 위해 커맨드라인을 대조한다."""
    if not pid or pid <= 0:
        return False
    if not expected_patterns or sys.platform == "win32":
        return True
    try:
        res = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return False
        cmdline = (res.stdout or "").strip()
        if not cmdline:
            return False
        return any(pat in cmdline for pat in expected_patterns)
    except Exception:
        return False


def _kill_pid(
    pid: int | str,
    timeout: float = 15.0,
    expected_patterns: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """PID 프로세스를 SIGTERM 우선(Graceful Shutdown)으로 종료하고, 미종료 시에만 SIGKILL로 정리한다."""
    try:
        pid_int = int(pid)
        if pid_int <= 0:
            return False
    except (ValueError, TypeError):
        return False

    if not _is_pid_alive(pid_int):
        return True

    if expected_patterns and not _is_pid_matching_patterns(pid_int, expected_patterns):
        print(f"⚠️ PID {pid_int}의 커맨드라인이 대상 서비스({expected_patterns})와 일치하지 않아 종료를 건너뜁니다.")
        return False

    grace_timeout = min(12.0, max(2.0, timeout * 0.8))

    # 1. psutil을 통한 자식 프로세스 포함 정상 종료(terminate -> wait -> kill)
    try:
        import psutil
        if psutil.pid_exists(pid_int):
            try:
                proc = psutil.Process(pid_int)
                children = proc.children(recursive=True)
                targets = [proc] + children
                for target in targets:
                    try:
                        target.terminate()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                _, alive = psutil.wait_procs(targets, timeout=grace_timeout)
                for target in alive:
                    try:
                        target.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                if alive:
                    psutil.wait_procs(alive, timeout=2.0)
                if not psutil.pid_exists(pid_int):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception:
        pass

    # 2. OS 시그널 기반 정상 종료(SIGTERM) -> 대기 -> 미종료 시 SIGKILL 에스컬레이션
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid_int)],
                check=False,
                creationflags=0x08000000,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    else:
        try:
            os.kill(pid_int, signal.SIGTERM)
        except (OSError, PermissionError):
            pass

        grace_deadline = time.time() + grace_timeout
        while time.time() < grace_deadline:
            if not _is_pid_alive(pid_int):
                return True
            time.sleep(0.25)

        if _is_pid_alive(pid_int):
            try:
                os.kill(pid_int, signal.SIGKILL)
            except (OSError, PermissionError):
                pass

    # 3. 프로세스가 실제로 OS 프로세스 테이블에서 소멸할 때까지 폴링 대기
    deadline = time.time() + max(2.0, timeout - grace_timeout)
    while time.time() < deadline:
        if not _is_pid_alive(pid_int):
            return True
        time.sleep(0.25)

    return not _is_pid_alive(pid_int)


def _kill_matching_script_processes(patterns: list[str], timeout: float = 8.0) -> list[int]:
    """스크립트명을 포함하는 프로세스를 찾아 일괄 강제 종료하고 소멸을 확인한다."""
    killed_pids: list[int] = []
    ancestors = _get_my_ancestor_pids()

    try:
        import psutil
        killed_procs: list[psutil.Process] = []
        for proc in psutil.process_iter(['pid', 'cmdline']):
            try:
                p_id = proc.info['pid']
                if p_id in ancestors:
                    continue
                cmdline = " ".join(proc.info['cmdline'] or [])
                if any(p in cmdline for p in patterns):
                    try:
                        parent = proc.parent()
                        if parent and parent.pid not in ancestors:
                            pname = (parent.name() or "").lower()
                            if any(shell in pname for shell in ("cmd", "powershell", "terminal", "conhost")):
                                _close_console_pid(parent.pid, ancestors)
                    except Exception:
                        pass
                    proc.kill()
                    killed_procs.append(proc)
                    killed_pids.append(p_id)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if killed_procs:
            try:
                psutil.wait_procs(killed_procs, timeout=min(3.0, timeout))
            except Exception:
                pass
    except Exception:
        pass

    if sys.platform != "win32":
        for pat in patterns:
            try:
                res = subprocess.run(
                    ["pgrep", "-f", pat],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        pid_str = line.strip()
                        if pid_str.isdigit():
                            pid_val = int(pid_str)
                            if pid_val not in ancestors and pid_val not in killed_pids:
                                if _kill_pid(pid_val, timeout=timeout):
                                    killed_pids.append(pid_val)
            except Exception:
                pass

    # 잔류 프로세스가 완전히 소멸될 때까지 폴링
    if killed_pids:
        deadline = time.time() + timeout
        while time.time() < deadline:
            still_alive = [pid for pid in killed_pids if _is_pid_alive(pid)]
            if not still_alive:
                break
            time.sleep(0.3)

    return killed_pids


def _get_exchange_db_path_for_process(exchange: str) -> str:
    """거래소별 SQLite DB 절대 경로를 반환한다."""
    ex = exchange.lower()
    project_dir = _project_root()
    if ex == "upbit":
        return os.path.join(project_dir, "data", "upbit", "trading.db")
    return os.path.join(project_dir, "data", "trading.db")


def _wait_for_db_unlocked(exchange: str, timeout: float = 12.0) -> bool:
    """이전 프로세스가 잡고 있던 SQLite DB 파일/WAL 잠금이 완전히 해제될 때까지 대기한다."""
    if exchange.lower() == "dashboard":
        return True

    db_path = _get_exchange_db_path_for_process(exchange)
    if not os.path.exists(db_path):
        return True

    import sqlite3
    start_time = time.time()
    deadline = start_time + timeout
    attempt = 0

    while time.time() < deadline:
        attempt += 1
        conn = None
        try:
            # check_same_thread=False, 짧은 타임아웃으로 잠금 획득 및 쿼리 실행 테스트
            conn = sqlite3.connect(db_path, timeout=1.0, check_same_thread=False)
            conn.execute("PRAGMA schema_version;")
            return True
        except (sqlite3.OperationalError, OSError):
            time.sleep(min(1.0, 0.25 * attempt))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return False


def stop_action(exchange: str = "upbit"):
    ex = exchange.lower()
    if ex == "all":
        stop_action("dashboard")
        for active_ex in get_enabled_exchanges():
            stop_action(active_ex)
        return

    if ex == "dashboard":
        print("======================================================")
        print(" [통합 퀀트 트레이딩 대시보드 서버 종료] ")
        print("======================================================\n")
        console_file = _console_pid_path("dashboard")
        if os.path.exists(console_file):
            try:
                with open(console_file, "r", encoding="utf-8") as f:
                    c_pid = int(f.read().strip())
                if _close_console_pid(c_pid):
                    print(f"🛑 [이전 콘솔 창 닫기 완료] PID: {c_pid}")
            except Exception:
                pass
            try:
                os.remove(console_file)
            except OSError:
                pass

        pid_file, _ = _runtime_paths("dashboard")
        pids = find_bot_processes("dashboard")
        stopped_count = 0
        if pids:
            for pid in pids:
                if _kill_pid(pid, expected_patterns=["dashboard_server.py"]):
                    print(f"🛑 [종료 완료] 대시보드 서버 PID: {pid}")
                    stopped_count += 1
                else:
                    print(f"⚠️ PID {pid} 종료 실패 또는 이미 종료됨")

        if os.path.exists(pid_file):
            try:
                os.remove(pid_file)
            except OSError:
                pass

        orphans = _kill_matching_script_processes(["dashboard_server.py"])
        for opid in orphans:
            if str(opid) not in pids:
                print(f"🛑 [백그라운드 잔여 대시보드 정리] PID: {opid}")
                stopped_count += 1

        closed_consoles = _find_and_kill_console_windows("restart_dashboard.bat", ["dashboard_server.py"])
        if closed_consoles > 0:
            print(f"🛑 [이전 대시보드 콘솔 창 닫기] 총 {closed_consoles}개 창 종료")
            stopped_count += closed_consoles
        if stopped_count > 0:
            print(f"\n✅ 통합 대시보드 서버(총 {stopped_count}개)를 완전히 종료했습니다.")
        else:
            print("ℹ️ 현재 실행 중인 대시보드 프로세스가 없습니다.")
        return

    ex_name = "업비트 (Upbit)" if ex == "upbit" else ex
    print("======================================================")
    print(f" [{ex_name} AI Pro Quant Trading Bot 종료] ")
    print("======================================================\n")

    console_file = _console_pid_path(exchange)
    if os.path.exists(console_file):
        try:
            with open(console_file, "r", encoding="utf-8") as f:
                c_pid = int(f.read().strip())
            if _close_console_pid(c_pid):
                print(f"🛑 [이전 {ex_name} 콘솔 창 닫기 완료] PID: {c_pid}")
        except Exception:
            pass
        try:
            os.remove(console_file)
        except OSError:
            pass

    script_patterns = ["watchdog_upbit.py", "main_upbit.py"] if ex == "upbit" else ["watchdog.py", "main.py"]
    pid_file, hb_file = _runtime_paths(exchange)
    pids = find_bot_processes(exchange)
    stopped_count = 0
    if pids:
        for pid in pids:
            if _kill_pid(pid, expected_patterns=script_patterns):
                print(f"🛑 [종료 완료] {ex_name} 봇 PID: {pid}")
                stopped_count += 1
            else:
                print(f"⚠️ PID {pid} 종료 실패 또는 이미 종료됨")
        try:
            os.remove(pid_file)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"⚠️ PID 파일 정리 실패: {exc}")

    # 고아 워치독 및 봇 잔여 프로세스 전수 소탕
    orphaned_pids = _kill_matching_script_processes(script_patterns)
    for opid in orphaned_pids:
        if str(opid) not in pids:
            print(f"🛑 [백그라운드 잔여 프로세스 강제 정리] {ex_name} PID: {opid}")
            stopped_count += 1

    bat_name = "restart_upbit.sh"
    closed_consoles = _find_and_kill_console_windows(bat_name, script_patterns)
    if closed_consoles > 0:
        print(f"🛑 [이전 {ex_name} 콘솔 창 닫기] 총 {closed_consoles}개 창 종료")
        stopped_count += closed_consoles

    # 하트비트 및 소유자 메타데이터 정리 (.watchdog.lock 파일 자체는 Unix flock inode 일관성을 위해 unlink하지 않는다)
    lock_file = os.path.join(os.path.dirname(hb_file), ".watchdog.lock")
    owner_file = f"{lock_file}.owner.json"
    for f in (hb_file, owner_file):
        if os.path.exists(f):
            try:
                os.remove(f)
            except OSError:
                pass

    if stopped_count > 0:
        print(f"\n✅ {ex_name} 워치독 및 봇 프로세스(총 {stopped_count}개)를 완전히 종료했습니다.")
    else:
        print(f"ℹ️ 현재 실행 중인 {ex_name} 봇 프로세스가 없습니다.")

    # 재시작 시 신규 봇이 disk I/O error 없이 바로 연결할 수 있도록 SQLite 파일 잠금 해제 확인
    if ex != "dashboard":
        print(f"⏳ [{ex_name}] 이전 프로세스의 SQLite 데이터베이스 잠금 해제 확인 중...")
        if _wait_for_db_unlocked(ex, timeout=12.0):
            print(f"🔓 [{ex_name}] SQLite 데이터베이스 잠금 정상 해제 확인 완료")
        else:
            print(f"⚠️ [{ex_name}] SQLite 데이터베이스 잠금 해제 지연 감지 (신규 기동 시 db_manager가 추가 대기합니다)")

    time.sleep(1)


def logs_action(exchange: str = "upbit"):
    ex_name = "업비트 (Upbit)" if exchange.lower() == "upbit" else exchange
    log_filename = "trading_upbit.log" if exchange.lower() == "upbit" else "trading.log"
    log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, log_filename)

    print("======================================================")
    print(f" [{ex_name} AI 봇 실시간 로그 모니터링] ")
    print(f" 파일: {log_file}")
    print(" (종료하려면 창을 닫거나 Ctrl+C 를 누르세요)")
    print("======================================================\n")

    while not os.path.exists(log_file):
        print(f"⏳ 로그 파일 생성 대기 중... ({log_file})")
        time.sleep(2)

    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            for line in lines[-50:]:
                print(line, end="")

            while True:
                line = f.readline()
                if line:
                    print(line, end="", flush=True)
                else:
                    time.sleep(0.5)
    except KeyboardInterrupt:
        print(f"\n👋 {ex_name} 로그 모니터링을 종료합니다.")

def _spawn_background_process(python_exe: str, script_path: str, cwd: str) -> int | None:
    """표준 입출력을 분리하고 Unix에서는 새 세션으로 백그라운드 서비스를 시작한다."""
    base_name = os.path.splitext(os.path.basename(script_path))[0]
    log_dir = os.path.join(cwd, "logs")
    os.makedirs(log_dir, exist_ok=True)
    spawn_log = os.path.join(log_dir, f"{base_name}_spawn.log")

    if sys.platform == "win32":
        flags = 0x08000000 | 0x00000200 | 0x00000008
    else:
        flags = 0

    try:
        # 자식이 상속한 로그 핸들은 유지하고 부모의 핸들은 시작 성공·실패 모두에서 닫는다.
        with open(spawn_log, "a", encoding="utf-8", errors="replace") as f_log:
            proc = subprocess.Popen(
                [python_exe, script_path],
                cwd=cwd,
                creationflags=flags,
                stdout=f_log,
                stderr=f_log,
                stdin=subprocess.DEVNULL,
                close_fds=(sys.platform != "win32"),
                # 터미널의 세션·프로세스 그룹에서 분리해 창 종료의 영향을 피한다.
                start_new_session=(sys.platform != "win32"),
            )
        return proc.pid
    except Exception as e:
        print(f"❌ 스폰 실패 ({script_path}): {e}")
        return None


def start_action(exchange: str = "upbit", background: bool = True) -> bool:
    """프로세스 안전 시작 (upbit | dashboard | all)"""
    ex = exchange.lower()
    if ex == "all":
        enabled = get_enabled_exchanges()
        labels = ["업비트" for _ in enabled]
        print("======================================================")
        print(f" [{' + '.join(labels)} + 통합 대시보드 일괄 가동 시작] ")
        print("======================================================\n")
        results: list[bool] = []
        for active_ex in enabled:
            results.append(start_action(active_ex, background=background))
            time.sleep(1.0)
        results.append(start_action("dashboard", background=background))
        return all(results)

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    python_exe = os.path.join(project_root, "venv", "Scripts", "python.exe")
    if not os.path.exists(python_exe):
        for candidate in [os.path.join("venv", "bin", "python3"), os.path.join("venv", "bin", "python")]:
            full_path = os.path.join(project_root, candidate)
            if os.path.exists(full_path):
                python_exe = full_path
                break
        else:
            python_exe = sys.executable

    if ex == "dashboard":
        print("======================================================")
        print(" [통합 퀀트 트레이딩 대시보드 서버 가동 시작] ")
        print("======================================================\n")
        pids = find_bot_processes("dashboard")
        if pids:
            print(f"ℹ️ 대시보드 서버가 이미 실행 중입니다 (PID: {', '.join(pids)}).")
            status_action("dashboard")
            return True

        pid_file, _ = _runtime_paths("dashboard")
        script_path = os.path.join(project_root, "src", "dashboard_server.py")
        if background:
            pid = _spawn_background_process(python_exe, script_path, project_root)
            if pid:
                _write_pid_file(pid_file, pid, "dashboard")
                print(f"🚀 통합 대시보드 서버를 백그라운드 프로세스로 가동했습니다. (PID: {pid})")
                time.sleep(1.0)
                status_action("dashboard")
                return True
            else:
                print("❌ 대시보드 스폰 실패")
                return False
        else:
            try:
                subprocess.run([python_exe, script_path], cwd=project_root)
            except KeyboardInterrupt:
                print("\n👋 대시보드 콘솔 실행을 종료합니다.")
            return True

    ex_name = "업비트 (Upbit)" if ex == "upbit" else ex
    print("======================================================")
    print(f" [{ex_name} AI Pro Quant Trading Bot 가동 시작] ")
    print("======================================================\n")

    pids = find_bot_processes(exchange)
    if pids:
        print(f"ℹ️ {ex_name} 워치독이 이미 실행 중입니다 (PID: {', '.join(pids)}). 중복 기동하지 않습니다.")
        status_action(exchange)
        return True

    pid_file, heartbeat_file = _runtime_paths(exchange)
    lock_file = os.path.join(os.path.dirname(heartbeat_file), ".watchdog.lock")
    owner_file = f"{lock_file}.owner.json"
    # .watchdog.lock은 unlink 시 서로 다른 inode로 중복 flock이 발생할 수 있으므로 제거하지 않는다.
    for f in (heartbeat_file, owner_file):
        if os.path.exists(f):
            try:
                os.remove(f)
            except OSError:
                pass

    if os.path.exists(pid_file):
        try:
            os.remove(pid_file)
        except OSError as exc:
            print(f"❌ 오래된 PID 파일 정리 실패: {exc}")
            return False

    script_name = "watchdog_upbit.py" if ex == "upbit" else "watchdog.py"
    script_path = os.path.join(project_root, "src", script_name)

    if background:
        watchdog_pid = _spawn_background_process(python_exe, script_path, project_root)
        if watchdog_pid:
            _write_pid_file(pid_file, watchdog_pid, exchange)
            print(f"🚀 {ex_name} 워치독 및 봇을 백그라운드 프로세스로 안전하게 가동했습니다. (PID: {watchdog_pid})")
        else:
            print(f"❌ {ex_name} 프로세스 스폰 실패")
            return False

        time.sleep(3.0)
        print()
        status_action(exchange)
        return True
    else:
        try:
            subprocess.run([python_exe, script_path], cwd=project_root)
        except KeyboardInterrupt:
            print(f"\n👋 {ex_name} 봇 콘솔 실행을 종료합니다.")
        return True


def main():
    parser = argparse.ArgumentParser(description="Trading Bot Process Manager")
    parser.add_argument("action_or_exchange", nargs="?", default="status", help="status | start | stop | logs | upbit | dashboard | all")
    parser.add_argument("action_sub", nargs="?", default="", help="status | start | stop | logs")
    parser.add_argument("--exchange", "-e", default="", help="upbit | dashboard | all")
    parser.add_argument("--background", "-b", action="store_true", default=True, help="Run in background (pythonw)")
    parser.add_argument("--foreground", "-f", action="store_true", help="Run in foreground console")

    args = parser.parse_args()

    first = (args.action_or_exchange or "").lower()
    second = (args.action_sub or "").lower()
    exchange = (args.exchange or "").lower()

    if first in ("upbit", "dashboard", "all"):
        exchange = first
        action = second if second else "status"
    else:
        action = first if first else "status"
        if not exchange:
            enabled = get_enabled_exchanges()
            exchange = enabled[0] if enabled else "upbit"

    is_bg = not args.foreground

    if action == "status":
        status_action(exchange)
    elif action in ("start", "run"):
        sys.exit(0 if start_action(exchange, background=is_bg) else 2)
    elif action == "stop":
        stop_action(exchange)
    elif action in ("logs", "log"):
        logs_action(exchange)
    elif action in ("record_console", "save_console", "save_window"):
        record_console_action(exchange)
    else:
        print(f"알 수 없는 액션: {action}")
        print("사용법:")
        print("  python src/process_manager.py [start|status|stop|logs]")
        print("  python src/process_manager.py [upbit|dashboard|all] [start|status|stop|logs]")


if __name__ == "__main__":
    main()
