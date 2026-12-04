#!/usr/bin/env bash
# 启动演示大屏（3 栏，无鉴权，端口 8600）
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
exec .venv/bin/python -m uvicorn app.demo_console:app --host 0.0.0.0 --port 8600