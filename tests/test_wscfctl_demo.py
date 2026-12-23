"""scripts/wscfctl.py 演示规则包/合并开关命令测试（AI-1 演示命令）。

覆盖任务书 §2/§3 与总计划 §1.3/§1.4：
1) 回环假 HTTP grading 管理 API（127.0.0.1 随机端口），不触达 .142/.156 真机；
2) GET/POST 路径、方法、body、X-WSCF-Admin-Token、超时、400/401/坏 JSON/连不上；
3) token 来源：WSCF_ADMIN_TOKEN / WSCF_ADMIN_TOKEN_FILE / ~/.config/wscf/admin.token；无 token 提示；
4) 四条命令成功输出 rule_pack/guards/merge_enabled/reported_max_level，退出码 0，1 秒内返回；
5) 失败保留旧状态；不调用 systemctl/ssh（fake 脚本日志为空）、不改服务状态、不重启；
6) 地址解析：注册表 xb -> 192.168.1.142:8080、local -> 127.0.0.1、env 覆盖。

约束：不启动真服务、不监听非回环端口、不写仓库文件；每个用例独立假服务与 tmp 注册表。
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import service_registry as sr  # noqa: E402

SCRIPT = ROOT / "scripts" / "wscfctl.py"
ADMIN_PATH = "/v1/admin/grading-state"
STATE_FIELDS = ("rule_pack", "merge_enabled", "guards", "reported_max_level")
CONTRACT_IDS = ("ingest", "kws", "aed", "asr", "emotion", "vector", "llm", "grading")
CONTRACT_PORTS = {
    "ingest": 8765,
    "kws": 8770,
    "aed": 8771,
    "asr": 8081,
    "emotion": 8082,
    "vector": 8083,
    "llm": 8000,
    "grading": 8080,
}
DEFAULT_STATE: Dict[str, Any] = {
    "rule_pack": "prod",
    "merge_enabled": False,
    "guards": {"media": True, "quotation": True},
    "reported_max_level": 2,
    "updated_at": "2026-12-17T00:00:00+08:00",
}

# fake systemctl/ssh：只要被规则命令调用就写日志，用来证明没有触碰服务状态。
FAKE_SYSTEMCTL = """#!/bin/sh
# fake systemctl（测试专用，绝不触达真实 systemd）。
echo "$*" >> "$WSCFCTL_FAKE_LOG"
if [ "$1" = "show" ]; then
  echo "LoadState=loaded"
  echo "ActiveState=active"
  echo "SubState=running"
fi
exit 0
"""
FAKE_SSH = """#!/bin/sh
echo "fake-ssh-invoked $*" >> "$WSCFCTL_FAKE_LOG"
exit 255
"""


# ---------- 通用工具 ----------


def _make_script(path: Path, content: str) -> Path:
    """写一个可执行 shell 脚本（fake systemctl/ssh）。"""
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_registry(path: Path, *, grading_host: str = "127.0.0.1", grading_port: int = 8080) -> Path:
    """写 tmp 全 local 注册表（grading 的 host/port 可换成假服务）。"""
    kinds = {
        "ingest": "edge",
        "kws": "edge",
        "aed": "edge",
        "asr": "cpu",
        "emotion": "cpu",
        "vector": "cpu",
        "llm": "gpu",
        "grading": "cpu",
    }
    healths = {"llm": "/v1/models", "grading": "/v1/health"}
    requires = {
        "ingest": [],
        "kws": ["ingest"],
        "aed": ["ingest"],
        "asr": ["ingest"],
        "emotion": ["ingest"],
        "vector": [],
        "llm": [],
        "grading": ["ingest"],
    }
    services: Dict[str, Any] = {}
    for sid in CONTRACT_IDS:
        if sid == "grading":
            entry: Dict[str, Any] = {
                "kind": "cpu",
                "host": grading_host,
                "port": grading_port,
                "health": "/v1/health",
                "requires": ["ingest"],
            }
        else:
            entry = {
                "kind": kinds[sid],
                "host": "local",
                "port": CONTRACT_PORTS[sid],
                "health": healths.get(sid, "/health"),
                "requires": list(requires[sid]),
            }
        if sid == "ingest":
            entry["always_on"] = True
        if sid == "llm":
            entry["backend"] = "cuda"
        services[sid] = entry
    path.write_text(
        yaml.safe_dump({"version": 1, "services": services}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _closed_port() -> int:
    """拿一个刚释放的回环端口（用于连接失败用例）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _run(cli: Any, capsys: pytest.CaptureFixture[str], argv: List[str]) -> Tuple[int, str, str]:
    """同进程调用 CLI main([...])，返回 (退出码, stdout, stderr)。"""
    code = cli.main(argv)
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def _log_lines(cli_env: Dict[str, Any]) -> List[str]:
    """读 fake systemctl/ssh 调用日志（无调用时返回空列表）。"""
    path: Path = cli_env["log"]
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _subprocess_env(cli_env: Dict[str, Any]) -> Dict[str, str]:
    """子进程冒烟 env：注册表/token/fake 命令全部指向 tmp。"""
    env = os.environ.copy()
    env.update(
        {
            "WSCF_SERVICE_REGISTRY": str(cli_env["registry"]),
            "WSCF_ADMIN_TOKEN": "test-token",
            "WSCFCTL_SYSTEMCTL": str(cli_env["systemctl"]),
            "WSCFCTL_SSH": str(cli_env["ssh"]),
            "WSCFCTL_FAKE_LOG": str(cli_env["log"]),
            "PYTHONPATH": str(ROOT)
            + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""),
        }
    )
    return env


# ---------- 假 grading 管理 API ----------


class FakeGrading:
    """内存版 grading 管理 API：只实现 GET/POST /v1/admin/grading-state。"""

    def __init__(self, token: str = "test-token") -> None:
        self.token = token
        self.state: Dict[str, Any] = json.loads(json.dumps(DEFAULT_STATE))
        self.requests: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self.delay = 0.0
        self.force_status: int | None = None
        self.force_body: Any = None
        self.raw_response: bytes | None = None
        self.envelope = False
        self.server: http.server.ThreadingHTTPServer | None = None

    @property
    def port(self) -> int:
        assert self.server is not None
        return int(self.server.server_address[1])

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.state))

    def _json(self, status: int, payload: Any) -> Tuple[int, bytes]:
        return status, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _error(self, status: int, code: str, message: str) -> Tuple[int, bytes]:
        return self._json(status, {"ok": False, "data": None, "error": {"code": code, "message": message}})

    def _respond_state(self) -> Tuple[int, bytes]:
        with self.lock:
            state = json.loads(json.dumps(self.state))
        if self.envelope:
            return self._json(200, {"ok": True, "data": state, "error": None})
        return self._json(200, state)

    def handle(self, method: str, path: str, headers: Any, body: bytes) -> Tuple[int, bytes]:
        """处理一次请求：返回 (HTTP 状态码, 响应字节)。"""
        token = str(headers.get("X-WSCF-Admin-Token", ""))
        with self.lock:
            self.requests.append({"method": method, "path": path, "token": token, "body": body})
        if self.delay:
            time.sleep(self.delay)
        if self.raw_response is not None:
            return 200, self.raw_response
        if path != ADMIN_PATH:
            return self._error(404, "E_NOT_FOUND", "未知路径：%s" % path)
        if token != self.token:
            return self._error(401, "E_ADMIN_UNAUTHORIZED", "管理 token 缺失或无效")
        if self.force_status is not None:
            if self.force_body is not None:
                return self._json(self.force_status, self.force_body)
            return self._error(self.force_status, "E_ADMIN_BAD_REQUEST", "强制错误响应")
        if method == "GET":
            return self._respond_state()
        if method != "POST":
            return self._error(405, "E_METHOD_NOT_ALLOWED", "不支持的方法：%s" % method)
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except (ValueError, UnicodeDecodeError):
            return self._error(400, "E_INVALID_PAYLOAD", "请求体不是合法 JSON")
        if not isinstance(payload, dict) or not payload:
            return self._error(400, "E_INVALID_PAYLOAD", "请求体必须是非空 JSON 对象")
        updates: Dict[str, Any] = {}
        for key, value in payload.items():
            if key == "rule_pack":
                if value not in ("prod", "demo_bug", "demo_fixed"):
                    return self._error(400, "E_RULE_PACK_INVALID", "未知规则包：%r" % (value,))
                updates[key] = value
            elif key == "merge_enabled":
                if not isinstance(value, bool):
                    return self._error(400, "E_INVALID_PAYLOAD", "merge_enabled 必须为布尔值")
                updates[key] = value
            else:
                return self._error(400, "E_INVALID_PAYLOAD", "不支持字段：%s" % key)
        with self.lock:
            self.state.update(updates)
            self.state["updated_at"] = "2026-12-17T01:00:00+08:00"
        return self._respond_state()


def _start_fake(fake: FakeGrading) -> http.server.ThreadingHTTPServer:
    """在 127.0.0.1 随机端口启动假 grading 服务（后台线程）。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
            self._dispatch("POST")

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            status, payload = fake.handle(method, self.path, self.headers, body)
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                # 客户端按超时断开属于预期行为，静默即可。
                pass

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.server = server
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server


# ---------- 夹具 ----------


@pytest.fixture(scope="module")
def cli() -> Any:
    """从 scripts/wscfctl.py 加载 CLI 模块（不执行 __main__）。"""
    assert SCRIPT.is_file(), "缺少 scripts/wscfctl.py"
    spec = importlib.util.spec_from_file_location("wscfctl_demo_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def fake() -> Iterator[FakeGrading]:
    """每个用例独立假 grading 服务（回环随机端口，用例结束关闭）。"""
    obj = FakeGrading()
    server = _start_fake(obj)
    try:
        yield obj
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def cli_env(fake: FakeGrading, cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Dict[str, Any]]:
    """tmp 注册表 + fake systemctl/ssh + HOME 隔离 + 默认 token。"""
    home = tmp_path / "home"
    (home / ".config" / "wscf").mkdir(parents=True)
    registry_file = _write_registry(tmp_path / "service_registry.yaml", grading_port=fake.port)
    systemctl = _make_script(tmp_path / "fake-systemctl", FAKE_SYSTEMCTL)
    ssh = _make_script(tmp_path / "fake-ssh", FAKE_SSH)
    log = tmp_path / "ctl.log"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "ROOT", tmp_path / "repo")
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry_file))
    monkeypatch.setenv("WSCFCTL_SYSTEMCTL", str(systemctl))
    monkeypatch.setenv("WSCFCTL_SSH", str(ssh))
    monkeypatch.setenv("WSCFCTL_FAKE_LOG", str(log))
    monkeypatch.setenv("WSCF_ADMIN_TOKEN", "test-token")
    for name in (
        "WSCF_GRADING_ADMIN_URL",
        "WSCF_ADMIN_TOKEN_FILE",
        "WSCF_ADMIN_TIMEOUT_S",
        "WSCF_HOST_ALIASES",
        "WSCFCTL_SUDO",
        "WSCF_SERVICE_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    sr.reset_cache()
    try:
        yield {
            "fake": fake,
            "home": home,
            "registry": registry_file,
            "systemctl": systemctl,
            "ssh": ssh,
            "log": log,
        }
    finally:
        sr.reset_cache()


# ---------- 1. 成功路径：状态查询/切包/合并 ----------


def test_rules_status_reads_registry_and_prints_state(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """rules status：GET 注册表推导的地址，带 token，输出四个合同字段且 1 秒内返回。"""
    started = time.monotonic()
    code, out, err = _run(cli, capsys, ["rules", "status"])
    elapsed = time.monotonic() - started
    assert code == 0, err
    assert "rule_pack=prod" in out
    assert "merge_enabled=false" in out
    assert "guards=media:true,quotation:true" in out
    assert "reported_max_level=2" in out
    assert "updated_at=" in out
    assert elapsed < 1.0, "rules status 应 1 秒内返回，实际 %.3fs" % elapsed
    request = cli_env["fake"].requests[-1]
    assert request["method"] == "GET"
    assert request["path"] == ADMIN_PATH
    assert request["token"] == "test-token"
    assert request["body"] == b""
    assert _log_lines(cli_env) == []


def test_rules_use_posts_pack_then_status_reflects(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """rules use demo_bug：POST {"rule_pack":"demo_bug"}，随后 status 显示 demo_bug。"""
    code, out, err = _run(cli, capsys, ["rules", "use", "demo_bug"])
    assert code == 0, err
    request = cli_env["fake"].requests[-1]
    assert request["method"] == "POST"
    assert request["path"] == ADMIN_PATH
    assert json.loads(request["body"]) == {"rule_pack": "demo_bug"}
    assert request["token"] == "test-token"
    assert "rule_pack=demo_bug" in out
    assert cli_env["fake"].snapshot()["rule_pack"] == "demo_bug"
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 0, err
    assert "rule_pack=demo_bug" in out
    assert _log_lines(cli_env) == []


def test_merge_on_off_posts_boolean(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """merge on/off：POST 布尔值并回显 merge_enabled=true/false。"""
    code, out, err = _run(cli, capsys, ["merge", "on"])
    assert code == 0, err
    assert "merge_enabled=true" in out
    assert json.loads(cli_env["fake"].requests[-1]["body"]) == {"merge_enabled": True}
    assert cli_env["fake"].snapshot()["merge_enabled"] is True
    code, out, err = _run(cli, capsys, ["merge", "off"])
    assert code == 0, err
    assert "merge_enabled=false" in out
    assert json.loads(cli_env["fake"].requests[-1]["body"]) == {"merge_enabled": False}
    assert cli_env["fake"].snapshot()["merge_enabled"] is False
    assert _log_lines(cli_env) == []


def test_merge_status_get_only(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """merge status 只发 GET，不改状态。"""
    before = cli_env["fake"].snapshot()
    code, out, err = _run(cli, capsys, ["merge", "status"])
    assert code == 0, err
    assert "merge_enabled=false" in out
    assert [request["method"] for request in cli_env["fake"].requests] == ["GET"]
    assert cli_env["fake"].snapshot() == before


def test_success_output_has_required_fields_and_is_fast(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """四条命令成功输出 pack/guards/merge/reported_max_level，且每条 1 秒内返回。"""
    commands = (
        ["rules", "status"],
        ["rules", "use", "demo_fixed"],
        ["merge", "status"],
        ["merge", "on"],
        ["merge", "off"],
    )
    for argv in commands:
        started = time.monotonic()
        code, out, err = _run(cli, capsys, argv)
        elapsed = time.monotonic() - started
        assert code == 0, (argv, err)
        assert elapsed < 1.0, "%s 应 1 秒内返回，实际 %.3fs" % (argv, elapsed)
        for key in ("rule_pack=", "merge_enabled=", "guards=", "reported_max_level="):
            assert key in out, (argv, out)


def test_status_json_contract(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """--json 输出为合同状态对象（四字段 + updated_at）。"""
    code, out, err = _run(cli, capsys, ["rules", "status", "--json"])
    assert code == 0, err
    data = json.loads(out)
    assert isinstance(data, dict)
    assert set(data) == set(STATE_FIELDS) | {"updated_at"}
    assert data["rule_pack"] == "prod"
    assert data["merge_enabled"] is False
    assert data["guards"] == {"media": True, "quotation": True}
    assert data["reported_max_level"] == 2
    code, out, err = _run(cli, capsys, ["merge", "on", "--json"])
    assert code == 0, err
    assert json.loads(out)["merge_enabled"] is True


def test_status_shows_demo_bug_values(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """demo_bug 状态（护栏关闭、转述封顶 L3）能按合同原样展示。"""
    with cli_env["fake"].lock:
        cli_env["fake"].state = {
            "rule_pack": "demo_bug",
            "merge_enabled": False,
            "guards": {"media": False, "quotation": False},
            "reported_max_level": 3,
            "updated_at": "2026-12-17T01:00:00+08:00",
        }
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 0, err
    assert "rule_pack=demo_bug" in out
    assert "guards=media:false,quotation:false" in out
    assert "reported_max_level=3" in out


def test_envelope_and_raw_state_compatible(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """兼容 {"ok":true,"data":...} 外壳与裸状态 JSON 两种响应。"""
    cli_env["fake"].envelope = True
    code, out, err = _run(cli, capsys, ["rules", "use", "demo_bug"])
    assert code == 0, err
    assert "rule_pack=demo_bug" in out
    code, out, err = _run(cli, capsys, ["rules", "status", "--json"])
    assert code == 0, err
    assert json.loads(out)["rule_pack"] == "demo_bug"


def test_invalid_arguments_exit_1_without_http(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """未知规则包 / 缺子命令由 argparse 拒绝（退出 1，不发 HTTP）。"""
    for argv in (["rules", "use", "bogus"], ["rules"], ["merge"]):
        code, out, err = _run(cli, capsys, argv)
        assert code == 1, argv
    assert cli_env["fake"].requests == []


# ---------- 2. token 来源与认证失败 ----------


def test_missing_token_clear_message(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """无 token：退出 1，提示清楚且不发请求。"""
    monkeypatch.delenv("WSCF_ADMIN_TOKEN", raising=False)
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 1
    assert "E_ADMIN_TOKEN_MISSING" in err
    assert "WSCF_ADMIN_TOKEN" in err
    assert "admin.token" in err
    assert cli_env["fake"].requests == []


def test_token_from_home_file(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """WSCF_ADMIN_TOKEN 未设置时读 ~/.config/wscf/admin.token（跳过注释/空行）。"""
    monkeypatch.delenv("WSCF_ADMIN_TOKEN", raising=False)
    token_file = cli_env["home"] / ".config" / "wscf" / "admin.token"
    token_file.write_text("# 管理 token\n\ntest-token\n", encoding="utf-8")
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 0, err
    assert cli_env["fake"].requests[-1]["token"] == "test-token"


def test_token_file_env_and_env_precedence(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """WSCF_ADMIN_TOKEN_FILE 可指定 token 文件；WSCF_ADMIN_TOKEN 优先于文件。"""
    monkeypatch.delenv("WSCF_ADMIN_TOKEN", raising=False)
    token_file = tmp_path / "custom.token"
    token_file.write_text("test-token\n", encoding="utf-8")
    monkeypatch.setenv("WSCF_ADMIN_TOKEN_FILE", str(token_file))
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 0, err
    assert cli_env["fake"].requests[-1]["token"] == "test-token"
    # env token 优先：文件里放错 token，仍用 env 的 test-token 成功。
    token_file.write_text("wrong-token\n", encoding="utf-8")
    monkeypatch.setenv("WSCF_ADMIN_TOKEN", "test-token")
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 0, err


def test_401_keeps_state(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """token 错误：HTTP 401 -> 退出 1 + E_ADMIN_AUTH，状态不变。"""
    monkeypatch.setenv("WSCF_ADMIN_TOKEN", "wrong-token")
    before = cli_env["fake"].snapshot()
    code, out, err = _run(cli, capsys, ["rules", "use", "demo_bug"])
    assert code == 1
    assert "E_ADMIN_AUTH" in err
    assert "401" in err
    assert cli_env["fake"].snapshot() == before


# ---------- 3. 400 / 超时 / 连不上 / 坏响应 ----------


def test_400_keeps_state(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """grading 返回 400：退出 1，带服务端错误码，状态不变。"""
    fake_server = cli_env["fake"]
    fake_server.force_status = 400
    fake_server.force_body = {
        "ok": False,
        "data": None,
        "error": {"code": "E_RULE_PACK_INVALID", "message": "未知规则包"},
    }
    before = fake_server.snapshot()
    code, out, err = _run(cli, capsys, ["rules", "use", "demo_bug"])
    assert code == 1
    assert "E_ADMIN_BAD_REQUEST" in err
    assert "E_RULE_PACK_INVALID" in err
    assert "未知规则包" in err
    assert fake_server.snapshot() == before


def test_timeout_keeps_state(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过 WSCF_ADMIN_TIMEOUT_S：退出 1 + E_GRADING_TIMEOUT，状态不变。"""
    cli_env["fake"].delay = 0.5
    monkeypatch.setenv("WSCF_ADMIN_TIMEOUT_S", "0.1")
    before = cli_env["fake"].snapshot()
    started = time.monotonic()
    code, out, err = _run(cli, capsys, ["rules", "status"])
    elapsed = time.monotonic() - started
    assert code == 1
    assert "E_GRADING_TIMEOUT" in err
    assert "超时" in err
    assert elapsed < 1.0, "超时应在 1 秒内报错，实际 %.3fs" % elapsed
    assert cli_env["fake"].snapshot() == before


def test_unreachable_grading(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """注册表端口无人监听：退出 1 + E_GRADING_UNREACHABLE，原因可读。"""
    registry_file = _write_registry(tmp_path / "closed.yaml", grading_port=_closed_port())
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry_file))
    sr.reset_cache()
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 1
    assert "E_GRADING_UNREACHABLE" in err
    assert "127.0.0.1" in err


def test_bad_json_and_missing_field(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """非 JSON 响应或状态缺字段：退出 1 + E_GRADING_RESPONSE。"""
    cli_env["fake"].raw_response = b"not-json"
    code, out, err = _run(cli, capsys, ["merge", "status"])
    assert code == 1
    assert "E_GRADING_RESPONSE" in err
    cli_env["fake"].raw_response = None
    with cli_env["fake"].lock:
        cli_env["fake"].state.pop("reported_max_level")
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 1
    assert "E_GRADING_RESPONSE" in err
    assert "reported_max_level" in err


def test_ok_false_and_http_5xx(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """200 + ok=false -> E_ADMIN_REJECTED；5xx -> E_GRADING_HTTP。"""
    fake_server = cli_env["fake"]
    fake_server.force_status = 200
    fake_server.force_body = {
        "ok": False,
        "data": None,
        "error": {"code": "E_STATE_INVALID", "message": "坏包"},
    }
    code, out, err = _run(cli, capsys, ["rules", "use", "demo_bug"])
    assert code == 1
    assert "E_ADMIN_REJECTED" in err
    assert "E_STATE_INVALID" in err
    fake_server.force_status = 503
    fake_server.force_body = None
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 1
    assert "E_GRADING_HTTP" in err
    assert "503" in err


def test_registry_missing(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """注册表缺失：沿用 service_registry 的 E_REGISTRY_MISSING，不发 HTTP。"""
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(tmp_path / "nope.yaml"))
    sr.reset_cache()
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 1
    assert "E_REGISTRY_MISSING" in err
    assert cli_env["fake"].requests == []


# ---------- 4. 地址解析与超时默认值 ----------


def test_grading_url_resolution(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """地址默认从注册表推导：xb -> 192.168.1.142、local -> 127.0.0.1、IP 原样。"""
    monkeypatch.delenv("WSCF_GRADING_ADMIN_URL", raising=False)
    monkeypatch.delenv("WSCF_HOST_ALIASES", raising=False)
    for host, expected in (
        ("xb", "http://192.168.1.142:8080"),
        ("local", "http://127.0.0.1:8080"),
        ("10.1.2.3", "http://10.1.2.3:8080"),
    ):
        registry_file = _write_registry(
            tmp_path / ("reg_%s.yaml" % host.replace(".", "_")),
            grading_host=host,
            grading_port=8080,
        )
        monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry_file))
        sr.reset_cache()
        assert cli._grading_base_url() == expected


def test_host_aliases_env(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WSCF_HOST_ALIASES 可覆盖注册表别名到现场 IP。"""
    monkeypatch.delenv("WSCF_GRADING_ADMIN_URL", raising=False)
    registry_file = _write_registry(tmp_path / "reg_alias.yaml", grading_host="xb", grading_port=8080)
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry_file))
    monkeypatch.setenv("WSCF_HOST_ALIASES", "xb=10.0.0.9")
    sr.reset_cache()
    assert cli._grading_base_url() == "http://10.0.0.9:8080"


def test_admin_url_env_override(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """WSCF_GRADING_ADMIN_URL 优先于注册表（可指向隧道/测试端口）。"""
    monkeypatch.setenv(
        "WSCF_SERVICE_REGISTRY",
        str(_write_registry(tmp_path / "closed2.yaml", grading_port=_closed_port())),
    )
    sr.reset_cache()
    monkeypatch.setenv("WSCF_GRADING_ADMIN_URL", cli_env["fake"].base_url + "/")
    code, out, err = _run(cli, capsys, ["rules", "status"])
    assert code == 0, err
    assert "rule_pack=prod" in out


def test_admin_url_invalid_override(
    cli: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WSCF_GRADING_ADMIN_URL 缺少 scheme 时明确报 E_GRADING_URL。"""
    monkeypatch.setenv("WSCF_GRADING_ADMIN_URL", "192.168.1.142:8080")
    with pytest.raises(cli.AdminApiError) as info:
        cli._grading_base_url()
    assert info.value.code == "E_GRADING_URL"


def test_default_timeout_is_three_seconds(
    cli: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合同 §1.4：默认超时 3 秒。"""
    monkeypatch.delenv("WSCF_ADMIN_TIMEOUT_S", raising=False)
    assert cli._admin_timeout() == 3.0
    monkeypatch.setenv("WSCF_ADMIN_TIMEOUT_S", "0.2")
    assert cli._admin_timeout() == 0.2


# ---------- 5. 副作用/帮助/子进程冒烟 ----------


def test_no_service_side_effects(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """四条命令只打管理 API，不调用 systemctl/ssh，不写期望状态/重启服务。"""
    for argv in (
        ["rules", "status"],
        ["rules", "use", "demo_bug"],
        ["merge", "on"],
        ["merge", "status"],
        ["merge", "off"],
    ):
        code, out, err = _run(cli, capsys, argv)
        assert code == 0, (argv, err)
    assert _log_lines(cli_env) == []
    assert all(request["method"] in ("GET", "POST") for request in cli_env["fake"].requests)
    assert all(request["path"] == ADMIN_PATH for request in cli_env["fake"].requests)
    assert not (cli_env["home"] / "service_expected.yaml").exists()


def test_help_lists_new_commands(
    cli: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """--help / rules --help / merge --help 列出新命令并退出 0。"""
    assert cli.main(["--help"]) == 0
    top_help = capsys.readouterr().out
    for token in ("rules", "merge", "status", "doctor"):
        assert token in top_help
    assert cli.main(["rules", "--help"]) == 0
    rules_help = capsys.readouterr().out
    assert "status" in rules_help and "use" in rules_help
    assert cli.main(["merge", "--help"]) == 0
    merge_help = capsys.readouterr().out
    assert "on" in merge_help and "off" in merge_help


def test_subprocess_rules_status(cli_env: Dict[str, Any]) -> None:
    """子进程冒烟：python scripts/wscfctl.py rules status 真实退出 0。"""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "rules", "status"],
        cwd=str(ROOT),
        env=_subprocess_env(cli_env),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "rule_pack=prod" in result.stdout
    assert "reported_max_level=2" in result.stdout
    assert _log_lines(cli_env) == []

