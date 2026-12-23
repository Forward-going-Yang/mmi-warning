"""app.portal.api.model_control 的接口与执行器测试（不连 DB / 不触达真实 sudo/ssh）。

覆盖 plan/F-001-实现任务书.md §7 的 8 条矩阵：执行器统一 monkeypatch 模块级
_EXECUTOR，超时用例只运行本地 python 进程。运行方式（仓库根目录）::

    .venv-portal/bin/python -m pytest -q tests/test_model_control.py
"""

from __future__ import annotations

import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Deque, Dict, Iterator, List

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.portal import auth as portal_auth  # noqa: E402
from app.portal.api import model_control  # noqa: E402
from app.portal.api import models as models_api  # noqa: E402
from app.portal.config import PortalConfig  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


async def _portal_error_handler(request: Request, exc: PortalError) -> JSONResponse:
    """把 PortalError 转成契约错误体（与 app/portal/main.py 一致）。"""
    return JSONResponse(exc.payload(), status_code=exc.status)


@pytest.fixture()
def lock_state() -> Iterator[None]:
    """每个用例前后清空 job 记录与组锁，保证可重复。"""
    model_control._reset_state_for_tests()
    yield
    model_control._reset_state_for_tests()


@pytest.fixture()
def client(tmp_path: Path, lock_state: None) -> Iterator[TestClient]:
    """组装最小测试 app（不跑 lifespan，不连 DB/SSH）。"""
    config = PortalConfig(model_ctl_unlock_file=str(tmp_path / "live_control.on"))
    app = FastAPI()
    app.state.portal_config = config
    app.state.portal = SimpleNamespace(config=config, db=SimpleNamespace())
    app.add_exception_handler(PortalError, _portal_error_handler)
    app.include_router(model_control.router, prefix="/api")
    app.include_router(models_api.router, prefix="/api")
    app.dependency_overrides[portal_auth.current_user] = lambda: {
        "user_id": "U-000001",
        "police_id": "900001",
        "role": "root",
    }
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """全局把重试等待替换为 no-op，任何用例都不会真的等 2 秒（用例可再覆盖）。"""
    monkeypatch.setattr(model_control, "_retry_wait", lambda seconds: None)


def _wait_job(client: TestClient, job_id: str, timeout_s: float = 5.0) -> Dict[str, Any]:
    """轮询 job 直到离开 running（最多等 timeout_s，避免固定 sleep）。"""
    deadline = time.monotonic() + timeout_s
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = client.get("/api/models/control/jobs/%s" % job_id)
        assert response.status_code == 200
        last = response.json()
        if last["state"] != "running":
            return last
        time.sleep(0.02)
    raise AssertionError("job %s 在 %ss 内未结束: %s" % (job_id, timeout_s, last))


def _install_executor(
    monkeypatch: pytest.MonkeyPatch, calls: List[Dict[str, Any]], exit_code: int = 0
) -> None:
    """替换执行器为 mock：记录调用参数、写入一行输出、返回指定退出码。"""

    def fake_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append({"host": host, "path": path, "timeout_s": timeout_s})
        out.append("[mock] 执行 %s" % path)
        return exit_code

    monkeypatch.setattr(model_control, "_EXECUTOR", fake_executor)


# ---------- 矩阵 1：未知 group ----------


def test_unknown_group_returns_400_invalid(client: TestClient) -> None:
    """未知 group 返回 400 E_INVALID。"""
    response = client.post("/api/models/control/groups/m9x/up")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID"


def test_unknown_job_returns_404_not_found(client: TestClient) -> None:
    """未知 job_id 返回 404 E_NOT_FOUND。"""
    response = client.get("/api/models/control/jobs/not-a-job")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ---------- 矩阵 2：同组并发 ----------


def test_same_group_concurrent_job_returns_409_busy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同组已有 job 在跑时，第二个请求 409 E_BUSY，message 带当前 job_id。"""
    release = threading.Event()
    started = threading.Event()

    def blocking_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        out.append("[mock] 正在启动")
        started.set()
        release.wait(5)
        out.append("[mock] 启动完成")
        return 0

    monkeypatch.setattr(model_control, "_EXECUTOR", blocking_executor)
    try:
        first = client.post("/api/models/control/groups/m7b/up")
        assert first.status_code == 202
        first_body = first.json()
        assert first_body["state"] == "running"
        assert started.wait(2), "执行器未在 2 秒内启动"
        second = client.post("/api/models/control/groups/m7b/down")
        assert second.status_code == 409
        error = second.json()["error"]
        assert error["code"] == "E_BUSY"
        assert first_body["job_id"] in error["message"]
        # 运行中的 job 必须实时可查（output_tail 已能看到首批输出）。
        running = client.get("/api/models/control/jobs/%s" % first_body["job_id"]).json()
        assert running["state"] == "running"
        assert "正在启动" in running["output_tail"]
    finally:
        release.set()
    final = _wait_job(client, first_body["job_id"])
    assert final["state"] == "succeeded"
    # 结束后组锁释放，同组可再次启动。
    third = client.post("/api/models/control/groups/m7b/down")
    assert third.status_code == 202
    assert _wait_job(client, third.json()["job_id"])["state"] == "succeeded"


# ---------- 矩阵 3：正常 up ----------


def test_up_success_records_job_and_output(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正常 up：202 返回契约字段，job 最终 succeeded / exit 0 / 输出非空。"""
    calls: List[Dict[str, Any]] = []

    def fake_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append({"host": host, "path": path, "timeout_s": timeout_s})
        out.append("▶ 检查 GPU")
        out.append("✔ 7B 已上线")
        return 0

    monkeypatch.setattr(model_control, "_EXECUTOR", fake_executor)
    response = client.post("/api/models/control/groups/m7b/up")
    assert response.status_code == 202
    body = response.json()
    assert body["group"] == "m7b"
    assert body["action"] == "up"
    assert body["state"] == "running"
    assert body["job_id"]
    assert isinstance(body["started_at"], int)
    final = _wait_job(client, body["job_id"])
    assert set(final) == {
        "job_id",
        "group",
        "action",
        "attempt",
        "state",
        "exit_code",
        "output_tail",
        "started_at",
        "ended_at",
    }
    assert final["state"] == "succeeded"
    assert final["exit_code"] == 0
    assert final["attempt"] == 1
    assert "7B 已上线" in final["output_tail"]
    assert isinstance(final["ended_at"], int)
    assert final["ended_at"] >= final["started_at"]
    assert calls == [{"host": "xb", "path": "/usr/local/bin/m7b", "timeout_s": 200}]


def test_down_uses_group_down_command_and_timeout(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """down 走 -down 脚本；medge 在 node 本地执行，超时 110s。"""
    calls: List[Dict[str, Any]] = []
    _install_executor(monkeypatch, calls)
    body = client.post("/api/models/control/groups/medge/down").json()
    assert body["group"] == "medge"
    assert body["action"] == "down"
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "succeeded"
    assert final["attempt"] == 1
    assert calls == [{"host": "local", "path": "/usr/local/bin/medge-down", "timeout_s": 110}]


# ---------- 矩阵 4：脚本非 0 退出 ----------


def test_nonzero_exit_marks_failed_and_keeps_tail(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """up 脚本非 0 退出（自动重试一次仍失败）：failed、exit≠0、尾行可见。"""
    calls: List[int] = []

    def failing_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append(1)
        out.append("步骤 1/3 完成")
        out.append("错误：8000 端口已被占用")
        return 3

    monkeypatch.setattr(model_control, "_EXECUTOR", failing_executor)
    body = client.post("/api/models/control/groups/mcpu/up").json()
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "failed"
    assert final["exit_code"] == 3
    assert final["attempt"] == 2
    assert len(calls) == 2
    assert "端口已被占用" in final["output_tail"]
    assert "[retry] 第 1 次失败 exit=3" in final["output_tail"]


# ---------- 矩阵 5：超时 ----------


def test_run_process_timeout_kills_group_and_marks_output() -> None:
    """真实执行器超时：杀掉本地 python 进程组并追加 [timeout N s]。"""
    out: Deque[str] = deque(maxlen=model_control.OUTPUT_MAX_LINES)
    started = time.monotonic()
    exit_code = model_control._run_process(
        [sys.executable, "-c", "import time; print('启动中', flush=True); time.sleep(30)"],
        1,
        out,
    )
    elapsed = time.monotonic() - started
    assert exit_code != 0
    assert any("[timeout 1 s]" in line for line in out)
    assert elapsed < 8, "超时终止耗时应远小于脚本自身的 30s"


def test_run_process_success_collects_stdout_lines() -> None:
    """真实执行器正常退出：退出码 0 且逐行收集 stdout。"""
    out: Deque[str] = deque(maxlen=model_control.OUTPUT_MAX_LINES)
    exit_code = model_control._run_process(
        [sys.executable, "-c", "print('hello'); print('world')"], 5, out
    )
    assert exit_code == 0
    assert list(out) == ["hello", "world"]


def test_timeout_job_marked_failed_with_marker(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """执行器报告超时（返回负退出码且输出含 [timeout）：重试一次后仍 failed。"""
    calls: List[int] = []

    def timeout_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append(1)
        out.append("[timeout %d s]" % timeout_s)
        return -15

    monkeypatch.setattr(model_control, "_EXECUTOR", timeout_executor)
    body = client.post("/api/models/control/groups/medge/up").json()
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "failed"
    assert final["exit_code"] != 0
    assert final["attempt"] == 2
    assert len(calls) == 2
    assert "[timeout" in final["output_tail"]


# ---------- §6.7 上线失败自动重试一次 ----------


def test_up_retry_first_fails_then_succeeds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """up 第 1 次非 0、第 2 次 0 → succeeded、exit 0、attempt=2、两次输出都保留。"""
    calls: List[int] = []
    waits: List[float] = []

    def flaky_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append(1)
        if len(calls) == 1:
            out.append("第 1 次：GPU 未就绪")
            return 5
        out.append("第 2 次：7B 已上线")
        return 0

    monkeypatch.setattr(model_control, "_EXECUTOR", flaky_executor)
    monkeypatch.setattr(model_control, "_retry_wait", waits.append)
    response = client.post("/api/models/control/groups/m7b/up")
    assert response.status_code == 202
    body = response.json()
    # 202 契约不变：不新增 attempt。
    assert "attempt" not in body
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "succeeded"
    assert final["exit_code"] == 0
    assert final["attempt"] == 2
    assert len(calls) == 2
    assert waits == [model_control.RETRY_WAIT_S] == [2.0]
    assert model_control.RETRY_MAX == 1
    text = final["output_tail"]
    assert "第 1 次：GPU 未就绪" in text
    assert "[retry] 第 1 次失败 exit=5，2 秒后自动重试" in text
    assert "第 2 次：7B 已上线" in text


def test_up_retry_both_fail_uses_second_exit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """up 两次都非 0 → failed、exit_code 以第 2 次为准、attempt=2、尾行可见。"""
    exits = [4, 7]
    calls: List[int] = []

    def always_fail(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        index = len(calls)
        calls.append(index + 1)
        out.append("第 %d 次：端口占用" % (index + 1))
        return exits[index]

    monkeypatch.setattr(model_control, "_EXECUTOR", always_fail)
    body = client.post("/api/models/control/groups/mcpu/up").json()
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "failed"
    assert final["exit_code"] == 7
    assert final["attempt"] == 2
    assert len(calls) == 2
    lines = final["output_tail"].splitlines()
    assert "第 1 次：端口占用" in final["output_tail"]
    assert lines[-1] == "第 2 次：端口占用"
    assert any("[retry] 第 1 次失败 exit=4，2 秒后自动重试" in line for line in lines)


def test_down_failure_does_not_retry(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """down 失败不重试：只执行 1 次，attempt=1，无 [retry] 行。"""
    calls: List[str] = []

    def down_fail(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append(path)
        out.append("停止失败：端口仍占用")
        return 9

    monkeypatch.setattr(model_control, "_EXECUTOR", down_fail)
    body = client.post("/api/models/control/groups/mcpu/down").json()
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "failed"
    assert final["exit_code"] == 9
    assert final["attempt"] == 1
    assert calls == ["/usr/local/bin/mcpu-down"]
    assert "[retry]" not in final["output_tail"]


def test_timeout_failure_triggers_retry_then_succeeds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超时（负退出 + [timeout）也自动重试一次；第 2 次成功则 succeeded。"""
    calls: List[int] = []

    def timeout_then_ok(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        calls.append(1)
        if len(calls) == 1:
            out.append("[timeout %d s]" % timeout_s)
            return -15
        out.append("重试成功：7B 已上线")
        return 0

    monkeypatch.setattr(model_control, "_EXECUTOR", timeout_then_ok)
    body = client.post("/api/models/control/groups/m7b/up").json()
    final = _wait_job(client, body["job_id"])
    assert final["state"] == "succeeded"
    assert final["exit_code"] == 0
    assert final["attempt"] == 2
    assert len(calls) == 2
    text = final["output_tail"]
    assert "[timeout" in text
    assert "[retry] 第 1 次失败 exit=-15，2 秒后自动重试" in text
    assert "重试成功：7B 已上线" in text


# ---------- 矩阵 6/7：unlock ----------


def test_unlock_true_when_flag_file_truthy(client: TestClient, tmp_path: Path) -> None:
    """flag 文件存在且内容为真值 → enabled=true；删除后立即变 false（实时读）。"""
    flag = tmp_path / "live_control.on"
    flag.write_text("1\n", encoding="utf-8")
    assert client.get("/api/models/control/unlock").json() == {"enabled": True}
    flag.write_text("ON", encoding="utf-8")
    assert client.get("/api/models/control/unlock").json() == {"enabled": True}
    flag.unlink()
    assert client.get("/api/models/control/unlock").json() == {"enabled": False}


def test_unlock_false_when_flag_missing(client: TestClient) -> None:
    """flag 文件不存在 → enabled=false。"""
    assert client.get("/api/models/control/unlock").json() == {"enabled": False}


@pytest.mark.parametrize("content", ["", "0", "false", "OFF", "no"])
def test_unlock_false_for_falsy_content(client: TestClient, tmp_path: Path, content: str) -> None:
    """flag 内容为 0/false/off/no/空 → enabled=false。"""
    (tmp_path / "live_control.on").write_text(content, encoding="utf-8")
    assert client.get("/api/models/control/unlock").json() == {"enabled": False}


# ---------- 矩阵 8：status groups ----------


def _patch_status_probes(
    monkeypatch: pytest.MonkeyPatch,
    flags: Dict[str, bool],
    edge_healthy: bool,
    llm_ready: bool,
) -> None:
    """mock 中心/边缘/GPU/vLLM 探测，状态聚合逻辑照常走真实代码。"""

    def fake_probe(url: str, timeout_s: float) -> Dict[str, Any]:
        if str(url).endswith("/v1/health"):
            return {
                "reachable": True,
                "healthy": True,
                "status_code": 200,
                "elapsed_ms": 2,
                "payload": {"ok": True, "ready": True, "flags": dict(flags)},
                "error": None,
            }
        if edge_healthy:
            return {
                "reachable": True,
                "healthy": True,
                "status_code": 200,
                "elapsed_ms": 2,
                "payload": {"ok": True, "ready": True},
                "error": None,
            }
        return {
            "reachable": False,
            "healthy": False,
            "status_code": None,
            "elapsed_ms": 2,
            "payload": None,
            "error": "connect refused",
        }

    monkeypatch.setattr(models_api, "_probe_http", fake_probe)
    monkeypatch.setattr(
        models_api,
        "build_gpu_cards",
        lambda config: [
            {
                "id": "center",
                "label": "中心机 .156",
                "host": "local",
                "reachable": True,
                "name": "NVIDIA GeForce RTX 5060",
                "used_mib": 1000,
                "total_mib": 8151,
                "util": 5,
                "temp_c": 40,
                "power_w": 9.5,
                "error": None,
            },
            {
                "id": "judge",
                "label": "判断机 .142",
                "host": "xb@192.168.1.142",
                "reachable": True,
                "name": "NVIDIA GeForce RTX 5060",
                "used_mib": 2000,
                "total_mib": 8151,
                "util": 10,
                "temp_c": 41,
                "power_w": 10.5,
                "error": None,
            },
        ],
    )
    monkeypatch.setattr(
        models_api,
        "_probe_llm_vllm",
        lambda config: {"reachable": llm_ready, "error": None, "latency_ms": 1},
    )
    monkeypatch.setattr(
        models_api, "_load_models", lambda db: [dict(item) for item in models_api.DEFAULT_MODELS]
    )


def _get_status(client: TestClient) -> Dict[str, Any]:
    """请求 /api/models/status?force=1（清缓存，避免用例间串味）。"""
    models_api._CACHE.clear()
    response = client.get("/api/models/status?force=1")
    assert response.status_code == 200
    return response.json()


def _groups_by_id(body: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """把 groups 数组转成 id -> 组对象，并校验字段形状。"""
    assert [item["id"] for item in body["groups"]] == ["m7b", "mcpu", "medge"]
    groups = {str(item["id"]): item for item in body["groups"]}
    for item in body["groups"]:
        assert set(item) == {"id", "label", "cards", "state", "detail"}
    return groups


def test_status_groups_all_online(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """中心 flags 全 true + 边缘健康 → 三组全 online，旧字段仍在。"""
    flags = {"llm": True, "asr": True, "emotion": True, "vector": True, "edge": True, "db": True}
    _patch_status_probes(monkeypatch, flags, edge_healthy=True, llm_ready=True)
    body = _get_status(client)
    groups = _groups_by_id(body)
    assert groups["m7b"]["state"] == "online"
    assert groups["m7b"]["label"] == "大模型 7B"
    assert groups["m7b"]["cards"] == ["llm"]
    assert groups["mcpu"]["state"] == "online"
    assert groups["mcpu"]["label"] == "中心 CPU 三件套"
    assert groups["mcpu"]["cards"] == ["asr", "emotion", "vector"]
    assert groups["medge"]["state"] == "online"
    assert groups["medge"]["label"] == "边缘识别"
    assert groups["medge"]["cards"] == ["kws", "aed"]
    # 旧字段语义不变
    assert len(body["models"]) == 6
    assert body["center"]["healthy"] is True
    assert body["edge"]["healthy"] is True
    assert "gpu" in body and "generated_at" in body
    # §6.8：两张 GPU 卡（中心机本机 + 判断机 SSH）
    assert [item["id"] for item in body["gpus"]] == ["center", "judge"]
    assert body["gpus"][1]["reachable"] is True


def test_status_groups_partial_and_offline(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mcpu 部分在线 → partial；边缘不健康 → medge offline。"""
    flags = {
        "llm": True,
        "asr": True,
        "emotion": False,
        "vector": False,
        "edge": False,
        "db": False,
    }
    _patch_status_probes(monkeypatch, flags, edge_healthy=False, llm_ready=False)
    groups = _groups_by_id(_get_status(client))
    assert groups["m7b"]["state"] == "online"
    assert groups["mcpu"]["state"] == "partial"
    assert "asr 在线" in groups["mcpu"]["detail"]
    assert groups["medge"]["state"] == "offline"


def test_status_groups_all_offline(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """中心 flags 全 false、边缘不可达、vLLM 不可达 → 三组全 offline。"""
    flags = {
        "llm": False,
        "asr": False,
        "emotion": False,
        "vector": False,
        "edge": False,
        "db": False,
    }
    _patch_status_probes(monkeypatch, flags, edge_healthy=False, llm_ready=False)
    groups = _groups_by_id(_get_status(client))
    assert [groups[key]["state"] for key in ("m7b", "mcpu", "medge")] == [
        "offline",
        "offline",
        "offline",
    ]


# ---------- 其他契约细节 ----------


def test_build_command_uses_registry_constants_without_shell() -> None:
    """命令只由常量拼接：local 用 sudo -n，xb 用免密 ssh，未知 host 报 500。"""
    assert model_control._build_command("local", "/usr/local/bin/medge") == [
        "sudo",
        "-n",
        "/usr/local/bin/medge",
    ]
    remote = model_control._build_command("xb", "/usr/local/bin/m7b")
    assert remote[:2] == ["ssh", "-o"]
    assert "BatchMode=yes" in remote
    assert "ConnectTimeout=5" in remote
    assert remote[-2] == model_control.get_config().model_ctl_xb_target
    assert remote[-1] == "sudo -n /usr/local/bin/m7b"
    with pytest.raises(PortalError) as excinfo:
        model_control._build_command("cloud", "/usr/local/bin/m7b")
    assert excinfo.value.status == 500


def test_output_tail_keeps_last_200_lines(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """output_tail 只保留最后 200 行。"""

    def noisy_executor(host: str, path: str, timeout_s: int, out: Deque[str]) -> int:
        for index in range(260):
            out.append("line-%03d" % index)
        return 0

    monkeypatch.setattr(model_control, "_EXECUTOR", noisy_executor)
    body = client.post("/api/models/control/groups/m7b/up").json()
    final = _wait_job(client, body["job_id"])
    lines = final["output_tail"].splitlines()
    assert len(lines) == 200
    assert lines[0] == "line-060"
    assert lines[-1] == "line-259"


def test_output_tail_truncated_to_32kb() -> None:
    """output_tail 按 UTF-8 截断到 32KB 以内（不切坏多字节字符）。"""
    out: Deque[str] = deque(["甲" * 100 for _ in range(200)], maxlen=200)
    text = model_control._output_tail(out)
    assert len(text.encode("utf-8")) <= model_control.OUTPUT_MAX_BYTES
    assert text
