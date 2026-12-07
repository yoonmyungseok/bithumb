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
