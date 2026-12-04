#!/usr/bin/env bash
# 安装 SVN 服务的 systemd 用户单元（开机自启，只读镜像）
#
# 用法：
#   bash scripts/install-svnserve.sh          # 安装并立即启动
#   bash scripts/install-svnserve.sh --remove # 卸载
#
# 说明：
# - 装到 ~/.config/systemd/user/，不需要 sudo
# - 通过 loginctl enable-linger 让服务在未登录时也运行
# - 若 enable-linger 失败（权限不足），服务仍可在登录会话中运行
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_SRC="$ROOT/deploy/wscf-svnserve.service"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_DST="$UNIT_DIR/wscf-svnserve.service"
REPO="$ROOT/.svn-repo"

if [ "${1:-}" = "--remove" ]; then
  systemctl --user disable --now wscf-svnserve.service 2>/dev/null || true
  rm -f "$UNIT_DST"
  systemctl --user daemon-reload 2>/dev/null || true
  echo "已卸载 wscf-svnserve.service"
  exit 0
fi

if [ ! -f "$UNIT_SRC" ]; then
  echo "找不到单元文件: $UNIT_SRC" >&2
  exit 1
fi
if [ ! -d "$REPO" ]; then
  echo "SVN 仓库不存在: $REPO（先运行 scripts/sync-to-svn.sh --init）" >&2
  exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "本机没有 systemctl，无法安装 user unit" >&2
  exit 1
fi

mkdir -p "$UNIT_DIR"
cp "$UNIT_SRC" "$UNIT_DST"
echo "已安装单元: $UNIT_DST"

systemctl --user daemon-reload
systemctl --user enable wscf-svnserve.service
systemctl --user restart wscf-svnserve.service
sleep 2

if systemctl --user is-active --quiet wscf-svnserve.service; then
  echo "服务已启动 ✅"
else
  echo "⚠ 服务未启动，查看日志：journalctl --user -u wscf-svnserve -n 30" >&2
  exit 1
fi

# 开机/未登录也运行
if loginctl enable-linger "$USER" 2>/dev/null; then
  echo "已启用 linger（未登录也可运行）✅"
else
  echo "⚠ linger 未启用（可能需要 sudo loginctl enable-linger $USER）；登录会话内仍可用"
fi

echo
echo "访问地址: svn://192.168.1.177:3690/trunk"
echo "查看状态: bash scripts/svn-status.sh"
echo "查看日志: journalctl --user -u wscf-svnserve -f"
