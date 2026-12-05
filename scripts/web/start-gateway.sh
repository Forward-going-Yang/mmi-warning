#!/usr/bin/env bash
# 开发机前端网关：后台启动 / 停止 / 状态
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT" || exit 1
PIDFILE="$ROOT/.deploy/gateway.pid"
LOG="$ROOT/.deploy/gateway.log"
mkdir -p "$ROOT/.deploy"

arg=""
if [ "$#" -ge 1 ]; then arg="$1"; fi

case "$arg" in
  --stop)
    if [ -f "$PIDFILE" ]; then kill "$(cat "$PIDFILE")" 2>/dev/null && echo "已停止"; rm -f "$PIDFILE"; else echo "未运行"; fi
    ;;
  --status)
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then echo "运行中 PID $(cat "$PIDFILE")"; ss -tln 2>/dev/null | grep -E ':851[123]'; else echo "未运行"; fi
    ;;
  "")
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then echo "已在运行 PID $(cat "$PIDFILE")"; exit 0; fi
    nohup node scripts/web/dev-gateway.mjs >>"$LOG" 2>&1 &
    echo $! > "$PIDFILE"
    sleep 1
    echo "已启动 PID $(cat "$PIDFILE")，日志 $LOG"
    ss -tln 2>/dev/null | grep -E ':851[123]'
    ;;
  *) echo "用法: $0 [--stop|--status]"; exit 1 ;;
esac
