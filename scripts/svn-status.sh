#!/usr/bin/env bash
# SVN 服务状态与访问记录
# 用法：bash scripts/svn-status.sh [--log-lines N]
#
# 输出：服务状态 / 当前连接 / 访问过的客户端 IP 统计 / 最近会话 / 版本 / 仓库体积
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${WSCF_SVN_REPO:-$ROOT/.svn-repo}"
LOG="$REPO/svnserve.log"
PORT="${WSCF_SVN_PORT:-3690}"
LINES=500
while [ $# -gt 0 ]; do
  case "$1" in
    --log-lines) LINES="${2:-500}"; shift 2 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

echo "════ SVN 服务状态 ════"
if ss -tln 2>/dev/null | grep -q ":$PORT"; then
  echo "监听: $(ss -tln 2>/dev/null | grep ":$PORT" | awk '{print $4}' | head -1)  （端口 $PORT）"
  [ -f "$REPO/svnserve.pid" ] && echo "PID : $(cat "$REPO/svnserve.pid" 2>/dev/null)"
else
  echo "⚠ 未监听 $PORT（启动：svnserve -d -r \"$REPO\" --listen-port $PORT）"
fi
echo "仓库: $REPO"
echo "版本: r$(svnlook youngest "$REPO" 2>/dev/null || echo '?')   体积: $(du -sh "$REPO" 2>/dev/null | cut -f1)"

echo
echo "════ 当前活跃连接 ════"
ACTIVE="$(ss -tn state established "( sport = :$PORT )" 2>/dev/null | tail -n +2 | wc -l)"
if [ "$ACTIVE" -eq 0 ]; then
  echo "无（svn 的连接是短连接，checkout/update 完成后立即断开，属正常）"
else
  ss -tn state established "( sport = :$PORT )" 2>/dev/null
fi

echo
echo "════ 曾经连过的客户端（最近 $LINES 条日志）════"
if [ -f "$LOG" ]; then
  tail -n "$LINES" "$LOG" | awk '{print $3}' | grep -E '^[0-9]+\.' | sort | uniq -c | sort -rn | awk '{printf "  %-18s %s 次\n", $2, $1}'
  echo
  echo "  —— 最近 10 次会话 ——"
  tail -n "$LINES" "$LOG" | grep -E ' open |checkout-or-export| commit | ERR ' | tail -10 | awk '{printf "  %s  %-16s %s\n", $2, $3, $6}'
else
  echo "  日志不存在：$LOG"
fi

echo
echo "════ 最近提交 ════"
svn log -q "file://$REPO" -l 5 2>/dev/null | grep -E '^r[0-9]+' | head -5
