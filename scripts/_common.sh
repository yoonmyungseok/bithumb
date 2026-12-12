#!/bin/bash
# 공통 프로젝트 루트 이동 및 Python 가상환경 탐색 헬퍼

resolve_project_python() {
    local allow_system="${1:-false}"
    if [ -f "venv/bin/python3" ]; then
        PYTHON_BIN="venv/bin/python3"
        return 0
    fi
    if [ -f "venv/bin/python" ]; then
        PYTHON_BIN="venv/bin/python"
        return 0
    fi
    if [ "$allow_system" = "true" ] && command -v python3 >/dev/null 2>&1; then
        PYTHON_BIN="python3"
        return 0
    fi
    echo "[ERROR] Virtual environment 'venv' not found!" >&2
    echo "Please create venv first: python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt" >&2
    return 1
}

is_pid_matching_cmd() {
    local pid="$1"
    local pattern="$2"
    [ -n "$pid" ] || return 1
    ps -p "$pid" >/dev/null 2>&1 || return 1
    local cmd
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    [[ "$cmd" == *"$pattern"* ]]
}

# 외장 볼륨(/Volumes/WD/upbit-logs) 심볼릭 링크 대상 디렉터리 마운트 대기·검증
ensure_external_log_storage() {
    local max_wait="${1:-30}"
    local dirs=("logs" "reports" "24h")
    local has_symlink=false
    local d

    for d in "${dirs[@]}"; do
        if [ -L "$d" ]; then
            has_symlink=true
            break
        fi
    done

    if [ "$has_symlink" = false ]; then
        return 0
    fi

    local elapsed=0
    while [ "$elapsed" -lt "$max_wait" ]; do
        local all_ready=true
        for d in "${dirs[@]}"; do
            if [ -L "$d" ] && [ ! -d "$d" ]; then
                all_ready=false
                break
            fi
        done
        if [ "$all_ready" = true ]; then
            return 0
        fi
        if [ "$elapsed" -eq 0 ]; then
            echo "[StorageGuard] 외장 볼륨(/Volumes/WD/upbit-logs) 마운트를 대기 중입니다 (최대 ${max_wait}초)..." >&2
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done

    echo "[ERROR] 외장 로그·리포트 저장소(/Volumes/WD/upbit-logs)에 접근할 수 없습니다." >&2
    for d in "${dirs[@]}"; do
        if [ -L "$d" ] && [ ! -d "$d" ]; then
            echo "  - 끊어진 심볼릭 링크: $d -> $(readlink "$d")" >&2
        fi
    done
    echo "외장 드라이브(/Volumes/WD) 연결 및 마운트 상태를 확인한 뒤 다시 실행하세요." >&2
    return 1
}
