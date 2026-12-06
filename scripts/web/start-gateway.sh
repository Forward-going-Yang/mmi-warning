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

PORTS_RE=':851[123]'
port_busy() { ss -tln 2>/dev/null | grep -qE "$PORTS_RE"; }

case "$arg" in
  --stop)
    stopped=0
    if [ -f "$PIDFILE" ]; then
      pid="$(cat "$PIDFILE")"
      if kill "$pid" 2>/dev/null; then stopped=1; fi
      rm -f "$PIDFILE"
    fi
    # pidfile 可能对不上（比如进程不是本脚本起的），按进程名兜底清理
    if pkill -f "scripts/web/dev-gateway.mjs" 2>/dev/null; then stopped=1; fi
    sleep 1
    if port_busy; then
      echo "⚠ 端口仍被占用（可能由其它会话启动），请手动结束：pgrep -af dev-gateway"; exit 1
    fi
    if [ "$stopped" = 1 ]; then echo "已停止"; else echo "未运行"; fi
    ;;
  --status)
    if port_busy; then
      echo -n "运行中（端口已监听）"
      if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then echo " PID $(cat "$PIDFILE")"; else echo "（PID 未知，非本脚本启动）"; fi
      ss -tln 2>/dev/null | grep -E "$PORTS_RE"
    else
      echo "未运行"
    fi
    ;;
  "")
    if port_busy; then echo "端口已被占用，网关可能已在运行："; ss -tln 2>/dev/null | grep -E "$PORTS_RE"; exit 1; fi
    nohup node scripts/web/dev-gateway.mjs >>"$LOG" 2>&1 &
    echo $! > "$PIDFILE"
    sleep 1.5
    if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "✗ 启动失败，见日志 $LOG"; tail -5 "$LOG"; exit 1
    fi
    echo "已启动 PID $(cat "$PIDFILE")，日志 $LOG"
    ss -tln 2>/dev/null | grep -E "$PORTS_RE"
    ;;
  *) echo "用法: $0 [--stop|--status]"; exit 1 ;;
esac
