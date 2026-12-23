#!/usr/bin/env bash
# WSCF 中心 .147 数据库切换（root 执行）：停用户态临时 PG → 起 system postgresql-18 → 全量恢复 .156 dump。
# 用法：sudo bash deploy/center-147/restore_db_147.sh /path/to/wscf_portal-YYYYMMDD.dump
# 安全：先备份 system PG 旧库到 /home/wscf_whpa/wscf-backups/；不删除 dump 与旧库备份。
set -euo pipefail
DUMP="${1:-}"
[[ -f "$DUMP" ]] || { echo "用法：$0 <pg_dump -Fc 文件>"; exit 1; }
[[ $(id -u) -eq 0 ]] || { echo "请用 root 执行"; exit 1; }
REPO=/opt/wscf/wscf
PSQL=/opt/wscf/pgsql18/bin/psql
PGRESTORE=/opt/wscf/pgsql18/bin/pg_restore
PGDUMP=/opt/wscf/pgsql18/bin/pg_dump
STAMP=$(date +%Y%m%d-%H%M)
BACKUP_DIR=/home/wscf_whpa/wscf-backups
mkdir -p "$BACKUP_DIR"

# 口令从现有 portal.env 读取（不打印、不写进脚本）
PW=$(/opt/wscf/venv/bin/python - <<'PY'
import re
p=open('/opt/wscf/wscf/config/portal.env').read()
m=re.search(r'WSCF_PORTAL_DSN=postgresql://[^:]+:([^@]+)@',p)
print(m.group(1) if m else '')
PY
)
[[ -n "$PW" ]] || { echo "无法从 portal.env 解析 DSN 口令"; exit 1; }

echo "== 1) 停止 wscf_whpa 用户态 PG（如仍在跑）"
UID_NUM=$(id -u wscf_whpa)
runuser -u wscf_whpa -- env XDG_RUNTIME_DIR="/run/user/$UID_NUM" systemctl --user disable --now wscf-pg.service >/dev/null 2>&1 || true
runuser -u wscf_whpa -- /opt/wscf/pgsql18/bin/pg_ctl -D /opt/wscf/pgdata-wscf -m fast stop >/dev/null 2>&1 || true

echo "== 2) 启动 system postgresql-18"
systemctl enable --now postgresql-18.service
for i in $(seq 1 30); do /opt/wscf/pgsql18/bin/pg_isready -h 127.0.0.1 -p 5432 >/dev/null 2>&1 && break; sleep 1; done
/opt/wscf/pgsql18/bin/pg_isready -h 127.0.0.1 -p 5432

# system PG 本地 socket（优先 /tmp，其次 /var/run/postgresql）
PGHOST=""
for h in /tmp /var/run/postgresql; do
  if runuser -u postgres -- "$PSQL" -h "$h" -d postgres -tAc 'select 1' >/dev/null 2>&1; then PGHOST="$h"; break; fi
done
[[ -n "$PGHOST" ]] || { echo "无法以 postgres 连接 system PG"; exit 1; }
pg_as_postgres() { runuser -u postgres -- "$PSQL" -h "$PGHOST" -v ON_ERROR_STOP=1 "$@"; }

echo "== 3) 备份 system PG 旧库"
if pg_as_postgres -d postgres -tAc "select 1 from pg_database where datname='wscf_portal'" | grep -q 1; then
  runuser -u postgres -- "$PGDUMP" -h "$PGHOST" -Fc -d wscf_portal > "$BACKUP_DIR/pg-system-pre-cutover-$STAMP.dump" || true
  echo "旧库备份：$BACKUP_DIR/pg-system-pre-cutover-$STAMP.dump"
fi

echo "== 4) 重建角色与库并恢复 $DUMP"
# postgres 用户读不到 /home/wscf_whpa（700），复制到 /tmp 并 644；结束清理。
TMP_DUMP=$(mktemp /tmp/wscf-portal-restore-XXXXXX.dump)
cp "$DUMP" "$TMP_DUMP"; chmod 644 "$TMP_DUMP"; trap 'rm -f "$TMP_DUMP"' EXIT
pg_as_postgres -d postgres -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wscf') THEN CREATE ROLE wscf LOGIN SUPERUSER; END IF; END \$\$;" >/dev/null
pg_as_postgres -d postgres -c "ALTER ROLE wscf WITH LOGIN SUPERUSER PASSWORD '$PW';" >/dev/null
pg_as_postgres -d postgres -c "DROP DATABASE IF EXISTS wscf_portal;" >/dev/null
pg_as_postgres -d postgres -c "CREATE DATABASE wscf_portal OWNER wscf;" >/dev/null
runuser -u postgres -- "$PGRESTORE" -h "$PGHOST" -d wscf_portal --no-owner --role=wscf --no-privileges -j 4 "$TMP_DUMP" >/dev/null
echo "恢复完成，校验："
PGPASSWORD="$PW" "$PSQL" -h 127.0.0.1 -p 5432 -U wscf -d wscf_portal -tAc "select 'message='||count(*) from public.message; select 'clues='||count(*) from core.clues; select 'review_record='||count(*) from public.review_record; select 'audit='||count(*) from public.audit_log;"
echo "下一步：sudo systemctl enable --now wscf-svc-vector.service wscf-svc-grading.service wscf-portal-admin.service wscf-portal-screen.service wscf-portal-ingest.service"
