#!/usr/bin/env bash
# 将 .156 portal 侧的黑话语料同步到 .142 wscf-api（pipeline 热加载靠 mtime）。
set -euo pipefail
SRC=/home/wscf/wscf/config/slang_terms.json
REMOTE=xb@192.168.1.142
DST=/home/xb/wscf/config/slang_terms.json
SSH="ssh -o StrictHostKeyChecking=no -o BatchMode=yes -o ConnectTimeout=3"
[ -f "$SRC" ] || exit 0
LOCAL=$(sha256sum "$SRC" | awk '{print $1}')
REMOTE_HASH=$($SSH "$REMOTE" "sha256sum $DST 2>/dev/null | cut -d\" \" -f1" 2>/dev/null || true)
[ "$LOCAL" = "$REMOTE_HASH" ] && exit 0
scp -q -o StrictHostKeyChecking=no -o BatchMode=yes -o ConnectTimeout=3 "$SRC" "$REMOTE:/tmp/slang_terms.json.new"
$SSH "$REMOTE" "mkdir -p /home/xb/wscf/config && mv /tmp/slang_terms.json.new $DST"
logger -t wscf-slang-sync "synced $SRC -> $REMOTE:$DST"
