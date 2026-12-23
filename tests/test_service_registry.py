"""AI-1 服务底座单测：service_registry 全量接口 + 8501 服务 API。

 覆盖任务书 §3/§5 与接口合同 §2/§5 的测试矩阵：
1) 合同注册表加载；2) 校验失败矩阵；3) 缺失/坏 YAML；4) host 解析；5) unit 映射；
6) 依赖顺序；7) preset；8) save/load expected；9) consistency；10) service_mode；
11) 状态探测（注入 probe_systemd/probe_http）；12) 启停 job；13) doctor。
另加 §6 的 8501 API 合同用例（最小 FastAPI app + dependency_overrides）与
main.py router 注册的 wiring 测试。

约束：不启动真服务、不执行真 systemctl/ssh/sudo、不监听端口、不连 DB；所有探测/执行器
注入 fake；每个用例清 service_registry.reset_cache() 与 reset_jobs_for_tests()。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Set, Tuple

import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import service_registry as sr  # noqa: E402
from app.portal import auth as portal_auth  # noqa: E402
from app.portal.api import services  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402

# 合同 §2：8 个服务、端口、依赖、host（冻结值）。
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
CONTRACT_HOSTS: Dict[str, str] = {
    "ingest": "local",
    "kws": "local",
    "aed": "local",
    "asr": "xb",
    "emotion": "xb",
    "vector": "xb",
    "llm": "xb",
    "grading": "xb",
}
# 合同 §5：GET /api/services 每行严格字段；§1.9：job 快照固定字段。
ROW_FIELDS: Set[str] = {
    "id",
    "state",
    "host",
    "port",
    "healthy",
    "backend",
    "requires",
    "always_on",
}
JOB_FIELDS: Set[str] = {
    "job_id",
    "action",
    "services",
    "state",
    "started_at",
    "finished_at",
    "output",
    "error",
}


# ---------- 通用工具 ----------


def _base_registry_data() -> Dict[str, Any]:
    """读取合同注册表 YAML（同时验证 A 的文件），返回可变 dict 供失败用例改坏。"""
    path = ROOT / "config" / "service_registry.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _write_yaml(path: Path, data: Any) -> Path:
    """把 python 对象写成 YAML 文件并返回路径。"""
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return path


def _write_expected_file(path: Path, *, preset: str, on: Set[str]) -> Path:
    """按合同 §1.8 的格式写期望状态文件（8 个键全列）。"""
    data = {
        "version": 1,
        "preset": preset,
        "updated_at": "2026-12-16T20:00:00+08:00",
        "services": {sid: bool(sid in on) for sid in CONTRACT_IDS},
    }
    return _write_yaml(path, data)


def _expect_registry_error(
    code: str, func: Callable[..., Any], *args: Any, **kwargs: Any
) -> "sr.RegistryError":
    """断言调用抛出指定错误码的 RegistryError，返回异常对象。"""
    with pytest.raises(sr.RegistryError) as excinfo:
        func(*args, **kwargs)
    exc = excinfo.value
    assert exc.code == code, "期望错误码 %s，实际 %s（%s）" % (code, exc.code, exc.message)
    assert exc.message, "RegistryError.message 不应为空"
    return exc


def _sid_of(value: Any) -> str:
    """兼容 probe 收到 ServiceDef 或服务 id/unit 名等形态，统一取服务 id。"""
    if hasattr(value, "id"):
        return str(value.id)
    text = str(value)
    for sid, unit in sr.UNIT_NAMES.items():
        if text in (sid, unit):
            return sid
    return text


def _fake_show_factory(states: Dict[str, str]) -> Callable[..., Dict[str, str]]:
    """构造 systemctl show 桩：按服务 id 返回 ActiveState；not-found 只给 LoadState。"""

    def fake_show(value: Any, host: str = "local", **kwargs: Any) -> Dict[str, str]:
        active = states.get(_sid_of(value), "active")
        if active == "not-found":
            return {"LoadState": "not-found"}
        return {"LoadState": "loaded", "ActiveState": active, "SubState": "running"}

    return fake_show


def _fake_http_factory(
    healthy_ports: Set[int], seen_timeouts: List[float]
) -> Callable[..., bool]:
    """构造 http_probe 桩：URL 里出现指定端口即 healthy；记录 timeout 便于断言。"""

    def fake_http(url: str, timeout: float = 0.0, **kwargs: Any) -> bool:
        seen_timeouts.append(float(timeout))
        return any(str(port) in url for port in healthy_ports)

    return fake_http


async def _portal_error_handler(request: Request, exc: PortalError) -> JSONResponse:
    """PortalError -> 契约错误体（与 app/portal/main.py 一致）。"""
    return JSONResponse(exc.payload(), status_code=exc.status)


# ---------- 夹具 ----------


@pytest.fixture(autouse=True)
def clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """每个用例清缓存/job 表与本任务相关 env，避免相互污染。"""
    for name in (
        "WSCF_SERVICE_REGISTRY",
        "WSCF_SERVICE_EXPECTED",
        "WSCF_SERVICE_MODE",
        "WSCFCTL_SYSTEMCTL",
        "WSCFCTL_SSH",
        "WSCFCTL_SUDO",
    ):
        monkeypatch.delenv(name, raising=False)
    sr.reset_cache()
    sr.reset_jobs_for_tests()
    yield
    sr.reset_jobs_for_tests()
    sr.reset_cache()


# ---------- 1. 常量 / 路径 env ----------


def test_contract_constants() -> None:
    """§1.2：模块级常量与合同一致。"""
    assert tuple(sr.REQUIRED_SERVICES) == CONTRACT_IDS
    assert set(sr.VALID_KINDS) == {"edge", "cpu", "gpu", "portal"}
    assert set(sr.VALID_BACKENDS) == {"cuda", "hygon", "ascend", "cpu"}
    assert set(sr.VALID_MODES) == {"split", "legacy"}
    assert tuple(sr.PRESET_NAMES) == ("small", "standard", "big", "custom")
    assert tuple(sr.PRESETS["small"]) == (
        "ingest",
        "kws",
        "aed",
        "asr",
        "emotion",
        "grading",
    )
    assert "llm" not in sr.PRESETS["small"] and "vector" not in sr.PRESETS["small"]
    assert "vector" in sr.PRESETS["standard"] and "llm" not in sr.PRESETS["standard"]
    assert set(sr.PRESETS["big"]) == set(CONTRACT_IDS)
    assert sr.UNIT_NAMES["llm"] == "vllm.service"
    assert sr.UNIT_NAMES["grading"] == "wscf-svc-grading.service"
    assert sr.STATE_RUNNING == "running"
    assert sr.STATE_STOPPED == "stopped"
    assert sr.STATE_FAILED == "failed"
    assert sr.STATE_STARTING == "starting"
    assert sr.STATE_UNKNOWN == "unknown"
    assert sr.DEFAULT_HTTP_TIMEOUT_S == 2.0
    portal_ids = [svc.id for svc in sr.PORTAL_SERVICES]
    assert portal_ids == ["portal-admin", "portal-screen"]
    assert [svc.port for svc in sr.PORTAL_SERVICES] == [8501, 8502]
    assert all(svc.always_on for svc in sr.PORTAL_SERVICES)
    assert all(svc.kind == "portal" for svc in sr.PORTAL_SERVICES)


def test_default_paths_point_to_repo_config() -> None:
    """§1.2：默认注册表/期望文件/systemd 目录都在仓库内。"""
    assert sr.ROOT == ROOT
    assert sr.DEFAULT_REGISTRY_PATH == ROOT / "config" / "service_registry.yaml"
    assert sr.DEFAULT_EXPECTED_PATH == ROOT / "config" / "service_expected.yaml"
    assert sr.SYSTEMD_DIR == ROOT / "deploy" / "systemd"


def test_path_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """§1.3：路径/命令 env 每次调用读取，可被测试覆盖。"""
    assert sr.registry_path() == sr.DEFAULT_REGISTRY_PATH
    assert sr.expected_path() == sr.DEFAULT_EXPECTED_PATH
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(tmp_path / "r.yaml"))
    monkeypatch.setenv("WSCF_SERVICE_EXPECTED", str(tmp_path / "e.yaml"))
    assert sr.registry_path() == tmp_path / "r.yaml"
    assert sr.expected_path() == tmp_path / "e.yaml"
    assert sr.systemctl_binary() == "systemctl"
    monkeypatch.setenv("WSCFCTL_SYSTEMCTL", str(tmp_path / "fake-systemctl"))
    assert sr.systemctl_binary() == str(tmp_path / "fake-systemctl")
    assert sr.ssh_binary() == "ssh"
    monkeypatch.setenv("WSCFCTL_SSH", str(tmp_path / "fake-ssh"))
    assert sr.ssh_binary() == str(tmp_path / "fake-ssh")
    assert sr.sudo_prefix() == []
    monkeypatch.setenv("WSCFCTL_SUDO", "sudo -n")
    assert sr.sudo_prefix() == ["sudo", "-n"]


# ---------- 2. 合同注册表加载 ----------


def test_load_contract_registry() -> None:
    """§7-1：加载合同注册表（8 服务/端口/requires/always_on/backend）。"""
    reg = sr.load_registry()
    assert reg.version == 1
    assert reg.ids() == list(CONTRACT_IDS)
    assert reg.validate() == []
    for sid in CONTRACT_IDS:
        svc = reg.get(sid)
        assert svc.id == sid
        assert svc.port == CONTRACT_PORTS[sid]
        assert svc.host == CONTRACT_HOSTS[sid]
        assert svc.health.startswith("/")
        assert isinstance(svc.always_on, bool)
    assert reg.get("kws").port == 8770 and reg.get("aed").port == 8771
    assert tuple(reg.get("kws").requires) == ("ingest",)
    assert tuple(reg.get("asr").requires) == ("ingest",)
    assert tuple(reg.get("emotion").requires) == ("ingest",)
    assert tuple(reg.get("grading").requires) == ("ingest",)
    assert tuple(reg.get("vector").requires) == ()
    assert reg.get("ingest").always_on is True
    assert all(not reg.get(sid).always_on for sid in CONTRACT_IDS if sid != "ingest")
    assert reg.get("llm").backend == "cuda"
    assert reg.get("llm").health == "/v1/models"
    assert reg.get("grading").health == "/v1/health"
    for sid in ("ingest", "kws", "aed", "asr", "emotion", "vector", "grading"):
        assert reg.get(sid).backend == ""
    # 字符串路径同样可用
    assert sr.load_registry(str(sr.DEFAULT_REGISTRY_PATH)).ids() == list(CONTRACT_IDS)


def test_get_registry_cache_and_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§1.5：get_registry 缓存、reset_cache、refresh；get_service/unit_name 走注册表。"""
    reg_path = tmp_path / "service_registry.yaml"
    reg_path.write_text(
        (ROOT / "config" / "service_registry.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(reg_path))
    sr.reset_cache()
    first = sr.get_registry()
    assert sr.get_registry() is first
    assert sr.get_service("kws").port == 8770
    assert sr.unit_name("kws") == "wscf-svc-kws.service"
    sr.reset_cache()
    reloaded = sr.get_registry()
    assert reloaded.ids() == first.ids()
    assert sr.get_registry(refresh=True).ids() == first.ids()


# ---------- 3. 校验失败矩阵 / 缺失 / 坏 YAML ----------


_VALIDATION_BREAKERS: List[Tuple[str, Callable[[Dict[str, Any]], Any]]] = [
    ("version_not_1", lambda d: d.update(version=2)),
    ("services_empty", lambda d: d.update(services={})),
    ("missing_ingest", lambda d: d["services"].pop("ingest")),
    (
        "unknown_service",
        lambda d: d["services"].__setitem__(
            "bogus", {"kind": "cpu", "host": "local", "port": 9000, "health": "/health"}
        ),
    ),
    ("bad_kind", lambda d: d["services"]["kws"].__setitem__("kind", "quantum")),
    ("bad_port_zero", lambda d: d["services"]["kws"].__setitem__("port", 0)),
    ("bad_port_high", lambda d: d["services"]["kws"].__setitem__("port", 70000)),
    ("bad_port_str", lambda d: d["services"]["kws"].__setitem__("port", "8770")),
    ("duplicate_port", lambda d: d["services"]["kws"].__setitem__("port", 8765)),
    ("bad_host_http", lambda d: d["services"]["kws"].__setitem__("host", "http://xb")),
    ("bad_host_slash", lambda d: d["services"]["kws"].__setitem__("host", "xb/foo")),
    ("bad_host_space", lambda d: d["services"]["kws"].__setitem__("host", "xb host")),
    ("bad_host_with_port", lambda d: d["services"]["kws"].__setitem__("host", "xb:8080")),
    ("bad_health", lambda d: d["services"]["kws"].__setitem__("health", "health")),
    ("bad_health_type", lambda d: d["services"]["kws"].__setitem__("health", 123)),
    ("self_dependency", lambda d: d["services"]["asr"].__setitem__("requires", ["asr"])),
    (
        "missing_dependency",
        lambda d: d["services"]["kws"].__setitem__("requires", ["nope"]),
    ),
    (
        "dependency_cycle",
        lambda d: (
            d["services"]["asr"].__setitem__("requires", ["grading"]),
            d["services"]["grading"].__setitem__("requires", ["asr"]),
        ),
    ),
    (
        "requires_not_list",
        lambda d: d["services"]["kws"].__setitem__("requires", "ingest"),
    ),
    ("bad_backend", lambda d: d["services"]["llm"].__setitem__("backend", "tensorflow")),
    (
        "ingest_not_always_on",
        lambda d: d["services"]["ingest"].__setitem__("always_on", False),
    ),
    (
        "always_on_not_bool",
        lambda d: d["services"]["ingest"].__setitem__("always_on", "true"),
    ),
]


@pytest.mark.parametrize(
    "case_id,breaker",
    _VALIDATION_BREAKERS,
    ids=[item[0] for item in _VALIDATION_BREAKERS],
)
def test_load_registry_validation_matrix(
    tmp_path: Path, case_id: str, breaker: Callable[[Dict[str, Any]], Any]
) -> None:
    """§7-2：注册表校验规则 1~9，任一不满足 -> E_REGISTRY_INVALID。"""
    data = _base_registry_data()
    breaker(data)
    path = _write_yaml(tmp_path / ("bad-%s.yaml" % case_id), data)
    _expect_registry_error("E_REGISTRY_INVALID", sr.load_registry, path)


def test_load_registry_missing_file(tmp_path: Path) -> None:
    """§7-3：文件缺失 -> E_REGISTRY_MISSING。"""
    _expect_registry_error("E_REGISTRY_MISSING", sr.load_registry, tmp_path / "nope.yaml")


def test_load_registry_bad_yaml(tmp_path: Path) -> None:
    """§7-3：YAML 解析失败 -> E_REGISTRY_INVALID。"""
    path = tmp_path / "broken.yaml"
    path.write_text("services: [unclosed\n", encoding="utf-8")
    _expect_registry_error("E_REGISTRY_INVALID", sr.load_registry, path)


# ---------- 4. host 解析 / ServiceDef 属性 ----------


@pytest.mark.parametrize("host", ["local", "127.0.0.1", "localhost", "::1"])
def test_is_local_host_true(host: str) -> None:
    """§7-4：local 形态（含回环）判定为本地。"""
    assert sr.is_local_host(host) is True


@pytest.mark.parametrize("host", ["xb", "10.1.2.3", "192.168.1.20"])
def test_is_local_host_false(host: str) -> None:
    """§7-4：主机名/IP 原样视为远端。"""
    assert sr.is_local_host(host) is False


@pytest.mark.parametrize(
    "host,expected",
    [
        ("local", "127.0.0.1"),
        ("127.0.0.1", "127.0.0.1"),
        ("localhost", "127.0.0.1"),
        ("::1", "127.0.0.1"),
        ("xb", "xb"),
        ("10.1.2.3", "10.1.2.3"),
    ],
)
def test_resolve_host(host: str, expected: str) -> None:
    """§7-4：local 解析为 127.0.0.1，其它主机名/IP 原样。"""
    assert sr.resolve_host(host) == expected


def test_service_def_properties() -> None:
    """§1.5：unit/is_local/is_startable/bind_host/base_url/health_url/as_dict。"""
    reg = sr.load_registry()
    ingest = reg.get("ingest")
    assert ingest.is_local is True
    assert ingest.bind_host == "127.0.0.1"
    assert ingest.base_url == "http://127.0.0.1:8765"
    assert ingest.health_url == "http://127.0.0.1:8765/health"
    llm = reg.get("llm")
    assert llm.is_local is False
    assert llm.is_startable is True
    assert llm.bind_host == "xb"
    assert llm.base_url == "http://xb:8000"
    assert llm.health_url == "http://xb:8000/v1/models"
    assert llm.unit == "vllm.service"
    assert llm.as_dict() == {
        "id": "llm",
        "kind": "gpu",
        "host": "xb",
        "port": 8000,
        "health": "/v1/models",
        "requires": [],
        "always_on": False,
        "backend": "cuda",
    }
    assert sr.PORTAL_SERVICES[0].is_startable is False
    assert sr.PORTAL_SERVICES[0].health_url == "http://127.0.0.1:8501/api/health"


def test_service_def_defaults_and_unknown_unit() -> None:
    """§1.5：缺省字段 + 未知 id 的 unit 属性抛 E_SERVICE_UNKNOWN。"""
    svc = sr.ServiceDef(id="kws", kind="edge", host="local", port=8770)
    assert svc.health == "/health"
    assert tuple(svc.requires) == ()
    assert svc.always_on is False
    assert svc.backend == ""
    assert svc.unit == "wscf-svc-kws.service"
    assert svc.as_dict()["requires"] == []
    bogus = sr.ServiceDef(id="bogus", kind="cpu", host="local", port=1)
    _expect_registry_error("E_SERVICE_UNKNOWN", lambda: bogus.unit)


@pytest.mark.parametrize(
    "sid,expected_unit",
    [
        ("llm", "vllm.service"),
        ("grading", "wscf-svc-grading.service"),
        ("ingest", "wscf-svc-ingest.service"),
        ("vector", "wscf-svc-vector.service"),
        ("portal-admin", "wscf-portal-admin.service"),
    ],
)
def test_unit_mapping(sid: str, expected_unit: str) -> None:
    """§7-5：unit 名映射（llm 沿用 vllm.service）。"""
    assert sr.unit_name(sid) == expected_unit


def test_unit_name_unknown() -> None:
    """§7-5：未知 id 抛 E_SERVICE_UNKNOWN。"""
    _expect_registry_error("E_SERVICE_UNKNOWN", sr.unit_name, "bogus")


# ---------- 5. 依赖顺序 ----------


def test_dependency_order() -> None:
    """§7-6：ingest 第一；依赖先于被依赖；stop_order 为反序。"""
    reg = sr.load_registry()
    order = reg.dependency_order()
    assert order[0] == "ingest"
    assert sorted(order) == sorted(CONTRACT_IDS)
    for sid in CONTRACT_IDS:
        for requirement in reg.get(sid).requires:
            assert order.index(requirement) < order.index(sid)
    assert reg.start_order() == order
    assert reg.stop_order() == list(reversed(order))


# ---------- 6. preset / expected 文件 ----------


def test_preset_states_matrix() -> None:
    """§7-7：small/standard/big/custom 的开关矩阵与 always_on 强制 True。"""
    small = sr.preset_states("small")
    assert set(small) == set(CONTRACT_IDS)
    assert {sid for sid, on in small.items() if on} == set(sr.PRESETS["small"])
    standard = sr.preset_states("standard")
    assert standard["vector"] is True
    assert standard["llm"] is False
    big = sr.preset_states("big")
    assert set(big) == set(CONTRACT_IDS)
    assert all(big.values())
    custom = sr.preset_states("custom", ["kws", "llm"])
    assert {sid for sid, on in custom.items() if on} == {"ingest", "kws", "llm"}
    forced = sr.preset_states("custom", [])
    assert forced["ingest"] is True
    assert sum(1 for on in forced.values() if on) == 1
    assert sr.preset_states("small", registry=sr.load_registry()) == small


def test_preset_states_errors() -> None:
    """§7-7：未知 preset / custom 缺 services / 未知 id 的错误码。"""
    _expect_registry_error("E_PRESET_UNKNOWN", sr.preset_states, "huge")
    _expect_registry_error("E_PRESET_SERVICES_REQUIRED", sr.preset_states, "custom")
    _expect_registry_error("E_SERVICE_UNKNOWN", sr.preset_states, "custom", ["bogus"])


def test_apply_preset_only_writes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§7-7：apply_preset 只写期望状态文件，绝不触发启停。"""
    expected = tmp_path / "service_expected.yaml"
    monkeypatch.setenv("WSCF_SERVICE_EXPECTED", str(expected))

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("preset 不允许调用启停/systemctl")

    monkeypatch.setattr(sr, "run_systemctl", _forbidden)
    monkeypatch.setattr(sr, "run_action", _forbidden)
    result = sr.apply_preset("small")
    assert set(result) == {"preset", "on", "off", "file"}
    assert result["preset"] == "small"
    assert Path(result["file"]).resolve() == expected.resolve()
    assert set(result["on"]) == set(sr.PRESETS["small"])
    assert set(result["off"]) == set(CONTRACT_IDS) - set(sr.PRESETS["small"])
    data = yaml.safe_load(expected.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["preset"] == "small"
    assert data["services"]["ingest"] is True
    assert data["services"]["llm"] is False
    assert data["services"]["vector"] is False


def test_save_and_load_expected_roundtrip(tmp_path: Path) -> None:
    """§7-8：save_expected 落盘（version/preset/updated_at/8 键）且可被 load_expected 读回。"""
    path = tmp_path / "service_expected.yaml"
    states = sr.preset_states("standard")
    returned = sr.save_expected(states, preset="standard", path=path)
    assert Path(returned).resolve() == path.resolve()
    assert path.is_file()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["preset"] == "standard"
    assert isinstance(data["updated_at"], str) and data["updated_at"]
    assert set(data["services"]) == set(CONTRACT_IDS)
    assert all(isinstance(value, bool) for value in data["services"].values())
    assert sr.load_expected(path) == states


def test_save_expected_forces_always_on_and_fills_all_keys(tmp_path: Path) -> None:
    """§7-8：save_expected 写全 8 键并把 always_on 服务强制为 True。"""
    path = tmp_path / "partial.yaml"
    sr.save_expected({"kws": True}, preset="custom", path=path)
    loaded = sr.load_expected(path)
    assert set(loaded) == set(CONTRACT_IDS)
    assert loaded["kws"] is True
    assert loaded["ingest"] is True
    assert loaded["llm"] is False


def test_save_expected_errors(tmp_path: Path) -> None:
    """§7-8：未知服务 id -> E_SERVICE_UNKNOWN；未知 preset -> E_PRESET_UNKNOWN。"""
    _expect_registry_error(
        "E_SERVICE_UNKNOWN", sr.save_expected, {"bogus": True}, path=tmp_path / "x.yaml"
    )
    _expect_registry_error(
        "E_PRESET_UNKNOWN",
        sr.save_expected,
        {"ingest": True},
        preset="huge",
        path=tmp_path / "y.yaml",
    )


def test_load_expected_strict_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§7-8：strict 缺失/格式错分别报 E_EXPECTED_MISSING/E_EXPECTED_INVALID；非 strict 兜底全 True。"""
    missing = tmp_path / "missing.yaml"
    _expect_registry_error(
        "E_EXPECTED_MISSING", sr.load_expected, missing, strict=True
    )
    fallback = sr.load_expected(missing, strict=False)
    assert set(fallback) == set(CONTRACT_IDS)
    assert all(fallback.values())
    broken = tmp_path / "broken-expected.yaml"
    broken.write_text("services: [1, 2]\n", encoding="utf-8")
    _expect_registry_error(
        "E_EXPECTED_INVALID", sr.load_expected, broken, strict=True
    )
    assert sr.load_expected(broken, strict=False) == fallback
    monkeypatch.setenv("WSCF_SERVICE_EXPECTED", str(missing))
    assert sr.load_expected() == fallback


# ---------- 7. consistency ----------


def test_consistency_expected_actual() -> None:
    """§7-9：expected 按注册表顺序取期望开且已注册；actual 取 running 行。"""
    reg = sr.load_registry()
    expected = sr.preset_states("standard", registry=reg)
    running = {"ingest", "kws", "llm"}
    rows = [
        {"id": sid, "state": "running" if sid in running else "stopped"}
        for sid in reg.ids()
    ]
    result = sr.consistency(registry=reg, expected=expected, rows=rows)
    assert set(result) == {"expected", "actual"}
    assert result["expected"] == [sid for sid in reg.ids() if expected.get(sid)]
    assert result["actual"] == [sid for sid in reg.ids() if sid in running]
    assert result["expected"] == [
        "ingest",
        "kws",
        "aed",
        "asr",
        "emotion",
        "vector",
        "grading",
    ]


def test_consistency_empty_rows() -> None:
    """§7-9：rows 为空（无服务 running）时 actual 为空列表。"""
    reg = sr.load_registry()
    expected = sr.preset_states("small", registry=reg)
    result = sr.consistency(registry=reg, expected=expected, rows=[])
    assert result["actual"] == []
    assert set(result) == {"expected", "actual"}


# ---------- 8. service_mode ----------


def test_service_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """§7-10：默认 split、legacy、非法值 E_SERVICE_MODE_INVALID。"""
    assert sr.service_mode() == "split"
    monkeypatch.setenv("WSCF_SERVICE_MODE", "legacy")
    assert sr.service_mode() == "legacy"
    monkeypatch.setenv("WSCF_SERVICE_MODE", "bogus")
    _expect_registry_error("E_SERVICE_MODE_INVALID", sr.service_mode)


# ---------- 9. 状态探测 ----------


@pytest.mark.parametrize(
    "show,expected",
    [
        ({}, "unknown"),
        ({"LoadState": "not-found"}, "unknown"),
        (
            {"LoadState": "loaded", "ActiveState": "active", "SubState": "running"},
            "running",
        ),
        ({"ActiveState": "activating"}, "starting"),
        ({"ActiveState": "failed"}, "failed"),
        ({"ActiveState": "inactive"}, "stopped"),
        ({"ActiveState": "deactivating"}, "stopped"),
        ({"ActiveState": "weird-state"}, "unknown"),
    ],
)
def test_service_state_mapping(show: Dict[str, str], expected: str) -> None:
    """§7-11：systemctl show 输出 -> running/starting/failed/stopped/unknown。"""
    reg = sr.load_registry()
    seen: List[str] = []

    def fake_show(value: Any, host: str = "local", **kwargs: Any) -> Dict[str, str]:
        seen.append(host)
        return show

    assert sr.service_state(reg.get("ingest"), probe_systemd=fake_show) == expected
    assert sr.service_state("ingest", probe_systemd=fake_show) == expected
    assert seen and seen[0] == "local"


def test_http_probe_never_raises() -> None:
    """§7-11：http_probe 对不可达/非法 URL 一律 False，不抛异常。"""
    assert sr.http_probe("http://127.0.0.1:1/", timeout=0.1) is False
    assert sr.http_probe("not-a-url", timeout=0.1) is False


def test_collect_status_contract_fields() -> None:
    """§7-11：collect_status 行字段严格 8 键、顺序=注册表顺序、状态/healthy 来自注入探测。"""
    reg = sr.load_registry()
    states = {
        "ingest": "active",
        "kws": "inactive",
        "aed": "failed",
        "asr": "activating",
        "emotion": "not-found",
        "vector": "active",
        "llm": "active",
        "grading": "active",
    }
    fake_show = _fake_show_factory(states)
    timeouts: List[float] = []
    fake_http = _fake_http_factory({8765, 8000}, timeouts)
    rows = sr.collect_status(
        registry=reg,
        timeout=0.25,
        probe_http=fake_http,
        probe_systemd=fake_show,
        parallel=False,
    )
    assert len(rows) == len(CONTRACT_IDS)
    assert [row["id"] for row in rows] == list(CONTRACT_IDS)
    for row in rows:
        assert set(row) == ROW_FIELDS
    by_id = {row["id"]: row for row in rows}
    assert by_id["ingest"]["state"] == "running"
    assert by_id["kws"]["state"] == "stopped"
    assert by_id["aed"]["state"] == "failed"
    assert by_id["asr"]["state"] == "starting"
    assert by_id["emotion"]["state"] == "unknown"
    assert by_id["ingest"]["healthy"] is True
    assert by_id["kws"]["healthy"] is False
    assert by_id["llm"]["healthy"] is True
    assert by_id["llm"]["backend"] == "cuda"
    assert by_id["grading"]["healthy"] is False
    assert by_id["emotion"]["backend"] == ""
    assert by_id["asr"]["host"] == "xb"
    assert by_id["asr"]["requires"] == ["ingest"]
    assert by_id["ingest"]["always_on"] is True
    assert by_id["vector"]["host"] == "xb"
    assert by_id["vector"]["requires"] == []
    assert by_id["vector"]["backend"] == ""
    assert timeouts and all(value == 0.25 for value in timeouts)


def test_collect_status_include_portal() -> None:
    """§7-11：include_portal=True 在 8 个服务后追加 2 个门户行（字段同 8 键）。"""
    reg = sr.load_registry()
    fake_show = _fake_show_factory({})
    fake_http = _fake_http_factory(set(), [])
    rows = sr.collect_status(
        include_portal=True,
        registry=reg,
        timeout=0.1,
        probe_http=fake_http,
        probe_systemd=fake_show,
        parallel=False,
    )
    assert len(rows) == 10
    assert [row["id"] for row in rows[:8]] == list(CONTRACT_IDS)
    portals = rows[8:]
    assert [row["id"] for row in portals] == ["portal-admin", "portal-screen"]
    assert [row["port"] for row in portals] == [8501, 8502]
    for row in portals:
        assert set(row) == ROW_FIELDS
        assert row["host"] == "local"
        assert row["always_on"] is True
        assert row["backend"] == ""
        assert row["state"] == "running"


# ---------- 10. 启停 job ----------


def test_command_result_ok() -> None:
    """§1.7：CommandResult.ok == (returncode == 0)。"""
    assert sr.CommandResult().ok is True
    assert sr.CommandResult(returncode=2, stderr="boom").ok is False


def test_order_services() -> None:
    """§1.9：start 用依赖序；stop 用反序且跳过 always_on；子集按依赖序去重。"""
    reg = sr.load_registry()
    assert sr.order_services("start") == reg.start_order()
    assert sr.order_services("start", "all") == reg.start_order()
    always_on = {sid for sid in reg.ids() if reg.get(sid).always_on}
    assert sr.order_services("stop") == [
        sid for sid in reg.stop_order() if sid not in always_on
    ]
    assert sr.order_services("start", ["asr", "kws"]) == [
        sid for sid in reg.start_order() if sid in {"asr", "kws"}
    ]
    assert sr.order_services("start", ["kws", "kws"]) == ["kws"]


def test_order_services_errors() -> None:
    """§1.9：未知服务 / stop always_on 的错误码。"""
    _expect_registry_error("E_SERVICE_UNKNOWN", sr.order_services, "start", ["bogus"])
    _expect_registry_error("E_SERVICE_ALWAYS_ON", sr.order_services, "stop", ["ingest"])


def test_run_action_start_dependency_order() -> None:
    """§7-12：start 按依赖序执行、job 终态 succeeded、快照 8 字段。"""
    reg = sr.load_registry()
    calls: List[Tuple[str, str]] = []

    def executor(sid: str, action: str) -> "sr.CommandResult":
        calls.append((sid, action))
        return sr.CommandResult(command="fake", returncode=0)

    job = sr.run_action("start", executor=executor, wait=True)
    assert job.state == "succeeded"
    assert list(job.services) == reg.start_order()
    assert calls == [(sid, "start") for sid in reg.start_order()]
    snapshot = job.snapshot()
    assert set(snapshot) == JOB_FIELDS
    assert snapshot["job_id"].startswith("svcjob-")
    assert isinstance(snapshot["started_at"], int) and snapshot["started_at"] > 0
    assert isinstance(snapshot["finished_at"], int)
    assert snapshot["error"] is None
    assert len(snapshot["output"]) == len(reg.start_order())
    assert all("ok rc=0" in line for line in snapshot["output"])
    assert sr.get_job(snapshot["job_id"]) == snapshot


def test_run_action_stop_reverse_order_skips_always_on() -> None:
    """§7-12：stop 按反序执行且跳过 always_on（ingest）。"""
    reg = sr.load_registry()
    always_on = {sid for sid in reg.ids() if reg.get(sid).always_on}
    expected = [sid for sid in reg.stop_order() if sid not in always_on]
    calls: List[Tuple[str, str]] = []

    def executor(sid: str, action: str) -> "sr.CommandResult":
        calls.append((sid, action))
        return sr.CommandResult(command="fake", returncode=0)

    job = sr.run_action("stop", executor=executor, wait=True)
    assert job.state == "succeeded"
    assert list(job.services) == expected
    assert calls == [(sid, "stop") for sid in expected]
    assert "ingest" not in job.services
    assert len(expected) == len(CONTRACT_IDS) - 1


def test_run_action_failure_marks_failed() -> None:
    """§7-12：执行器非 0 -> job failed + error + 失败输出行。"""

    def executor(sid: str, action: str) -> "sr.CommandResult":
        return sr.CommandResult(command="fake", returncode=1, stderr="boom-" + sid)

    job = sr.run_action("start", ["kws"], executor=executor, wait=True)
    snapshot = job.snapshot()
    assert snapshot["state"] == "failed"
    assert snapshot["error"]
    assert "kws" in snapshot["error"]
    assert any("failed rc=1" in line for line in snapshot["output"])


def test_run_action_errors() -> None:
    """§7-12：未知 action -> E_INVALID_ACTION；stop always_on -> E_SERVICE_ALWAYS_ON。"""

    def executor(sid: str, action: str) -> "sr.CommandResult":
        return sr.CommandResult(command="fake", returncode=0)

    _expect_registry_error(
        "E_INVALID_ACTION", sr.run_action, "restart", executor=executor
    )
    _expect_registry_error(
        "E_SERVICE_ALWAYS_ON", sr.run_action, "stop", ["ingest"], executor=executor
    )
    _expect_registry_error(
        "E_SERVICE_UNKNOWN", sr.run_action, "start", ["bogus"], executor=executor
    )


def test_job_helpers_wait_get_reset() -> None:
    """§7-12：get_job/wait_job 未知返回 None；reset_jobs_for_tests 清空。"""

    def executor(sid: str, action: str) -> "sr.CommandResult":
        return sr.CommandResult(command="fake", returncode=0)

    job = sr.run_action("start", ["kws"], executor=executor)
    snapshot = sr.wait_job(job.job_id, timeout=5.0)
    assert snapshot is not None
    assert snapshot["state"] == "succeeded"
    assert sr.get_job(job.job_id) == snapshot
    assert sr.get_job("svcjob-unknown") is None
    assert sr.wait_job("svcjob-unknown", timeout=0.2) is None
    sr.reset_jobs_for_tests()
    assert sr.get_job(job.job_id) is None


# ---------- 11. doctor ----------


def test_doctor_ok_with_fake_probes() -> None:
    """§7-13：正常注册表 + 注入探测 -> ok True、errors 0、检查项齐全。"""
    reg = sr.load_registry()
    fake_show = _fake_show_factory({})
    fake_http = _fake_http_factory(set(CONTRACT_PORTS.values()), [])
    report = sr.doctor(registry=reg, probe_http=fake_http, probe_systemd=fake_show)
    assert set(report) == {"ok", "mode", "checks", "errors", "warnings"}
    assert report["ok"] is True
    assert report["errors"] == 0
    assert report["mode"] == "split"
    assert isinstance(report["checks"], list) and report["checks"]
    names = [check["name"] for check in report["checks"]]
    assert "registry" in names
    assert "service_mode" in names
    assert "expected" in names
    assert "unit_templates" in names
    for check in report["checks"]:
        assert set(check) == {"name", "level", "ok", "detail"}
        assert check["level"] in ("ok", "warn", "error", "info")
    for sid in CONTRACT_IDS:
        assert ("service:" + sid) in names
    unit_check = report["checks"][names.index("unit_templates")]
    assert unit_check["ok"] is True


def test_doctor_bad_registry_reports_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§7-13：注册表缺失 -> ok False 且 errors > 0。"""
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(tmp_path / "missing.yaml"))
    fake_show = _fake_show_factory({})
    fake_http = _fake_http_factory(set(), [])
    sr.reset_cache()
    report = sr.doctor(probe_http=fake_http, probe_systemd=fake_show)
    assert report["ok"] is False
    assert report["errors"] >= 1
    registry_checks = [check for check in report["checks"] if check["name"] == "registry"]
    assert registry_checks and registry_checks[0]["level"] == "error"


def test_doctor_invalid_mode_reports_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """§7-13：非法 WSCF_SERVICE_MODE -> ok False 且 errors > 0。"""
    monkeypatch.setenv("WSCF_SERVICE_MODE", "bogus")
    reg = sr.load_registry()
    fake_show = _fake_show_factory({})
    fake_http = _fake_http_factory(set(CONTRACT_PORTS.values()), [])
    report = sr.doctor(registry=reg, probe_http=fake_http, probe_systemd=fake_show)
    assert report["ok"] is False
    assert report["errors"] >= 1
    mode_checks = [check for check in report["checks"] if check["name"] == "service_mode"]
    assert mode_checks and mode_checks[0]["ok"] is False


# ---------- 12. 8501 服务 API（§6） ----------


def _fake_user() -> Dict[str, Any]:
    """已登录用户桩（依赖覆盖用）。"""
    return {"user_id": "U-000001", "police_id": "900001", "role": "root"}


@pytest.fixture()
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Dict[str, Any]]:
    """最小 FastAPI app + 依赖覆盖 + 全 fake 探测/执行器（不触真实 systemctl/端口）。"""
    registry_file = tmp_path / "service_registry.yaml"
    registry_file.write_text(
        (ROOT / "config" / "service_registry.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    expected_file = tmp_path / "service_expected.yaml"
    _write_expected_file(expected_file, preset="small", on=set(sr.PRESETS["small"]))
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry_file))
    monkeypatch.setenv("WSCF_SERVICE_EXPECTED", str(expected_file))
    sr.reset_cache()
    sr.reset_jobs_for_tests()
    calls: List[Tuple[str, str, str]] = []
    http_timeouts: List[float] = []

    def fake_run_systemctl(
        value: Any,
        action: str,
        host: str = "local",
        timeout: float = sr.DEFAULT_CMD_TIMEOUT_S,
        **kwargs: Any,
    ) -> "sr.CommandResult":
        calls.append((_sid_of(value), action, host))
        return sr.CommandResult(command="fake", returncode=0, stdout="", stderr="")

    def fake_systemctl_show(
        value: Any, host: str = "local", timeout: float = 0.0, **kwargs: Any
    ) -> Dict[str, str]:
        return {"LoadState": "loaded", "ActiveState": "active", "SubState": "running"}

    def fake_http_probe(url: str, timeout: float = 0.0, **kwargs: Any) -> bool:
        http_timeouts.append(float(timeout))
        return True

    monkeypatch.setattr(sr, "run_systemctl", fake_run_systemctl)
    monkeypatch.setattr(sr, "systemctl_show", fake_systemctl_show)
    monkeypatch.setattr(sr, "http_probe", fake_http_probe)
    app = FastAPI()
    app.add_exception_handler(PortalError, _portal_error_handler)
    app.include_router(services.router, prefix="/api")
    app.dependency_overrides[portal_auth.current_user] = _fake_user
    with TestClient(app) as client:
        yield {
            "client": client,
            "app": app,
            "calls": calls,
            "http_timeouts": http_timeouts,
            "expected_file": expected_file,
            "registry_file": registry_file,
        }
    app.dependency_overrides.clear()
    sr.reset_jobs_for_tests()
    sr.reset_cache()


def test_api_list_services_contract(api_env: Dict[str, Any]) -> None:
    """§6 GET /api/services：200、8 行、字段严格合同 §5、探测超时用 PROBE_TIMEOUT_S。"""
    response = api_env["client"].get("/api/services")
    assert response.status_code == 200
    rows = response.json()
    assert isinstance(rows, list)
    assert len(rows) == len(CONTRACT_IDS)
    assert [row["id"] for row in rows] == list(CONTRACT_IDS)
    for row in rows:
        assert set(row) == ROW_FIELDS
        assert row["state"] == "running"
        assert row["healthy"] is True
        assert row["host"] == CONTRACT_HOSTS[row["id"]]
        assert row["port"] == CONTRACT_PORTS[row["id"]]
        assert isinstance(row["requires"], list)
        assert isinstance(row["always_on"], bool)
        assert isinstance(row["backend"], str)
    assert api_env["http_timeouts"]
    assert all(value == services.PROBE_TIMEOUT_S for value in api_env["http_timeouts"])


def test_api_public_reads_and_login_for_control() -> None:
    """GET /api/services 与 /api/services/models 免登录（8502 降级条/4B 卡片用）；控制端点仍需登录。"""
    app = FastAPI()
    app.add_exception_handler(PortalError, _portal_error_handler)
    app.include_router(services.router, prefix="/api")
    with TestClient(app) as client:
        assert client.get("/api/services").status_code == 200
        assert client.get("/api/services/models").status_code == 200
        response = client.post("/api/services/kws/start")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_REQUIRED"


def test_api_start_returns_202_job_id(api_env: Dict[str, Any]) -> None:
    """§6 POST /api/services/{id}/start：202 {'job_id'}，job 可查询且终态 succeeded。"""
    client = api_env["client"]
    response = client.post("/api/services/kws/start")
    assert response.status_code == 202
    body = response.json()
    assert set(body) == {"job_id"}
    assert str(body["job_id"]).startswith("svcjob-")
    snapshot = sr.wait_job(body["job_id"], timeout=5.0)
    assert snapshot is not None
    assert snapshot["state"] == "succeeded"
    assert ("kws", "start", "local") in api_env["calls"]
    job_response = client.get("/api/services/jobs/%s" % body["job_id"])
    assert job_response.status_code == 200
    job_body = job_response.json()
    assert set(job_body) == JOB_FIELDS
    assert job_body["state"] == "succeeded"


def test_api_stop_returns_202_job_id(api_env: Dict[str, Any]) -> None:
    """§6 POST /api/services/{id}/stop：可控服务 202 {'job_id'}，按 stop 语义执行。"""
    client = api_env["client"]
    response = client.post("/api/services/kws/stop")
    assert response.status_code == 202
    body = response.json()
    assert set(body) == {"job_id"}
    snapshot = sr.wait_job(body["job_id"], timeout=5.0)
    assert snapshot is not None and snapshot["state"] == "succeeded"
    assert ("kws", "stop", "local") in api_env["calls"]


def test_api_stop_always_on_conflict(api_env: Dict[str, Any]) -> None:
    """§6：stop always_on -> 409 E_SERVICE_ALWAYS_ON。"""
    response = api_env["client"].post("/api/services/ingest/stop")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_SERVICE_ALWAYS_ON"


def test_api_registry_fault_maps_to_500(
    api_env: Dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§6.1：注册表/期望文件故障 -> PortalError 500（原样保留 RegistryError 错误码）。"""
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(tmp_path / "missing.yaml"))
    sr.reset_cache()
    response = api_env["client"].get("/api/services")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "E_REGISTRY_MISSING"


def test_api_unknown_service_and_job(api_env: Dict[str, Any]) -> None:
    """§6：未知服务 404 E_SERVICE_UNKNOWN；未知 job 404 E_JOB_UNKNOWN。"""
    client = api_env["client"]
    response = client.post("/api/services/bogus/start")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_SERVICE_UNKNOWN"
    job_response = client.get("/api/services/jobs/svcjob-unknown")
    assert job_response.status_code == 404
    assert job_response.json()["error"]["code"] == "E_JOB_UNKNOWN"


def test_api_preset_contract(api_env: Dict[str, Any]) -> None:
    """§6 POST /api/services/preset：200 {preset,on,off,file}；custom 缺 services 400。"""
    client = api_env["client"]
    expected_file = api_env["expected_file"]
    response = client.post("/api/services/preset", json={"preset": "small"})
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"preset", "on", "off", "file"}
    assert body["preset"] == "small"
    assert Path(body["file"]).resolve() == expected_file.resolve()
    assert body["on"] == ["ingest", "kws", "aed", "asr", "emotion", "grading"]
    assert set(body["off"]) == set(CONTRACT_IDS) - set(sr.PRESETS["small"])
    data = yaml.safe_load(expected_file.read_text(encoding="utf-8"))
    assert data["preset"] == "small"
    assert data["services"]["ingest"] is True
    assert data["services"]["llm"] is False
    assert data["services"]["vector"] is False
    custom_response = client.post(
        "/api/services/preset", json={"preset": "custom", "services": ["kws"]}
    )
    assert custom_response.status_code == 200
    custom_body = custom_response.json()
    assert custom_body["on"] == ["ingest", "kws"]
    missing_response = client.post("/api/services/preset", json={"preset": "custom"})
    assert missing_response.status_code == 400
    assert missing_response.json()["error"]["code"] == "E_PRESET_SERVICES_REQUIRED"
    unknown_response = client.post("/api/services/preset", json={"preset": "huge"})
    assert unknown_response.status_code == 400
    assert unknown_response.json()["error"]["code"] == "E_PRESET_UNKNOWN"


def test_api_consistency_contract(
    api_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """§6 GET /api/services/consistency：200 严格两键 expected/actual。"""
    running = {"ingest", "llm"}
    rows = [
        {"id": sid, "state": "running" if sid in running else "stopped"}
        for sid in CONTRACT_IDS
    ]
    monkeypatch.setattr(sr, "collect_status", lambda **kwargs: rows)
    response = api_env["client"].get("/api/services/consistency")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"expected", "actual"}
    assert body["expected"] == ["ingest", "kws", "aed", "asr", "emotion", "grading"]
    assert body["actual"] == ["ingest", "llm"]


# ---------- 13. main.py wiring ----------


def _flatten_route_paths(routes: Any, prefix: str = "") -> List[str]:
    """递归展开 FastAPI app.routes 的路径。

    当前 FastAPI（0.16x）把 include_router 表示为嵌套的 _IncludedRouter：外层保存
    original_router，include_context.prefix 是本次 include 附加的前缀，叶子 APIRoute.path
    已含所属 router 自身 prefix。故递归时只累加 include_context.prefix。
    """
    paths: List[str] = []
    for route in routes:
        original = getattr(route, "original_router", None)
        path = getattr(route, "path", None)
        if original is not None:
            context = getattr(route, "include_context", None)
            added_prefix = getattr(context, "prefix", "") or ""
            paths.extend(_flatten_route_paths(original.routes, prefix + added_prefix))
        elif isinstance(path, str):
            paths.append(prefix + path)
    return paths


def test_main_registers_services_router() -> None:
    """§6.2：import app.portal.main 后 /api/services* 路由已注册。"""
    import app.portal.main as portal_main

    paths = set(_flatten_route_paths(portal_main.app.routes))
    assert "/api/services" in paths, sorted(paths)
    assert "/api/services/preset" in paths
    assert "/api/services/consistency" in paths
    assert "/api/services/jobs/{job_id}" in paths
    assert "/api/services/{service_id}/start" in paths
    assert "/api/services/{service_id}/stop" in paths
