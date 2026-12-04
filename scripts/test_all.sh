#!/usr/bin/env bash
# WSCF 测试总入口：按「不依赖模型 → 依赖 API → 依赖看板 → 依赖边缘」顺序跑
#
# 用法：
#   bash scripts/test_all.sh                 # 跑全部（失败项会列出）
#   bash scripts/test_all.sh --skip-console  # 跳过看板测试（无 streamlit 时）
#   bash scripts/test_all.sh --skip-api      # 跳过 API 测试（服务未启动时）
#   bash scripts/test_all.sh --base http://192.168.1.142:8080
#
# 退出码：0 全部通过；1 有失败
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

BASE="http://127.0.0.1:8080"
SKIP_API=0
SKIP_CONSOLE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --base) BASE="${2:-$BASE}"; shift 2 ;;
    --skip-api) SKIP_API=1; shift ;;
    --skip-console) SKIP_CONSOLE=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

PY="python3"
[ -x "$ROOT/.venv/bin/python" ] && PY="$ROOT/.venv/bin/python"

PASS=0
FAIL=0
SKIP=0
FAILED_NAMES=()

run_step() {
  local name="$1"; shift
  echo
  echo "════ $name ════"
  if "$@"; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    FAILED_NAMES+=("$name")
  fi
}

skip_step() {
  echo
  echo "════ $1 ════"
  echo "[SKIP] $2"
  SKIP=$((SKIP + 1))
}

# 1. 补丁自检（纯静态，不依赖模型）
run_step "黑话补丁自检" "$PY" scripts/verify_slang_patch.py

# 2. 累计积分（纯函数单测，秒级；集成测试因需等 31 秒去重窗口，单独运行）
run_step "累计积分单测" "$PY" scripts/test_cumulative.py --unit
run_step "时段修正单测" "$PY" scripts/test_time_window.py --unit
run_step "关键词等级校验" "$PY" scripts/test_keyword_levels.py
run_step "判级规则单测" "$PY" scripts/test_grading_rules.py

# 3. API 契约
if [ "$SKIP_API" -eq 1 ]; then
  skip_step "中心 API 契约" "指定 --skip-api"
else
  run_step "中心 API 契约" "$PY" scripts/test_api_contract.py --base "$BASE"
fi

# 3.5 鉴权与角色权限
if [ "$SKIP_API" -eq 1 ]; then
  skip_step "鉴权与角色权限" "指定 --skip-api"
else
  run_step "鉴权与角色权限" "$PY" scripts/test_auth.py "$BASE"
fi

# 4. 看板
if [ "$SKIP_CONSOLE" -eq 1 ]; then
  skip_step "看板无头测试" "指定 --skip-console"
else
  if "$PY" -c "import streamlit" >/dev/null 2>&1; then
    run_step "看板无头测试" env WSCF_CONSOLE_NO_AUTOREFRESH=1 "$PY" scripts/test_console_apptest.py
  else
    skip_step "看板无头测试" "当前解释器没有 streamlit"
  fi
fi

# 5. 边缘音频诊断（可选，需要边缘可达与模型）
if [ -f scripts/audio_diagnose.py ] && command -v ssh >/dev/null 2>&1; then
  if ssh -o BatchMode=yes -o ConnectTimeout=3 uw 'test -d ~/wscf/models/panns-cnn14-audioset' >/dev/null 2>&1; then
    echo
    echo "════ 边缘模型就绪（audio_diagnose 需在边缘执行，此处仅检查） ════"
    echo "[PASS] 边缘 PANNs 模型目录存在"
    PASS=$((PASS + 1))
  else
    skip_step "边缘模型检查" "无法连到边缘机或模型未部署"
  fi
else
  skip_step "边缘模型检查" "缺少脚本或 ssh"
fi

echo
echo "════ 汇总 ════"
echo "通过 $PASS / 失败 $FAIL / 跳过 $SKIP"
if [ "$FAIL" -gt 0 ]; then
  printf '失败项：%s\n' "${FAILED_NAMES[*]}"
  exit 1
fi
echo "全部通过"
