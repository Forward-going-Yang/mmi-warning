"""scripts/wscfctl.py CLI 单测：fake systemctl / tmp 注册表，不触达真实 systemctl/ssh/sudo/端口。

 覆盖任务书 §3/§5 与接口合同 §6 的测试矩阵：
1) fake systemctl 脚本 + tmp 全 local 注册表/expected 环境；
2) importlib 从 scripts/wscfctl.py 加载模块，调用 main([...]) 断言退出码/输出；
3) status：8+2 行、行格式、退出 0；--json 为长度 10 的 list；
4) preset small：只写 tmp expected（fake systemctl 日志为空）、未知 preset 退出 1；
5) start all / stop all：fake 调用顺序（start 依赖序、stop 反序且无 ingest）、job_id 输出；
   stop ingest -> 1 且 stderr 含 E_SERVICE_ALWAYS_ON；未知服务退出 1；job 子命令串联；
6) doctor：注入探测后输出 [ok] 与 doctor 汇总；坏 mode 时退出 1；
7) 子进程冒烟：--help / status / preset bogus；
8) systemd 模板一致性：7 个单元存在、段/ExecStart/端口与注册表一致。

约束：不启动真服务、不执行真 systemctl/ssh/sudo、不监听端口；所有 systemctl/ssh 均指向
tmp_path 下的 fake 脚本；每个用例清 service_registry.reset_cache()/reset_jobs_for_tests()。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import service_registry as sr  # noqa: E402

SCRIPT = ROOT / "scripts" / "wscfctl.py"

CONTRACT_IDS: Tuple[str, ...] = (
    "ingest",
    "kws",
    "aed",
    "asr",
    "emotion",
    "vector",
    "llm",
    "grading",
)
CONTRACT_PORTS: Dict[str, int] = {
    "ingest": 8765,
    "kws": 8770,
    "aed": 8771,
    "asr": 8081,
    "emotion": 8082,
    "vector": 8083,
    "llm": 8000,
    "grading": 8080,
}
# §5：deploy/systemd 只有 7 个 wscf-svc-* 单元（llm 沿用 vllm.service，门户沿用现有单元）。
SYSTEMD_UNIT_IDS: Tuple[str, ...] = (
    "ingest",
    "kws",
    "aed",
    "asr",
    "emotion",
    "vector",
    "grading",
)
ROW_FIELDS = {
    "id",
    "state",
    "host",
    "port",
    "healthy",
    "backend",
    "requires",
    "always_on",
}
# 合同 §4 行格式：id state host:port true|false backend（不加表头）。
STATUS_LINE_RE = re.compile(
    "^([^ ]+) (running|stopped|failed|starting|unknown) [^ ]+:[0-9]+ (true|false) [^ ]+$"
)

# fake systemctl：show 输出 running；start/stop 等动作把 argv 追加到日志文件。
FAKE_SYSTEMCTL = """#!/bin/sh
# fake systemctl（测试专用，绝不触达真实 systemd）。
if [ "$1" = "show" ]; then
  echo "LoadState=loaded"
  echo "ActiveState=active"
  echo "SubState=running"
  exit 0
fi
echo "$*" >> "$WSCFCTL_FAKE_LOG"
exit 0
"""

# fake ssh：只要被调用就写日志并失败，用来证明测试没有走远端。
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


def _write_yaml(path: Path, data: Any) -> Path:
    """把 python 对象写成 YAML 文件并返回路径。"""
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return path


def _all_local_registry_data() -> Dict[str, Any]:
    """构造全 local 的等价注册表（8 服务、合同端口/依赖），避免任何 ssh 路径。"""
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
        entry: Dict[str, Any] = {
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
    return {"version": 1, "services": services}


def _write_expected_file(path: Path, *, preset: str, on: set) -> Path:
    """按合同 §1.8 的格式写期望状态文件（8 个键全列）。"""
    data = {
        "version": 1,
        "preset": preset,
        "updated_at": "2026-12-16T20:00:00+08:00",
        "services": {sid: bool(sid in on) for sid in CONTRACT_IDS},
    }
    return _write_yaml(path, data)


def _run(cli: Any, capsys: pytest.CaptureFixture[str], argv: List[str]) -> Tuple[int, str, str]:
    """同进程调用 CLI main([...])，返回 (退出码, stdout, stderr)。"""
    code = cli.main(argv)
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def _log_lines(cli_env: Dict[str, Any]) -> List[str]:
    """读 fake systemctl 调用日志（无调用时返回空列表）。"""
    path: Path = cli_env["log"]
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _log_units(cli_env: Dict[str, Any]) -> List[str]:
    """把 fake 日志解析为被操作的 unit 名列表（断言不含 ssh 调用）。"""
    units: List[str] = []
    for line in _log_lines(cli_env):
        assert "fake-ssh-invoked" not in line, "测试不应调用 ssh：%s" % line
        parts = line.split()
        assert len(parts) >= 2, "fake 日志行格式异常：%s" % line
        units.append(parts[1])
    return units


def _subprocess_env(cli_env: Dict[str, Any]) -> Dict[str, str]:
    """子进程冒烟用 env：registry/expected/fake 命令全部指向 tmp。"""
    env = os.environ.copy()
    env.update(
        {
            "WSCF_SERVICE_REGISTRY": str(cli_env["registry"]),
            "WSCF_SERVICE_EXPECTED": str(cli_env["expected"]),
            "WSCFCTL_SYSTEMCTL": str(cli_env["systemctl"]),
            "WSCFCTL_SSH": str(cli_env["ssh"]),
            "WSCFCTL_FAKE_LOG": str(cli_env["log"]),
            "PYTHONPATH": str(ROOT)
            + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""),
        }
    )
    env.pop("WSCFCTL_SUDO", None)
    env.pop("WSCF_SERVICE_MODE", None)
    return env


def _run_subprocess(
    cli_env: Dict[str, Any], argv: List[str], timeout: float = 60.0
) -> "subprocess.CompletedProcess[str]":
    """以子进程方式运行 scripts/wscfctl.py（与真实安装后 wscfctl 等价）。"""
    return subprocess.run(
        [sys.executable, str(SCRIPT)] + argv,
        cwd=str(ROOT),
        env=_subprocess_env(cli_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# ---------- 夹具 ----------


@pytest.fixture(scope="module")
def cli() -> Any:
    """从 scripts/wscfctl.py 加载 CLI 模块（不执行 __main__）。"""
    assert SCRIPT.is_file(), "缺少 scripts/wscfctl.py（B 交付）"
    spec = importlib.util.spec_from_file_location("wscfctl_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Dict[str, Any]]:
    """tmp 全 local 注册表/expected + fake systemctl/ssh + 清缓存。"""
    registry_file = _write_yaml(
        tmp_path / "service_registry.yaml", _all_local_registry_data()
    )
    expected_file = tmp_path / "service_expected.yaml"
    _write_expected_file(expected_file, preset="small", on=set(sr.PRESETS["small"]))
    systemctl = _make_script(tmp_path / "fake-systemctl", FAKE_SYSTEMCTL)
    ssh = _make_script(tmp_path / "fake-ssh", FAKE_SSH)
    log = tmp_path / "systemctl.log"
    monkeypatch.delenv("WSCF_SERVICE_MODE", raising=False)
    monkeypatch.delenv("WSCFCTL_SUDO", raising=False)
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry_file))
    monkeypatch.setenv("WSCF_SERVICE_EXPECTED", str(expected_file))
    monkeypatch.setenv("WSCFCTL_SYSTEMCTL", str(systemctl))
    monkeypatch.setenv("WSCFCTL_SSH", str(ssh))
    monkeypatch.setenv("WSCFCTL_FAKE_LOG", str(log))
    sr.reset_cache()
    sr.reset_jobs_for_tests()
    yield {
        "registry": registry_file,
        "expected": expected_file,
        "systemctl": systemctl,
        "ssh": ssh,
        "log": log,
    }
    sr.reset_jobs_for_tests()
    sr.reset_cache()


# ---------- 1. fake 环境自检 ----------


def test_fake_systemctl_script_works(cli_env: Dict[str, Any]) -> None:
    """§7-1：fake systemctl 的 show 输出 running 三件套，可直接被命令行调用。"""
    result = subprocess.run(
        [str(cli_env["systemctl"]), "show", "wscf-svc-ingest.service"],
        env=_subprocess_env(cli_env),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert "LoadState=loaded" in result.stdout
    assert "ActiveState=active" in result.stdout
    assert "SubState=running" in result.stdout


# ---------- 2. status ----------


def test_status_text_contract(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-3：status 输出 8 服务 + 2 门户共 10 行，行格式严格合同 §4，退出 0。"""
    code, out, err = _run(cli, capsys, ["status"])
    assert code == 0, err
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 10, out
    for line in lines:
        assert STATUS_LINE_RE.match(line), "行格式不符：%r" % line
    ids = [line.split()[0] for line in lines]
    assert ids[:8] == list(CONTRACT_IDS)
    assert ids[8:] == ["portal-admin", "portal-screen"]
    for line in lines[:8]:
        parts = line.split()
        assert parts[1] == "running"
        assert parts[2] == "local:%d" % CONTRACT_PORTS[parts[0]]
    # status 只调用 show，不写 systemctl 动作日志
    assert _log_lines(cli_env) == []


def test_status_json_is_list(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-3：status --json 是长度 10 的 list，行字段严格合同 §5 的 8 键。"""
    code, out, err = _run(cli, capsys, ["status", "--json"])
    assert code == 0, err
    rows = json.loads(out)
    assert isinstance(rows, list)
    assert len(rows) == 10
    assert [row["id"] for row in rows[:8]] == list(CONTRACT_IDS)
    for row in rows:
        assert set(row) == ROW_FIELDS, row
    assert rows[0]["host"] == "local"
    assert rows[0]["port"] == CONTRACT_PORTS["ingest"]
    assert rows[6]["backend"] == "cuda"


# ---------- 3. preset ----------


def test_preset_small_only_writes_expected(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-4：preset small 只写 expected（llm/vector false），fake systemctl 无调用。"""
    _write_expected_file(cli_env["expected"], preset="big", on=set(CONTRACT_IDS))
    code, out, err = _run(cli, capsys, ["preset", "small"])
    assert code == 0, err
    # §4 首行固定为 preset=<name> expected=<abs path>，其余行 on=/off=。
    first_line = out.splitlines()[0]
    first_match = re.match("^preset=([^ ]+) expected=([^ ]+)$", first_line)
    assert first_match is not None, "preset 首行格式不符：%r" % first_line
    assert first_match.group(1) == "small"
    assert Path(first_match.group(2)).resolve() == cli_env["expected"].resolve()
    tail: Dict[str, str] = {}
    for line in out.splitlines()[1:]:
        for token in line.split():
            if "=" in token:
                key, value = token.split("=", 1)
                tail[key] = value
    assert set(tail["on"].split(",")) == set(sr.PRESETS["small"])
    assert set(tail["off"].split(",")) == set(CONTRACT_IDS) - set(sr.PRESETS["small"])
    data = yaml.safe_load(cli_env["expected"].read_text(encoding="utf-8"))
    assert data["preset"] == "small"
    assert data["services"]["ingest"] is True
    assert data["services"]["llm"] is False
    assert data["services"]["vector"] is False
    assert _log_lines(cli_env) == []


def test_preset_custom_and_errors(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-4：custom --services 只开指定服务 + always_on；custom 缺 services/未知 preset 退出 1。"""
    code, out, err = _run(cli, capsys, ["preset", "custom", "--services", "kws,llm"])
    assert code == 0, err
    data = yaml.safe_load(cli_env["expected"].read_text(encoding="utf-8"))
    assert data["preset"] == "custom"
    assert data["services"]["ingest"] is True
    assert data["services"]["kws"] is True
    assert data["services"]["llm"] is True
    assert data["services"]["asr"] is False
    assert _log_lines(cli_env) == []
    code, out, err = _run(cli, capsys, ["preset", "custom"])
    assert code == 1
    assert "E_PRESET_SERVICES_REQUIRED" in err
    code, out, err = _run(cli, capsys, ["preset", "bogus"])
    assert code == 1


# ---------- 4. start / stop ----------


def test_start_all_dependency_order(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-5：start all 按依赖序调用 systemctl，输出 job_id，退出 0。"""
    code, out, err = _run(cli, capsys, ["start", "all", "--timeout", "30"])
    assert code == 0, err
    lines = out.splitlines()
    assert lines, out
    assert lines[0].startswith("job_id=svcjob-"), lines[0]
    assert "action=start" in lines[0]
    assert lines[-1].startswith("job svcjob-")
    assert lines[-1].endswith("state=succeeded")
    assert sum("ok rc=0" in line for line in lines) == 8
    units = _log_units(cli_env)
    reg = sr.get_registry()
    assert units == [sr.UNIT_NAMES[sid] for sid in reg.start_order()]
    assert units[0] == "wscf-svc-ingest.service"


def test_stop_all_reverse_order_without_always_on(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-5：stop all 按反序执行且跳过 always_on（ingest），退出 0。"""
    code, out, err = _run(cli, capsys, ["stop", "all", "--timeout", "30"])
    assert code == 0, err
    units = _log_units(cli_env)
    reg = sr.get_registry()
    always_on = {sid for sid in reg.ids() if reg.get(sid).always_on}
    expected = [sr.UNIT_NAMES[sid] for sid in reg.stop_order() if sid not in always_on]
    assert units == expected
    assert len(units) == 7
    assert "wscf-svc-ingest.service" not in units
    assert "job svcjob-" in out and "state=succeeded" in out


def test_start_single_and_job_subcommand(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-5：start <svc> 只启一个服务；job <id> 在同进程内可查且失败 job 退出 1。"""
    code, out, err = _run(cli, capsys, ["start", "kws"])
    assert code == 0, err
    assert _log_units(cli_env) == ["wscf-svc-kws.service"]
    first_line = out.splitlines()[0]
    job_id = first_line.split()[0].split("=", 1)[1]
    assert job_id.startswith("svcjob-")
    code, out, err = _run(cli, capsys, ["job", job_id])
    assert code == 0, err
    assert "state=succeeded" in out
    assert "kws start ok rc=0" in out
    code, out, err = _run(cli, capsys, ["job", "svcjob-nope"])
    assert code == 1
    assert "E_JOB_UNKNOWN" in err


def test_stop_always_on_and_unknown_service(
    cli: Any, cli_env: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """§7-5：stop ingest -> 1 + E_SERVICE_ALWAYS_ON；未知服务 -> 1 + E_SERVICE_UNKNOWN。"""
    code, out, err = _run(cli, capsys, ["stop", "ingest"])
    assert code == 1
    assert "E_SERVICE_ALWAYS_ON" in err
    assert _log_lines(cli_env) == []
    code, out, err = _run(cli, capsys, ["start", "bogus"])
    assert code == 1
    assert "E_SERVICE_UNKNOWN" in err


# ---------- 5. doctor ----------


def _patch_running_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 systemctl show/http_probe 换成常 running/healthy，避免真实探测。"""

    def fake_show(value: Any, host: str = "local", **kwargs: Any) -> Dict[str, str]:
        return {"LoadState": "loaded", "ActiveState": "active", "SubState": "running"}

    def fake_http(url: str, timeout: float = 0.0, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(sr, "systemctl_show", fake_show)
    monkeypatch.setattr(sr, "http_probe", fake_http)


def test_doctor_ok(
    cli: Any,
    cli_env: Dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7-6：doctor 逐行 [level] name: detail，末尾 doctor: ok errors=0，退出 0。"""
    _patch_running_probes(monkeypatch)
    code, out, err = _run(cli, capsys, ["doctor"])
    assert code == 0, (out, err)
    assert "[ok]" in out
    assert "registry:" in out
    assert "doctor: ok errors=0" in out
    assert "warnings=" in out


def test_doctor_bad_mode_exit_1(
    cli: Any,
    cli_env: Dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7-6：注入坏 WSCF_SERVICE_MODE 时 doctor 退出 1。"""
    _patch_running_probes(monkeypatch)
    monkeypatch.setenv("WSCF_SERVICE_MODE", "bogus")
    code, out, err = _run(cli, capsys, ["doctor"])
    assert code == 1
    assert "doctor: failed" in out or "E_SERVICE_MODE_INVALID" in (out + err)


# ---------- 6. 子进程冒烟 ----------


def test_subprocess_help(cli_env: Dict[str, Any]) -> None:
    """§7-7：python scripts/wscfctl.py --help 退出 0。"""
    result = _run_subprocess(cli_env, ["--help"])
    assert result.returncode == 0, result.stderr
    for token in ("status", "start", "stop", "preset", "doctor", "job"):
        assert token in result.stdout


def test_subprocess_status(cli_env: Dict[str, Any]) -> None:
    """§7-7：子进程 status 退出 0，输出 10 行（8 服务 + 2 门户）。"""
    result = _run_subprocess(cli_env, ["status"])
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 10, result.stdout
    assert [line.split()[0] for line in lines[:8]] == list(CONTRACT_IDS)
    assert all(STATUS_LINE_RE.match(line) for line in lines), lines


def test_subprocess_preset_bogus(cli_env: Dict[str, Any]) -> None:
    """§7-7：子进程 preset bogus 退出 1。"""
    result = _run_subprocess(cli_env, ["preset", "bogus"])
    assert result.returncode == 1


# ---------- 7. systemd 模板一致性 ----------


def test_systemd_unit_templates_contract() -> None:
    """§7-8：deploy/systemd 下 7 个单元存在，段/ExecStart/端口与注册表一致。"""
    systemd_dir = sr.SYSTEMD_DIR
    assert systemd_dir.is_dir(), "缺少 deploy/systemd 目录（B 交付）"
    names = sorted(path.name for path in systemd_dir.glob("wscf-svc-*.service"))
    expected_names = sorted(sr.UNIT_NAMES[sid] for sid in SYSTEMD_UNIT_IDS)
    assert names == expected_names
    for sid in SYSTEMD_UNIT_IDS:
        path = systemd_dir / sr.UNIT_NAMES[sid]
        text = path.read_text(encoding="utf-8")
        assert (path.stat().st_mode & 0o777) == 0o644, "%s 权限应为 644" % path
        for section in ("[Unit]", "[Service]", "[Install]"):
            assert section in text, "%s 缺少 %s" % (path, section)
        assert "ExecStart=" in text
        match = re.search("--port[ ]+([0-9]+)", text)
        assert match is not None, "%s ExecStart 未带 --port" % path
        assert int(match.group(1)) == CONTRACT_PORTS[sid]
        assert "WSCF_SERVICE_MODE=split" in text
        assert "WSCF_SERVICE_REGISTRY=/opt/wscf/config/service_registry.yaml" in text
        assert "Restart=on-failure" in text
        assert "WantedBy=multi-user.target" in text
        assert "User=wscf" in text and "WorkingDirectory=/opt/wscf" in text
        after_lines = [line for line in text.splitlines() if line.startswith("After=")]
        assert after_lines, "%s 缺少 After=" % path
        if sid == "ingest":
            assert "wscf-svc-ingest.service" not in after_lines[0]
        else:
            assert "wscf-svc-ingest.service" in after_lines[0]
        assert "Wants=network-online.target" in text
