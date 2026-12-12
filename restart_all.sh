#!/bin/bash
set -euo pipefail
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"
source "scripts/_common.sh"

resolve_project_python false

echo "======================================================"
echo "   Restarting All Quant Bots and Dashboard Server..."
echo "======================================================"

echo "[1/2] Stopping all running bots and dashboard..."
"$PYTHON_BIN" src/process_manager.py all stop
sleep 2

echo "[2/2] Starting all bots and dashboard..."
ensure_external_log_storage 30
"$PYTHON_BIN" src/process_manager.py all start
EXIT_CODE=$?

echo ""
echo "======================================================"
echo "  Unified Dashboard: http://localhost:7979"
echo "  Check Status:      ./status_all.sh"
echo "  Stop All:          ./stop_all.sh"
echo "======================================================"
exit $EXIT_CODE
