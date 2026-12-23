"""AI-1 服务底座：注册表加载/校验、host 解析、状态探测、期望状态与启停 job。

模块定位
--------
本模块是服务拆分（2026-12）的注册与探测底座，供三处复用：

- CLI ``scripts/wscfctl.py``：status / start / stop / preset / doctor / job；
- 门户 8501 的 ``app/portal/api/services.py``：/api/services 系列端点；
- ``doctor`` 自检：注册表、service_mode、期望文件、systemd 模板、逐服务状态。

设计要点
--------
- 注册表与期望状态都是 YAML 文件，契约见 ``plan/服务拆分-接口合同-2026-12-16.md``
  §2/§5 与 ``plan/AI-1-服务底座-任务书-2026-12-16.md``；本模块只依赖 stdlib + PyYAML。
- 任何外部探测（systemctl / ssh / HTTP）失败都吞掉：返回 False、空 dict 或非 0
  :class:`CommandResult`，只有配置/参数错误才抛 :class:`RegistryError`。
- 期望状态（preset）只写 ``config/service_expected.yaml``，绝不触发启停。
- 启停通过进程内 job 表异步执行，job_id 供 CLI 与 8501 API 共用。

环境变量（每次调用时读取，不在 import 时固化）
----------------------------------------------
- ``WSCF_SERVICE_REGISTRY``：注册表路径；
- ``WSCF_SERVICE_EXPECTED``：期望状态路径；
- ``WSCF_SERVICE_MODE``：split（默认）/ legacy；
- ``WSCFCTL_SYSTEMCTL`` / ``WSCFCTL_SSH`` / ``WSCFCTL_SUDO``：命令覆盖（测试/现场）。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY_PATH = ROOT / 'config/service_registry.yaml'
DEFAULT_EXPECTED_PATH = ROOT / 'config/service_expected.yaml'
SYSTEMD_DIR = ROOT / 'deploy/systemd'

REQUIRED_SERVICES = ('ingest', 'kws', 'aed', 'asr', 'emotion', 'vector', 'llm', 'grading')
VALID_KINDS = ('edge', 'cpu', 'gpu', 'portal')
VALID_BACKENDS = ('cuda', 'hygon', 'ascend', 'cpu')
VALID_MODES = ('split', 'legacy')
PRESET_NAMES = ('small', 'standard', 'big', 'custom')
PRESETS = {
    'small': ('ingest', 'kws', 'aed', 'asr', 'emotion', 'grading'),
    'standard': ('ingest', 'kws', 'aed', 'asr', 'emotion', 'vector', 'grading'),
    'big': ('ingest', 'kws', 'aed', 'asr', 'emotion', 'vector', 'llm', 'grading'),
}
UNIT_NAMES = {
    'ingest': 'wscf-svc-ingest.service',   'kws': 'wscf-svc-kws.service',
    'aed': 'wscf-svc-aed.service',         'asr': 'wscf-svc-asr.service',
    'emotion': 'wscf-svc-emotion.service', 'vector': 'wscf-svc-vector.service',
    'grading': 'wscf-svc-grading.service', 'llm': 'vllm.service',
    'portal-admin': 'wscf-portal-admin.service', 'portal-screen': 'wscf-portal-screen.service',
}
STATE_RUNNING = 'running'
STATE_STOPPED = 'stopped'
STATE_FAILED = 'failed'
STATE_STARTING = 'starting'
STATE_UNKNOWN = 'unknown'
JOB_HISTORY_MAX = 100
DEFAULT_HTTP_TIMEOUT_S = 2.0
DEFAULT_CMD_TIMEOUT_S = 15.0

# 机器可读错误码（RegistryError.code）
E_REGISTRY_MISSING = 'E_REGISTRY_MISSING'
E_REGISTRY_INVALID = 'E_REGISTRY_INVALID'
E_EXPECTED_MISSING = 'E_EXPECTED_MISSING'
E_EXPECTED_INVALID = 'E_EXPECTED_INVALID'
E_SERVICE_UNKNOWN = 'E_SERVICE_UNKNOWN'
E_SERVICE_ALWAYS_ON = 'E_SERVICE_ALWAYS_ON'
E_SERVICE_NOT_CONTROLLABLE = 'E_SERVICE_NOT_CONTROLLABLE'
E_PRESET_UNKNOWN = 'E_PRESET_UNKNOWN'
E_PRESET_SERVICES_REQUIRED = 'E_PRESET_SERVICES_REQUIRED'
E_SERVICE_MODE_INVALID = 'E_SERVICE_MODE_INVALID'
E_INVALID_ACTION = 'E_INVALID_ACTION'
E_JOB_UNKNOWN = 'E_JOB_UNKNOWN'

_LOCAL_HOSTS = frozenset({'local', '127.0.0.1', 'localhost', '::1'})
_ID_RE = re.compile(r'^[a-z][a-z0-9_]*$')
_STATE_PROPERTIES = ('ActiveState', 'SubState', 'LoadState')

class RegistryError(Exception):
    """注册表/期望状态/参数错误：带上机器可读的 code 与中文 message。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

def registry_path() -> Path:
    """返回注册表路径：env WSCF_SERVICE_REGISTRY 优先，否则默认 config/service_registry.yaml。"""
    raw = os.environ.get('WSCF_SERVICE_REGISTRY', '').strip()
    return Path(raw).expanduser() if raw else DEFAULT_REGISTRY_PATH


def expected_path() -> Path:
    """返回期望状态路径：env WSCF_SERVICE_EXPECTED 优先，否则默认 config/service_expected.yaml。"""
    raw = os.environ.get('WSCF_SERVICE_EXPECTED', '').strip()
    return Path(raw).expanduser() if raw else DEFAULT_EXPECTED_PATH


def systemctl_binary() -> str:
    """systemctl 可执行文件：env WSCFCTL_SYSTEMCTL 覆盖，默认 'systemctl'。"""
    return os.environ.get('WSCFCTL_SYSTEMCTL', '').strip() or 'systemctl'


def ssh_binary() -> str:
    """ssh 可执行文件：env WSCFCTL_SSH 覆盖，默认 'ssh'。"""
    return os.environ.get('WSCFCTL_SSH', '').strip() or 'ssh'


def sudo_prefix() -> list[str]:
    """sudo 前缀：env WSCFCTL_SUDO 按 shlex 切分，默认空列表（生产可设 'sudo -n'）。"""
    raw = os.environ.get('WSCFCTL_SUDO', '').strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return []


def service_mode() -> str:
    """读取 env WSCF_SERVICE_MODE：默认 'split'，非法值抛 E_SERVICE_MODE_INVALID。"""
    raw = os.environ.get('WSCF_SERVICE_MODE')
    mode = (raw or '').strip() or 'split'
    if mode not in VALID_MODES:
        raise RegistryError(
            E_SERVICE_MODE_INVALID,
            f'WSCF_SERVICE_MODE 非法：{mode!r}（允许 {", ".join(VALID_MODES)}）',
        )
    return mode


def _raw_service_mode() -> str:
    """不校验地返回当前 mode 原始值（doctor 在 mode 非法时展示用）。"""
    raw = os.environ.get('WSCF_SERVICE_MODE')
    return (raw or '').strip() or 'split'


def is_local_host(host: str) -> bool:
    """host 是否本机：local / 127.0.0.1 / localhost / ::1。"""
    return isinstance(host, str) and host.strip().lower() in _LOCAL_HOSTS


def resolve_host(host: str) -> str:
    """解析 host：本机别名统一为 '127.0.0.1'，其它原样返回。"""
    if is_local_host(host):
        return '127.0.0.1'
    return host


def unit_name(sid: str) -> str:
    """服务 id -> systemd unit 名；未知 id 抛 E_SERVICE_UNKNOWN。"""
    try:
        return UNIT_NAMES[sid]
    except (KeyError, TypeError):
        raise RegistryError(E_SERVICE_UNKNOWN, f'未知服务 id：{sid!r}') from None

@dataclass(frozen=True)
class ServiceDef:
    """单个服务定义：字段与合同 §2 的服务表一一对应。"""

    id: str
    kind: str
    host: str
    port: int
    health: str = '/health'
    requires: tuple[str, ...] = ()
    always_on: bool = False
    backend: str = ''

    @property
    def unit(self) -> str:
        """systemd unit 名（UNIT_NAMES 映射）。"""
        return unit_name(self.id)

    @property
    def is_local(self) -> bool:
        """是否部署在本机。"""
        return is_local_host(self.host)

    @property
    def is_startable(self) -> bool:
        """是否可启停：portal 类型不可控。"""
        return self.kind != 'portal'

    @property
    def bind_host(self) -> str:
        """探测/监听用 host：本机别名归一为 127.0.0.1。"""
        return resolve_host(self.host)

    @property
    def base_url(self) -> str:
        """服务根 URL：http://{bind_host}:{port}。"""
        return f'http://{self.bind_host}:{self.port}'

    @property
    def health_url(self) -> str:
        """health 探测 URL：base_url + health 路径。"""
        return self.base_url + self.health

    def as_dict(self) -> dict[str, Any]:
        """转字典（requires 用 list），字段顺序固定。"""
        return {
            'id': self.id,
            'kind': self.kind,
            'host': self.host,
            'port': self.port,
            'health': self.health,
            'requires': list(self.requires),
            'always_on': self.always_on,
            'backend': self.backend,
        }


PORTAL_SERVICES: tuple[ServiceDef, ...] = (
    ServiceDef(
        id='portal-admin', kind='portal', host='local', port=8501,
        health='/api/health', requires=(), always_on=True,
    ),
    ServiceDef(
        id='portal-screen', kind='portal', host='local', port=8502,
        health='/api/health', requires=(), always_on=True,
    ),
)


def _is_int(value: Any) -> bool:
    """严格判断整数（排除 bool）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_host(host: Any) -> bool:
    """host 是否合法：local/主机名/IP；拒绝 http://、斜杠、空格、带端口写法。"""
    if not isinstance(host, str) or not host:
        return False
    if host != host.strip() or any(ch.isspace() for ch in host):
        return False
    if any(token in host for token in ('://', '/', '@', '?', '#')):
        return False
    if is_local_host(host):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if ':' in host:
        return False
    if len(host) > 253:
        return False
    for label in host.split('.'):
        if not label or len(label) > 63:
            return False
        if label.startswith('-') or label.endswith('-'):
            return False
        if re.fullmatch(r'[A-Za-z0-9-]+', label) is None:
            return False
    return True


def _dependency_cycle(graph: Mapping[str, Sequence[str]]) -> list[str]:
    """按层拓扑排序检测依赖环；无环返回 []，有环返回无法入层的节点。"""
    placed: set[str] = set()
    remaining = list(graph)
    while remaining:
        layer = [sid for sid in remaining if all(dep in placed for dep in graph[sid])]
        if not layer:
            return remaining
        placed.update(layer)
        remaining = [sid for sid in remaining if sid not in placed]
    return []


def _service_from_mapping(sid: str, entry: Any) -> ServiceDef:
    """容错地把 YAML 条目转成 ServiceDef（非法值留给 validate 报错，构造不抛）。"""
    if isinstance(entry, ServiceDef):
        return entry
    if isinstance(entry, Mapping):
        kind = entry.get('kind')
        host = entry.get('host')
        port = entry.get('port')
        health = entry.get('health')
        requires = entry.get('requires')
        always_on = entry.get('always_on')
        backend = entry.get('backend')
        return ServiceDef(
            id=sid,
            kind=kind if isinstance(kind, str) else '',
            host=host if isinstance(host, str) else '',
            port=port if _is_int(port) else 0,
            health=health if isinstance(health, str) else '/health',
            requires=(
                tuple(dep for dep in requires if isinstance(dep, str))
                if isinstance(requires, (list, tuple)) else ()
            ),
            always_on=always_on if isinstance(always_on, bool) else False,
            backend=backend if isinstance(backend, str) else '',
        )
    return ServiceDef(id=sid, kind='', host='', port=0)


def _coerce_service_def(sid: str, value: Any) -> ServiceDef:
    """把 ServiceDef 或映射统一成 ServiceDef。"""
    if isinstance(value, ServiceDef):
        return value
    return _service_from_mapping(sid, value)


def _payload_from_services(version: Any, services: Mapping[str, ServiceDef]) -> dict[str, Any]:
    """把 ServiceDef 映射还原成注册表 YAML 结构，供 validate 复用同一套校验。"""
    entries: dict[str, Any] = {}
    for sid, svc in services.items():
        entry: dict[str, Any] = {
            'kind': svc.kind,
            'host': svc.host,
            'port': svc.port,
            'health': svc.health,
            'requires': list(svc.requires) if isinstance(svc.requires, (list, tuple)) else svc.requires,
            'always_on': svc.always_on,
        }
        if svc.backend:
            entry['backend'] = svc.backend
        entries[sid] = entry
    return {'version': version, 'services': entries}


def _validate_payload(data: Any) -> list[str]:
    """校验注册表原始结构（合同 §2 + INTERFACE §1.6），收集全部错误不抛。"""
    if not isinstance(data, Mapping):
        return ['注册表根节点必须为映射（dict）']
    errors: list[str] = []
    version = data.get('version')
    if not _is_int(version) or version != 1:
        errors.append(f'version 必须为整数 1，实际为 {version!r}')
    raw_services = data.get('services')
    if not isinstance(raw_services, Mapping) or not raw_services:
        errors.append('services 必须为非空映射')
        return errors
    known = {sid for sid in raw_services if isinstance(sid, str)}
    for sid in raw_services:
        if not isinstance(sid, str) or _ID_RE.fullmatch(sid) is None:
            errors.append(f'服务 id 非法：{sid!r}')
    for required in REQUIRED_SERVICES:
        if required not in known:
            errors.append(f'缺少必需服务：{required}')
    for sid in known:
        if sid not in REQUIRED_SERVICES:
            errors.append(f'未知服务 id：{sid}')
    seen_ports: dict[tuple[str, int], str] = {}
    for sid in raw_services:
        if not isinstance(sid, str):
            continue
        entry = raw_services[sid]
        if not isinstance(entry, Mapping):
            errors.append(f'服务 {sid} 的定义必须为映射（dict）')
            continue
        kind = entry.get('kind')
        if kind not in VALID_KINDS:
            errors.append(f'服务 {sid} 的 kind 非法：{kind!r}（允许 {", ".join(VALID_KINDS)}）')
        host = entry.get('host')
        if not _is_valid_host(host):
            errors.append(f'服务 {sid} 的 host 非法：{host!r}')
        port = entry.get('port')
        if not _is_int(port) or not 1 <= port <= 65535:
            errors.append(f'服务 {sid} 的 port 必须为 1..65535 的整数，实际为 {port!r}')
        else:
            bind = resolve_host(host) if isinstance(host, str) else str(host)
            key = (bind, port)
            previous = seen_ports.get(key)
            if previous is not None:
                errors.append(f'服务 {sid} 与 {previous} 在 {bind} 上端口重复：{port}')
            else:
                seen_ports[key] = sid
        health = entry.get('health', '/health')
        if not isinstance(health, str) or not health.startswith('/'):
            errors.append(f'服务 {sid} 的 health 必须以 / 开头，实际为 {health!r}')
        requires = entry.get('requires', [])
        if not isinstance(requires, (list, tuple)) or not all(isinstance(dep, str) for dep in requires):
            errors.append(f'服务 {sid} 的 requires 必须为字符串列表')
        else:
            for dep in requires:
                if dep == sid:
                    errors.append(f'服务 {sid} 不能依赖自身')
                elif dep not in known:
                    errors.append(f'服务 {sid} 依赖了不存在的服务：{dep}')
        always_on = entry.get('always_on', False)
        if not isinstance(always_on, bool):
            errors.append(f'服务 {sid} 的 always_on 必须为布尔值')
        elif sid == 'ingest' and always_on is not True:
            errors.append('ingest.always_on 必须为 true')
        backend = entry.get('backend', '')
        if backend not in (None, '') and backend not in VALID_BACKENDS:
            errors.append(f'服务 {sid} 的 backend 非法：{backend!r}（允许 {", ".join(VALID_BACKENDS)}）')
    graph: dict[str, list[str]] = {}
    for sid in known:
        entry = raw_services[sid]
        if not isinstance(entry, Mapping):
            graph[sid] = []
            continue
        deps = entry.get('requires')
        graph[sid] = (
            [dep for dep in deps if isinstance(dep, str) and dep in known and dep != sid]
            if isinstance(deps, (list, tuple)) else []
        )
    cycle = _dependency_cycle(graph)
    if cycle:
        errors.append(f'服务依赖存在环：{", ".join(cycle)}')
    return errors

class Registry:
    """服务注册表：services 保持 YAML 文件顺序，便于稳定排序。"""

    def __init__(
        self,
        version: int,
        services: Mapping[str, Any],
        *,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        self.version: Any = version
        self.services: dict[str, ServiceDef] = {
            str(sid): _coerce_service_def(str(sid), svc) for sid, svc in services.items()
        }
        # 保留原始 YAML 结构，validate 能报告出被 ServiceDef 收敛掉的类型错误
        self._raw: dict[str, Any] | None = dict(raw) if isinstance(raw, Mapping) else None

    def ids(self) -> list[str]:
        """按文件顺序返回服务 id 列表。"""
        return list(self.services.keys())

    def get(self, sid: str) -> ServiceDef:
        """取服务定义；未知 id 抛 E_SERVICE_UNKNOWN。"""
        try:
            svc = self.services.get(sid)
        except TypeError:
            svc = None
        if svc is None:
            raise RegistryError(E_SERVICE_UNKNOWN, f'未知服务 id：{sid!r}')
        return svc

    def require_controllable(self, sid: str) -> ServiceDef:
        """取可启停的服务定义；portal/不可控抛 E_SERVICE_NOT_CONTROLLABLE。"""
        svc = self.get(sid)
        if not svc.is_startable:
            raise RegistryError(E_SERVICE_NOT_CONTROLLABLE, f'服务 {sid} 不可控制（portal 类型）')
        return svc

    def validate(self) -> list[str]:
        """返回错误信息列表（空 = 通过），全部收集不抛。"""
        payload = self._raw if self._raw is not None else _payload_from_services(self.version, self.services)
        return _validate_payload(payload)

    def dependency_order(self) -> list[str]:
        """依赖拓扑序：同层按文件顺序；有环抛 E_REGISTRY_INVALID。"""
        order = self.ids()
        graph: dict[str, list[str]] = {}
        for sid in order:
            deps = self.services[sid].requires
            graph[sid] = (
                [dep for dep in deps if dep in self.services]
                if isinstance(deps, (list, tuple)) else []
            )
        cycle = _dependency_cycle(graph)
        if cycle:
            raise RegistryError(E_REGISTRY_INVALID, f'服务依赖存在环：{", ".join(cycle)}')
        result: list[str] = []
        placed: set[str] = set()
        remaining = list(order)
        while remaining:
            layer = [sid for sid in remaining if all(dep in placed for dep in graph[sid])]
            result.extend(layer)
            placed.update(layer)
            remaining = [sid for sid in remaining if sid not in placed]
        return result

    def start_order(self) -> list[str]:
        """启动顺序（等于依赖拓扑序）。"""
        return self.dependency_order()

    def stop_order(self) -> list[str]:
        """停止顺序（依赖拓扑序的反序）。"""
        return list(reversed(self.dependency_order()))


def load_registry(path: Path | str | None = None) -> Registry:
    """加载并校验注册表：文件缺失抛 E_REGISTRY_MISSING，YAML/校验失败抛 E_REGISTRY_INVALID。"""
    target = Path(path) if path is not None else registry_path()
    if not target.is_file():
        raise RegistryError(E_REGISTRY_MISSING, f'服务注册表不存在：{target}')
    try:
        text = target.read_text(encoding='utf-8')
    except OSError as exc:
        raise RegistryError(E_REGISTRY_INVALID, f'服务注册表读取失败：{target}（{exc}）') from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RegistryError(E_REGISTRY_INVALID, f'服务注册表 YAML 解析失败：{target}（{exc}）') from exc
    if not isinstance(data, Mapping):
        raise RegistryError(E_REGISTRY_INVALID, f'服务注册表根节点必须为映射：{target}')
    raw_services = data.get('services')
    services: dict[str, ServiceDef] = {}
    if isinstance(raw_services, Mapping):
        for sid, entry in raw_services.items():
            if isinstance(sid, str):
                services[sid] = _service_from_mapping(sid, entry)
    registry = Registry(data.get('version'), services, raw=data)
    problems = registry.validate()
    if problems:
        raise RegistryError(E_REGISTRY_INVALID, f'服务注册表校验失败：{"；".join(problems)}')
    return registry


_registry_cache_lock = threading.Lock()
_registry_cache_key: tuple[str, int, int] | None = None
_registry_cache_value: Registry | None = None


def get_registry(refresh: bool = False, path: Path | str | None = None) -> Registry:
    """按 abspath + mtime_ns + size 缓存注册表；refresh=True 强制重载。"""
    global _registry_cache_key, _registry_cache_value
    target = Path(path) if path is not None else registry_path()
    try:
        stat = target.stat()
        key: tuple[str, int, int] = (str(target.resolve()), int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        key = (str(target), -1, -1)
    with _registry_cache_lock:
        if not refresh and _registry_cache_value is not None and _registry_cache_key == key:
            return _registry_cache_value
    loaded = load_registry(target)
    with _registry_cache_lock:
        _registry_cache_key = key
        _registry_cache_value = loaded
    return loaded


def reset_cache() -> None:
    """清空注册表缓存（测试用）。"""
    global _registry_cache_key, _registry_cache_value
    with _registry_cache_lock:
        _registry_cache_key = None
        _registry_cache_value = None


def get_service(sid: str) -> ServiceDef:
    """按 id 取服务定义（基于缓存注册表）。"""
    return get_registry().get(sid)

@dataclass
class CommandResult:
    """外部命令执行结果：任何异常/超时都转成非 0 结果，不向上抛。"""

    command: str = ''
    returncode: int = 0
    stdout: str = ''
    stderr: str = ''

    @property
    def ok(self) -> bool:
        """命令是否成功（returncode == 0）。"""
        return self.returncode == 0


def http_probe(url: str, timeout: float = DEFAULT_HTTP_TIMEOUT_S) -> bool:
    """GET 探测 health：2xx/3xx 为 True；JSON dict 含 ok 键时以 bool(ok) 为准；异常一律 False。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - 只探测内网服务
            status = getattr(response, 'status', None)
            if status is None:
                status = response.getcode()
            if not isinstance(status, int) or not 200 <= status < 400:
                return False
            body = response.read(65536)
            try:
                payload = json.loads(body.decode('utf-8', 'replace'))
            except (ValueError, UnicodeDecodeError):
                return True
            if isinstance(payload, Mapping) and 'ok' in payload:
                return bool(payload['ok'])
            return True
    except Exception:
        return False


def _unit_for(value: str) -> str:
    """服务 id -> unit 名；已是完整 unit 名的原样返回。"""
    if isinstance(value, str) and value in UNIT_NAMES:
        return UNIT_NAMES[value]
    return str(value)


def _run_command(command: Sequence[str], *, timeout: float) -> CommandResult:
    """执行外部命令，吞掉超时/OSError 等异常并转成非 0 CommandResult。"""
    display = ' '.join(str(part) for part in command)
    try:
        completed = subprocess.run(
            list(command), capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ''
        stderr = exc.stderr or ''
        if isinstance(stdout, bytes):
            stdout = stdout.decode('utf-8', 'replace')
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', 'replace')
        return CommandResult(command=display, returncode=124, stdout=stdout, stderr=(stderr + '命令超时').strip())
    except OSError as exc:
        return CommandResult(command=display, returncode=127, stderr=str(exc))
    except Exception as exc:
        return CommandResult(command=display, returncode=1, stderr=str(exc))
    return CommandResult(
        command=display,
        returncode=int(completed.returncode),
        stdout=completed.stdout or '',
        stderr=completed.stderr or '',
    )


def run_systemctl(
    value: str, action: str, *, host: str = 'local', timeout: float = DEFAULT_CMD_TIMEOUT_S,
) -> CommandResult:
    """执行 systemctl <action> <unit>（本地或远端 SSH）；失败返回非 0 CommandResult。"""
    unit = _unit_for(value)
    if not host or is_local_host(host):
        command = sudo_prefix() + [systemctl_binary(), action, unit]
    else:
        command = (
            [ssh_binary(), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', host]
            + sudo_prefix()
            + [systemctl_binary(), action, unit]
        )
    return _run_command(command, timeout=timeout)


def systemctl_show(
    value: str, *, host: str = 'local', timeout: float = DEFAULT_CMD_TIMEOUT_S,
) -> dict[str, str]:
    """执行 systemctl show 读取 ActiveState/SubState/LoadState；命令失败返回空 dict。"""
    unit = _unit_for(value)
    args = ['show', unit, '-p', 'ActiveState', '-p', 'SubState', '-p', 'LoadState', '--no-pager']
    if not host or is_local_host(host):
        command = sudo_prefix() + [systemctl_binary()] + args
    else:
        command = (
            [ssh_binary(), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', host]
            + sudo_prefix()
            + [systemctl_binary()]
            + args
        )
    result = _run_command(command, timeout=timeout)
    if not result.ok:
        return {}
    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, raw = line.partition('=')
        if not separator:
            continue
        key = key.strip()
        if key in _STATE_PROPERTIES:
            properties[key] = raw.strip()
    return properties


def _default_probe_systemd(value: str, host: str) -> dict[str, str]:
    """默认 systemd 探测器：service_state/collect_status 缺省注入用（位置参数调用）。"""
    return systemctl_show(value, host=host)


def service_state(
    svc: ServiceDef | str,
    *,
    probe_systemd: Callable[[str, str], Mapping[str, str]] | None = None,
) -> str:
    """把 systemctl 属性映射成 running/stopped/failed/starting/unknown。"""
    probe = probe_systemd if probe_systemd is not None else _default_probe_systemd
    if isinstance(svc, ServiceDef):
        value, host = svc.id, svc.host
    else:
        value = str(svc)
        host = 'local'
        try:
            definition = get_registry().get(value)
        except RegistryError:
            definition = None
        if definition is not None:
            host = definition.host
    try:
        shown = probe(value, host)
    except Exception:
        shown = {}
    if not isinstance(shown, Mapping):
        return STATE_UNKNOWN
    load_state = str(shown.get('LoadState', '')).strip()
    active_state = str(shown.get('ActiveState', '')).strip()
    if load_state == 'not-found':
        return STATE_UNKNOWN
    if active_state == 'active':
        return STATE_RUNNING
    if active_state == 'activating':
        return STATE_STARTING
    if active_state == 'failed':
        return STATE_FAILED
    if active_state in ('inactive', 'deactivating'):
        return STATE_STOPPED
    return STATE_UNKNOWN


def _status_row(svc: ServiceDef, state: str, healthy: bool) -> dict[str, Any]:
    """状态行严格 8 个合同字段（顺序固定，不多不少）。"""
    return {
        'id': svc.id,
        'state': state,
        'host': svc.host,
        'port': svc.port,
        'healthy': healthy,
        'backend': svc.backend or '',
        'requires': list(svc.requires),
        'always_on': svc.always_on,
    }


def collect_status(
    *,
    include_portal: bool = False,
    registry: Registry | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    probe_http: Callable[[str, float], bool] | None = None,
    probe_systemd: Callable[[str, str], Mapping[str, str]] | None = None,
    parallel: bool = True,
) -> list[dict]:
    """逐服务探测 state + healthy，字段严格等于合同 8 键；parallel 时线程池并发但顺序稳定。"""
    reg = registry if registry is not None else get_registry()
    definitions: list[ServiceDef] = list(reg.services.values())
    if include_portal:
        definitions.extend(PORTAL_SERVICES)
    http = probe_http if probe_http is not None else http_probe
    systemd = probe_systemd if probe_systemd is not None else _default_probe_systemd

    def probe_one(svc: ServiceDef) -> dict[str, Any]:
        state = service_state(svc, probe_systemd=systemd)
        try:
            healthy = bool(http(svc.health_url, timeout))
        except Exception:
            healthy = False
        return _status_row(svc, state, healthy)

    if parallel and definitions:
        workers = min(8, len(definitions))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='wscf-svc-probe') as pool:
            return list(pool.map(probe_one, definitions))
    return [probe_one(svc) for svc in definitions]

def _normalize_service_ids(value: Any) -> list[str]:
    """把 None / 'a,b' / 可迭代对象统一成去空白的 id 列表（保持顺序）。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(',') if part.strip()]
    try:
        items = list(value)
    except TypeError:
        items = [value]
    result: list[str] = []
    for item in items:
        text = str(item).strip() if not isinstance(item, str) else item.strip()
        if text:
            result.append(text)
    return result


def _known_service_ids() -> set[str]:
    """当前注册表可接受的服务 id；注册表不可用时退化为合同 8 服务。"""
    known = set(REQUIRED_SERVICES)
    try:
        known.update(get_registry().ids())
    except RegistryError:
        pass
    return known


def _always_on_ids() -> set[str]:
    """当前注册表里的常开服务 id；注册表不可用时退化为 {'ingest'}。"""
    try:
        return {sid for sid, svc in get_registry().services.items() if svc.always_on}
    except RegistryError:
        return {'ingest'}


def _parse_expected(data: Any) -> dict[str, bool]:
    """解析期望状态 YAML 结构；格式错误抛 E_EXPECTED_INVALID。"""
    if not isinstance(data, Mapping):
        raise RegistryError(E_EXPECTED_INVALID, '期望状态文件根节点必须为映射（dict）')
    version = data.get('version')
    if 'version' in data and (not _is_int(version) or version != 1):
        raise RegistryError(E_EXPECTED_INVALID, f'期望状态文件 version 必须为整数 1，实际为 {version!r}')
    preset = data.get('preset')
    if preset is not None and preset not in PRESET_NAMES:
        raise RegistryError(E_EXPECTED_INVALID, f'期望状态文件 preset 非法：{preset!r}')
    services = data.get('services')
    if not isinstance(services, Mapping) or not services:
        raise RegistryError(E_EXPECTED_INVALID, '期望状态文件 services 必须为非空映射')
    states: dict[str, bool] = {}
    for sid, value in services.items():
        if not isinstance(sid, str) or sid not in REQUIRED_SERVICES:
            raise RegistryError(E_EXPECTED_INVALID, f'期望状态文件包含未知服务 id：{sid!r}')
        if not isinstance(value, bool):
            raise RegistryError(E_EXPECTED_INVALID, f'期望状态文件服务 {sid} 的值必须为布尔值')
        states[sid] = value
    return {sid: states[sid] for sid in REQUIRED_SERVICES if sid in states}


def _expected_preset(target: Path) -> str | None:
    """尽力读取期望状态文件里的 preset（doctor 展示用，失败返回 None）。"""
    try:
        data = yaml.safe_load(Path(target).read_text(encoding='utf-8'))
    except Exception:
        return None
    if isinstance(data, Mapping):
        preset = data.get('preset')
        if isinstance(preset, str) and preset:
            return preset
    return None


def load_expected(path: Path | str | None = None, *, strict: bool = False) -> dict[str, bool]:
    """读取期望状态；strict 时缺失/格式错抛 E_EXPECTED_MISSING / E_EXPECTED_INVALID，否则全 True 兜底。"""
    target = Path(path) if path is not None else expected_path()
    fallback = {sid: True for sid in REQUIRED_SERVICES}
    try:
        text = target.read_text(encoding='utf-8')
    except FileNotFoundError:
        if strict:
            raise RegistryError(E_EXPECTED_MISSING, f'期望状态文件不存在：{target}') from None
        return fallback
    except OSError as exc:
        if strict:
            raise RegistryError(E_EXPECTED_MISSING, f'期望状态文件不可读：{target}（{exc}）') from exc
        return fallback
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        if strict:
            raise RegistryError(E_EXPECTED_INVALID, f'期望状态文件 YAML 解析失败：{target}（{exc}）') from exc
        return fallback
    try:
        return _parse_expected(data)
    except RegistryError:
        if strict:
            raise
        return fallback


def save_expected(
    states: dict[str, bool], *, preset: str = 'custom', path: Path | str | None = None,
) -> Path:
    """原子写入期望状态（写全 8 个键、always_on 强制 True），返回写入路径。"""
    if preset not in PRESET_NAMES:
        raise RegistryError(E_PRESET_UNKNOWN, f'未知套餐：{preset!r}（允许 {", ".join(PRESET_NAMES)}）')
    if not isinstance(states, Mapping):
        raise RegistryError(E_EXPECTED_INVALID, '期望状态必须为 {服务 id: bool} 映射')
    known = _known_service_ids()
    for sid, value in states.items():
        if sid not in known:
            raise RegistryError(E_SERVICE_UNKNOWN, f'未知服务 id：{sid!r}')
        if not isinstance(value, bool):
            raise RegistryError(E_EXPECTED_INVALID, f'服务 {sid} 的期望状态必须为布尔值')
    always_on = _always_on_ids()
    services: dict[str, bool] = {}
    for sid in REQUIRED_SERVICES:
        value = states.get(sid, False)
        services[sid] = True if sid in always_on else bool(value)
    payload = {
        'version': 1,
        'preset': preset,
        'updated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'services': services,
    }
    target = Path(path) if path is not None else expected_path()
    target = target.expanduser().resolve()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
        handle_fd, tmp_name = tempfile.mkstemp(
            prefix=target.name + '.', suffix='.tmp', dir=str(target.parent),
        )
        try:
            with os.fdopen(handle_fd, 'w', encoding='utf-8') as handle:
                handle.write(text)
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise RegistryError(E_EXPECTED_INVALID, f'写入期望状态文件失败：{target}（{exc}）') from exc
    return target


def preset_states(
    preset: str, services: Sequence[str] | str | None = None, *, registry: Registry | None = None,
) -> dict[str, bool]:
    """按套餐计算期望状态：small/standard/big 取 PRESETS，custom 用 services，always_on 强制 True。"""
    if preset not in PRESET_NAMES:
        raise RegistryError(E_PRESET_UNKNOWN, f'未知套餐：{preset!r}（允许 {", ".join(PRESET_NAMES)}）')
    reg = registry if registry is not None else get_registry()
    always_on = {sid for sid, svc in reg.services.items() if svc.always_on}
    if preset == 'custom':
        if services is None:
            raise RegistryError(E_PRESET_SERVICES_REQUIRED, 'custom 套餐必须提供 services 列表')
        requested = _normalize_service_ids(services)
        for sid in requested:
            if sid not in reg.services:
                raise RegistryError(E_SERVICE_UNKNOWN, f'未知服务 id：{sid!r}')
        chosen = set(requested)
    else:
        chosen = set(PRESETS[preset])
    return {sid: (sid in chosen) or (sid in always_on) for sid in reg.ids()}


def apply_preset(
    preset: str,
    services: Sequence[str] | str | None = None,
    *,
    registry: Registry | None = None,
    path: Path | str | None = None,
) -> dict:
    """只写期望状态文件（绝不启停），返回 {'preset','on','off','file'}。"""
    reg = registry if registry is not None else get_registry()
    states = preset_states(preset, services, registry=reg)
    saved = save_expected(states, preset=preset, path=path)
    on = [sid for sid in reg.ids() if states.get(sid)]
    off = [sid for sid in reg.ids() if not states.get(sid)]
    return {'preset': preset, 'on': on, 'off': off, 'file': str(saved)}


def consistency(
    *,
    registry: Registry | None = None,
    expected: dict[str, bool] | None = None,
    rows: list[dict] | None = None,
) -> dict:
    """实际与期望的一致性：严格两键 {'expected': [...], 'actual': [...]}，按注册表顺序。"""
    reg = registry if registry is not None else get_registry()
    wanted = expected if expected is not None else load_expected()
    current = rows if rows is not None else collect_status(registry=reg)
    running: set[str] = set()
    for row in current or []:
        if not isinstance(row, Mapping):
            continue
        sid = row.get('id')
        if isinstance(sid, str) and row.get('state') == STATE_RUNNING:
            running.add(sid)
    expected_on = [sid for sid in reg.ids() if bool(wanted.get(sid))]
    actual = [sid for sid in reg.ids() if sid in running]
    return {'expected': expected_on, 'actual': actual}

def order_services(
    action: str, service_ids: Sequence[str] | str | None = None, *, registry: Registry | None = None,
) -> list[str]:
    """把请求解析成依赖序的目标服务列表；stop 跳过 always_on；未知服务等抛 RegistryError。"""
    if action not in ('start', 'stop'):
        raise RegistryError(E_INVALID_ACTION, f'不支持的动作：{action!r}（仅 start/stop）')
    reg = registry if registry is not None else get_registry()
    always_on = {sid for sid, svc in reg.services.items() if svc.always_on}
    if action == 'start':
        full = reg.start_order()
    else:
        full = [sid for sid in reg.stop_order() if sid not in always_on]
    use_all = (
        service_ids is None
        or (isinstance(service_ids, str) and service_ids.strip().lower() == 'all')
    )
    if use_all:
        return list(full)
    requested = _normalize_service_ids(service_ids)
    portal_ids = {svc.id for svc in PORTAL_SERVICES}
    chosen: set[str] = set()
    for sid in requested:
        if sid in portal_ids:
            raise RegistryError(E_SERVICE_NOT_CONTROLLABLE, f'服务 {sid} 为门户，不可启停')
        definition = reg.get(sid)
        if not definition.is_startable:
            raise RegistryError(E_SERVICE_NOT_CONTROLLABLE, f'服务 {sid} 不可控制（portal 类型）')
        if action == 'stop' and definition.id in always_on:
            raise RegistryError(E_SERVICE_ALWAYS_ON, f'服务 {sid} 为常开服务，不允许停止')
        chosen.add(sid)
    return [sid for sid in full if sid in chosen]


def _now_ms() -> int:
    """当前 epoch 毫秒时间戳（int）。"""
    return int(time.time() * 1000)


@dataclass
class Job:
    """启停 job 的内存快照：state in queued/running/succeeded/failed。"""

    job_id: str
    action: str
    services: list[str]
    state: str = 'queued'
    started_at: int = 0
    finished_at: int | None = None
    output: list[str] = field(default_factory=list)
    error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        """返回固定 8 字段快照（output/services 为副本）。"""
        return {
            'job_id': self.job_id,
            'action': self.action,
            'services': list(self.services),
            'state': self.state,
            'started_at': int(self.started_at),
            'finished_at': None if self.finished_at is None else int(self.finished_at),
            'output': list(self.output),
            'error': self.error,
        }


_JOBS: dict[str, Job] = {}
_JOBS_LOCK = threading.RLock()


def _append_output(job: Job, line: str) -> None:
    """线程安全地追加一行 job 输出。"""
    with _JOBS_LOCK:
        job.output.append(line)


def _trim_jobs_locked() -> None:
    """超过 JOB_HISTORY_MAX 时淘汰最旧的已结束 job（调用方需持锁）。"""
    while len(_JOBS) > JOB_HISTORY_MAX:
        victim = next(
            (jid for jid, item in _JOBS.items() if item.state in ('succeeded', 'failed')),
            None,
        )
        if victim is None:
            return
        _JOBS.pop(victim, None)


def _make_default_executor(reg: Registry) -> Callable[[str, str], CommandResult]:
    """默认 executor：按服务 host 调 run_systemctl(sid, action, host=svc.host)。"""

    def execute(sid: str, action: str) -> CommandResult:
        definition = reg.get(sid)
        return run_systemctl(sid, action, host=definition.host)

    return execute


def run_action(
    action: str,
    service_ids: Sequence[str] | str | None = None,
    *,
    executor: Callable[[str, str], CommandResult] | None = None,
    wait: bool = False,
    timeout: float = 60.0,
    registry: Registry | None = None,
) -> Job:
    """异步执行 start/stop：建 job + daemon 线程逐个执行；wait=True 最多等 timeout 秒。"""
    if action not in ('start', 'stop'):
        raise RegistryError(E_INVALID_ACTION, f'不支持的动作：{action!r}（仅 start/stop）')
    reg = registry if registry is not None else get_registry()
    targets = order_services(action, service_ids, registry=reg)
    job = Job(
        job_id='svcjob-' + uuid.uuid4().hex[:12],
        action=action,
        services=list(targets),
        state='queued',
        started_at=_now_ms(),
    )
    with _JOBS_LOCK:
        _JOBS[job.job_id] = job
        _trim_jobs_locked()
    execute = executor if executor is not None else _make_default_executor(reg)

    def worker() -> None:
        with _JOBS_LOCK:
            job.state = 'running'
        failures: list[str] = []
        for sid in targets:
            definition = reg.services.get(sid)
            if action == 'stop' and definition is not None and definition.always_on:
                _append_output(job, f'{sid} skip always_on')
                continue
            try:
                result = execute(sid, action)
            except Exception as exc:
                result = CommandResult(command='', returncode=1, stderr=str(exc))
            if getattr(result, 'ok', False):
                _append_output(job, f'{sid} {action} ok rc=0')
            else:
                returncode = getattr(result, 'returncode', 1)
                stderr = getattr(result, 'stderr', '') or ''
                _append_output(job, f'{sid} {action} failed rc={returncode}: {str(stderr)[:200]}')
                failures.append(sid)
        with _JOBS_LOCK:
            job.finished_at = _now_ms()
            if failures:
                job.state = 'failed'
                job.error = f'失败服务：{",".join(failures)}'
            else:
                job.state = 'succeeded'

    thread = threading.Thread(target=worker, name=f'svcjob-{job.job_id}', daemon=True)
    thread.start()
    if wait:
        thread.join(timeout=max(0.0, float(timeout)))
    return job


def get_job(job_id: str) -> dict | None:
    """按 job_id 取快照；未知返回 None。"""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return job.snapshot() if job is not None else None


def wait_job(job_id: str, *, timeout: float = 60.0, poll: float = 0.05) -> dict | None:
    """轮询等待 job 到终态（succeeded/failed）或超时；未知 job 返回 None。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    interval = max(0.005, float(poll))
    while True:
        snapshot = get_job(job_id)
        if snapshot is None:
            return None
        if snapshot['state'] in ('succeeded', 'failed'):
            return snapshot
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return snapshot
        time.sleep(min(interval, remaining))


def reset_jobs_for_tests() -> None:
    """清空 job 表（测试用）。"""
    with _JOBS_LOCK:
        _JOBS.clear()

def doctor(
    *,
    registry: Registry | None = None,
    rows: list[dict] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    probe_http: Callable[[str, float], bool] | None = None,
    probe_systemd: Callable[[str, str], Mapping[str, str]] | None = None,
) -> dict:
    """自检：注册表/service_mode/期望文件/systemd 模板/逐服务状态/依赖一致性。"""
    checks: list[dict[str, Any]] = []
    loaded: Registry | None = registry
    registry_error: RegistryError | None = None
    if loaded is None:
        try:
            loaded = load_registry()
        except RegistryError as exc:
            registry_error = exc
    if loaded is not None:
        problems = loaded.validate()
        if problems:
            checks.append({'name': 'registry', 'level': 'error', 'ok': False, 'detail': '；'.join(problems)})
        else:
            checks.append({
                'name': 'registry', 'level': 'ok', 'ok': True,
                'detail': f'{len(loaded.services)} services valid',
            })
    else:
        detail = (
            f'{registry_error.code}: {registry_error.message}' if registry_error is not None
            else '服务注册表不可用'
        )
        checks.append({'name': 'registry', 'level': 'error', 'ok': False, 'detail': detail})
    try:
        mode = service_mode()
    except RegistryError as exc:
        mode = _raw_service_mode()
        checks.append({'name': 'service_mode', 'level': 'error', 'ok': False, 'detail': f'{exc.code}: {exc.message}'})
    else:
        if mode == 'legacy':
            checks.append({
                'name': 'service_mode', 'level': 'warn', 'ok': False,
                'detail': 'legacy 单进程模式，服务开关不可用',
            })
        else:
            checks.append({'name': 'service_mode', 'level': 'ok', 'ok': True, 'detail': f'mode={mode}'})
    try:
        expected = load_expected(strict=True)
    except RegistryError as exc:
        expected = load_expected()
        checks.append({'name': 'expected', 'level': 'error', 'ok': False, 'detail': f'{exc.code}: {exc.message}'})
    else:
        preset = _expected_preset(expected_path()) or 'unknown'
        on_count = sum(1 for value in expected.values() if value)
        checks.append({
            'name': 'expected', 'level': 'ok', 'ok': True,
            'detail': f'preset={preset} on={on_count}',
        })
    template_ids = ('ingest', 'kws', 'aed', 'asr', 'emotion', 'vector', 'grading')
    systemd_dir = Path(SYSTEMD_DIR)
    missing = [UNIT_NAMES[sid] for sid in template_ids if not (systemd_dir / UNIT_NAMES[sid]).is_file()]
    if missing:
        checks.append({
            'name': 'unit_templates', 'level': 'error', 'ok': False,
            'detail': f'缺少 systemd 单元模板：{", ".join(missing)}',
        })
    else:
        checks.append({
            'name': 'unit_templates', 'level': 'ok', 'ok': True,
            'detail': f'{len(template_ids)} 个 systemd 单元模板存在',
        })
    status_rows = rows
    if status_rows is None and loaded is not None:
        try:
            status_rows = collect_status(
                registry=loaded, timeout=timeout,
                probe_http=probe_http, probe_systemd=probe_systemd,
            )
        except RegistryError:
            status_rows = []
    row_map: dict[str, Mapping[str, Any]] = {}
    for row in status_rows or []:
        if isinstance(row, Mapping) and isinstance(row.get('id'), str):
            row_map[row['id']] = row
    if loaded is not None:
        for sid, svc in loaded.services.items():
            row = row_map.get(sid, {})
            state = str(row.get('state') or STATE_UNKNOWN)
            healthy = bool(row.get('healthy'))
            wanted = expected.get(sid)
            wanted_text = (
                ('true' if bool(wanted) else 'false')
                if wanted is not None else ('true' if svc.always_on else 'false')
            )
            detail = (
                f'state={state} healthy={"true" if healthy else "false"}'
                f' expected={wanted_text} backend={svc.backend or "-"}'
            )
            level = 'info'
            ok = True
            if state == STATE_UNKNOWN and not svc.is_local:
                level = 'warn'
                ok = False
                detail += f'；host {svc.host} 不可达或 systemctl 不可用'
            checks.append({'name': f'service:{sid}', 'level': level, 'ok': ok, 'detail': detail})
        for sid, svc in loaded.services.items():
            row = row_map.get(sid)
            if not row or row.get('state') != STATE_RUNNING:
                continue
            for dependency in svc.requires:
                dependency_row = row_map.get(dependency, {})
                if dependency_row.get('state') != STATE_RUNNING:
                    checks.append({
                        'name': f'dependency:{sid}', 'level': 'warn', 'ok': False,
                        'detail': f'{sid} 运行中但依赖 {dependency} 未运行',
                    })
    errors = sum(1 for check in checks if check['level'] == 'error' and not check['ok'])
    warnings = sum(1 for check in checks if check['level'] == 'warn')
    return {'ok': errors == 0, 'mode': mode, 'checks': checks, 'errors': errors, 'warnings': warnings}


__all__ = [
    # 常量
    'ROOT',
    'DEFAULT_REGISTRY_PATH',
    'DEFAULT_EXPECTED_PATH',
    'SYSTEMD_DIR',
    'REQUIRED_SERVICES',
    'VALID_KINDS',
    'VALID_BACKENDS',
    'VALID_MODES',
    'PRESET_NAMES',
    'PRESETS',
    'UNIT_NAMES',
    'PORTAL_SERVICES',
    'STATE_RUNNING',
    'STATE_STOPPED',
    'STATE_FAILED',
    'STATE_STARTING',
    'STATE_UNKNOWN',
    'JOB_HISTORY_MAX',
    'DEFAULT_HTTP_TIMEOUT_S',
    'DEFAULT_CMD_TIMEOUT_S',
    # 错误码
    'E_REGISTRY_MISSING',
    'E_REGISTRY_INVALID',
    'E_EXPECTED_MISSING',
    'E_EXPECTED_INVALID',
    'E_SERVICE_UNKNOWN',
    'E_SERVICE_ALWAYS_ON',
    'E_SERVICE_NOT_CONTROLLABLE',
    'E_PRESET_UNKNOWN',
    'E_PRESET_SERVICES_REQUIRED',
    'E_SERVICE_MODE_INVALID',
    'E_INVALID_ACTION',
    'E_JOB_UNKNOWN',
    # 异常与数据模型
    'RegistryError',
    'ServiceDef',
    'Registry',
    'CommandResult',
    'Job',
    # 路径与环境
    'registry_path',
    'expected_path',
    'systemctl_binary',
    'ssh_binary',
    'sudo_prefix',
    # 注册表
    'load_registry',
    'get_registry',
    'reset_cache',
    'get_service',
    'service_mode',
    'is_local_host',
    'resolve_host',
    'unit_name',
    # 状态探测
    'http_probe',
    'run_systemctl',
    'systemctl_show',
    'service_state',
    'collect_status',
    # 期望状态与套餐
    'load_expected',
    'save_expected',
    'preset_states',
    'apply_preset',
    'consistency',
    # 启停 job
    'order_services',
    'run_action',
    'get_job',
    'wait_job',
    'reset_jobs_for_tests',
    # 自检
    'doctor',
]
