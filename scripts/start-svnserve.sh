#!/usr/bin/env bash
# 立即启动 SVN 服务（不使用 systemd，前台脚本方式）
# 适用于：临时调试、systemd 不可用、或在交互式终端里手动启动
#
# 用法：
#   bash scripts/start-svnserve.sh           # 后台启动（daemon）
#   bash scripts/start-svnserve.sh --stop    # 停止
#   bash scripts/start-svnserve.sh --status  # 状态
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$ROOT/.svn-repo"
PORT="${WSCF_SVN_PORT:-3690}"
HOST="${WSCF_SVN_HOST:-192.168.1.177}"
PIDFILE="$REPO/svnserve.pid"

status() {
  if ss -tln 2>/dev/null | grep -q ":$PORT"; then
    echo "运行中：$HOST:$PORT（PID $(cat "$PIDFILE" 2>/dev/null || echo '?')）"
  else
    echo "未运行（端口 $PORT 未监听）"
  fi
}

stop() {
  if [ -f "$PIDFILE" ]; then
    kill "$(cat "$PIDFILE")" 2>/dev/null && echo "已停止 PID $(cat "$PIDFILE")" || echo "停止失败（进程可能已退出）"
    rm -f "$PIDFILE"
  else
    pkill -f "svnserve.*$REPO" 2>/dev/null && echo "已按进程名停止" || echo "没有运行中的 svnserve"
  fi
}

case "${1:-}" in
  --stop) stop ;;
  --status) status ;;
  "")
    if [ ! -d "$REPO" ]; then echo "仓库不存在: $REPO" >&2; exit 1; fi
    # 注意：不能加 -R（--read-only），否则所有提交都会被拒绝且报"认证失败"。
    svnserve -d -r "$REPO" --listen-host "$HOST" --listen-port "$PORT" \
      --log-file "$REPO/svnserve.log" --pid-file "$PIDFILE"
    sleep 1
    status
    echo "访问: svn://$HOST:$PORT/trunk"
    ;;
  *) echo "用法: $0 [--stop|--status]" >&2; exit 2 ;;
esac
