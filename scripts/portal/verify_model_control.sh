#!/usr/bin/env bash
# F-001 模型上线控制：验收脚本。默认只读；--live 才真实启停。
#
# 默认只读流程：登录 -> GET /api/models/status 断言 groups 含 m7b/mcpu/medge
#              -> GET /api/models/control/unlock 打印 enabled -> 打印三组状态与 6 卡状态。
# --live <组>：打印醒目警告后，真实调用 up/down，轮询 job 直到结束，
#              输出 exit_code 与 output_tail 尾 10 行；失败返回非 0。
#
# 用法：
#   bash scripts/portal/verify_model_control.sh                 # 只读（本机 8501）
#   WSCF_ADMIN_URL=http://192.168.1.156:8501 bash scripts/portal/verify_model_control.sh
#   bash scripts/portal/verify_model_control.sh --live m7b      # 真机启停（按当前状态自动 up/down）
#   bash scripts/portal/verify_model_control.sh --live mcpu --action down
#
# 环境变量：
#   WSCF_ADMIN_URL  后台地址，默认 http://127.0.0.1:8501
#   POLICE_ID / PASSWORD  登录账号，默认沿用仓库 demo 900001/123456（生产请覆盖）
#   WSCF_TOKEN      已有 JWT（设置后跳过登录）
#   WSCF_VERIFY_TIMEOUT     job 轮询超时秒数，默认 240
#   WSCF_VERIFY_CONFIRM_SECONDS  --live 警告后等待秒数，默认 3（0=不等待）
set -euo pipefail

ADMIN_URL="${WSCF_ADMIN_URL:-http://127.0.0.1:8501}"
POLICE_ID="${POLICE_ID:-900001}"
PASSWORD="${PASSWORD:-123456}"
TOKEN="${WSCF_TOKEN:-}"
LIVE_GROUP=""
FORCE_ACTION="auto"
POLL_TIMEOUT="${WSCF_VERIFY_TIMEOUT:-240}"
CONFIRM_SECONDS="${WSCF_VERIFY_CONFIRM_SECONDS:-3}"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/wscf-modelctl-verify.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
REQ_BODY="$TMP_DIR/resp.json"
REQ_CODE=""

if [ -t 1 ]; then
  C_RED=$'\033[31m'
  C_GREEN=$'\033[32m'
  C_YELLOW=$'\033[33m'
  C_BOLD=$'\033[1m'
  C_RESET=$'\033[0m'
else
  C_RED=""
  C_GREEN=""
  C_YELLOW=""
  C_BOLD=""
  C_RESET=""
fi

usage() {
  cat <<'EOF'
用法：
  bash scripts/portal/verify_model_control.sh [--url URL] [--live m7b|mcpu|medge]
                                              [--action auto|up|down] [--timeout 秒]

参数：
  --url URL       后台地址（等价环境变量 WSCF_ADMIN_URL，默认 http://127.0.0.1:8501）
  --live GROUP    真实启停指定组（m7b|mcpu|medge）；默认只读，不改变任何状态
  --action        与 --live 搭配：auto（默认，online 则 down 否则 up）、up、down
  --timeout N     job 轮询超时秒数（默认 240）
  -h, --help      显示本帮助

只读验收内容：
  1) 登录；2) /api/models/status 断言 groups 含 m7b/mcpu/medge；
  3) /api/models/control/unlock 打印 enabled；4) 打印三组 state 与 6 卡状态。

真机启停（--live）会真实启动/停止模型服务，仅在已授权时执行。
EOF
}

die_usage() { usage >&2; exit 2; }
fail() { printf '%s[FAIL]%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }
log() { printf '%s\n' "$*"; }
ok() { printf '%s[ok]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --url)
      [ $# -ge 2 ] || die_usage
      ADMIN_URL="$2"
      shift 2
      ;;
    --url=*)
      ADMIN_URL="${1#*=}"
      shift
      ;;
    --live)
      [ $# -ge 2 ] || die_usage
      LIVE_GROUP="$2"
      shift 2
      ;;
    --live=*)
      LIVE_GROUP="${1#*=}"
      shift
      ;;
    --action)
      [ $# -ge 2 ] || die_usage
      FORCE_ACTION="$2"
      shift 2
      ;;
    --action=*)
      FORCE_ACTION="${1#*=}"
      shift
      ;;
    --timeout)
      [ $# -ge 2 ] || die_usage
      POLL_TIMEOUT="$2"
      shift 2
      ;;
    --timeout=*)
      POLL_TIMEOUT="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf '未知参数：%s\n' "$1" >&2
      die_usage
      ;;
  esac
done

case "$LIVE_GROUP" in
  ""|m7b|mcpu|medge) ;;
  *) die_usage ;;
esac
case "$FORCE_ACTION" in
  auto|up|down) ;;
  *) die_usage ;;
esac
case "$POLL_TIMEOUT" in
  ''|*[!0-9]*) fail "--timeout 必须是整数秒" ;;
esac
case "$CONFIRM_SECONDS" in
  ''|*[!0-9]*) CONFIRM_SECONDS=3 ;;
esac
ADMIN_URL="${ADMIN_URL%/}"

http_req() {
  local method="$1"
  local path="$2"
  local data="${3:-}"
  local auth="${4:-1}"
  local -a args=(-sS --max-time 25 -o "$REQ_BODY" -w '%{http_code}' -X "$method")
  if [ "$auth" = 1 ]; then
    args+=(-H "Authorization: Bearer $TOKEN")
  fi
  if [ -n "$data" ]; then
    args+=(-H 'Content-Type: application/json' --data-binary "$data")
  fi
  if ! REQ_CODE="$(curl "${args[@]}" "$ADMIN_URL$path" 2>"$TMP_DIR/curl.err")"; then
    fail "请求 $path 失败：$(cat "$TMP_DIR/curl.err" 2>/dev/null)"
  fi
}

json_field() {
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$1" "$2" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    raise SystemExit(0)
value = data.get(sys.argv[2]) if isinstance(data, dict) else None
if value is not None:
    print(value)
PY
  elif command -v jq >/dev/null 2>&1; then
    jq -r --arg k "$2" 'if .[$k] == null then empty else (.[$k] | tostring) end' "$1"
  fi
}

json_bool_field() {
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

json_group_state() {
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$1" "$2" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("__missing__")
    raise SystemExit(0)
for item in data.get("groups") or []:
    if isinstance(item, dict) and str(item.get("id")) == sys.argv[2]:
        print(item.get("state") or "unknown")
        raise SystemExit(0)
print("__missing__")
PY
  else
    printf 'unknown'
  fi
}

login() {
  if [ -n "$TOKEN" ]; then
    ok "使用现有 WSCF_TOKEN（跳过登录）"
    return 0
  fi
  local body
  body="$(printf '{"police_id":"%s","password":"%s"}' "$POLICE_ID" "$PASSWORD")"
  http_req POST /api/auth/login "$body" 0
  if [ "$REQ_CODE" != 200 ]; then
    fail "登录失败 HTTP $REQ_CODE：$(head -c 300 "$REQ_BODY")（检查 POLICE_ID/PASSWORD）"
  fi
  TOKEN="$(json_field "$REQ_BODY" token)"
  if [ -z "$TOKEN" ]; then
    fail "登录响应缺少 token"
  fi
  ok "登录成功：$POLICE_ID（密码不显示）"
}

readonly_status() {
  http_req GET "/api/models/status?force=1"
  if [ "$REQ_CODE" != 200 ]; then
    fail "GET /api/models/status HTTP $REQ_CODE：$(head -c 300 "$REQ_BODY")"
  fi
  cp "$REQ_BODY" "$TMP_DIR/status.json"
  if command -v python3 >/dev/null 2>&1; then
    if ! python3 - "$TMP_DIR/status.json" <<'PY'
import json
import sys

data = json.load(open(sys.argv[1], encoding="utf-8"))
models = data.get("models")
assert isinstance(models, list) and models, "models 缺失或不是数组"
groups = data.get("groups")
assert isinstance(groups, list) and groups, "groups 缺失（F-001 后端是否已部署并重启？）"
ids = {str(item.get("id")) for item in groups if isinstance(item, dict)}
missing = {"m7b", "mcpu", "medge"} - ids
assert not missing, "groups 缺少: " + ",".join(sorted(missing))
order = ["llm", "asr", "emotion", "vector", "kws", "aed"]
cards = {}
for item in models:
    if isinstance(item, dict):
        cards[str(item.get("code"))] = item
missing_cards = [code for code in order if code not in cards]
assert not missing_cards, "models 缺少卡片: " + ",".join(missing_cards)
print("groups:")
for item in groups:
    print("  %-6s %-8s cards=%-20s %s" % (
        item.get("id"), item.get("state"),
        ",".join(str(card) for card in (item.get("cards") or [])),
        item.get("detail") or ""))
print("cards:")
for index, code in enumerate(order, 1):
    item = cards[code]
    print("  %02d %-8s %-9s %s" % (index, code, item.get("status"), item.get("detail") or ""))
PY
    then
      fail "status 断言失败（见上方 AssertionError，检查后端 groups 是否就绪）"
    fi
  else
    grep -q '"groups"' "$TMP_DIR/status.json" || fail "响应缺少 groups"
    for group in m7b mcpu medge; do
      grep -q "\"$group\"" "$TMP_DIR/status.json" || fail "groups 缺少 $group"
    done
    log "（未安装 python3，仅做 grep 粗校验）"
  fi
  ok "GET /api/models/status：groups 含 m7b/mcpu/medge"
}

check_unlock() {
  http_req GET /api/models/control/unlock
  if [ "$REQ_CODE" != 200 ]; then
    fail "GET /api/models/control/unlock HTTP $REQ_CODE：$(head -c 300 "$REQ_BODY")"
  fi
  local enabled
  enabled="$(json_bool_field "$REQ_BODY" enabled)"
  ok "解锁状态：enabled=$enabled"
  if [ "$enabled" = false ]; then
    warn "当前未解锁：页面按钮隐藏；解锁用 bash scripts/portal/modelctl_unlock.sh unlock"
  fi
}

print_job_tail() {
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$1" <<'PY'
import json
import sys

data = json.load(open(sys.argv[1], encoding="utf-8"))
text = data.get("output_tail") or ""
lines = text.splitlines()
if not lines:
    print("    (输出为空)")
else:
    for line in lines[-10:]:
        print("    " + line)
PY
  else
    json_field "$1" output_tail | tail -n 10 | sed 's/^/    /'
  fi
}

run_live() {
  local group="$1"
  local action="$FORCE_ACTION"
  local state group_state exit_code started deadline last_state job_id

  printf '%s\n' "${C_RED}${C_BOLD}!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!${C_RESET}" >&2
  printf '%s\n' "${C_RED}${C_BOLD}!!! 真实操作：即将对生产模型执行启停 !!!${C_RESET}" >&2
  printf '%s\n' "  组=$group  地址=$ADMIN_URL" >&2
  printf '%s\n' "  会真实启动/停止 .142/.156 上的模型服务，可能影响演示与生产流量。" >&2
  printf '%s\n' "  仅在已授权且现场确认后执行；Ctrl-C 可取消。" >&2
  printf '%s\n' "${C_RED}${C_BOLD}!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!${C_RESET}" >&2
  if [ "$CONFIRM_SECONDS" -gt 0 ]; then
    printf '  %s 秒后开始（Ctrl-C 取消）\n' "$CONFIRM_SECONDS" >&2
    sleep "$CONFIRM_SECONDS"
  fi

  http_req GET "/api/models/status?force=1"
  if [ "$REQ_CODE" != 200 ]; then
    fail "预检 GET /api/models/status HTTP $REQ_CODE：$(head -c 300 "$REQ_BODY")"
  fi
  cp "$REQ_BODY" "$TMP_DIR/status-live.json"
  group_state="$(json_group_state "$TMP_DIR/status-live.json" "$group")"
  if [ "$group_state" = "__missing__" ]; then
    fail "组 $group 不在 groups 中（后端未部署 F-001？）"
  fi
  if [ "$action" = "auto" ]; then
    if [ "$group_state" = "online" ]; then
      action="down"
    else
      action="up"
    fi
  fi
  log "当前组状态：$group=$group_state，选择动作：$action"

  http_req POST "/api/models/control/groups/$group/$action"
  case "$REQ_CODE" in
    202) ;;
    401|403) fail "认证失败 HTTP $REQ_CODE：WSCF_TOKEN 可能过期" ;;
    409) fail "该组已有 job 在跑 HTTP 409：$(head -c 300 "$REQ_BODY")" ;;
    400) fail "请求被拒绝 HTTP 400：$(head -c 300 "$REQ_BODY")" ;;
    *) fail "启停请求 HTTP $REQ_CODE：$(head -c 300 "$REQ_BODY")" ;;
  esac
  job_id="$(json_field "$REQ_BODY" job_id)"
  if [ -z "$job_id" ]; then
    fail "202 响应缺少 job_id：$(head -c 300 "$REQ_BODY")"
  fi
  ok "已创建 job：$job_id（$group/$action）"

  started="$SECONDS"
  deadline=$((SECONDS + POLL_TIMEOUT))
  last_state=""
  while :; do
    http_req GET "/api/models/control/jobs/$job_id"
    if [ "$REQ_CODE" != 200 ]; then
      fail "GET job HTTP $REQ_CODE：$(head -c 300 "$REQ_BODY")"
    fi
    state="$(json_field "$REQ_BODY" state)"
    if [ "$state" != "$last_state" ]; then
      printf '  [%3ss] job state=%s\n' "$((SECONDS - started))" "$state"
      last_state="$state"
    fi
    if [ "$state" != "running" ]; then
      break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      fail "轮询超时 ${POLL_TIMEOUT}s（job 仍 running；可手工查 $ADMIN_URL/api/models/control/jobs/$job_id）"
    fi
    sleep 1
  done

  exit_code="$(json_field "$REQ_BODY" exit_code)"
  log "  exit_code：${exit_code:-null}"
  log "  output_tail（尾 10 行）："
  print_job_tail "$REQ_BODY"
  if [ "$state" != "succeeded" ] || [ "${exit_code:-}" != "0" ]; then
    fail "job 未成功：state=$state exit_code=${exit_code:-null}（见上方 output_tail）"
  fi
  ok "job 成功：$group/$action exit_code=0"

  http_req GET "/api/models/status?force=1"
  if [ "$REQ_CODE" = 200 ]; then
    cp "$REQ_BODY" "$TMP_DIR/status-after.json"
    group_state="$(json_group_state "$TMP_DIR/status-after.json" "$group")"
    log "真实探测组状态：$group=$group_state"
    case "$action" in
      up)
        if [ "$group_state" != "online" ]; then
          warn "job 成功但组状态为 $group_state（探测延迟或就绪判定不同，稍后刷新页面确认）。"
        fi
        ;;
      down)
        if [ "$group_state" != "offline" ]; then
          warn "job 成功但组状态为 $group_state（探测延迟，稍后刷新页面确认）。"
        fi
        ;;
    esac
  else
    warn "POST 后 GET /api/models/status HTTP $REQ_CODE，跳过组状态复核"
  fi
}

login
echo
log "== 只读检查（不改变任何状态）=="
readonly_status
check_unlock

if [ -n "$LIVE_GROUP" ]; then
  echo
  log "== 真实启停：$LIVE_GROUP =="
  run_live "$LIVE_GROUP"
fi

echo
ok "验证完成（地址：$ADMIN_URL）"
