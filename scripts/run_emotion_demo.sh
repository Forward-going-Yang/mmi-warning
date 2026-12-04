#!/usr/bin/env bash
# 启动情绪基线 Demo：自动挑一个装了 numpy 的解释器。
set -euo pipefail
cd "$(dirname "$0")/.." || exit 1

CANDIDATES=()
if [ -x ".venv-portal/bin/python" ]; then CANDIDATES+=(".venv-portal/bin/python"); fi
if [ -x ".venv/bin/python" ]; then CANDIDATES+=(".venv/bin/python"); fi
for name in python3.12 python3.11 python3 python; do
  if command -v "$name" >/dev/null 2>&1; then CANDIDATES+=("$name"); fi
done

for py in "${CANDIDATES[@]}"; do
  if "$py" -c "import numpy" >/dev/null 2>&1; then
    exec "$py" scripts/emotion_demo.py "$@"
  fi
done

echo "找不到带 numpy 的 Python。请先安装：python -m pip install numpy" >&2
echo "或用仓库自带环境：.venv-portal/bin/python scripts/emotion_demo.py" >&2
exit 2
