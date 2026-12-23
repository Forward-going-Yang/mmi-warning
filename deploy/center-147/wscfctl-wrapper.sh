#!/bin/sh
# WSCF 服务底座统一入口（.147 中心；自动带中心默认环境）
export WSCF_SERVICE_REGISTRY="${WSCF_SERVICE_REGISTRY:-/opt/wscf/wscf/config/service_registry.yaml}"
export WSCF_SERVICE_EXPECTED="${WSCF_SERVICE_EXPECTED:-/opt/wscf/wscf/config/service_expected.yaml}"
export WSCF_SERVICE_MODE="${WSCF_SERVICE_MODE:-split}"
export WSCFCTL_SUDO="${WSCFCTL_SUDO:-sudo -n}"
export WSCF_GRADING_ADMIN_URL="${WSCF_GRADING_ADMIN_URL:-http://127.0.0.1:8080}"
export WSCF_ADMIN_TOKEN_FILE="${WSCF_ADMIN_TOKEN_FILE:-/opt/wscf/wscf/config/admin.token}"
exec /opt/wscf/venv/bin/python /opt/wscf/wscf/scripts/wscfctl.py "$@"
