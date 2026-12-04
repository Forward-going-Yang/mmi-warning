#!/usr/bin/env bash
# 中心机（192.168.1.142）一次性安装脚本：PostgreSQL + portal 三个 systemd 单元。
# 用法：sudo bash scripts/portal/install_center.sh
set -euo pipefail

APP_ROOT="${APP_ROOT:-/home/xb/wscf}"
PORTAL_ENV="$APP_ROOT/config/portal.env"
RUN_USER="${RUN_USER:-xb}"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 执行：sudo bash $0" >&2
  exit 1
fi

echo "==> 1/6 安装 PostgreSQL（若缺）"
pacman -Sy --needed --noconfirm postgresql

if [ ! -f /var/lib/postgresql/data/PG_VERSION ] && [ ! -f /var/lib/postgres/data/PG_VERSION ]; then
  echo "==> 初始化 PostgreSQL 数据目录"
  runuser -u postgres -- initdb --locale=C.UTF-8 -E UTF8 --auth-local=peer --auth-host=scram-sha-256 -D /var/lib/postgres/data
fi
systemctl enable --now postgresql

echo "==> 2/6 生成/读取数据库口令"
if [ -f "$PORTAL_ENV" ]; then
  DSN="$(grep -E '^WSCF_PORTAL_DSN=' "$PORTAL_ENV" | head -1 | cut -d= -f2-)"
  PG_PW="$(printf '%s' "$DSN" | sed -E 's#^postgresql://[^:]+:([^@]+)@.*#\1#')"
else
  PG_PW="$(openssl rand -hex 12)"
fi

echo "==> 3/6 创建角色与数据库"
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='wscf'" | grep -qx 1; then
  runuser -u postgres -- psql -c "CREATE ROLE wscf LOGIN PASSWORD '$PG_PW'"
else
  runuser -u postgres -- psql -c "ALTER ROLE wscf WITH LOGIN PASSWORD '$PG_PW'"
fi
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname='wscf_portal'" | grep -qx 1; then
  runuser -u postgres -- createdb -O wscf wscf_portal
fi

echo "==> 4/6 建表 + 种子数据"
PGPASSWORD="$PG_PW" psql -h 127.0.0.1 -U wscf -d wscf_portal -v ON_ERROR_STOP=1 -f "$APP_ROOT/app/portal/sql/schema.sql"
PGPASSWORD="$PG_PW" psql -h 127.0.0.1 -U wscf -d wscf_portal -v ON_ERROR_STOP=1 -f "$APP_ROOT/app/portal/sql/seed.sql"

echo "==> 5/6 写运行期配置（不含明文进 git）"
mkdir -p "$APP_ROOT/config" "$APP_ROOT/web-dist/admin" "$APP_ROOT/web-dist/screen" "$APP_ROOT/logs"
if [ ! -f "$PORTAL_ENV" ]; then
  cat > "$PORTAL_ENV" <<ENVEOF
WSCF_PORTAL_DSN=postgresql://wscf:$PG_PW@127.0.0.1:5432/wscf_portal
WSCF_CENTER_API=http://127.0.0.1:8080
WSCF_EDGE_API=http://192.168.1.164:8765
WSCF_SQLITE_PATH=/home/xb/wscf/data/wscf.db
ENVEOF
  chmod 600 "$PORTAL_ENV"
  chown "$RUN_USER":"$RUN_USER" "$PORTAL_ENV"
fi
chown -R "$RUN_USER":"$RUN_USER" "$APP_ROOT/web-dist" "$APP_ROOT/logs"

echo "==> 6/6 安装 systemd 单元 + 防火墙"
install -m 644 "$APP_ROOT/deploy/wscf-portal-admin.service" /etc/systemd/system/
install -m 644 "$APP_ROOT/deploy/wscf-portal-screen.service" /etc/systemd/system/
install -m 644 "$APP_ROOT/deploy/wscf-portal-ingest.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable wscf-portal-admin wscf-portal-screen wscf-portal-ingest
ufw allow from 192.168.1.0/24 to any port 8502 proto tcp || true

echo "==> 停用旧 Streamlit 看板（端口 8501 让给新后台）"
systemctl disable --now wscf-console 2>/dev/null || true

echo "==> 启动 portal 服务"
systemctl restart wscf-portal-admin wscf-portal-screen wscf-portal-ingest
sleep 2
systemctl --no-pager --lines=0 status wscf-portal-admin wscf-portal-screen wscf-portal-ingest | sed -n '1,60p'
echo "完成：admin http://192.168.1.142:8501   screen http://192.168.1.142:8502"