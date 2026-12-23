#!/usr/bin/env bash
# F-001 模型上线控制：开发机 -> 中心机 .156 部署（4 个后端 py + admin 构建产物）。
#
# 传输方式：paramiko（本机 OpenSSH 客户端不可用/未配 key，禁止依赖 ssh/scp/rsync 免密）。
#   - 本机 Python 默认 .venv-portal/bin/python（已装 paramiko 5.1.0）
#   - SSH 口令只从环境变量 NODE_PASSWORD 读取；不写死、不回显
#   - 远端重启 portal 优先 kill 自己的 uvicorn 进程（systemd Restart=always 自动拉起），
#     失败再退回 REMOTE_SUDO；sudo 口令只从 NODE_SUDO_PASSWORD 读取
#
# 用法：
#   NODE_PASSWORD='***' bash scripts/portal/deploy_model_control.sh --build
#   bash scripts/portal/deploy_model_control.sh --dry-run
#   bash scripts/portal/deploy_model_control.sh --rollback <备份目录>
#
# 环境变量：
#   NODE_HOST（192.168.1.156） NODE_USER（wscf） NODE_PORT（22）
#   NODE_PASSWORD（SSH 口令；本机没 key 时必须） NODE_KEY_FILE（可选私钥路径）
#   REMOTE_ROOT（/home/wscf/wscf） ADMIN_PORT（8501） REMOTE_UNIT（wscf-portal-admin）
#   REMOTE_SUDO（默认 "sudo -n"） NODE_SUDO_PASSWORD（可选，sudo -S 兜底）
#   SSH_OPTS（保留兼容；paramiko 模式不生效）
#   POLICE_ID / PASSWORD（登录自检；默认沿用仓库 demo 900001/123456，生产请覆盖）
#   WSCF_PY（本机 Python，默认 .venv-portal/bin/python）
#
# 备份：远端 $REMOTE_ROOT/.deploy_backup/modelctl-<时间戳>/（含 manifest.txt）；
#       失败自动回滚；--rollback 可手工恢复。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
NODE_HOST="${NODE_HOST:-192.168.1.156}"
NODE_USER="${NODE_USER:-wscf}"
NODE_PORT="${NODE_PORT:-22}"
REMOTE_ROOT="${REMOTE_ROOT:-/home/wscf/wscf}"
ADMIN_PORT="${ADMIN_PORT:-8501}"
REMOTE_UNIT="${REMOTE_UNIT:-wscf-portal-admin}"
REMOTE_SUDO="${REMOTE_SUDO:-sudo -n}"
SSH_OPTS="${SSH_OPTS:-}"
# 仓库现有 demo 登录账号（与 scripts/portal/smoke_test.sh 一致，不是生产账号）；生产部署请用环境变量覆盖。
POLICE_ID="${POLICE_ID:-900001}"
PASSWORD="${PASSWORD:-123456}"
PY="${WSCF_PY:-$ROOT/.venv-portal/bin/python}"
LOCAL_DIST="$ROOT/web/apps/admin/dist"
PY_FILES="app/portal/main.py
app/portal/config.py
app/portal/api/models.py
app/portal/api/model_control.py"

BUILD=0
DRY_RUN=0
ROLLBACK_DIR=""

usage() {
  cat <<'EOF'
用法：
  bash scripts/portal/deploy_model_control.sh [--build] [--dry-run]
  bash scripts/portal/deploy_model_control.sh --rollback <备份目录> [--dry-run]

参数：
  --build            部署前执行 pnpm --filter @wscf/admin build
  --dry-run          只打印动作，不连接远端、不落盘
  --rollback <目录>  恢复远端备份并重启（目录可为绝对路径、~/ 开头、
                     或 .deploy_backup 下的 modelctl-<时间戳> 名字）
  -h, --help         显示本帮助

说明：
  1) 远端操作走 paramiko，不依赖本机 ssh/scp/rsync；
  2) SSH 口令只从 NODE_PASSWORD 读，sudo 口令只从 NODE_SUDO_PASSWORD 读，均不回显；
  3) 提供 4 个后端 py + 构建好的 dist；远端先备份再上传，失败自动回滚；
  4) 重启优先 kill uvicorn（systemd Restart=always 拉起），失败才用 REMOTE_SUDO。
EOF
}

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
log() { printf '[deploy] %s\n' "$*"; }
warn() { printf '[deploy][WARN] %s\n' "$*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --build)
      BUILD=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --rollback)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        die "--rollback 需要备份目录参数"
      fi
      ROLLBACK_DIR="$2"
      shift 2
      ;;
    --rollback=*)
      ROLLBACK_DIR="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知参数：$1（用 --help 查看用法）"
      ;;
  esac
done

if [ "$DRY_RUN" = 1 ]; then
  log "== DRY-RUN：不连接远端、不写任何文件 =="
  log "目标      ：$NODE_USER@$NODE_HOST:$NODE_PORT  REMOTE_ROOT=$REMOTE_ROOT"
  log "本机 Python：$PY（paramiko 传输；不依赖 ssh/scp/rsync 免密）"
  if [ -n "$SSH_OPTS" ]; then
    warn "SSH_OPTS 在 paramiko 模式下不生效；连接参数用 NODE_PORT/NODE_PASSWORD/NODE_KEY_FILE。"
  fi
  if [ -n "$ROLLBACK_DIR" ]; then
    log "模式      ：回滚"
    log "  1) paramiko 连接（口令只从 NODE_PASSWORD 读；dry-run 不连接）"
    log "  2) 校验远端备份清单：$ROLLBACK_DIR/manifest.txt"
    log "  3) 按 manifest 恢复 present 项、删除 absent 项到 $REMOTE_ROOT"
    log "  4) kill uvicorn 主进程（systemd 拉起）；失败才用 '$REMOTE_SUDO systemctl restart $REMOTE_UNIT'"
    log "  5) 等 curl http://127.0.0.1:$ADMIN_PORT/api/health；登录后打印 /api/models/status 的 groups"
  else
    log "模式      ：部署"
    if [ "$BUILD" = 1 ]; then
      log "  0) ( cd web && pnpm --filter @wscf/admin build )"
    else
      log "  0) 跳过构建，复用 $LOCAL_DIST（不存在会在真实执行时报错）"
    fi
    log "  1) paramiko 连接 $NODE_USER@$NODE_HOST:$NODE_PORT"
    log "  2) 远端备份 -> $REMOTE_ROOT/.deploy_backup/modelctl-<时间戳>/："
    while IFS= read -r rel; do
      if [ -n "$rel" ]; then
        log "       - $rel"
      fi
    done <<< "$PY_FILES"
    log "       - web-dist/admin"
    log "  3) 上传 4 个 py（SFTP）与 dist（tar.gz 流解包，等价 rsync --delete）"
    log "  4) 重启：kill -TERM 自己的 uvicorn 主进程（systemd Restart=always 拉起），失败退回 $REMOTE_SUDO systemctl restart $REMOTE_UNIT"
    log "  5) 自检：curl 127.0.0.1:$ADMIN_PORT/api/health；登录后 /api/models/status 断言 groups 含 m7b/mcpu/medge"
    log "  6) 任一步失败：自动回滚备份并重启，然后非 0 退出"
  fi
  log ""
  log "真实执行所需：NODE_PASSWORD（SSH；本机无 key 时必填）、可选 NODE_SUDO_PASSWORD；两者均不落盘、不回显。"
  exit 0
fi

if [ "$BUILD" = 1 ]; then
  command -v pnpm >/dev/null 2>&1 || die "未找到 pnpm：请在开发机安装 pnpm，或去掉 --build 手工构建 dist"
  log "构建 admin：pnpm --filter @wscf/admin build"
  ( cd "$ROOT/web" && pnpm --filter @wscf/admin build )
else
  log "跳过构建，复用现有 dist：$LOCAL_DIST"
fi

[ -x "$PY" ] || die "本机 Python 不可执行：$PY（可用 WSCF_PY 指定）"
if ! "$PY" -c 'import paramiko' >/dev/null 2>&1; then
  die "本机 Python 缺少 paramiko：$PY（应使用 .venv-portal/bin/python，已装 paramiko 5.1.0）"
fi

MISSING_FILES=()
while IFS= read -r rel; do
  if [ -n "$rel" ] && [ ! -f "$ROOT/$rel" ]; then
    MISSING_FILES+=("$rel")
  fi
done <<< "$PY_FILES"
if [ "${#MISSING_FILES[@]}" -gt 0 ]; then
  printf '[deploy][FAIL] 后端文件缺失（等待子代理 A 合并后再部署）：\n' >&2
  printf '  %s\n' "${MISSING_FILES[@]}" >&2
  exit 1
fi

[ -d "$LOCAL_DIST" ] || die "前端构建产物不存在：$LOCAL_DIST（加 --build 或先 pnpm --filter @wscf/admin build）"
[ -f "$LOCAL_DIST/index.html" ] || die "$LOCAL_DIST 缺少 index.html，构建产物不完整"

if [ -n "$ROLLBACK_DIR" ]; then
  DEPLOY_MODE="rollback"
else
  DEPLOY_MODE="deploy"
fi

export NODE_HOST NODE_USER NODE_PORT REMOTE_ROOT ADMIN_PORT REMOTE_UNIT REMOTE_SUDO SSH_OPTS
export LOCAL_ROOT="$ROOT"
export LOCAL_DIST
export LOCAL_PY="$PY"
export WSCF_DEPLOY_MODE="$DEPLOY_MODE"
export WSCF_DEPLOY_BACKUP_DIR="$ROLLBACK_DIR"
export WSCF_DEPLOY_PY_FILES="$PY_FILES"
export POLICE_ID PASSWORD
export NODE_PASSWORD="${NODE_PASSWORD:-}"
export NODE_KEY_FILE="${NODE_KEY_FILE:-}"
export NODE_SUDO_PASSWORD="${NODE_SUDO_PASSWORD:-}"
export WSCF_DEPLOY_MAX_WAIT="${WSCF_DEPLOY_MAX_WAIT:-30}"

log "远端阶段开始：$NODE_USER@$NODE_HOST:$NODE_PORT（paramiko）"
set +e
"$PY" - <<'PYTHON'
import io
import json
import os
import shlex
import socket
import sys
import tarfile
import time
import traceback


def env(name, default=""):
    value = os.environ.get(name)
    if value is None or not str(value).strip():
        return default
    return str(value).strip()


LOG_PREFIX = "[deploy]"


def log(message):
    print("%s %s" % (LOG_PREFIX, message), flush=True)


def warn(message):
    print("%s[WARN] %s" % (LOG_PREFIX, message), file=sys.stderr, flush=True)


class DeployError(RuntimeError):
    pass


HOST = env("NODE_HOST", "192.168.1.156")
USER = env("NODE_USER", "wscf")
PORT = int(env("NODE_PORT", "22"))
REMOTE_ROOT = env("REMOTE_ROOT", "/home/wscf/wscf").rstrip("/")
ADMIN_PORT = env("ADMIN_PORT", "8501")
UNIT = env("REMOTE_UNIT", "wscf-portal-admin")
REMOTE_SUDO = env("REMOTE_SUDO", "sudo -n")
LOCAL_ROOT = env("LOCAL_ROOT", ".")
LOCAL_DIST = env("LOCAL_DIST", os.path.join(LOCAL_ROOT, "web/apps/admin/dist"))
LOCAL_PY = env("LOCAL_PY", ".venv-portal/bin/python")
PY_FILES = [line.strip() for line in env("WSCF_DEPLOY_PY_FILES").splitlines() if line.strip()]
POLICE_ID = env("POLICE_ID", "900001")
PASSWORD = env("PASSWORD", "123456")
NODE_KEY_FILE = env("NODE_KEY_FILE", "")
NODE_PASSWORD = os.environ.get("NODE_PASSWORD", "")
NODE_SUDO_PASSWORD = os.environ.get("NODE_SUDO_PASSWORD", "")
MODE = env("WSCF_DEPLOY_MODE", "deploy")
RAW_BACKUP_DIR = env("WSCF_DEPLOY_BACKUP_DIR", "")
WAIT_MAX = int(env("WSCF_DEPLOY_MAX_WAIT", "30"))
BACKUP_ROOT = REMOTE_ROOT + "/.deploy_backup"
NEW_BACKUP_DIR = BACKUP_ROOT + "/modelctl-" + time.strftime("%Y%m%d-%H%M%S")

BACKUP_SCRIPT = r'''set -euo pipefail
BACKUP_DIR="$1"
ROOT="$2"
shift 2
mkdir -p "$BACKUP_DIR"
: > "$BACKUP_DIR/manifest.txt"
for rel in "$@"; do
  if [ -e "$ROOT/$rel" ]; then
    mkdir -p "$BACKUP_DIR/$(dirname "$rel")"
    cp -a "$ROOT/$rel" "$BACKUP_DIR/$rel"
    printf 'present %s\n' "$rel" >> "$BACKUP_DIR/manifest.txt"
  else
    printf 'absent %s\n' "$rel" >> "$BACKUP_DIR/manifest.txt"
  fi
done
printf 'backup ok: %s\n' "$BACKUP_DIR"
'''

RESTORE_SCRIPT = r'''set -euo pipefail
DIR="$1"
ROOT="$2"
if [ ! -f "$DIR/manifest.txt" ]; then
  printf '缺少 manifest.txt: %s\n' "$DIR" >&2
  exit 1
fi
while read -r kind rel; do
  if [ -z "${kind:-}" ]; then
    continue
  fi
  case "$kind" in
    present)
      if [ ! -e "$DIR/$rel" ]; then
        printf '备份缺失: %s\n' "$DIR/$rel" >&2
        exit 1
      fi
      mkdir -p "$ROOT/$(dirname "$rel")"
      rm -rf "$ROOT/$rel"
      cp -a "$DIR/$rel" "$ROOT/$rel"
      printf 'restored %s\n' "$rel"
      ;;
    absent)
      if [ -e "$ROOT/$rel" ]; then
        rm -rf "$ROOT/$rel"
        printf 'removed %s\n' "$rel"
      fi
      ;;
    *)
      printf '未知 manifest 行: %s %s\n' "$kind" "$rel" >&2
      exit 1
      ;;
  esac
done < "$DIR/manifest.txt"
printf 'restore ok\n'
'''

client = None


def _exec(command, timeout=180, stdin_data=None):
    if client is None:
        raise DeployError("SSH 尚未连接")
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    if stdin_data is not None:
        if isinstance(stdin_data, str):
            stdin_data = stdin_data.encode("utf-8")
        stdin.write(stdin_data)
        try:
            stdin.channel.shutdown_write()
        except Exception:
            pass
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    return rc, out, err


def run_cmd(command, timeout=120, stdin_data=None):
    return _exec(command, timeout=timeout, stdin_data=stdin_data)


def run_script(script, args=(), timeout=300):
    command = "bash -s -- " + " ".join(shlex.quote(str(item)) for item in args)
    return _exec(command, timeout=timeout, stdin_data=script)


def connect():
    global client
    client = paramiko.SSHClient()
    try:
        client.load_system_host_keys()
    except Exception:
        pass
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {
        "hostname": HOST,
        "port": PORT,
        "username": USER,
        "timeout": 10,
        "banner_timeout": 15,
        "auth_timeout": 15,
        "allow_agent": True,
        "look_for_keys": True,
    }
    if NODE_PASSWORD:
        kwargs["password"] = NODE_PASSWORD
    if NODE_KEY_FILE:
        kwargs["key_filename"] = NODE_KEY_FILE
    log("连接 %s@%s:%s（paramiko）" % (USER, HOST, PORT))
    try:
        client.connect(**kwargs)
    except paramiko.AuthenticationException:
        raise DeployError(
            "SSH 认证失败：本机可能未配 key，也未提供 NODE_PASSWORD。\n"
            "  1) 提供口令（只从环境变量读，不落盘不回显）：NODE_PASSWORD='...' bash scripts/portal/deploy_model_control.sh --build\n"
            "  2) 或用 DSH ssh 工具（已配置 node=wscf@192.168.1.156）上传 4 个 py 与 dist 后，按 SOP 手工重启/自检，\n"
            "  3) 或手工 rsync/scp 分发；本脚本不内置任何口令。"
        )
    except (socket.timeout, TimeoutError):
        raise DeployError("连接 %s:%s 超时：确认 .156 在线、22 端口可达。" % (HOST, PORT))
    except Exception as exc:
        raise DeployError(
            "SSH 连接失败：%s: %s\n  本机 OpenSSH 不可用/未配 key 时请提供 NODE_PASSWORD；或改用 DSH ssh 工具/手工方式。"
            % (type(exc).__name__, exc)
        )
    log("SSH 连接成功")


def resolve_backup_dir(raw):
    if not raw:
        raise DeployError("--rollback 需要备份目录参数")
    if raw.startswith("~/"):
        return "/home/" + USER + "/" + raw[2:]
    if raw.startswith("/"):
        return raw
    if raw.startswith("modelctl-"):
        return BACKUP_ROOT + "/" + raw
    return REMOTE_ROOT + "/" + raw


def require_layout():
    target = REMOTE_ROOT + "/app/portal"
    rc, out, err = run_cmd("test -d " + shlex.quote(target), timeout=20)
    if rc != 0:
        raise DeployError("远端目录不存在：%s（确认 REMOTE_ROOT=%s）" % (target, REMOTE_ROOT))
    log("远端目录检查通过：%s" % target)


def make_backup(directory):
    log("远端备份 → " + directory)
    rels = list(PY_FILES) + ["web-dist/admin"]
    rc, out, err = run_script(BACKUP_SCRIPT, [directory, REMOTE_ROOT] + rels)
    if rc != 0:
        raise DeployError("远端备份失败：" + (err.strip() or out.strip())[-300:])
    log("备份完成（manifest.txt 已写入）")


def restore_backup(directory):
    log("恢复备份 ← " + directory)
    rc, out, err = run_script(RESTORE_SCRIPT, [directory, REMOTE_ROOT])
    if rc != 0:
        raise DeployError("恢复备份失败：" + (err.strip() or out.strip())[-300:])
    for line in out.splitlines():
        if line.strip():
            log("  " + line.strip())
    log("文件已恢复")


def upload_python_files():
    sftp = client.open_sftp()
    try:
        for rel in PY_FILES:
            local_path = os.path.join(LOCAL_ROOT, rel)
            remote_path = REMOTE_ROOT + "/" + rel
            if not os.path.isfile(local_path):
                raise DeployError("本机缺少文件：" + local_path)
            log("上传 " + rel)
            sftp.put(local_path, remote_path)
            try:
                sftp.chmod(remote_path, 0o644)
            except Exception:
                pass
    finally:
        sftp.close()


def upload_dist():
    if not os.path.isdir(LOCAL_DIST):
        raise DeployError("本机 dist 不存在：" + LOCAL_DIST)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in sorted(os.listdir(LOCAL_DIST)):
            archive.add(os.path.join(LOCAL_DIST, name), arcname=name)
    payload = buffer.getvalue()
    dest = REMOTE_ROOT + "/web-dist/admin"
    log("上传 dist（%d 字节）→ %s（先清空，等价 rsync --delete）" % (len(payload), dest))
    rc, out, err = run_cmd(
        "rm -rf " + shlex.quote(dest) + " && mkdir -p " + shlex.quote(dest),
        timeout=60,
    )
    if rc != 0:
        raise DeployError("远端清理 dist 目录失败：" + (err.strip() or out.strip())[-300:])
    rc, out, err = run_cmd("tar -xzf - -C " + shlex.quote(dest), timeout=180, stdin_data=payload)
    if rc != 0:
        raise DeployError("远端解包 dist 失败（远端需要 tar）：" + (err.strip() or out.strip())[-300:])
    log("dist 上传完成")


UVICORN_FILTER = "[u]vicorn app.portal.main:app.*--port " + ADMIN_PORT


def restart_policy():
    rc, out, err = run_cmd(
        "systemctl show " + shlex.quote(UNIT) + " -p Restart --value", timeout=20
    )
    return out.strip() if rc == 0 else ""


def kill_uvicorn():
    policy = restart_policy()
    if policy and policy != "always":
        warn("远端 %s 的 Restart=%s（非 always）：跳过 kill，改用 sudo 兜底" % (UNIT, policy))
        return False
    command = "pgrep -u " + shlex.quote(USER) + " -f " + shlex.quote(UVICORN_FILTER)
    rc, out, err = run_cmd(command, timeout=20)
    pids = [token.strip() for token in out.split() if token.strip().isdigit()]
    if not pids:
        warn("未找到运行中的 uvicorn 进程（可能已停止），尝试重启兜底")
        return False
    log("kill -TERM uvicorn 主进程 pids=%s（systemd Restart=always 将自动拉起）" % ",".join(pids))
    run_cmd("kill -TERM " + " ".join(pids), timeout=20)
    return True


def restart_with_sudo():
    if NODE_SUDO_PASSWORD:
        log("使用 NODE_SUDO_PASSWORD 通过 sudo -S 重启（口令不回显）")
        rc, out, err = run_cmd(
            "sudo -S -p '' systemctl restart " + shlex.quote(UNIT),
            timeout=60,
            stdin_data=NODE_SUDO_PASSWORD + "\n",
        )
    else:
        rc, out, err = run_cmd(REMOTE_SUDO + " systemctl restart " + shlex.quote(UNIT), timeout=60)
    if rc != 0:
        warn("sudo 兜底重启失败；可在 .156 手工执行：sudo systemctl restart " + UNIT)
        return False
    return True


def wait_health(max_wait):
    url = "http://127.0.0.1:%s/api/health" % ADMIN_PORT
    probe = "curl -sf --max-time 2 " + shlex.quote(url)
    deadline = time.time() + max_wait
    while time.time() < deadline:
        rc, out, err = run_cmd(probe, timeout=10)
        if rc == 0 and out.strip():
            return True
        time.sleep(1)
    return False


def restart_and_wait():
    if kill_uvicorn():
        if wait_health(WAIT_MAX):
            return
        warn("kill 后 %ss 内 /api/health 未恢复，尝试 sudo 兜底" % WAIT_MAX)
    elif wait_health(5):
        return
    if restart_with_sudo():
        if wait_health(WAIT_MAX):
            return
    if wait_health(10):
        return
    raise DeployError(
        "portal 重启后健康检查未通过：curl http://127.0.0.1:%s/api/health" % ADMIN_PORT
    )


def login_token():
    url = "http://127.0.0.1:%s/api/auth/login" % ADMIN_PORT
    body = json.dumps({"police_id": POLICE_ID, "password": PASSWORD})
    rc, out, err = run_cmd(
        "curl -sS --max-time 10 -X POST -H 'Content-Type: application/json' --data-binary @- "
        + shlex.quote(url),
        timeout=20,
        stdin_data=body,
    )
    if rc != 0:
        raise DeployError("登录请求失败：" + (err.strip() or out.strip())[-200:])
    try:
        payload = json.loads(out)
    except Exception:
        raise DeployError("登录返回不是 JSON：" + out.strip()[:200])
    token = payload.get("token")
    if not token:
        raise DeployError(
            "登录失败（返回无 token，检查 POLICE_ID/PASSWORD 环境变量）：" + out.strip()[:300]
        )
    return str(token)


def fetch_status(token):
    url = "http://127.0.0.1:%s/api/models/status?force=1" % ADMIN_PORT
    config = 'header = "Authorization: Bearer ' + token + '"\n'
    rc, out, err = run_cmd(
        "curl -sS --max-time 20 -K - " + shlex.quote(url),
        timeout=30,
        stdin_data=config,
    )
    if rc != 0 or not out.strip():
        rc, out, err = run_cmd(
            "curl -sS --max-time 20 -H " + shlex.quote("Authorization: Bearer " + token) + " " + shlex.quote(url),
            timeout=30,
        )
    if rc != 0:
        raise DeployError("GET /api/models/status 失败：" + (err.strip() or out.strip())[-200:])
    try:
        return json.loads(out)
    except Exception:
        raise DeployError("/api/models/status 返回不是 JSON：" + out.strip()[:200])


def assert_groups(status):
    groups = status.get("groups")
    if not isinstance(groups, list) or not groups:
        raise DeployError(
            "响应缺少 groups 数组：部署可能未生效（检查 4 个 py 是否上传、portal 是否重启）"
        )
    ids = set()
    summary = []
    for item in groups:
        if not isinstance(item, dict):
            continue
        ids.add(str(item.get("id")))
        summary.append("%s=%s" % (item.get("id"), item.get("state")))
    missing = {"m7b", "mcpu", "medge"} - ids
    if missing:
        raise DeployError("groups 缺少：" + ",".join(sorted(missing)))
    log("groups 断言通过：" + ", ".join(summary))


def verify_after_restart():
    log("等待 /api/health 就绪（最多 %ss）" % WAIT_MAX)
    if not wait_health(WAIT_MAX):
        raise DeployError("健康检查未通过：curl http://127.0.0.1:%s/api/health" % ADMIN_PORT)
    token = login_token()
    status = fetch_status(token)
    assert_groups(status)
    log("登录与 groups 自检通过")


def deploy():
    log("本次备份目录：" + NEW_BACKUP_DIR)
    made_backup = False
    try:
        require_layout()
        make_backup(NEW_BACKUP_DIR)
        made_backup = True
        upload_python_files()
        upload_dist()
        restart_and_wait()
        verify_after_restart()
    except Exception as exc:
        warn("部署失败：" + str(exc))
        if made_backup:
            warn("开始自动回滚 ← " + NEW_BACKUP_DIR)
            try:
                restore_backup(NEW_BACKUP_DIR)
                restart_and_wait()
                if wait_health(WAIT_MAX):
                    warn("自动回滚完成，portal 已恢复健康；备份目录保留：" + NEW_BACKUP_DIR)
                else:
                    warn("文件已回滚，但健康检查未通过，请手工检查：" + NEW_BACKUP_DIR)
            except Exception as rollback_exc:
                warn("自动回滚失败：" + str(rollback_exc))
                warn("请按 SOP 手工恢复：备份目录 " + NEW_BACKUP_DIR)
        raise
    log("")
    log("部署完成：")
    log("  后端代码：" + REMOTE_ROOT + "/app/portal/{main,config}.py、api/{models,model_control}.py")
    log("  前端产物：" + REMOTE_ROOT + "/web-dist/admin")
    log("  本次备份：" + NEW_BACKUP_DIR)
    log("  回滚命令：bash scripts/portal/deploy_model_control.sh --rollback " + NEW_BACKUP_DIR)
    log("  下一步  ：在 .156 执行 bash scripts/portal/modelctl_unlock.sh unlock 解锁按钮；")
    log("            再跑 bash scripts/portal/verify_model_control.sh 做只读验收。")


def rollback():
    directory = resolve_backup_dir(RAW_BACKUP_DIR)
    log("回滚目标：" + directory)
    rc, out, err = run_cmd("test -f " + shlex.quote(directory + "/manifest.txt"), timeout=20)
    if rc != 0:
        raise DeployError("备份目录缺少 manifest.txt：" + directory)
    restore_backup(directory)
    restart_and_wait()
    verify_after_restart()
    log("回滚完成：" + directory)


def main():
    connect()
    if MODE == "rollback":
        rollback()
    else:
        deploy()


try:
    import paramiko
except Exception as exc:
    print("%s[FAIL] 本机 Python（%s）无法 import paramiko：%s" % (LOG_PREFIX, LOCAL_PY, exc), file=sys.stderr, flush=True)
    print("  请使用仓库自带的 .venv-portal/bin/python（已装 paramiko 5.1.0），或安装 paramiko 后重试。", file=sys.stderr, flush=True)
    sys.exit(4)

try:
    main()
except DeployError as exc:
    print("%s[FAIL] %s" % (LOG_PREFIX, exc), file=sys.stderr, flush=True)
    sys.exit(1)
except SystemExit:
    raise
except Exception:
    traceback.print_exc()
    sys.exit(1)
finally:
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
PYTHON
RC=$?
set -e
if [ "$RC" -ne 0 ]; then
  warn "部署流程失败（退出码 $RC）；若已建立备份，脚本已尝试自动回滚，详见上方输出。"
  exit "$RC"
fi
log "部署脚本正常结束。"
