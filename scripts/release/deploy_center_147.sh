#!/usr/bin/env bash
# WSCF 代码上线（新拓扑）：开发机 → 中心 .147（代码 + web-dist）。
# 用法：scripts/release/deploy_center_147.sh [--skip-build] [--skip-restart]
# 说明：
#   - 只上线 git HEAD；不覆盖 .147 运行期配置（config.yaml/portal.env 及 service_registry/slang 等运行期文件）。
#   - 需已执行 deploy/center-147/install_center_147.sh（system 单元 + wscf_whpa sudo -n）。
#   - 未安装 system 单元前可用 --skip-restart 仅同步代码/静态产物。
#   - 若本机 ssh 别名不可用：WSCF_SSH_CONFIG=/path/to/ssh_config scripts/release/deploy_center_147.sh
set -euo pipefail
HOST=whpa
REMOTE_BASE=/home/wscf_whpa/releases
SSH_OPTS=()
if [ -n "${WSCF_SSH_CONFIG:-}" ]; then SSH_OPTS=(-F "$WSCF_SSH_CONFIG"); fi
run_ssh() { ssh "${SSH_OPTS[@]}" "$@"; }
run_scp() { scp "${SSH_OPTS[@]}" "$@"; }
REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
BRANCH=feat/iter-2026-12
SKIP_BUILD=0; SKIP_RESTART=0
for a in "$@"; do case "$a" in --skip-build) SKIP_BUILD=1;; --skip-restart) SKIP_RESTART=1;; *) echo "未知参数 $a"; exit 2;; esac; done
cd "$REPO_ROOT"
STAMP=$(date +%Y%m%d-%H%M%S)
REV=$(git rev-parse HEAD); SHORT=$(git rev-parse --short HEAD)
OUT=".deploy-build/release-$STAMP"; mkdir -p "$OUT"
echo "== 发布 $SHORT ($STAMP) → $HOST"

if [ "$SKIP_BUILD" = 0 ]; then
  echo "== 构建 web（admin / screen）"
  pnpm -C web/apps/admin build >/dev/null
  pnpm -C web/apps/screen build >/dev/null
fi
[ -f web/apps/admin/dist/index.html ] && [ -f web/apps/screen/dist/index.html ] || { echo "缺少 dist，请先构建"; exit 1; }
tar czf "$OUT/admin-dist.tgz" -C web/apps/admin/dist .
tar czf "$OUT/screen-dist.tgz" -C web/apps/screen/dist .
git bundle create "$OUT/wscf.bundle" "$BRANCH" >/dev/null
echo "$REV" > "$OUT/REVISION"

cat > "$OUT/apply.sh" <<'REMOTE'
#!/usr/bin/env bash
# 在 .147 上执行（由 deploy_center_147.sh 上传）：代码 git reset + 部署 web-dist + 可选重启。
set -euo pipefail
DIR="$1"; BR="$2"; TARGET="$3"; RESTART="${4:-1}"
cd /opt/wscf/wscf
OLD=$(git rev-parse --short HEAD 2>/dev/null || echo none)
mkdir -p "$DIR/backup/config"
rsync -a --delete web-dist/admin/ "$DIR/backup/admin/" 2>/dev/null || cp -a web-dist/admin "$DIR/backup/admin"
rsync -a --delete web-dist/screen/ "$DIR/backup/screen/" 2>/dev/null || cp -a web-dist/screen "$DIR/backup/screen"
# 运行期配置（git 跟踪但按实例/运行期修改）先备份，reset 后还原；rule_packs 走仓库更新
RUNTIME_CFG="config/capabilities.json config/demo_nodes.json config/keywords.levels.tsv config/keywords.zh.txt config/keywords_227.zh.txt config/model_cards.yaml config/service_expected.yaml config/service_registry.yaml config/slang_terms.json"
for f in $RUNTIME_CFG; do [ -f "$f" ] && cp -a "$f" "$DIR/backup/config/$(basename $f)"; done
[ -f config/service_registry.target.yaml ] && cp -a config/service_registry.target.yaml "$DIR/backup/config/"
echo "旧 HEAD=$OLD；web-dist/config 备份在 $DIR/backup/"
git fetch "$DIR/wscf.bundle" "$BR" 2>&1 | tail -1
git checkout -q -f -B "$BR" FETCH_HEAD
git reset -q --hard FETCH_HEAD
NEW=$(git rev-parse HEAD); echo "新 HEAD=$NEW（期望 $TARGET）"
[ "$NEW" = "$TARGET" ] || { echo "HEAD 不一致，停止"; exit 1; }
for f in $RUNTIME_CFG; do if [ -f "$DIR/backup/config/$(basename $f)" ]; then cp -a "$DIR/backup/config/$(basename $f)" "$f"; fi; done
[ -f "$DIR/backup/config/service_registry.target.yaml" ] && cp -a "$DIR/backup/config/service_registry.target.yaml" config/
rm -rf web-dist/admin web-dist/screen; mkdir -p web-dist/admin web-dist/screen
tar xzf "$DIR/admin-dist.tgz" -C web-dist/admin
tar xzf "$DIR/screen-dist.tgz" -C web-dist/screen
if [ "$RESTART" = "1" ]; then
  sudo -n systemctl restart wscf-svc-vector.service wscf-svc-grading.service wscf-portal-admin.service wscf-portal-ingest.service
  sudo -n systemctl stop --no-block wscf-portal-screen.service || true
  sleep 2
  sudo -n systemctl kill -s KILL wscf-portal-screen.service 2>/dev/null || true
  sleep 1
  sudo -n systemctl start wscf-portal-screen.service
  sleep 6
  curl -s -m 5 -o /dev/null -w "8501=%{http_code} " http://127.0.0.1:8501/
  curl -s -m 5 -o /dev/null -w "8502=%{http_code}\n" http://127.0.0.1:8502/
  curl -s -m 5 http://127.0.0.1:8080/v1/health | head -c 180; echo
else
  echo "[skip-restart] 未重启服务"
fi
echo "回滚：cd /opt/wscf/wscf && git reset --hard $OLD && cp -a $DIR/backup/admin/. web-dist/admin/ && cp -a $DIR/backup/screen/. web-dist/screen/ && cp -a $DIR/backup/config/. config/ && 重启服务"
REMOTE
chmod +x "$OUT/apply.sh"

echo "== 上传到 $HOST:$REMOTE_BASE/$STAMP"
run_ssh "$HOST" "mkdir -p $REMOTE_BASE/$STAMP"
run_scp -q "$OUT/wscf.bundle" "$OUT/admin-dist.tgz" "$OUT/screen-dist.tgz" "$OUT/apply.sh" "$OUT/REVISION" "$HOST:$REMOTE_BASE/$STAMP/"
RESTART_FLAG=1; [ "$SKIP_RESTART" = 1 ] && RESTART_FLAG=0
run_ssh "$HOST" "bash '$REMOTE_BASE/$STAMP/apply.sh' '$REMOTE_BASE/$STAMP' '$BRANCH' '$REV' $RESTART_FLAG"
echo "== 完成 $SHORT；产物 $OUT/"
