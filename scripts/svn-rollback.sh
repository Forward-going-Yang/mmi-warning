#!/usr/bin/env bash
# 回档工具（git 是唯一真相源，SVN 为镜像）
#
# 用法：
#   bash scripts/svn-rollback.sh --list                  # 查看 git 提交与 SVN 版本对照
#   bash scripts/svn-rollback.sh --to-git <sha> --yes    # 回滚工作区到某提交（会先自动打备份 tag）
#   bash scripts/svn-rollback.sh --revert <sha> --yes    # 用 revert 生成反向提交，保留历史
#   bash scripts/svn-rollback.sh --to-svn <rev> --yes    # 仅恢复 SVN trunk 内容到某版本（不改 git）
#
# 建议：优先 --revert（保留历史，适合已推送/已部署的错误提交）
#       --to-git 用于本地彻底回退（会丢弃其后的提交，但会先打备份 tag）
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${WSCF_SVN_REPO:-$ROOT/.svn-repo}"
WC="${WSCF_SVN_WC:-$ROOT/.svn-wc}"
URL="file://$REPO"

MODE=""; TARGET=""; CONFIRM=0
while [ $# -gt 0 ]; do
  case "$1" in
    --list) MODE="list"; shift ;;
    --to-git) MODE="to-git"; TARGET="${2:-}"; shift 2 ;;
    --revert) MODE="revert"; TARGET="${2:-}"; shift 2 ;;
    --to-svn) MODE="to-svn"; TARGET="${2:-}"; shift 2 ;;
    --yes) CONFIRM=1; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

cd "$ROOT"

show_list() {
  echo "════ SVN 版本 ←→ git 提交 对照 ════"
  local n=0
  for rev in $(svn log -q "$URL" 2>/dev/null | grep -oE '^r[0-9]+' | tr -d 'r' | head -20); do
    local sha msg
    sha="$(svn propget --revprop -r "$rev" wscf:git-sha "$URL" 2>/dev/null || true)"
    msg="$(svn log -r "$rev" "$URL" 2>/dev/null | sed -n '4p' | cut -c1-60)"
    printf '  r%-4s  %-10s  %s\n' "$rev" "${sha:-（无）}" "$msg"
    n=$((n+1))
    [ "$n" -ge 15 ] && break
  done
  echo
  echo "════ 最近 git 提交 ════"
  git log --oneline -15
  echo
  echo "════ 里程碑 tag ════"
  git tag -l | tail -10 || echo "  （无）"
}

require_confirm() {
  if [ "$CONFIRM" -ne 1 ]; then
    echo "这是破坏性操作：$1" >&2
    echo "确认无误请追加 --yes 重试" >&2
    exit 3
  fi
}

backup_tag() {
  local tag="backup-$(date +%Y%m%d-%H%M%S)"
  git tag "$tag" 2>/dev/null && echo "已创建备份 tag: $tag（可用 git reset --hard $tag 恢复）"
}

sync_now() {
  echo "→ 同步到 SVN ..."
  bash scripts/sync-to-svn.sh 2>&1 | tail -3
}

case "$MODE" in
  list) show_list ;;
  to-git)
    require_confirm "git reset --hard $TARGET（丢弃其后的提交）"
    [ -n "$TARGET" ] || { echo '缺少提交号' >&2; exit 2; }
    echo "当前 HEAD: $(git rev-parse --short HEAD)"
    backup_tag
    git reset --hard "$TARGET" && echo "已回滚到 $TARGET" && sync_now
    ;;
  revert)
    require_confirm "git revert $TARGET（生成反向提交，保留历史）"
    [ -n "$TARGET" ] || { echo '缺少提交号' >&2; exit 2; }
    git revert --no-edit "$TARGET" && echo "已生成反向提交" && sync_now
    ;;
  to-svn)
    require_confirm "把 SVN trunk 内容恢复为 r$TARGET（不影响 git；下次 git 同步会覆盖）"
    [ -n "$TARGET" ] || { echo '缺少版本号' >&2; exit 2; }
    TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
    svn export -q --force "$URL/trunk@$TARGET" "$TMP" || { echo '导出失败' >&2; exit 1; }
    rsync -a --delete --exclude=.svn "$TMP/" "$WC/"
    svn add --force --no-ignore "$WC" >/dev/null 2>&1 || true
    svn status "$WC" | sed -n 's/^!\{1,\}[[:space:]]\{1,\}\(.*\)$/\1/p' | while IFS= read -r p; do
      [ -n "$p" ] && svn rm --force "$p" >/dev/null 2>&1 || true
    done
    svn commit "$WC" -m "回滚: trunk 内容恢复为 r$TARGET（仅 SVN，git 未变）" 2>&1 | tail -2
    echo "提示：git HEAD 仍是 $(git rev-parse --short HEAD)，下次 git 提交会重新覆盖 SVN。"
    ;;
  *) echo "用法见: bash scripts/svn-rollback.sh --help" >&2; exit 2 ;;
esac
