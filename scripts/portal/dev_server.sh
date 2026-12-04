#!/usr/bin/env bash
# 本地联调：后台 9000 / 大屏 9001，直接托管已构建的 web dist（模拟生产）。
# 用法：bash scripts/portal/dev_server.sh [admin|screen|both]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MODE="${1:-both}"
PY="$ROOT/.venv-portal/bin/python"
DSN="${WSCF_PORTAL_DSN:-postgresql://wscf:wscf_dev_pw@127.0.0.1:5432/wscf_portal}"

start_admin() {
  WSCF_PORTAL_DEV=1 WSCF_PORTAL_DSN="$DSN" WSCF_PORTAL_MODE=admin \
  WSCF_PORTAL_WEB_DIST="$ROOT/web/apps/admin/dist" \
    "$PY" -m uvicorn app.portal.main:app --host 127.0.0.1 --port 9000
}
start_screen() {
  WSCF_PORTAL_DEV=1 WSCF_PORTAL_DSN="$DSN" WSCF_PORTAL_MODE=screen \
  WSCF_PORTAL_WEB_DIST="$ROOT/web/apps/screen/dist" \
    "$PY" -m uvicorn app.portal.main:app --host 127.0.0.1 --port 9001
}

cd "$ROOT"
case "$MODE" in
  admin)  start_admin ;;
  screen) start_screen ;;
  both)
    start_admin & ADMIN_PID=$!
    start_screen & SCREEN_PID=$!
    trap 'kill $ADMIN_PID $SCREEN_PID 2>/dev/null' EXIT INT TERM
    wait
    ;;
  *) echo "usage: $0 [admin|screen|both]" >&2; exit 2 ;;
esac
