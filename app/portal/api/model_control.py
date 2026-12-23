"""模型组启停控制：按组异步执行中心/边缘的真实启动与关闭脚本。

接口契约见 plan/F-001-实现任务书.md §4：
- POST /models/control/groups/{group}/up|down -> 202 {job_id, group, action, state, started_at}
- GET  /models/control/jobs/{job_id}          -> 200 job 快照（含 output_tail，最后 200 行 / ≤32KB）
- GET  /models/control/unlock                 -> 200 {enabled}

任务书 §6.7 变更：job 快照新增 attempt（1=首次，2=发生过重试）；仅 action="up"
失败（非 0 退出 / 超时 / 执行器异常）自动重试 RETRY_MAX 次，down 不重试。
job 状态只存进程内存（portal 重启丢失可接受）；组状态一律以 GET /api/models/status
的真实探测为准，不信 job 返回值。执行命令只来自 GROUP_REGISTRY 常量，不拼接用户输入。
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Request

from ..auth import CurrentUser
from ..config import get_config
from ..errors import PortalError
from .common import now_ms

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/models/control", tags=["model-control"])

# 组 -> 卡片/执行位置/启停脚本/超时（契约 §3，只允许这 3 组）。
GROUP_REGISTRY: Dict[str, Dict[str, Any]] = {
    "m7b": {
        "cards": ["llm"],
        "host": "xb",
        "up": "/usr/local/bin/m7b",
        "down": "/usr/local/bin/m7b-down",
        "timeout_s": 200,
    },
    "mcpu": {
        "cards": ["asr", "emotion", "vector"],
        "host": "xb",
        "up": "/usr/local/bin/mcpu",
        "down": "/usr/local/bin/mcpu-down",
        "timeout_s": 140,
    },
    "medge": {
        "cards": ["kws", "aed"],
        "host": "local",
        "up": "/usr/local/bin/medge",
        "down": "/usr/local/bin/medge-down",
        "timeout_s": 110,
    },
}

OUTPUT_MAX_LINES = 200
OUTPUT_MAX_BYTES = 32 * 1024
JOB_HISTORY_MAX = 100
KILL_GRACE_S = 3.0
# 上线失败自动重试（任务书 §6.7）：仅 action == "up"；等待函数可被测试 monkeypatch。
RETRY_WAIT_S = 2.0
RETRY_MAX = 1
# 解锁文件内容为这些值（忽略大小写/首尾空白）时视为关闭。
UNLOCK_OFF_VALUES = frozenset({"", "0", "false", "off", "no"})

# 执行器签名：(host, path, timeout_s, out) -> 退出码；测试 monkeypatch 此入口。
Executor = Callable[[str, str, int, Deque[str]], int]


@dataclass
class Job:
    """一次组启停任务的运行快照（output 只保留最近 OUTPUT_MAX_LINES 行）。"""

    job_id: str
    group: str
    action: str
    attempt: int = 1
    state: str = "running"
    exit_code: Optional[int] = None
    output: Deque[str] = field(default_factory=lambda: deque(maxlen=OUTPUT_MAX_LINES))
    started_at: int = 0
    ended_at: Optional[int] = None
    # 默认执行器内部自行回收 Popen；字段保留给自定义执行器/调试使用。
    proc: Optional[subprocess.Popen] = None


_JOBS: Dict[str, Job] = {}
_BUSY: Dict[str, str] = {}
_LOCK = threading.Lock()


# ---------- 组与配置 ----------


def _group_entry(group: str) -> Tuple[str, Dict[str, Any]]:
    """规范化组名并返回 (组 id, 注册表项)；未知组抛 400 E_INVALID。"""
    key = str(group or "").strip().lower()
    spec = GROUP_REGISTRY.get(key)
    if spec is None:
        raise PortalError(
            "E_INVALID",
            "未知模型组：%s（可选：%s）" % (group, " / ".join(GROUP_REGISTRY)),
            400,
        )
    return key, spec


def _app_config(request: Request) -> Any:
    """取应用配置：优先 app.state.portal_config，回退 PortalState.config。"""
    config = getattr(request.app.state, "portal_config", None)
    if config is None:
        portal = getattr(request.app.state, "portal", None)
        config = getattr(portal, "config", None)
    if config is None:
        raise PortalError("E_INTERNAL", "服务配置未就绪", 500)
    return config


def _unlock_enabled(path_text: str) -> bool:
    """实时判断解锁 flag 文件：不存在或内容为假值即关闭（每次请求重新读）。"""
    raw = str(path_text or "").strip()
    if not raw:
        return False
    try:
        path = Path(raw).expanduser()
        if not path.exists():
            return False
        content = path.read_text(encoding="utf-8", errors="ignore").strip().lower()
    except OSError as exc:
        logger.warning("读取模型启停解锁文件失败 path=%s: %s", raw, exc)
        return False
    return content not in UNLOCK_OFF_VALUES


# ---------- 命令与执行器 ----------


def _build_command(host: str, path: str) -> List[str]:
    """构造启动命令：local 走 sudo -n，xb 走免密 ssh；host/path 只来自常量注册表。"""
    if host == "local":
        return ["sudo", "-n", path]
    if host == "xb":
        target = str(get_config().model_ctl_xb_target)
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            target,
            "sudo -n " + path,
        ]
    raise PortalError("E_INTERNAL", "未知执行主机：%s" % host, 500)


def _pump_lines(stream: Any, out: Deque[str]) -> None:
    """逐行读子进程输出写入 deque，job 运行中即可被查询。"""
    try:
        for line in stream:
            out.append(str(line).rstrip("\n"))
    except (OSError, ValueError) as exc:
        logger.debug("读取子进程输出失败: %s", exc)
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    """向子进程所在进程组发信号；进程组已消失时退回单进程发送。"""
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except OSError:
        try:
            proc.send_signal(sig)
        except OSError:
            pass


def _terminate_group(proc: subprocess.Popen) -> None:
    """先 SIGTERM 整个进程组，KILL_GRACE_S 秒后仍在则 SIGKILL。"""
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_S)
        return
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc, signal.SIGKILL)


def _run_process(command: Sequence[str], timeout_s: int, out: Deque[str]) -> int:
    """执行命令并实时收集输出；超时杀进程组并追加 [timeout N s]，返回退出码。"""
    proc = subprocess.Popen(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    reader = threading.Thread(
        target=_pump_lines, args=(proc.stdout, out), daemon=True, name="model-ctl-reader"
    )
    reader.start()
    timed_out = False
    exit_code: Optional[int]
    try:
        exit_code = proc.wait(timeout=max(1, int(timeout_s)))
    except subprocess.TimeoutExpired:
        timed_out = True
        out.append("[timeout %d s]" % int(timeout_s))
        logger.warning("model_ctl 命令超时（%ss），终止进程组: %s", timeout_s, command)
        _terminate_group(proc)
        try:
            exit_code = proc.wait(timeout=max(1.0, KILL_GRACE_S))
        except subprocess.TimeoutExpired:
            exit_code = -9
    reader.join(timeout=KILL_GRACE_S)
    if timed_out and exit_code == 0:
        exit_code = -int(signal.SIGTERM)
    return int(exit_code if exit_code is not None else -1)


def _default_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
    """真实执行脚本并返回退出码（测试统一 monkeypatch 模块级 _EXECUTOR）。"""
    return _run_process(_build_command(host, path), timeout_s, out)


def _retry_wait(seconds: float) -> None:
    """重试前等待；独立函数便于测试 monkeypatch，避免真的等 2 秒。"""
    time.sleep(max(0.0, float(seconds)))


_EXECUTOR: Executor = _default_executor


# ---------- job 生命周期 ----------


def _output_tail(lines: Iterable[str]) -> str:
    """最后 200 行输出拼接为字符串，按 UTF-8 截断到 32KB 以内。"""
    text = "\n".join(lines)
    if len(text.encode("utf-8")) <= OUTPUT_MAX_BYTES:
        return text
    return text.encode("utf-8")[-OUTPUT_MAX_BYTES:].decode("utf-8", errors="ignore")


def _job_payload(job: Job) -> Dict[str, Any]:
    """Job -> 接口响应体（契约 §4 字段，旧调用方不感知）。"""
    return {
        "job_id": job.job_id,
        "group": job.group,
        "action": job.action,
        "attempt": int(job.attempt),
        "state": job.state,
        "exit_code": job.exit_code,
        "output_tail": _output_tail(job.output),
        "started_at": job.started_at,
        "ended_at": job.ended_at,
    }


def _prune_jobs_locked() -> None:
    """_JOBS 超过 JOB_HISTORY_MAX 时淘汰最旧的已结束 job（运行中的不动）。"""
    while len(_JOBS) > JOB_HISTORY_MAX:
        victim = next((job_id for job_id, job in _JOBS.items() if job.state != "running"), None)
        if victim is None:
            break
        del _JOBS[victim]


def _finish_job(job: Job, exit_code: int) -> None:
    """写入 job 终态与结束时间，并释放该组锁。"""
    with _LOCK:
        job.exit_code = int(exit_code)
        job.state = "succeeded" if exit_code == 0 else "failed"
        job.ended_at = now_ms()
        job.proc = None
        _BUSY.pop(job.group, None)
    if job.state == "succeeded":
        logger.info(
            "model_ctl job=%s group=%s action=%s attempt=%s exit=%s 结束",
            job.job_id,
            job.group,
            job.action,
            job.attempt,
            job.exit_code,
        )
        return
    tail = " | ".join(list(job.output)[-3:])[:500]
    logger.warning(
        "model_ctl job=%s group=%s action=%s attempt=%s exit=%s 失败 tail=%s",
        job.job_id,
        job.group,
        job.action,
        job.attempt,
        job.exit_code,
        tail,
    )


def _run_job(job: Job, spec: Dict[str, Any]) -> None:
    """job 线程入口：执行脚本（up 失败自动重试一次）、记录结果、结束释放组锁。"""
    host = str(spec.get("host") or "local")
    path = str(spec.get("up") if job.action == "up" else spec.get("down") or "")
    timeout_s = int(spec.get("timeout_s") or 0)
    max_attempts = int(RETRY_MAX) + 1 if job.action == "up" else 1
    logger.info(
        "model_ctl job=%s group=%s action=%s 开始 host=%s timeout=%ss max_attempts=%d",
        job.job_id,
        job.group,
        job.action,
        host,
        timeout_s,
        max_attempts,
    )
    exit_code = -1
    try:
        for attempt in range(1, max_attempts + 1):
            job.attempt = attempt
            try:
                exit_code = int(_EXECUTOR(host, path, timeout_s, job.output))
            except Exception as exc:  # 执行器异常按失败处理（up 会触发重试）
                logger.warning(
                    "model_ctl job=%s group=%s 第 %d 次执行器异常: %s: %s",
                    job.job_id,
                    job.group,
                    attempt,
                    type(exc).__name__,
                    exc,
                )
                job.output.append("[executor error] %s: %s" % (type(exc).__name__, exc))
                exit_code = -1
            if exit_code == 0 or attempt >= max_attempts:
                break
            wait_text = "%g" % float(RETRY_WAIT_S)
            job.output.append(
                "[retry] 第 %d 次失败 exit=%s，%s 秒后自动重试" % (attempt, exit_code, wait_text)
            )
            logger.warning(
                "model_ctl job=%s group=%s action=%s 第 %d 次失败 exit=%s，%s 秒后自动重试",
                job.job_id,
                job.group,
                job.action,
                attempt,
                exit_code,
                wait_text,
            )
            _retry_wait(RETRY_WAIT_S)
    finally:
        _finish_job(job, exit_code)


def _start_group(group: str, action: str) -> Dict[str, Any]:
    """校验组、抢占组锁并启动 daemon 线程，立即返回 202 契约体。"""
    group_id, spec = _group_entry(group)
    with _LOCK:
        busy_job = _BUSY.get(group_id)
        if busy_job:
            raise PortalError(
                "E_BUSY",
                "该组已有任务在执行（job_id=%s），请等待完成" % busy_job,
                409,
            )
        job = Job(
            job_id=uuid.uuid4().hex[:16],
            group=group_id,
            action=action,
            started_at=now_ms(),
        )
        _JOBS[job.job_id] = job
        _BUSY[group_id] = job.job_id
        _prune_jobs_locked()
    thread = threading.Thread(
        target=_run_job,
        args=(job, spec),
        name="model-ctl-%s-%s" % (group_id, action),
        daemon=True,
    )
    thread.start()
    return {
        "job_id": job.job_id,
        "group": group_id,
        "action": action,
        "state": "running",
        "started_at": job.started_at,
    }


def _reset_state_for_tests() -> None:
    """清空 job 记录与组锁（仅测试用，避免用例相互污染）。"""
    with _LOCK:
        _JOBS.clear()
        _BUSY.clear()


# ---------- 路由 ----------


@router.post("/groups/{group}/up", status_code=202)
def start_group_up(group: str, user: CurrentUser) -> dict:
    """启动模型组：202 立即返回 running job；未知组 400，组内已有任务 409。"""
    return _start_group(group, "up")


@router.post("/groups/{group}/down", status_code=202)
def start_group_down(group: str, user: CurrentUser) -> dict:
    """关闭模型组：202 立即返回 running job；未知组 400，组内已有任务 409。"""
    return _start_group(group, "down")


@router.get("/jobs/{job_id}")
def get_job(job_id: str, user: CurrentUser) -> dict:
    """查询 job 快照；未知或已淘汰的 job 返回 404 E_NOT_FOUND。"""
    key = str(job_id or "").strip()
    with _LOCK:
        job = _JOBS.get(key)
        if job is None:
            raise PortalError("E_NOT_FOUND", "任务不存在或已过期：%s" % job_id, 404)
        return _job_payload(job)


@router.get("/unlock")
def get_unlock(request: Request, user: CurrentUser) -> dict:
    """实时读取解锁 flag 文件（不缓存）；true 时前端展示启停按钮。"""
    config = _app_config(request)
    return {"enabled": _unlock_enabled(str(getattr(config, "model_ctl_unlock_file", "") or ""))}
