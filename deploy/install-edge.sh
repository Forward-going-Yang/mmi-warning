#!/usr/bin/env bash
# 边缘服务 systemd 安装脚本（需要 root，幂等）
# 安装两个互相独立的服务：
#   wscf-edge        常驻采集/回放 -> KWS/AED -> 事件上报（见 docs/edge-deployment.md）
#   wscf-edge-ingest 节点 --HTTP 音频--> 边缘（见 docs/api-contract.md §3.0）
# 用法：sudo bash deploy/install-edge.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE_SRC="$REPO_DIR/deploy/wscf-edge.service"
SERVICE_INGEST_SRC="$REPO_DIR/deploy/wscf-edge-ingest.service"
SERVICE_DST=/etc/systemd/system/wscf-edge.service
SERVICE_INGEST_DST=/etc/systemd/system/wscf-edge-ingest.service
ENV_DIR=/home/uw/.config/wscf

if [ "$(id -u)" -ne 0 ]; then
  echo "需要 root 运行：sudo bash $0" >&2
  exit 1
fi

echo "[1/6] 检查依赖文件"
for required in \
  "$REPO_DIR/edge.yaml" \
  "$REPO_DIR/edge/ingest_server.py" \
  "$SERVICE_SRC" \
  "$SERVICE_INGEST_SRC"; do
  [ -f "$required" ] || { echo "缺少 $required，请检查仓库完整性" >&2; exit 1; }
done
if [ ! -f "$REPO_DIR/edge.yaml" ]; then
  echo "缺少 $REPO_DIR/edge.yaml，请先从 edge.yaml.example 复制并修改" >&2
  exit 1
fi

echo "[2/6] 检查密钥文件 $ENV_DIR/edge.env"
if [ ! -f "$ENV_DIR/edge.env" ]; then
  echo "缺少 $ENV_DIR/edge.env（含 WSCF_CACHE_KEY）。生成方式：" >&2
  echo "  mkdir -p $ENV_DIR && python3 -c \"import secrets;print('WSCF_CACHE_KEY='+secrets.token_hex(32))\" > $ENV_DIR/edge.env && chmod 600 $ENV_DIR/edge.env" >&2
  exit 1
fi

echo "[3/6] 安装单元文件"
install -m 644 "$SERVICE_SRC" "$SERVICE_DST"
install -m 644 "$SERVICE_INGEST_SRC" "$SERVICE_INGEST_DST"
systemctl daemon-reload

echo "[4/6] 启用服务（已启用时保持幂等）"
systemctl enable wscf-edge
systemctl enable wscf-edge-ingest

echo "[5/6] 启动/重启服务"
systemctl restart wscf-edge
systemctl restart wscf-edge-ingest
sleep 5
systemctl --no-pager --lines=15 status wscf-edge || true
echo
systemctl --no-pager --lines=15 status wscf-edge-ingest || true

echo "[6/6] 健康检查（ingest 模型加载需要数秒，失败不阻断安装）"
if command -v curl >/dev/null 2>&1; then
  curl -fsS -m 5 http://127.0.0.1:8765/health || echo "警告：ingest /health 暂不可用，请查看 tail -f $REPO_DIR/logs/edge-ingest.log" >&2
  echo
fi

echo
echo "完成。查看日志：journalctl -u wscf-edge -f / journalctl -u wscf-edge-ingest -f"
echo "或：tail -f $REPO_DIR/logs/edge.log $REPO_DIR/logs/edge-ingest.log"
