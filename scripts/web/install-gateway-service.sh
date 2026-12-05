#!/usr/bin/env bash
# 把前端网关装成 systemd --user 服务（开机自启，无需每次手动起）
# 用法：bash scripts/web/install-gateway-service.sh
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
mkdir -p "$HOME/.config/systemd/user"
install -m 644 "$REPO/scripts/web/wscf-gateway.service" "$HOME/.config/systemd/user/wscf-gateway.service"
systemctl --user daemon-reload
systemctl --user enable --now wscf-gateway
# 允许未登录也启动 user 服务（需要系统允许 linger）
loginctl enable-linger "$USER" 2>/dev/null || true
sleep 1
systemctl --user --no-pager status wscf-gateway | head -8
echo "完成：http://$(hostname -I | awk '{print $1}'):8511 （admin） / :8512 （大屏）"
