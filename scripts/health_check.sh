#!/usr/bin/env bash
# WSCF 全栈健康检查：网络 / 中心 / Portal(8501/8502) / 边缘 / 采集节点 / 端到端
#
# 用法（在开发机执行，依赖 ssh 到 xb/uw）：
#   bash scripts/health_check.sh                 # 全量检查
#   bash scripts/health_check.sh --no-ssh        # 只做 HTTP 检查（不需要 ssh）
#   bash scripts/health_check.sh --local         # 在中心机本机跑（不 ssh 自己）
#   bash scripts/health_check.sh --json          # 末尾额外输出 JSON 摘要
#   bash scripts/health_check.sh --e2e           # 额外注入一条无风险事件验证链路（会写 events 表）
#
# 退出码：0 全部通过（允许 WARN）；1 存在 FAIL
set -uo pipefail

CENTER="${WSCF_CENTER:-192.168.1.142}"          # 中心：7B + 判级 API
EDGE="${WSCF_EDGE:-192.168.1.156}"              # 边缘：识别 + 数据库 + 门户 + 4B
NODE="${WSCF_NODE:-192.168.1.100}"              # 采集节点
NEW_CENTER="${WSCF_NEW_CENTER:-192.168.1.147}"  # 新中心（麒麟，未接生产）
SSH_CENTER="${WSCF_SSH_CENTER:-xb@${CENTER}}"
SSH_EDGE="${WSCF_SSH_EDGE:-wscf@${EDGE}}"
SSH_NEW="${WSCF_SSH_NEW:-wscf_whpa@${NEW_CENTER}}"
API="http://${CENTER}:8080"
PORTAL_ADMIN="${WSCF_PORTAL_ADMIN:-http://${EDGE}:8501}"
PORTAL_SCREEN="${WSCF_PORTAL_SCREEN:-http://${EDGE}:8502}"
INGEST="http://${EDGE}:8765"
NODE_API="http://${NODE}"
POLICE_ID="${WSCF_POLICE_ID:-900001}"
PASSWORD="${WSCF_PASSWORD:-123456}"

NO_SSH=0
LOCAL=0
JSON=0
E2E=0
for arg in "$@"; do
  case "$arg" in
    --no-ssh) NO_SSH=1 ;;
    --local) LOCAL=1 ;;
    --json) JSON=1 ;;
    --e2e) E2E=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg" >&2; exit 2 ;;
  esac
done

# ===== SSH 访问：免密优先；否则用 ssh 自己提示密码（脚本不保存）=====
SSH_PASS="${WSCF_SSH_PASS:-}"
ASKPASS=""
SOCK_DIR=""
cleanup_ssh() {
  [ -n "$ASKPASS" ] && rm -f "$ASKPASS"
  [ -n "$SOCK_DIR" ] && rm -rf "$SOCK_DIR"
  unset WSCF_SSH_PASS SSH_PASS 2>/dev/null || true
}
trap cleanup_ssh EXIT INT TERM

if [ "$NO_SSH" -eq 0 ]; then
  if [ -n "$SSH_PASS" ]; then
    # 非交互：密码经环境变量传给临时 askpass（文件里只有变量引用，不含密码）
    ASKPASS="$(mktemp /tmp/wscf_askpass.XXXXXX)"
    chmod 700 "$ASKPASS"
    printf '#!/bin/sh\nprintf %%s\\n "$WSCF_SSH_PASS"\n' > "$ASKPASS"
    export WSCF_SSH_PASS="$SSH_PASS"
  else
    need_password=0
    if [ "$LOCAL" -eq 0 ]; then
      ssh -o BatchMode=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=no "$SSH_CENTER" true 2>/dev/null || need_password=1
    fi
    ssh -o BatchMode=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=no "$SSH_EDGE" true 2>/dev/null || need_password=1
    if [ "$need_password" -eq 1 ]; then
      if [ -t 0 ]; then
        SOCK_DIR="$(mktemp -d /tmp/wscf_ssh.XXXXXX)"
        printf '需要 SSH 密码：下面会分别提示中心机与边缘机（ssh 自己提示，脚本不保存密码）\n'
        if [ "$LOCAL" -eq 0 ]; then
          ssh -M -S "$SOCK_DIR/center" -o ControlPersist=600 -o ConnectTimeout=8 -o StrictHostKeyChecking=no "$SSH_CENTER" true || true
        fi
        ssh -M -S "$SOCK_DIR/edge" -o ControlPersist=600 -o ConnectTimeout=8 -o StrictHostKeyChecking=no "$SSH_EDGE" true || true
      else
        printf '[WARN] 无 ssh 免密且非交互终端，跳过 ssh 检查（可设 WSCF_SSH_PASS 环境变量）\n'
        NO_SSH=1
      fi
    fi
  fi
fi

PASS=0; WARN=0; FAIL=0; SKIP=0
ROWS=()
FAILED_NAMES=()

row() {
  local status="$1" name="$2" detail="${3:-}"
  case "$status" in
    PASS) PASS=$((PASS+1)) ;;
    WARN) WARN=$((WARN+1)) ;;
    FAIL) FAIL=$((FAIL+1)); FAILED_NAMES+=("$name") ;;
    SKIP) SKIP=$((SKIP+1)) ;;
  esac
  local color=""
  case "$status" in
    PASS) color="\033[32m" ;;
    WARN) color="\033[33m" ;;
    FAIL) color="\033[31m" ;;
    SKIP) color="\033[90m" ;;
  esac
  printf "  ${color}%-4s\033[0m %-28s %s\n" "$status" "$name" "$detail"
  ROWS+=("$status|$name|$detail")
}

have() { command -v "$1" >/dev/null 2>&1; }

json_get() {
  local payload="$1" key="$2"
  if have python3; then
    printf '%s' "$payload" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    print(""); raise SystemExit
for k in sys.argv[1].split("."):
    d = d.get(k) if isinstance(d, dict) else None
print("" if d is None else d)' "$key" 2>/dev/null
  else
    printf '%s' "$payload" | grep -o "\"$key\"[[:space:]]*:[[:space:]]*\"?[^,\"}]*" | head -1 | sed 's/.*:[[:space:]]*"\?//'
  fi
}

json_len() {
  local payload="$1" key="$2"
  if have python3; then
    printf '%s' "$payload" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    d = {}
v = d.get(sys.argv[1]) if isinstance(d, dict) else None
print(len(v) if isinstance(v, (list, dict)) else 0)' "$key" 2>/dev/null
  else
    echo 0
  fi
}
http_code() { local c; c="$(curl -s -o /dev/null -m "${2:-5}" -w '%{http_code}' "$1" 2>/dev/null)"; printf '%s' "${c:-000}"; }
http_body() { curl -s -m "${2:-5}" "$1" 2>/dev/null || true; }
ssh_run() {
  local target="$1" cmd="$2" sock=""
  case "$target" in
    "$SSH_CENTER") sock="$SOCK_DIR/center" ;;
    "$SSH_EDGE") sock="$SOCK_DIR/edge" ;;
  esac
  if [ -n "$sock" ] && [ -S "$sock" ]; then
    # 复用交互式登录建立的 ControlMaster 连接（密码只输入一次）
    ssh -S "$sock" -o ConnectTimeout=5 "$target" "$cmd" 2>/dev/null
  elif [ -n "$ASKPASS" ]; then
    SSH_ASKPASS="$ASKPASS" SSH_ASKPASS_REQUIRE=force DISPLAY=:0 setsid -w \
      ssh -o PreferredAuthentications=password -o PubkeyAuthentication=no \
          -o NumberOfPasswordPrompts=1 -o ConnectTimeout=5 \
          -o StrictHostKeyChecking=no "$target" "$cmd" 2>/dev/null
  else
    ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no "$target" "$cmd" 2>/dev/null
  fi
}
# --local：在中心机本机直接执行，不再 ssh 自己
on_center() { if [ "$LOCAL" -eq 1 ]; then bash -c "$1"; else ssh_run "$SSH_CENTER" "$1"; fi; }
section() { printf '\n══ %s ══\n' "$*"; }

section "网络连接"
for item in "中心机 ${CENTER}" "边缘 ${EDGE}" "采集节点 ${NODE}"; do
  name="${item%% *}"; host="${item##* }"
  if ! have ping; then row SKIP "ping ${name}" "本机没有 ping"; continue; fi
  if ping -c 1 -W 1 "$host" >/dev/null 2>&1; then row PASS "ping ${name}" "$host"
  else row FAIL "ping ${name}" "$host 不通"; fi
done

if [ "$NO_SSH" -eq 0 ]; then
  if [ "$LOCAL" -eq 0 ]; then
    ssh_pairs=("中心 ${SSH_CENTER}" "边缘 ${SSH_EDGE}")
  else
    ssh_pairs=("边缘 ${SSH_EDGE}")
  fi
  for pair in "${ssh_pairs[@]}"; do
    sname="${pair%% *}"; shost="${pair##* }"
    if ssh_run "$shost" true >/dev/null 2>&1; then
      row PASS "SSH ${sname}" "${shost} 可登录"
    else
      row FAIL "SSH ${sname}" "${shost} 认证失败（密码错误/sshd/网络）"
    fi
  done
fi

section "中心服务（${CENTER}）"
health="$(http_body "${API}/v1/health")"
if [ "$(http_code "${API}/v1/health")" = "200" ]; then
  ready="$(json_get "$health" data.ready)"
  row PASS "API /v1/health" "ready=${ready:-?}"
  for mod in llm asr vector db edge; do
    value="$(json_get "$health" "data.${mod}")"
    if [ "$value" = "True" ] || [ "$value" = "true" ]; then row PASS "模块 ${mod}" "就绪"
    else row FAIL "模块 ${mod}" "未就绪（${value:-空}）"; fi
  done
  emotion="$(json_get "$health" data.emotion)"
  if [ "$emotion" = "True" ] || [ "$emotion" = "true" ]; then row PASS "模块 emotion" "就绪（仅展示，不参与判级）"
  else row WARN "模块 emotion" "未就绪（不影响判级）"; fi
else
  row FAIL "API 可达性" "${API}/v1/health 无响应"
fi

login_body="$(curl -s -m 5 -X POST "${API}/v1/auth/login" -H 'Content-Type: application/json' -d "{\"police_id\":\"${POLICE_ID}\",\"password\":\"${PASSWORD}\"}" 2>/dev/null || true)"
token="$(json_get "$login_body" data.token)"
if [ -n "$token" ]; then
  row PASS "账号登录" "${POLICE_ID} 登录成功"
  me="$(curl -s -m 5 "${API}/v1/auth/me" -H "Authorization: Bearer ${token}" 2>/dev/null || true)"
  role="$(json_get "$me" data.role)"
  row PASS "登录态校验" "role=${role:-?}"
else
  row FAIL "账号登录" "${POLICE_ID} 登录失败（检查密码/服务）"
fi

code="$(http_code "${PORTAL_ADMIN}/")"
if [ "$code" = "200" ]; then row PASS "后台首页（8501）" "${PORTAL_ADMIN}"; else row FAIL "后台首页（8501）" "${PORTAL_ADMIN} 返回 ${code}"; fi

section "新中心（.147，可选）"
# 新中心（.147）可选检查：离线只 WARN，不影响生产判定
if ping -c 1 -W 1 "${NEW_CENTER}" >/dev/null 2>&1; then
  if [ "$(http_code "http://${NEW_CENTER}:8080/v1/health")" = "200" ]; then
    row PASS "新中心 API（.147）" "8080/v1/health 可达（未接生产）"
  else
    row WARN "新中心 API（.147）" "8080 未就绪（未接生产）"
  fi
  if [ "$(http_code "http://${NEW_CENTER}:8501/")" = "200" ]; then
    row PASS "新中心门户（.147）" "8501 可达"
  else
    row WARN "新中心门户（.147）" "8501 未就绪"
  fi
else
  row WARN "新中心（.147）" "离线或不在同一网段（未接生产）"
fi

if [ "$NO_SSH" -eq 1 ]; then
  row SKIP "systemd 服务" "指定 --no-ssh"
  row SKIP "GPU 显存" "指定 --no-ssh"
  row SKIP "中心磁盘" "指定 --no-ssh"
  row SKIP "PostgreSQL 版本" "指定 --no-ssh"
else
  svc="$(on_center 'systemctl is-active vllm wscf-api' | tr '\n' ' ')"
  if [ "$(printf '%s' "${svc}" | grep -o active | wc -l)" -ge 2 ]; then row PASS "systemd 服务" "vllm/wscf-api active"
  else row FAIL "systemd 服务" "${svc:-ssh 不可达}"; fi
  m7="$(http_body "http://${CENTER}:8000/v1/models" 5)"
  if printf '%s' "${m7}" | grep -q "qwen2.5-7b"; then row PASS "中心 7B 模型" "qwen2.5-7b-instruct-awq 已加载"
  else row FAIL "中心 7B 模型" "8000/v1/models 未返回 7B"; fi
  gpu="$(on_center "nvidia-smi --query-gpu=memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits" | head -1)"
  if [ -n "$gpu" ]; then
    used="$(printf '%s' "$gpu" | cut -d, -f1 | tr -d ' ')"
    total="$(printf '%s' "$gpu" | cut -d, -f2 | tr -d ' ')"
    temp="$(printf '%s' "$gpu" | cut -d, -f3 | tr -d ' ')"
    if [ -n "$used" ] && [ -n "$total" ] && [ "$total" -gt 0 ] 2>/dev/null; then
      pct=$((used * 100 / total))
      if [ "$pct" -ge 97 ]; then row WARN "GPU 显存" "${used}/${total} MiB（${pct}%，接近上限）"
      else row PASS "GPU 显存" "${used}/${total} MiB（${pct}%），温度 ${temp}°C"; fi
    else row WARN "GPU 显存" "解析失败: ${gpu}"; fi
  else row WARN "GPU 显存" "nvidia-smi 不可用"; fi
  disk="$(on_center "df -h /home | tail -1 | awk '{print \$5}'")"
  if [ -n "$disk" ]; then
    dpct="${disk%\%}"
    if [ "${dpct:-0}" -ge 90 ] 2>/dev/null; then row WARN "中心磁盘" "使用率 ${disk}"; else row PASS "中心磁盘" "使用率 ${disk}"; fi
  else row WARN "中心磁盘" "读取失败"; fi
  pgver="$(ssh_run "${SSH_EDGE}" "PGPASSWORD='39de0b4578535386e6aaf150' psql -h 127.0.0.1 -U wscf -d wscf_portal -Atc 'show server_version'" | head -1)"
  if printf '%s' "${pgver}" | grep -q '^18\.'; then row PASS "PostgreSQL 版本" "${pgver}（.156）"
  else row FAIL "PostgreSQL 版本" "${pgver:-读取失败}（预期 18.x）"; fi
fi

section "Portal 前后端分离（8501 后台 / 8502 大屏）"
admin_health="$(http_body "${PORTAL_ADMIN}/api/health")"
if [ "$(http_code "${PORTAL_ADMIN}/api/health")" = "200" ] && [ "$(json_get "$admin_health" ok)" = "True" ]; then
  row PASS "Portal 后台 health" "db=$(json_get "$admin_health" db) sqlite=$(json_get "$admin_health" sqlite)"
else
  row FAIL "Portal 后台 health" "${PORTAL_ADMIN}/api/health 无响应"
fi

p_login="$(curl -s -m 5 -X POST "${PORTAL_ADMIN}/api/auth/login" -H 'Content-Type: application/json' -d "{\"police_id\":\"${POLICE_ID}\",\"password\":\"${PASSWORD}\"}" 2>/dev/null || true)"
p_token="$(json_get "$p_login" token)"
if [ -n "$p_token" ]; then
  row PASS "Portal 登录" "${POLICE_ID} 登录成功"
  models_body="$(curl -s -m 20 "${PORTAL_ADMIN}/api/models/status?force=1" -H "Authorization: Bearer ${p_token}" 2>/dev/null || true)"
  model_stat="$(printf '%s' "$models_body" | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
ms = d.get("models") or []
online = sum(1 for m in ms if m.get("status") == "online")
print("%d/%d" % (online, len(ms)))' 2>/dev/null)"
  center_ok="$(json_get "$models_body" center.healthy)"
  if [ "$model_stat" = "6/6" ]; then row PASS "模型状态" "已上线 6/6，center=${center_ok}"
  elif [ -n "$model_stat" ]; then row WARN "模型状态" "已上线 ${model_stat}，center=${center_ok}"
  else row WARN "模型状态" "接口无返回"; fi
else
  row FAIL "Portal 登录" "${POLICE_ID}/${PASSWORD} 登录失败"
fi

screen_state="$(http_body "${PORTAL_SCREEN}/api/screen/state")"
if [ "$(http_code "${PORTAL_SCREEN}/api/screen/state")" = "200" ]; then
  n_inm="$(json_len "$screen_state" inmates)"
  n_msg="$(json_len "$screen_state" messages)"
  n_vd="$(json_len "$screen_state" verdicts)"
  row PASS "大屏 state" "犯人=${n_inm:-?} 消息=${n_msg:-?} 判断=${n_vd:-?}"
else
  row FAIL "大屏 state" "${PORTAL_SCREEN}/api/screen/state 无响应"
fi

if [ "$NO_SSH" -eq 1 ]; then
  row SKIP "Portal systemd" "指定 --no-ssh"
  row SKIP "PostgreSQL" "指定 --no-ssh"
else
  psvc="$(ssh_run "${SSH_EDGE}" 'systemctl is-active wscf-portal-admin wscf-portal-screen wscf-portal-ingest postgresql' | tr '\n' ' ')"
  if [ "$(printf '%s' "${psvc}" | grep -o active | wc -l)" -ge 4 ]; then row PASS "Portal systemd" "admin/screen/ingest/postgresql active"
  else row FAIL "Portal systemd" "${psvc:-ssh 不可达}"; fi
  if ssh_run "${SSH_EDGE}" "PGPASSWORD='39de0b4578535386e6aaf150' psql -h 127.0.0.1 -U wscf -d wscf_portal -Atc 'select 1'" | grep -q '^1$'; then row PASS "PostgreSQL 连接" "127.0.0.1:5432 可连接"
  else row FAIL "PostgreSQL 连接" "psql 连接失败"; fi
fi

section "边缘处理器（${EDGE}）"
if [ "$(http_code "${INGEST}/health")" = "200" ]; then
  ih="$(http_body "${INGEST}/health")"
  row PASS "ingest /health" "status=$(json_get "$ih" data.status)"
else
  row FAIL "ingest /health" "${INGEST}/health 无响应"
fi

if [ "$NO_SSH" -eq 1 ]; then
  row SKIP "边缘 systemd" "指定 --no-ssh"
  row SKIP "KWS/AED 加载" "指定 --no-ssh"
  row SKIP "边缘磁盘/缓存" "指定 --no-ssh"
else
  esvc="$(ssh_run "${SSH_EDGE}" 'systemctl is-active wscf-edge wscf-edge-ingest wscf-vllm' | tr '\n' ' ')"
  if [ "$(printf '%s' "$esvc" | grep -o active | wc -l)" -ge 3 ]; then row PASS "边缘 systemd" "wscf-edge/wscf-edge-ingest/wscf-vllm active"
  elif [ "$LOCAL" -eq 1 ]; then row WARN "边缘 systemd" "中心机无到边缘的 ssh 免密，建议在开发机跑全量"
  else row FAIL "边缘 systemd" "${esvc:-ssh 不可达}"; fi
  kws="$(ssh_run "${SSH_EDGE}" "grep -c -i 'kws' /home/wscf/wscf/logs/edge-ingest.log 2>/dev/null | tail -1")"
  aed="$(ssh_run "${SSH_EDGE}" "grep -c 'PANNs AED' /home/wscf/wscf/logs/edge-ingest.log 2>/dev/null | tail -1")"
  if [ "${kws:-0}" -ge 1 ] 2>/dev/null && [ "${aed:-0}" -ge 1 ] 2>/dev/null; then row PASS "KWS/AED 加载" "日志中有加载记录"
  else row WARN "KWS/AED 加载" "日志未见加载记录（kws=${kws:-0} aed=${aed:-0}）"; fi
  m4="$(http_body "http://${EDGE}:8000/v1/models" 5)"
  if printf '%s' "${m4}" | grep -q "qwen3-4b"; then row PASS "边缘 4B 模型" "qwen3-4b-awq 已加载（判级第二票）"
  else row WARN "边缘 4B 模型" "8000/v1/models 未返回 4B"; fi
  cache="$(ssh_run "${SSH_EDGE}" "du -sh /home/wscf/wscf/data/edge-cache 2>/dev/null | cut -f1")"
  edisk="$(ssh_run "$SSH_EDGE" "df -h /home | tail -1 | awk '{print \$5}'")"
  if [ -n "$cache" ] || [ -n "$edisk" ]; then
    row PASS "边缘缓存/磁盘" "cache=${cache:-?} disk=${edisk:-?}"
  else
    row WARN "边缘缓存/磁盘" "ssh 读取失败（认证/网络）"
  fi
fi

section "采集节点（${NODE}）"
node_body="$(http_body "${NODE_API}/status")"
if [ "$(http_code "${NODE_API}/status")" = "200" ]; then
  wifi="$(json_get "$node_body" wifi)"
  temp="$(json_get "$node_body" temp_c)"
  heap="$(json_get "$node_body" heap_free)"
  psram="$(json_get "$node_body" psram_free)"
  trig="$(json_get "$node_body" triggers)"
  upok="$(json_get "$node_body" uploads)"
  code_node="$(json_get "$node_body" last_http_code)"
  dropped="$(json_get "$node_body" up_dropped)"
  if [ "$wifi" = "True" ] || [ "$wifi" = "true" ]; then row PASS "节点 Wi-Fi" "rssi=$(json_get "$node_body" rssi_dbm) dBm"
  else row FAIL "节点 Wi-Fi" "未连接"; fi
  if [ -n "$temp" ] && [ "${temp%.*}" -lt 75 ] 2>/dev/null; then row PASS "节点温度" "${temp}°C"
  else row WARN "节点温度" "${temp:-?}°C（>75 需关注）"; fi
  if [ -n "$heap" ] && [ "$heap" -gt 50000 ] 2>/dev/null; then row PASS "节点内部内存" "heap=${heap}"
  else row WARN "节点内部内存" "heap=${heap:-?}"; fi
  if [ -n "$psram" ] && [ "$psram" -gt 3000000 ] 2>/dev/null; then row PASS "节点 PSRAM" "free=${psram}"
  else row WARN "节点 PSRAM" "free=${psram:-?}"; fi
  row PASS "节点触发/上传" "trig=${trig} up_ok=${upok} code=${code_node}"
  if [ "${dropped:-0}" = "0" ]; then row PASS "节点上传队列" "无丢弃"; else row WARN "节点上传队列" "丢弃 ${dropped} 次"; fi
else
  row FAIL "节点 /status" "${NODE_API}/status 无响应（板子没上电/不在同一网段？）"
fi

section "端到端链路"
if [ "$NO_SSH" -eq 1 ]; then
  row SKIP "节点最近上报" "指定 --no-ssh"
else
  lastmsg="$(ssh_run "${SSH_EDGE}" "PGPASSWORD='39de0b4578535386e6aaf150' psql -h 127.0.0.1 -U wscf -d wscf_portal -Atc \"select to_char(to_timestamp(max(ts)/1000),'MM-DD HH24:MI:SS') from public.message\"")"
  nmsg="$(ssh_run "${SSH_EDGE}" "PGPASSWORD='39de0b4578535386e6aaf150' psql -h 127.0.0.1 -U wscf -d wscf_portal -Atc 'select count(*) from public.message'")"
  if [ -n "${lastmsg}" ] && [ -n "${nmsg}" ]; then
    row PASS "消息入库" "共 ${nmsg} 条，最新 ${lastmsg}"
  else
    row WARN "消息入库" "查询失败（PG/权限）"
  fi
fi

if [ "$E2E" -eq 1 ] && [ -n "${token:-}" ]; then
  eid="hc-$(date +%s)"
  nowms="$(python3 -c 'import time;print(int(time.time()*1000))' 2>/dev/null || echo 0)"
  payload="{\"event_id\":\"${eid}\",\"ts\":${nowms},\"node_id\":\"health-check\",\"box_id\":\"BOX01\",\"type\":\"keyword\",\"trigger\":\"食堂\",\"score\":0.5,\"audio\":{\"clip_ref\":\"\",\"duration_ms\":8000,\"energy_db\":-40},\"kws\":[]}"
  code2="$(curl -s -o /tmp/hc_e2e.json -m 10 -w '%{http_code}' -X POST "${API}/v1/events" -H 'Content-Type: application/json' -H "Authorization: Bearer ${token}" -d "$payload")"
  if [ "$code2" = "200" ] || [ "$code2" = "201" ]; then row PASS "注入事件（无风险）" "accepted"
  else row FAIL "注入事件（无风险）" "HTTP ${code2}"; fi
fi

printf '\n────────────────────────────────\n'
printf "通过 %d | 警告 %d | 失败 %d | 跳过 %d\n" "$PASS" "$WARN" "$FAIL" "$SKIP"
if [ "$FAIL" -gt 0 ]; then
  printf '失败项：\n'
  for name in "${FAILED_NAMES[@]}"; do printf '  - %s\n' "$name"; done
fi

if [ "$JSON" -eq 1 ]; then
  printf '\n{\n'
  printf '  "pass": %d, "warn": %d, "fail": %d, "skip": %d,\n' "$PASS" "$WARN" "$FAIL" "$SKIP"
  printf '  "rows": [\n'
  first=1
  for item in "${ROWS[@]}"; do
    status="${item%%|*}"; rest="${item#*|}"; name="${rest%%|*}"; detail="${rest#*|}"
    detail="${detail//\\/\\\\}"; detail="${detail//\"/\\\"}"
    [ "$first" -eq 0 ] && printf ',\n'
    first=0
    printf '    {"status": "%s", "name": "%s", "detail": "%s"}' "$status" "$name" "$detail"
  done
  printf '\n  ]\n}\n'
fi

[ "$FAIL" -eq 0 ] && exit 0 || exit 1
