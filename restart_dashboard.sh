#!/bin/bash
set -euo pipefail

# 호출한 위치와 무관하게 이 스크립트가 있는 프로젝트에서 실행한다.
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"
source "scripts/_common.sh"

resolve_project_python false

echo "[대시보드] 기존 서버를 종료합니다."
"$PYTHON_BIN" src/process_manager.py dashboard stop
sleep 1

echo "[대시보드] 통합 서버를 백그라운드로 실행합니다."
ensure_external_log_storage 30
# 기존 프로세스 관리 경로로 터미널과 분리해 시작하고 시작 실패 코드를 전달한다.
"$PYTHON_BIN" src/process_manager.py dashboard start --background
echo "[안내] 상태 확인: ./status_all.sh / 종료: venv/bin/python src/process_manager.py dashboard stop"
