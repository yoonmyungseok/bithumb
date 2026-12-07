#!/bin/bash
set -euo pipefail
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"
source "scripts/_common.sh"

PID_FILE="data/.sheets_sync.pid"

if [ -f "$PID_FILE" ]; then
    PID="$(cat "$PID_FILE" 2>/dev/null || true)"
    if is_pid_matching_cmd "$PID" "src/sheets/sync_worker.py"; then
        echo "[SheetsSync] 워커(PID: $PID)를 안전하게 종료합니다..."
        kill -TERM "$PID" 2>/dev/null || true
        sleep 2
        if is_pid_matching_cmd "$PID" "src/sheets/sync_worker.py"; then
            kill -9 "$PID" 2>/dev/null || true
        fi
        rm -f "$PID_FILE"
        echo "[SheetsSync] 워커가 종료되었습니다."
    else
        echo "[SheetsSync] 유효한 워커 프로세스가 실행 중이지 않습니다."
        rm -f "$PID_FILE"
    fi
else
    PIDS="$(pgrep -f "src/sheets/sync_worker.py" || true)"
    if [ -n "$PIDS" ]; then
        echo "[SheetsSync] 실행 중인 워커(PID: $PIDS)를 종료합니다..."
        kill $PIDS 2>/dev/null || true
    else
        echo "[SheetsSync] 실행 중인 워커가 없습니다."
    fi
fi
