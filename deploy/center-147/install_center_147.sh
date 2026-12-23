#!/usr/bin/env bash
# WSCF 中心 .147 首次安装（root 执行）：安装 systemd 单元 / sudoers / 防火墙；不触碰 DB 与数据。
# 用法：sudo bash deploy/center-147/install_center_147.sh
# 之后：sudo bash deploy/center-147/restore_db_147.sh <dump>；再 systemctl enable --now 中心服务。
set -euo pipefail
USER_NAME=wscf_whpa
REPO=/opt/wscf/wscf
UNIT_SRC="$REPO/deploy/center-147/systemd"
[[ $(id -u) -eq 0 ]] || { echo "请用 root 执行"; exit 1; }
[ -d "$UNIT_SRC" ] || { echo "缺少 $UNIT_SRC"; exit 1; }

echo "== 1) 停止 wscf_whpa 的用户态临时单元（避免与 system 单元抢端口）"
UID_NUM=$(id -u "$USER_NAME")
for u in wscf-portal-admin wscf-portal-screen wscf-portal-ingest wscf-grading wscf-vector; do
  runuser -u "$USER_NAME" -- env XDG_RUNTIME_DIR="/run/user/$UID_NUM" systemctl --user disable --now "$u.service" >/dev/null 2>&1 || true
done

echo "== 2) 安装 systemd 单元"
install -m 644 "$UNIT_SRC"/wscf-svc-asr.service "$UNIT_SRC"/wscf-svc-emotion.service \
  "$UNIT_SRC"/wscf-svc-grading.service "$UNIT_SRC"/wscf-svc-vector.service \
  "$UNIT_SRC"/wscf-portal-admin.service "$UNIT_SRC"/wscf-portal-screen.service \
  "$UNIT_SRC"/wscf-portal-ingest.service /etc/systemd/system/
# vllm 单元仅在推理环境就绪后启用（当前 /opt/wscf/vllm-venv 不存在）
install -m 644 "$UNIT_SRC"/vllm.service "$UNIT_SRC"/wscf-vllm-4b.service /etc/systemd/system/
systemctl daemon-reload

echo "== 3) sudoers：允许 wscf_whpa 以 sudo -n 管理中心单元（供 8501 服务开关 / wscfctl）"
SCTL=$(command -v systemctl || echo /usr/bin/systemctl)
cat > /etc/sudoers.d/wscf-whpa-center <<EOF
Defaults:$USER_NAME !requiretty
$USER_NAME ALL=(root) NOPASSWD: $SCTL show *, $SCTL is-active *, $SCTL start wscf-svc-*, $SCTL stop wscf-svc-*, $SCTL restart wscf-svc-*, $SCTL start wscf-portal-*, $SCTL stop wscf-portal-*, $SCTL restart wscf-portal-*, $SCTL stop --no-block wscf-portal-*, $SCTL kill -s KILL wscf-portal-*, $SCTL start vllm.service, $SCTL stop vllm.service, $SCTL restart vllm.service, $SCTL start wscf-vllm-4b.service, $SCTL stop wscf-vllm-4b.service, $SCTL restart wscf-vllm-4b.service
EOF
chmod 440 /etc/sudoers.d/wscf-whpa-center
visudo -cf /etc/sudoers.d/wscf-whpa-center >/dev/null

echo "== 3b) 安装 /usr/local/bin/wscfctl（自动带中心环境）"
install -m 755 "$REPO/deploy/center-147/wscfctl-wrapper.sh" /usr/local/bin/wscfctl

# 4) 防火墙：对 192.168.1.0/24 放行 8501/8502/8080；8000/8083/5432 仅本机
if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
  firewall-cmd --permanent --add-port=8501/tcp --add-port=8502/tcp >/dev/null
  firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="192.168.1.0/24" port port="8080" protocol="tcp" accept' >/dev/null
  firewall-cmd --reload >/dev/null
  echo "firewalld 已放行 8501/8502/8080(内网)"
else
  echo "firewalld 未运行，跳过（请自行确认 8501/8502/8080 可达）"
fi

echo "== 5) 完成。下一步："
echo "  sudo bash $REPO/deploy/center-147/restore_db_147.sh <wscf_portal-*.dump>"
echo "  sudo systemctl enable --now wscf-svc-asr.service wscf-svc-emotion.service wscf-svc-vector.service wscf-svc-grading.service wscf-portal-admin.service wscf-portal-screen.service wscf-portal-ingest.service"
echo "  curl -s http://127.0.0.1:8501/api/health; curl -s http://127.0.0.1:8502/api/reviews?limit=1 | head -c 120"
