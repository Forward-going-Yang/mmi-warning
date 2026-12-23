#!/usr/bin/env bash
# F-001 模型上线控制：最小化 NOPASSWD sudoers 安装/卸载（在目标机以 root 执行）。
#
# 目的：让 portal 以非交互方式执行 6 个模型启停脚本，且不把任何口令写进代码。
#   xb   (.142 判断机) : xb   -> m7b, m7b-down, mcpu, mcpu-down
#   node (.156 中心机) : wscf -> medge, medge-down
#
# 用法：
#   sudo bash modelctl_install_sudoers.sh xb              # 在 192.168.1.142 上执行
#   sudo bash modelctl_install_sudoers.sh node            # 在 192.168.1.156 上执行
#   bash modelctl_install_sudoers.sh xb --dry-run         # 只打印内容，不写文件（无需 root）
#   sudo bash modelctl_install_sudoers.sh xb --uninstall  # 卸载，恢复原行为
#
# 安全约束：
#   - 只放行 /usr/local/bin 下 6 个固定脚本；不给 shell、不给通配符；
#   - 写入前 visudo -c -f 校验、写入后再 visudo -c 整体复核，失败自动回滚；
#   - 已有文件先 cp -a 备份为 .bak-时间戳；内容相同则跳过（幂等）；
#   - 本脚本不含任何口令。
set -euo pipefail

TARGET_FILE="/etc/sudoers.d/wscf-model"
MODE="install"
DRY_RUN=0
TARGET=""

usage() {
  cat <<EOF
用法：
  sudo bash $0 xb|node [--uninstall] [--dry-run]

参数：
  xb           在判断机 192.168.1.142 安装（用户 xb，放行 m7b/mcpu 启停）
  node         在中心机 192.168.1.156 安装（用户 wscf，放行 medge 启停）
  --uninstall  卸载 /etc/sudoers.d/wscf-model 并提示回滚结果
  --dry-run    只打印将写入/执行的内容，不落盘（普通用户可用）
  -h, --help   显示本帮助

说明：
  - 目标文件固定为 /etc/sudoers.d/wscf-model，权限 0440、属主 root:root；
  - 安装后 6 个脚本可被 sudo -n 免密执行，F-001 的异步 job 才不会卡在 sudo -v；
  - 回滚 = 删除该文件（或用本脚本 --uninstall），普通用户重新需要 sudo 口令。
EOF
}

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    xb|node)
      [ -z "$TARGET" ] || die "只能指定一个目标（xb 或 node）"
      TARGET="$1"
      shift
      ;;
    --uninstall)
      MODE="uninstall"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知参数：$1（用 --help 查看用法）"
      ;;
  esac
done
[ -n "$TARGET" ] || { usage >&2; exit 2; }

if [ "$TARGET" = "xb" ]; then
  SUDOERS_USER="xb"
  HOST_HINT="判断机 xb（192.168.1.142）"
  EXPECTED_USER="xb"
  FIRST_BIN="/usr/local/bin/m7b"
  ALLOW_LIST="/usr/local/bin/m7b, /usr/local/bin/m7b-down, /usr/local/bin/mcpu, /usr/local/bin/mcpu-down"
else
  SUDOERS_USER="wscf"
  HOST_HINT="中心机 wscf-node（192.168.1.156）"
  EXPECTED_USER="wscf"
  FIRST_BIN="/usr/local/bin/medge"
  ALLOW_LIST="/usr/local/bin/medge, /usr/local/bin/medge-down"
fi
CONTENT="$SUDOERS_USER ALL=(root) NOPASSWD: $ALLOW_LIST"

HOST_USER_WARN=""
if ! id -u "$EXPECTED_USER" >/dev/null 2>&1; then
  HOST_USER_WARN="警告：本机没有用户 $EXPECTED_USER，请确认是在 $HOST_HINT 上执行"
fi

next_backup_path() {
  local base
  base="$TARGET_FILE.bak-$(date +%Y%m%d-%H%M%S)"
  if [ -e "$base" ]; then
    base="$base-$$"
  fi
  printf '%s' "$base"
}

if [ "$DRY_RUN" = 1 ]; then
  log "== DRY-RUN：不写任何文件 =="
  log "目标机  ：$HOST_HINT"
  log "目标文件：$TARGET_FILE（安装后权限 0440，root:root）"
  if [ -n "$HOST_USER_WARN" ]; then
    log "$HOST_USER_WARN"
  fi
  log ""
  if [ "$MODE" = "install" ]; then
    log "将写入内容："
    log "$CONTENT"
    log ""
    log "真实执行序列："
    log "  1) 写临时文件并用 visudo -c -f 校验语法"
    log "  2) 已存在则 cp -a 备份为 $(next_backup_path)"
    log "  3) install -m 0440 临时文件 $TARGET_FILE"
    log "  4) visudo -c 整体复核；失败自动恢复备份"
    log "  5) 已存在且内容一致时跳过（幂等）"
  else
    log "将执行卸载："
    log "  1) cp -a 备份 $TARGET_FILE 为 $(next_backup_path)"
    log "  2) rm -f $TARGET_FILE"
    log "  3) visudo -c 整体复核；失败自动恢复备份"
    log ""
    log "回滚影响：$SUDOERS_USER 重新需要 sudo 口令，F-001 启停会报 'sudo: a password is required'。"
  fi
  exit 0
fi

[ "$(id -u)" -eq 0 ] || die "需要 root 执行；可用 --dry-run 预览：bash $0 $TARGET --dry-run"

if [ "$MODE" = "uninstall" ]; then
  if [ ! -e "$TARGET_FILE" ]; then
    log "未找到 $TARGET_FILE，无需删除。"
    exit 0
  fi
  BACKUP="$(next_backup_path)"
  cp -a "$TARGET_FILE" "$BACKUP"
  log "已备份原文件：$BACKUP"
  rm -f "$TARGET_FILE"
  if visudo -c >/dev/null 2>&1; then
    log "已删除 $TARGET_FILE；sudoers 整体校验通过。"
    log "回滚提示：$SUDOERS_USER 的模型脚本提权已失效（重新需要口令）。"
    log "如需恢复：sudo install -m 0440 '$BACKUP' '$TARGET_FILE'"
    exit 0
  fi
  cp -a "$BACKUP" "$TARGET_FILE"
  die "删除后 visudo 校验失败，已恢复 $TARGET_FILE；请检查 $BACKUP"
fi

TMP_FILE="$(mktemp /tmp/wscf-model-sudoers.XXXXXX)"
cleanup() { rm -f "$TMP_FILE"; }
trap cleanup EXIT

if [ -e "$TARGET_FILE" ] && cmp -s <(printf '%s\n' "$CONTENT") "$TARGET_FILE"; then
  log "已存在且内容一致，跳过（幂等）：$TARGET_FILE"
  log "当前内容：$CONTENT"
  exit 0
fi

printf '%s\n' "$CONTENT" > "$TMP_FILE"
chmod 0440 "$TMP_FILE"
if ! VISUDO_OUT="$(visudo -c -f "$TMP_FILE" 2>&1)"; then
  die "visudo 语法校验失败，未安装：$VISUDO_OUT"
fi

BACKUP=""
if [ -e "$TARGET_FILE" ]; then
  BACKUP="$(next_backup_path)"
  cp -a "$TARGET_FILE" "$BACKUP"
  log "已备份原文件：$BACKUP"
fi

install -m 0440 -o root -g root "$TMP_FILE" "$TARGET_FILE"

if ! VISUDO_OUT="$(visudo -c 2>&1)"; then
  if [ -n "$BACKUP" ]; then
    cp -a "$BACKUP" "$TARGET_FILE"
    die "写入后 visudo 整体校验失败，已恢复备份：$VISUDO_OUT"
  fi
  rm -f "$TARGET_FILE"
  die "写入后 visudo 整体校验失败，已删除新文件：$VISUDO_OUT"
fi

log "已安装：$TARGET_FILE"
log "内容：$CONTENT"
log ""
log "验证（root）："
log "  sudo -l -U $SUDOERS_USER | grep -F /usr/local/bin/"
log "  sudo -u $SUDOERS_USER sudo -n -l $FIRST_BIN   # 能直接列出说明免密生效"
log ""
log "回滚：sudo bash $0 $TARGET --uninstall"
