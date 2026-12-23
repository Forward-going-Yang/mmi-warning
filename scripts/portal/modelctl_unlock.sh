#!/usr/bin/env bash
# F-001 模型上线控制：现场解锁/上锁（在中心机 .156 以 wscf 用户运行）。
#
# 解锁只是前端按钮的显隐开关（flag 文件），不改变后端权限：
#   /home/wscf/wscf/config/live_control.on  内容为 1 = 解锁；删除 = 上锁
# 页面每 2 秒轮询 GET /api/models/control/unlock，无需刷新页面。
#
# 用法：
#   bash modelctl_unlock.sh unlock           # 解锁：按钮 2 秒内出现
#   bash modelctl_unlock.sh lock             # 上锁：按钮 2 秒内消失
#   bash modelctl_unlock.sh status           # 查看标记文件状态
#   bash modelctl_unlock.sh --check          # 调接口校验 enabled（需 WSCF_TOKEN）
#   bash modelctl_unlock.sh unlock --check   # 执行动作后再校验
#
# 环境变量：
#   WSCF_MODEL_CTL_UNLOCK_FILE  覆盖标记文件（与后端同名 env；默认见上）
#   WSCF_ADMIN_URL              后台地址，默认 http://127.0.0.1:8501
#   WSCF_TOKEN                  登录 JWT；未设置时 --check 只打印获取方法
#
# 安全：本脚本不含任何口令；登录口令只在提示里以占位符出现。
set -euo pipefail

UNLOCK_FILE="${WSCF_MODEL_CTL_UNLOCK_FILE:-/home/wscf/wscf/config/live_control.on}"
ADMIN_URL="${WSCF_ADMIN_URL:-http://127.0.0.1:8501}"
ADMIN_URL="${ADMIN_URL%/}"
TOKEN="${WSCF_TOKEN:-}"
ACTION=""
CHECK=0

usage() {
  cat <<'EOF'
用法：
  bash modelctl_unlock.sh unlock|lock|status [--check]

动作：
  unlock   写标记文件（内容 1），页面按钮 2 秒内出现
  lock     删除标记文件，页面按钮 2 秒内消失
  status   只查看标记文件状态，不修改
  --check  额外调用 GET /api/models/control/unlock 校验 enabled

环境变量：
  WSCF_MODEL_CTL_UNLOCK_FILE  覆盖标记文件（默认 /home/wscf/wscf/config/live_control.on）
  WSCF_ADMIN_URL              后台地址（默认 http://127.0.0.1:8501）
  WSCF_TOKEN                  登录 JWT（--check 需要；不内置口令）
EOF
}

die() { printf '错误：%s\n' "$*" >&2; exit 2; }
log() { printf '%s\n' "$*"; }
warn() { printf '警告：%s\n' "$*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    unlock|lock|status)
      [ -z "$ACTION" ] || die "只能指定一个动作（unlock/lock/status）"
      ACTION="$1"
      shift
      ;;
    --check)
      CHECK=1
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

[ -n "$ACTION" ] || [ "$CHECK" = 1 ] || { usage >&2; exit 2; }

file_state() {
  local value
  if [ ! -f "$UNLOCK_FILE" ]; then
    printf 'locked'
    return 0
  fi
  value="$(tr -d '[:space:]' < "$UNLOCK_FILE" | tr '[:upper:]' '[:lower:]')"
  case "$value" in
    ''|0|false|off|no) printf 'locked' ;;
    *) printf 'unlocked' ;;
  esac
}

json_bool() {
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$1" "$2" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("unknown")
    raise SystemExit(0)
value = data.get(sys.argv[2]) if isinstance(data, dict) else None
print("true" if value else "false")
PY
  elif command -v jq >/dev/null 2>&1; then
    if jq -e --arg k "$2" '.[$k] == true' "$1" >/dev/null 2>&1; then
      printf 'true'
    else
      printf 'false'
    fi
  else
    printf 'unknown'
  fi
}

check_api() {
  if [ -z "$TOKEN" ]; then
    warn "未设置 WSCF_TOKEN，--check 跳过接口校验（本次只按文件状态判断）。"
    cat >&2 <<'EOF'

获取 token（在 .156 上执行；把占位符换成你的账号，口令不要写进脚本或仓库）：
  curl -sS -X POST http://127.0.0.1:8501/api/auth/login -H 'Content-Type: application/json' -d '{"police_id":"<你的警号>","password":"<你的密码>"}'
  # 从返回 JSON 取 token 字段后：
  export WSCF_TOKEN='<token>'
  bash modelctl_unlock.sh --check
EOF
    return 2
  fi
  local tmp code api_state local_state
  tmp="$(mktemp "${TMPDIR:-/tmp}/wscf-unlock-check.XXXXXX")"
  code="$(curl -sS --max-time 10 -o "$tmp" -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$ADMIN_URL/api/models/control/unlock" 2>/dev/null)" || {
    rm -f "$tmp"
    warn "请求 $ADMIN_URL/api/models/control/unlock 失败（网络错误或后台不可达）。"
    return 2
  }
  case "$code" in
    200) ;;
    401|403)
      rm -f "$tmp"
      warn "接口返回 HTTP $code：WSCF_TOKEN 无效或已过期，请重新登录获取。"
      return 2
      ;;
    404)
      rm -f "$tmp"
      warn "接口返回 404：portal 还没部署 F-001 后端（先运行 deploy_model_control.sh）。"
      return 2
      ;;
    *)
      warn "接口返回 HTTP $code：$(head -c 300 "$tmp" 2>/dev/null)"
      rm -f "$tmp"
      return 2
      ;;
  esac
  api_state="$(json_bool "$tmp" enabled)"
  rm -f "$tmp"
  local_state="$(file_state)"
  log "标记文件状态：$local_state（$UNLOCK_FILE）"
  log "接口 enabled ：$api_state（$ADMIN_URL/api/models/control/unlock）"
  case "$api_state" in
    true)
      if [ "$local_state" = "unlocked" ]; then
        log "校验通过：文件与接口一致（已解锁）。"
        return 0
      fi
      warn "不一致：文件为 locked，但接口返回 enabled=true。请检查 portal 的 WSCF_MODEL_CTL_UNLOCK_FILE 是否指向同一路径。"
      return 1
      ;;
    false)
      if [ "$local_state" = "locked" ]; then
        log "校验通过：文件与接口一致（已上锁）。"
        return 0
      fi
      warn "不一致：文件为 unlocked，但接口返回 enabled=false。请确认文件内容为 1/true/on。"
      return 1
      ;;
    *)
      warn "无法解析接口返回的 enabled 字段。"
      return 2
      ;;
  esac
}

if [ "$(id -u)" -eq 0 ]; then
  warn "当前以 root 运行；建议用 wscf 用户执行，避免标记文件属主变成 root。"
fi

case "$ACTION" in
  unlock)
    if [ -f "$UNLOCK_FILE" ] && [ "$(file_state)" = "unlocked" ]; then
      log "已处于解锁状态（$UNLOCK_FILE 内容为 1），无需重复写入。"
    else
      mkdir -p "$(dirname "$UNLOCK_FILE")" || die "无法创建目录：$(dirname "$UNLOCK_FILE")"
      printf '1\n' > "$UNLOCK_FILE" || die "写入失败：$UNLOCK_FILE（确认以 wscf 用户运行）"
      log "已解锁：写入 $UNLOCK_FILE"
    fi
    log ""
    log "后续动作（浏览器 2 秒内在 8501 模型页生效，无需刷新）："
    log "  1. 6 张卡片的「⚡上线 / 关闭」按钮出现；"
    log "  2. 点击前确认目标机 sudoers 已安装（modelctl_install_sudoers.sh），否则 job 会报 sudo 需要口令；"
    log "  3. 演示结束执行：bash $0 lock"
    ;;
  lock)
    if [ -e "$UNLOCK_FILE" ]; then
      rm -f "$UNLOCK_FILE"
      log "已上锁：删除 $UNLOCK_FILE"
    else
      log "本来就是上锁状态（$UNLOCK_FILE 不存在），无需处理。"
    fi
    log ""
    log "后续动作（浏览器 2 秒内生效）："
    log "  1. 页面按钮消失，模型状态照常显示；"
    log "  2. 已在运行的 job 会在后台继续跑完。"
    ;;
  status)
    log "解锁标记文件：$UNLOCK_FILE"
    if [ -f "$UNLOCK_FILE" ]; then
      log "状态：$(file_state)（存在，内容：$(tr -d '[:space:]' < "$UNLOCK_FILE")）"
      log "页面：按钮应可见（2 秒内生效）。"
    else
      log "状态：locked（文件不存在）"
      log "页面：按钮隐藏；执行 unlock 后出现。"
    fi
    log ""
    log "解锁：bash $0 unlock   上锁：bash $0 lock"
    ;;
  "")
    ;;
esac

if [ "$CHECK" = 1 ]; then
  log ""
  log "== 接口校验 =="
  CHECK_RC=0
  check_api || CHECK_RC=$?
  exit "$CHECK_RC"
fi
exit 0
