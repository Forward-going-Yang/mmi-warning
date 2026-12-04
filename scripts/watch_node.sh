#!/usr/bin/env bash
# 实时查看感知节点（板子）的录音+转发情况（在边缘机运行）
# 用法：bash scripts/watch_node.sh [节点IP]   例：bash scripts/watch_node.sh 192.168.1.100
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
IP="${1:-192.168.1.100}"
LOG="logs/edge-ingest.log"

echo "==== 监听节点 $IP 的请求（Ctrl+C 退出）===="
echo "==== 每行 = 一次录音上传：bytes=音频大小，kws/aed=边缘识别命中数 ===="
echo
tail -n 5 -F "$LOG" 2>/dev/null | grep --line-buffered "ip=$IP" | while read -r line; do
  ts=$(echo "$line" | awk '{print $1, $2}')
  info=$(echo "$line" | sed 's/.*INGEST //')
  echo "[$ts] $info"
done