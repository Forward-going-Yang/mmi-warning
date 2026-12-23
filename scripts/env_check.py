#!/usr/bin/env python3
"""WSCF 软件运行环境自检（不检测服务，只查环境）。

在算法开发机本地运行，检查：
  - 本机：OS/内核/Python/venv/依赖/Node/pnpm/git 分支与工作区/配置/目录权限/sudo/locale/时间同步
  - 远程：中心(.142)与边缘(.156) 的 Python/venv/配置/目录权限/sudo（SSH 只读）

不检查任何服务接口/端口/模型加载；只查“软件运行环境”。

不启动服务、不加载模型、不写库、不联网公网。

用法：
  python3 scripts/env_check.py                # 本地 + 默认远程 center=xb@192.168.1.142 edge=wscf@192.168.1.156
  python3 scripts/env_check.py --no-remote    # 只查本机
  python3 scripts/env_check.py --remote center=xb@192.168.1.142,edge=wscf@192.168.1.156
  python3 scripts/env_check.py --key ~/.ssh/id_ed25519
  python3 scripts/env_check.py --ssh-interactive   # 免密未配置时，手动输 SSH 密码（不落盘）
  python3 scripts/env_check.py --pace 0.12         # 调整逐项扫描动效节奏
  python3 scripts/env_check.py --fast              # 关闭动效

退出码：0 全部 PASS/WARN；1 存在 FAIL。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REMOTES = "center=xb@192.168.1.142,edge=wscf@192.168.1.156"

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
COLORS = {PASS: "\033[32m", WARN: "\033[33m", FAIL: "\033[31m", "DIM": "\033[2m", "RESET": "\033[0m"}

results: list[tuple[str, str, str, str]] = []  # (status, group, item, detail)
SSH_INTERACTIVE = False
TTY = sys.stdout.isatty()
PACE = 0.18
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_frame = 0
_last_group = ""
SSH_TMP_PREFIX = "/tmp/wscf-env-ssh"


def _cleanup_ssh() -> None:
    import glob
    for path in glob.glob(SSH_TMP_PREFIX + "-*"):
        try:
            os.unlink(path)
        except OSError:
            pass


import atexit  # noqa: E402

atexit.register(_cleanup_ssh)


def color(text: str, name: str) -> str:
    if not sys.stdout.isatty():
        return text
    return COLORS[name] + text + COLORS["RESET"]


def record(status: str, group: str, item: str, detail: str = "") -> None:
    global _frame, _last_group
    if group != _last_group:
        print("\n[" + group + "]")
        _last_group = group
    if TTY and PACE > 0:
        # 短暂“扫描”动画：让检查过程可见，不是瞬间刷出结果。
        for offset in (0, 1):
            frame = SPIN[(_frame + offset) % len(SPIN)]
            sys.stdout.write("\r  " + frame + " " + item.ljust(18))
            sys.stdout.flush()
            time.sleep(PACE / 2.0)
        _frame += 1
        sys.stdout.write("\r" + " " * 40 + "\r")
    results.append((status, group, item, detail))
    print("  " + color(status, status) + " " + item.ljust(18) + detail)


def run(cmd: list[str] | str, timeout: float = 5.0, shell: bool = False) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            shell=shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            text=True,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 127, str(exc)


def check_cmd(group: str, item: str, cmd: list[str] | str, want: str = "", shell: bool = False) -> None:
    code, out = run(cmd, shell=shell)
    if code != 0:
        record(FAIL, group, item, out[:160] or "命令失败")
        return
    if want and want not in out:
        record(FAIL, group, item, "输出不符合预期: " + out[:120])
        return
    record(PASS, group, item, out.splitlines()[0][:120] if out else "")



def check_local() -> None:
    # 系统
    release = Path("/etc/os-release")
    if release.exists():
        text = release.read_text(encoding="utf-8", errors="ignore")
        name = next((ln.split("=", 1)[1].strip().strip('"') for ln in text.splitlines() if ln.startswith("PRETTY_NAME=")), "")
        record(PASS, "系统", "操作系统", name or "已读取 /etc/os-release")
    else:
        record(FAIL, "系统", "操作系统", "缺少 /etc/os-release")
    check_cmd("系统", "内核", ["uname", "-r"])
    check_cmd("系统", "架构", ["uname", "-m"])

    # 运行时
    code, out = run(["python3", "--version"])
    if code == 0:
        ver = out.replace("Python ", "")
        record(PASS if tuple(int(x) for x in ver.split(".")[:2]) >= (3, 10) else FAIL, "运行时", "Python", ver)
    else:
        record(FAIL, "运行时", "Python", "python3 不可用")

    venv = ROOT / ".venv" / "bin" / "python"
    record(PASS if venv.exists() else FAIL, "运行时", "中心 venv", str(venv) if venv.exists() else "缺少 .venv/bin/python")
    venv_portal = ROOT / ".venv-portal" / "bin" / "python"
    record(PASS if venv_portal.exists() else WARN, "运行时", "portal venv", str(venv_portal) if venv_portal.exists() else "缺少 .venv-portal（portal 测试用）")

    dep_ok = None
    dep_detail = ""
    for candidate in (venv, venv_portal):
        if not candidate.exists():
            continue
        code, out = run([str(candidate), "-c", "import fastapi,uvicorn,numpy;print('deps ok')"])
        if code == 0:
            dep_ok = True
            dep_detail = "fastapi/uvicorn/numpy 可导入（" + str(candidate.parent.parent.name) + "）"
            break
        dep_detail = out.splitlines()[-1][:100] if out else "导入失败"
    if dep_ok:
        record(PASS, "运行时", "核心依赖", dep_detail)
    else:
        record(FAIL, "运行时", "核心依赖", dep_detail or "未找到可用 venv")

    check_cmd("运行时", "Node", ["node", "--version"])
    check_cmd("运行时", "pnpm", ["pnpm", "--version"])

    # 代码与配置
    repo = ROOT
    record(PASS if repo.exists() else FAIL, "代码", "仓库路径", str(repo))
    code, out = run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"])
    record(PASS if code == 0 else FAIL, "代码", "分支", out[:80] if code == 0 else "不是 git 仓库")
    code, out = run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"])
    record(PASS if code == 0 else FAIL, "代码", "HEAD", out[:40] if code == 0 else "无法读取 HEAD")
    code, out = run(["git", "-C", str(repo), "status", "--porcelain"])
    if code != 0:
        record(WARN, "代码", "工作区", "无法读取 git status")
    elif out.strip():
        record(WARN, "代码", "工作区", f"有 {len(out.splitlines())} 个未提交改动")
    else:
        record(PASS, "代码", "工作区", "干净")

    for rel, label in (("config/config.yaml", "config.yaml"), ("edge.yaml", "edge.yaml"), ("config/portal.env", "portal.env")):
        path = ROOT / rel
        record(PASS if path.exists() else WARN, "配置", label, str(path.relative_to(ROOT)) if path.exists() else "未找到")

    for rel in ("logs", "data", ".deploy-build"):
        path = ROOT / rel
        if not path.exists():
            record(WARN, "权限", rel + " 目录", "不存在")
            continue
        probe = path / ".env_check_probe"
        try:
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            record(PASS, "权限", rel + " 可写", str(path.relative_to(ROOT)))
        except Exception as exc:  # noqa: BLE001
            record(FAIL, "权限", rel + " 可写", str(exc)[:100])

    # 环境变量 / 时间
    record(PASS if "UTF-8" in os.environ.get("LANG", "").upper() else WARN, "环境", "locale", os.environ.get("LANG", "(空)"))
    code, out = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    if code == 0:
        record(PASS if out.strip() == "yes" else WARN, "环境", "时间同步", out.strip())
    else:
        record(WARN, "环境", "时间同步", "timedatectl 不可用")

    # sudo 规则（只读检查，不执行提权命令）
    code, out = run(["sudo", "-n", "-l"], timeout=4.0)
    if code == 0:
        hit = any(word in out for word in ("m7b", "mcpu", "medge", "wscf"))
        record(PASS if hit else WARN, "提权", "sudoers 模型控制", "已配置免密规则" if hit else "sudo 可用但未见模型启停规则")
    else:
        record(WARN, "提权", "sudoers 模型控制", "sudo -n -l 不可用（可能需密码）")

    # 不检查服务端口/接口——按用户要求只查软件运行环境。


def parse_remotes(text: str) -> list[tuple[str, str]]:
    targets = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            name, spec = part.split("=", 1)
        else:
            name, spec = part.split("@", 1)[1] if "@" in part else part, part
        targets.append((name.strip(), spec.strip()))
    return targets


def ssh(hostspec: str, key: str, remote_cmd: str, timeout: float = 6.0) -> tuple[int, str]:
    cmd = [
        "ssh",
        "-F", "/dev/null",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=4",
    ]
    if SSH_INTERACTIVE:
        # 交互模式：首次连接提示输入密码（不落盘），同机后续复用 ControlMaster。
        cmd += [
            "-o", "BatchMode=no",
            "-o", "NumberOfPasswordPrompts=1",
            "-o", "ControlMaster=auto",
            "-o", "ControlPath=" + SSH_TMP_PREFIX + "-%C",
            "-o", "ControlPersist=120",
        ]
    else:
        cmd += ["-o", "BatchMode=yes"]
    if key:
        cmd += ["-i", key]
    cmd += [hostspec, remote_cmd]
    return run(cmd, timeout=timeout)


def check_remote(name: str, hostspec: str, key: str) -> None:
    group = "远程/" + name
    probe_timeout = 120.0 if SSH_INTERACTIVE else 5.0
    code, out = ssh(hostspec, key, "echo ok", timeout=probe_timeout)
    if code != 0 or "ok" not in out:
        record(FAIL, group, "SSH 连通", (out or "ssh 失败")[:120])
        return
    record(PASS, group, "SSH 连通", hostspec)

    checks = [
        ("Python", "python3 --version 2>&1"),
        ("中心 venv", "test -x ~/wscf/.venv/bin/python && echo yes || echo no"),
        ("config.yaml", "test -f ~/wscf/config/config.yaml && echo yes || echo no"),
        ("edge.yaml", "test -f ~/wscf/edge.yaml && echo yes || echo no"),
        ("日志可写", "test -w ~/wscf/logs && echo yes || echo no"),
        ("sudo 规则", "sudo -n -l 2>/dev/null | grep -Ec 'm7b|mcpu|medge|wscf' || true"),
    ]
    for item, cmd in checks:
        code, out = ssh(hostspec, key, cmd, timeout=(120.0 if SSH_INTERACTIVE else 6.0))
        line = (out or "").splitlines()[0][:100] if out else ""
        if item == "sudo 规则":
            ok = bool(line.strip().isdigit() and int(line.strip()) > 0)
        else:
            ok = code == 0 and "no" not in line.lower()
        record(PASS if ok else WARN, group, item, line or "无输出")


def main() -> int:
    parser = argparse.ArgumentParser(description="WSCF 软件运行环境自检")
    parser.add_argument("--no-remote", action="store_true", help="只检查本机")
    parser.add_argument("--remote", default=os.environ.get("WSCF_ENV_REMOTE", DEFAULT_REMOTES), help="远程目标 name=user@host,...")
    parser.add_argument("--key", default=os.environ.get("WSCF_ENV_SSH_KEY", ""), help="SSH 私钥路径")
    parser.add_argument("--ssh-interactive", action="store_true", help="允许 SSH 交互输入密码（不落盘，ControlMaster 复用）")
    parser.add_argument("--pace", type=float, default=0.18, help="每项扫描动画时长（秒），0 关闭")
    parser.add_argument("--fast", action="store_true", help="关闭动画，最快输出")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    global SSH_INTERACTIVE, PACE
    SSH_INTERACTIVE = bool(args.ssh_interactive)
    PACE = 0.0 if args.fast else max(0.0, float(args.pace))
    if SSH_INTERACTIVE:
        print("SSH 交互模式：首次连接每台服务器会提示输入密码（不落盘）。")

    started = time.time()
    print("WSCF 软件运行环境自检")
    print("仓库:", ROOT)
    check_local()
    if not args.no_remote:
        for name, spec in parse_remotes(args.remote):
            check_remote(name, spec, args.key)

    if args.json:
        import json
        print(json.dumps([{"status": s, "group": g, "item": i, "detail": d} for s, g, i, d in results], ensure_ascii=False, indent=2))

    counts = {s: sum(1 for r in results if r[0] == s) for s in (PASS, WARN, FAIL)}
    elapsed = time.time() - started
    verdict = "通过" if counts[FAIL] == 0 else "存在异常"
    print("\n" + "=" * 60)
    print(f"结果：{verdict}  PASS {counts[PASS]} / WARN {counts[WARN]} / FAIL {counts[FAIL]}  耗时 {elapsed:.1f}s")
    if counts[FAIL]:
        print("修复建议：")
        for status, g, item, detail in results:
            if status == FAIL:
                print(f"  - {g} / {item}: {detail}")
    return 0 if counts[FAIL] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
