#!/usr/bin/env bash
# 开发机侧：构建两个前端并打包成 .deploy/web-dist.tar.gz（含 admin/、screen/、live/ 三个目录）。
# live/ = 8503 独立实时监控：以 admin 构建产物为基础，把 monitor.html 复制为 live/index.html，
# 使 live 服务根路径 / 直接打开监控页（assets 等与 admin 同构，可复用同一份构建）。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT/web"

echo "==> pnpm install"
pnpm install --reporter=append-only >/dev/null

echo "==> build admin（多页：dist/index.html + dist/monitor.html）"
pnpm --filter @wscf/admin build

echo "==> build screen"
pnpm --filter @wscf/screen build

OUT="$ROOT/.deploy/web-dist"
rm -rf "$OUT"
mkdir -p "$OUT/admin" "$OUT/screen" "$OUT/live"
cp -r apps/admin/dist/. "$OUT/admin/"
cp -r apps/admin/dist/. "$OUT/live/"
# live 根路径即监控页：monitor.html 覆盖 admin 的 index.html
cp "$OUT/live/monitor.html" "$OUT/live/index.html"
cp -r apps/screen/dist/. "$OUT/screen/"

cd "$ROOT/.deploy"
tar czf web-dist.tar.gz web-dist
echo "==> 产物：$ROOT/.deploy/web-dist.tar.gz"
ls -lh "$OUT/admin/index.html" "$OUT/screen/index.html" "$OUT/live/index.html"
