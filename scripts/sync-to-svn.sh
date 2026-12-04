#!/usr/bin/env bash
# Git -> SVN 单向镜像同步（git 是唯一真相源，SVN 只读）
#
# 用法：
#   bash scripts/sync-to-svn.sh              # 增量同步到 trunk
#   bash scripts/sync-to-svn.sh --init       # 首次同步（干净导入）
#   bash scripts/sync-to-svn.sh --tag v1.0   # 同步并打 SVN tag
#   bash scripts/sync-to-svn.sh --status     # 只看差异，不提交
#
# 前置：
#   sudo pacman -S --needed subversion
#   svnadmin create ~/svn/wscf
#   svn mkdir -m init file://$HOME/svn/wscf/trunk file://$HOME/svn/wscf/tags file://$HOME/svn/wscf/branches
#
# 排除项：.git/.deploy/dist/data/models/__pycache__ 等大文件与生成物
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# 默认放在仓库工作区内（开发机的 $HOME 处于只读沙箱，工作区可写且已 gitignore）
SVN_REPO="${WSCF_SVN_REPO:-$REPO_ROOT/.svn-repo}"
WC="${WSCF_SVN_WC:-$REPO_ROOT/.svn-wc}"
URL_PREFIX="file://$SVN_REPO"
LOG_DIR="$REPO_ROOT/.svn-repo"
LOG_FILE="$LOG_DIR/sync.log"

MODE="sync"
TAG=""
for arg in "$@"; do
  case "$arg" in
    --init) MODE="init" ;;
    --status) MODE="status" ;;
    --tag) MODE="tag" ;;
    --tag=*) MODE="tag"; TAG="${arg#--tag=}" ;;
    *) echo "未知参数: $arg" >&2; exit 2 ;;
  esac
done
if [ "$MODE" = "tag" ] && [ -z "$TAG" ]; then
  echo "--tag 需要标签名，例如 --tag=v0.3" >&2; exit 2
fi

mkdir -p "$LOG_DIR"
log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG_FILE"; }

if ! command -v svn >/dev/null 2>&1; then
  echo "未找到 svn 命令。请先安装：sudo pacman -S --needed subversion" >&2
  exit 1
fi
if [ ! -d "$SVN_REPO" ]; then
  echo "SVN 仓库不存在: $SVN_REPO（先执行 svnadmin create $SVN_REPO）" >&2
  exit 1
fi

GIT_SHA="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
GIT_MSG="$(git -C "$REPO_ROOT" log -1 --pretty=%B | head -1)"
log "开始同步 git $GIT_SHA -> SVN（模式 $MODE）"

# 首次：检出 trunk
if [ ! -d "$WC/.svn" ]; then
  log "检出 trunk 到 $WC"
  svn checkout "$URL_PREFIX/trunk" "$WC" >>"$LOG_FILE" 2>&1
fi

# 工作副本保持干净且与仓库同步：
# 之前的失败案例是 WC 停在 r1、仓库已 r88，提交删除 .review 时 E155011「目录已经过时」。
# 镜像同步下本地改动无意义，先 revert 再 update/cleanup，保证 svn status 的条目是最新的。
if [ -d "$WC/.svn" ]; then
  svn revert -R "$WC" >>"$LOG_FILE" 2>&1 || true
  if ! svn update --non-interactive --accept postpone "$WC" >>"$LOG_FILE" 2>&1; then
    log "警告：svn update 失败，尝试 cleanup 后继续"
    svn cleanup "$WC" >>"$LOG_FILE" 2>&1 || true
    svn update --non-interactive --accept postpone "$WC" >>"$LOG_FILE" 2>&1 || log "警告：svn update 仍失败，继续尝试"
  fi
  svn resolve --accept working -R "$WC" >>"$LOG_FILE" 2>&1 || true
fi

# 导出 git HEAD 到临时目录（不含 .git）
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
git -C "$REPO_ROOT" archive HEAD | tar -x -C "$TMP"

# 排除大文件/生成物
# 只保护 SVN 元数据；其余全部以 git archive 为准（rsync --delete 会把工作副本里
# 任何非 git 文件清掉，避免把 .review/.screenshot/node_modules 等垃圾 svn add 进来）
EXCLUDES=(
  '--exclude=.svn'
)

if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete "${EXCLUDES[@]}" --exclude='.svn' "$TMP/" "$WC/"
else
  # 无 rsync：用 tar 覆盖 + 手动清理已删除文件
  tar -C "$TMP" -cf - . | tar -C "$WC" -xf -
  ( cd "$TMP" && find . -type f | sed 's|^\./||' ) | sort > "$TMP/.new-files"
  ( cd "$WC" && find . -path ./.svn -prune -o -type f -print | sed 's|^\./||' ) | sort > "$TMP/.old-files"
  while IFS= read -r f; do
    [ -f "$TMP/$f" ] || rm -f "$WC/$f"
  done < <(comm -13 "$TMP/.new-files" "$TMP/.old-files" 2>/dev/null || true)
fi

# 同步版本控制状态
svn add --force --no-ignore --parents "$WC" >>"$LOG_FILE" 2>&1 || true
# 删除 SVN 里已不存在于 git 的文件/目录（rsync --delete 会让它们变成 missing 状态）
# 注意：svn status 对绝对 WC 路径会输出绝对路径，直接用它，不要再拼 WC 前缀
svn status "$WC" | sed -n 's/^!\{1,\}[[:space:]]\{1,\}\(.*\)$/\1/p' | while IFS= read -r path; do
  [ -n "$path" ] || continue
  case "$path" in
    "$WC"/*) target="$path" ;;
    *) target="$WC/$path" ;;
  esac
  svn rm --force "$target" >>"$LOG_FILE" 2>&1 || true
done

if [ "$MODE" = "status" ]; then
  echo "--- SVN 与 git 的差异 ---"
  svn status "$WC" | head -40
  exit 0
fi

# 无变更则跳过
CHANGES="$(svn status "$WC" | wc -l)"
if [ "$CHANGES" -eq 0 ]; then
  log "无变更，跳过提交"
else
  svn commit "$WC" -m "$GIT_MSG" >>"$LOG_FILE" 2>&1
  REV_NOW="$(svnlook youngest "$SVN_REPO" 2>/dev/null || echo '')"
  # 在版本属性里记录来源 git 提交，回档时可直接对照（需要 pre-revprop-change 钩子）
  if [ -n "$REV_NOW" ]; then
    svn propset --revprop -r "$REV_NOW" wscf:git-sha "$GIT_SHA" "file://$SVN_REPO" >>"$LOG_FILE" 2>&1 \
      || log "提示：未能写入 wscf:git-sha 版本属性（检查 hooks/pre-revprop-change）"
  fi
  log "已提交 SVN（$CHANGES 项变更，对应 git $GIT_SHA）"
fi

# 打 tag
if [ "$MODE" = "tag" ]; then
  REV="$(svn info --show-item revision "$WC")"
  svn copy -m "tag $TAG @ git $GIT_SHA" "$URL_PREFIX/trunk@$REV" "$URL_PREFIX/tags/$TAG" >>"$LOG_FILE" 2>&1
  log "已创建 SVN tag: tags/$TAG（r$REV）"
fi

log "同步完成：git $GIT_SHA -> SVN r$(svnlook youngest "$SVN_REPO" 2>/dev/null || echo '?')"