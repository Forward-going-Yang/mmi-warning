#!/usr/bin/env bash
# 部署后冒烟：后台 8501 + 大屏 8502 接口与页面。
# 用法：bash scripts/portal/smoke_test.sh [host]
#   可用 ADMIN_URL / SCREEN_URL 覆盖地址（本地联调时指到 9000/9001）。
set -euo pipefail
HOST="${1:-127.0.0.1}"
ADMIN="${ADMIN_URL:-http://${HOST}:8501}"
SCREEN="${SCREEN_URL:-http://${HOST}:8502}"
PY="${PY:-python3}"

fail() { echo "FAIL: $*" >&2; exit 1; }
ok()   { echo "ok  : $*"; }

echo "== 后台 $ADMIN =="
curl -sf "$ADMIN/api/health" | $PY -c 'import sys,json; d=json.load(sys.stdin); assert d["ok"] and d["db"], d' && ok "admin /api/health"

CODE=$(curl -s -o /tmp/portal_login.json -w '%{http_code}' -X POST "$ADMIN/api/auth/login" -H 'Content-Type: application/json' -d '{"police_id":"900001","password":"123456"}')
[ "$CODE" = "200" ] || fail "login HTTP $CODE: $(cat /tmp/portal_login.json)"
TOKEN=$($PY -c 'import json;print(json.load(open("/tmp/portal_login.json"))["token"])')
ok "login 900001"

for path in models/status staff staff/S-001 areas areas/A-01 inmates inmates/P-001 devices; do
  CODE=$(curl -s -o /tmp/portal_api.json -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$ADMIN/api/$path")
  [ "$CODE" = "200" ] || fail "GET /api/$path HTTP $CODE: $(head -c 300 /tmp/portal_api.json)"
  ok "admin /api/$path"
done

CODE=$(curl -s -o /tmp/portal_admin.html -w '%{http_code}' "$ADMIN/")
[ "$CODE" = "200" ] || fail "admin SPA HTTP $CODE"
grep -q '<div id="root">' /tmp/portal_admin.html || fail "admin SPA 未返回 index.html"
ok "admin SPA index"

echo "== 大屏 $SCREEN =="
curl -sf "$SCREEN/api/health" >/dev/null && ok "screen /api/health"
CODE=$(curl -s -o /tmp/portal_state.json -w '%{http_code}' "$SCREEN/api/screen/state")
[ "$CODE" = "200" ] || fail "screen/state HTTP $CODE"
$PY - <<'PY'
import json
d = json.load(open('/tmp/portal_state.json'))
assert isinstance(d.get('inmates'), list) and d['inmates'], 'inmates 为空'
assert isinstance(d.get('messages'), list), 'messages 缺失'
assert isinstance(d.get('verdicts'), list), 'verdicts 缺失'
assert 'stats' in d and 'l1' in d['stats'], 'stats 缺失'
levels = {m.get('level') for m in d['messages']}
print('     inmates=%d messages=%d verdicts=%d levels=%s' % (len(d['inmates']), len(d['messages']), len(d['verdicts']), sorted(x for x in levels if x)))
PY
ok "screen /api/screen/state"

ETAG=$(curl -s -D - -o /dev/null "$SCREEN/api/screen/state" | tr -d '\r' | awk -F': ' 'tolower($1)=="etag"{print $2}')
[ -n "$ETAG" ] || fail "screen/state 无 ETag"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "If-None-Match: $ETAG" "$SCREEN/api/screen/state")
[ "$CODE" = "304" ] || fail "ETag 复验应为 304，实际 $CODE"
ok "screen /api/screen/state ETag 304"

CODE=$(curl -s -o /dev/null -w '%{http_code}' "$SCREEN/")
[ "$CODE" = "200" ] || fail "screen SPA HTTP $CODE"
ok "screen SPA index"

echo "== 通过 =="
