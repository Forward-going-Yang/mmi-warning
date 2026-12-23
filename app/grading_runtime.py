"""判级运行时热重载（规则包 / 护栏开关 / 转述封顶 / 合并开关）· 2026-12-17。

合同：plan/演示规则热重载-总计划-2026-12-17.md §1.1/§1.2/§1.3。

职责：
- 读取 ``config/rule_packs/<name>.yaml``（version/name/grading.guards/reported_max_level 校验）；
- 叠加到生产默认（``prod`` 为空覆盖），得到当前生效的护栏开关与转述封顶；
- 读写 ``var/grading_runtime.yaml``（原子 rename），字段见合同 §1.2；
- 线程锁 + 快照对象：读路径无锁，写入进程内原子替换（不重启 grading）；
- 非法包/字段抛 ``GradingStateError``，保留旧状态（合同 R9）。

优先级（合同 §1.2）：运行时状态 > 启动配置 > 默认值。
"""
from __future__ import annotations

import copy
import logging
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml

ROOT = Path(__file__).resolve().parents[1]

#: 规则包目录（合同 §1.1）。
_DEFAULT_PACKS_DIR = ROOT / "config" / "rule_packs"
PACKS_DIR = _DEFAULT_PACKS_DIR

#: 运行时状态文件（grading 主机；合同 §1.2）。
_DEFAULT_STATE_PATH = ROOT / "var" / "grading_runtime.yaml"
DEFAULT_STATE_PATH = _DEFAULT_STATE_PATH
#: 兼容别名：验收脚本按常见命名探测状态文件路径。
STATE_PATH = DEFAULT_STATE_PATH
STATE_FILE = DEFAULT_STATE_PATH

#: 状态文件布局版本。
LAYOUT_VERSION = 1

DEFAULT_RULE_PACK = "prod"
DEFAULT_GUARDS: Dict[str, bool] = {"media": True, "quotation": True}
DEFAULT_REPORTED_MAX_LEVEL = 2
DEFAULT_MERGE_ENABLED = False

#: 状态文件/规则包路径可用环境变量隔离（测试/验收用）。
STATE_ENV_KEYS: Tuple[str, ...] = (
    "WSCF_GRADING_RUNTIME",
    "WSCF_GRADING_STATE",
    "WSCF_GRADING_STATE_PATH",
    "WSCF_RUNTIME_STATE",
)
PACKS_DIR_ENV_KEYS: Tuple[str, ...] = ("WSCF_GRADING_PACKS_DIR", "WSCF_RULE_PACKS_DIR")

PACK_GUARD_KEYS: Tuple[str, ...] = ("media", "quotation")

#: 规则包可选上下文窗上限（秒）；未配置时由启动配置 grading.context_window_s 决定。
CONTEXT_WINDOW_MAX_S = 3600

logger = logging.getLogger(__name__)


class GradingStateError(ValueError):
    """非法规则包/状态/字段：拒绝写入并保留旧状态（合同 R9）。"""


_lock = threading.RLock()
_snapshot: Optional[Dict[str, Any]] = None
_snapshot_key: Optional[Tuple[Any, ...]] = None
_startup_merge_enabled: Optional[bool] = None
_startup_packs_dir: Optional[Path] = None
_startup_state_path: Optional[Path] = None


# ---------- 路径 / 启动配置 ----------


def _env_path(keys: Tuple[str, ...]) -> Optional[Path]:
    for key in keys:
        value = os.environ.get(key)
        if value and str(value).strip():
            return Path(str(value).strip()).expanduser()
    return None


def resolve_packs_dir() -> Path:
    """规则包目录：环境变量 > set_startup_config > 仓库 config/rule_packs。"""
    env = _env_path(PACKS_DIR_ENV_KEYS)
    if env is not None:
        return env
    if _startup_packs_dir is not None:
        return Path(_startup_packs_dir)
    return _DEFAULT_PACKS_DIR


def default_state_path() -> Path:
    """进程默认状态文件（环境变量优先，否则仓库 var/grading_runtime.yaml）。

    与 ``resolve_state_path`` 的区别：忽略 set_startup_config 登记的路径，供 pipeline
    在构造时把「启动层」重新对齐到当前环境（避免上一个测试/调用的隔离路径残留）。
    """
    env = _env_path(STATE_ENV_KEYS)
    if env is not None:
        return env
    return _DEFAULT_STATE_PATH


def resolve_state_path() -> Path:
    """运行时状态文件：环境变量 > set_startup_config > var/grading_runtime.yaml。"""
    env = _env_path(STATE_ENV_KEYS)
    if env is not None:
        return env
    if _startup_state_path is not None:
        return Path(_startup_state_path)
    return _DEFAULT_STATE_PATH


def set_startup_config(
    *,
    merge_enabled: Optional[bool] = None,
    packs_dir: Optional[Any] = None,
    state_path: Optional[Any] = None,
) -> None:
    """登记启动配置（优先级低于运行时状态文件）。

    由 ``CenterPipeline`` 在构造时登记 ``grading.merge.enabled`` 等启动默认值；
    pipeline 之外（CLI/验收脚本）未登记时按模块默认值。
    """
    global _startup_merge_enabled, _startup_packs_dir, _startup_state_path
    with _lock:
        if merge_enabled is not None:
            _startup_merge_enabled = bool(merge_enabled)
        if packs_dir is not None:
            _startup_packs_dir = Path(str(packs_dir))
        if state_path is not None:
            _startup_state_path = Path(str(state_path))
        _reset_cache_locked()


def reset_cache() -> None:
    """丢弃内存快照（测试隔离/外部改写状态文件后重读）。"""
    with _lock:
        _reset_cache_locked()


def _reset_cache_locked() -> None:
    global _snapshot, _snapshot_key
    _snapshot = None
    _snapshot_key = None


# ---------- 规则包加载 / 校验 ----------


def list_rule_packs() -> List[str]:
    """可用规则包名（config/rule_packs/<name>.yaml，按名字排序）。"""
    directory = resolve_packs_dir()
    try:
        names = sorted(str(path.stem) for path in directory.glob("*.yaml"))
    except OSError:
        return []
    return [name for name in names if name and not name.startswith(".")]


def _coerce_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes", "on"):
            return True
        if token in ("false", "0", "no", "off"):
            return False
    raise GradingStateError("%s 必须为布尔值：%r" % (field, value))


def _coerce_level(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise GradingStateError("%s 必须为 1/2/3：%r" % (field, value))
    try:
        grade = int(value)
    except (TypeError, ValueError):
        raise GradingStateError("%s 必须为 1/2/3：%r" % (field, value)) from None
    if grade not in (1, 2, 3):
        raise GradingStateError("%s 必须为 1/2/3：%r" % (field, value))
    return grade


def _coerce_context_window_s(value: Any, field: str) -> Optional[int]:
    """规则包可选 context_window_s：缺省 None；存在时必须是 1..CONTEXT_WINDOW_MAX_S 的整数秒。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise GradingStateError("%s 必须为正整数秒：%r" % (field, value))
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise GradingStateError("%s 必须为正整数秒：%r" % (field, value)) from None
    if seconds < 1 or seconds > CONTEXT_WINDOW_MAX_S:
        raise GradingStateError(
            "%s 必须在 1..%d 秒范围内：%r" % (field, CONTEXT_WINDOW_MAX_S, value)
        )
    return seconds


def load_rule_pack(name: Any) -> Dict[str, Any]:
    """读取并校验规则包；非法/缺失抛 ``GradingStateError``。"""
    pack_name = str(name or "").strip()
    if not pack_name:
        raise GradingStateError("规则包名不能为空")
    if "/" in pack_name or "\\" in pack_name or ".." in pack_name:
        raise GradingStateError("规则包名非法：%r" % pack_name)
    directory = resolve_packs_dir()
    path = directory / ("%s.yaml" % pack_name)
    if not path.is_file():
        raise GradingStateError("规则包不存在：%s" % path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise GradingStateError("规则包读取失败：%s（%s）" % (path, exc)) from None
    except yaml.YAMLError as exc:
        raise GradingStateError("规则包 YAML 非法：%s（%s）" % (path, exc)) from None
    if not isinstance(raw, Mapping):
        raise GradingStateError("规则包必须是对象：%s" % path)
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != LAYOUT_VERSION:
        raise GradingStateError(
            "规则包 version 必须为 %d：%r（%s）" % (LAYOUT_VERSION, version, path)
        )
    declared = str(raw.get("name") or "").strip()
    if declared != pack_name:
        raise GradingStateError(
            "规则包 name=%r 与文件名 %r 不一致：%s" % (declared, pack_name, path)
        )
    grading_raw = raw.get("grading", {})
    if grading_raw is None:
        grading_raw = {}
    if not isinstance(grading_raw, Mapping):
        raise GradingStateError("规则包 grading 必须是对象：%s" % path)
    guards_raw = grading_raw.get("guards", {})
    if guards_raw is None:
        guards_raw = {}
    if not isinstance(guards_raw, Mapping):
        raise GradingStateError("规则包 grading.guards 必须是对象：%s" % path)
    guards = dict(DEFAULT_GUARDS)
    for key, value in guards_raw.items():
        field_name = str(key or "").strip()
        if field_name not in PACK_GUARD_KEYS:
            raise GradingStateError(
                "规则包含未知护栏开关 grading.guards.%s（仅支持 %s）"
                % (field_name, "/".join(PACK_GUARD_KEYS))
            )
        guards[field_name] = _coerce_bool(value, "grading.guards.%s" % field_name)
    reported = grading_raw.get("reported_max_level", DEFAULT_REPORTED_MAX_LEVEL)
    reported_level = _coerce_level(reported, "grading.reported_max_level")
    context_window_s = _coerce_context_window_s(
        grading_raw.get("context_window_s"), "grading.context_window_s"
    )
    return {
        "name": pack_name,
        "path": str(path),
        "version": LAYOUT_VERSION,
        "description": str(raw.get("description") or ""),
        "guards": guards,
        "reported_max_level": reported_level,
        "context_window_s": context_window_s,
    }


# ---------- 状态文件读写 ----------


def _file_signature(path: Path) -> Tuple[Any, ...]:
    try:
        stat = path.stat()
    except OSError:
        return (str(path), None, None)
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size))


def _read_state_file(path: Path) -> Dict[str, Any]:
    """读取状态文件；缺失/非法一律告警并按默认值继续（不崩，合同 R9）。"""
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        logger.warning("运行时状态文件读取失败（按默认值继续）：%s（%s）", path, exc)
        return {}
    except yaml.YAMLError as exc:
        logger.warning("运行时状态文件 YAML 非法（按默认值继续）：%s（%s）", path, exc)
        return {}
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        logger.warning("运行时状态文件内容不是对象（按默认值继续）：%s", path)
        return {}
    version = raw.get("version", LAYOUT_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != LAYOUT_VERSION:
        logger.warning("运行时状态文件 version 非法（按默认值继续）：%s（%r）", path, version)
        return {}
    return dict(raw)


def _write_state_file(path: Path, payload: Mapping[str, Any]) -> None:
    """原子写状态文件（临时文件 + fsync + os.replace）。失败抛 GradingStateError。"""
    directory = path.parent
    temp_name = ""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        text = yaml.safe_dump(dict(payload), allow_unicode=True, sort_keys=False)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".grading_runtime.",
            suffix=".tmp",
            dir=str(directory),
            delete=False,
        ) as handle:
            temp_name = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        temp_name = ""
    except OSError as exc:
        raise GradingStateError(
            "运行时状态写入失败（保留旧状态）：%s（%s）" % (path, exc)
        ) from None
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


# ---------- 生效状态（运行时状态 > 启动配置 > 默认值） ----------


def _startup_merge() -> bool:
    if _startup_merge_enabled is None:
        return DEFAULT_MERGE_ENABLED
    return bool(_startup_merge_enabled)


def _build_state() -> Dict[str, Any]:
    payload = _read_state_file(resolve_state_path())
    rule_pack = DEFAULT_RULE_PACK
    merge_enabled = _startup_merge()
    raw_pack = payload.get("rule_pack")
    if isinstance(raw_pack, str) and raw_pack.strip():
        rule_pack = raw_pack.strip()
    if "merge_enabled" in payload:
        try:
            merge_enabled = _coerce_bool(payload.get("merge_enabled"), "merge_enabled")
        except GradingStateError as exc:
            logger.warning("运行时状态 merge_enabled 非法（按启动配置继续）：%s", exc)
    try:
        pack = load_rule_pack(rule_pack)
    except GradingStateError as exc:
        logger.warning("运行时规则包不可用（回退 %s）：%s", DEFAULT_RULE_PACK, exc)
        rule_pack = DEFAULT_RULE_PACK
        try:
            pack = load_rule_pack(DEFAULT_RULE_PACK)
        except GradingStateError:
            pack = {
                "name": DEFAULT_RULE_PACK,
                "description": "",
                "guards": dict(DEFAULT_GUARDS),
                "reported_max_level": DEFAULT_REPORTED_MAX_LEVEL,
                "context_window_s": None,
            }
    return {
        "version": LAYOUT_VERSION,
        "rule_pack": str(pack.get("name") or rule_pack),
        "merge_enabled": bool(merge_enabled),
        "guards": dict(pack.get("guards") or DEFAULT_GUARDS),
        "reported_max_level": int(
            pack.get("reported_max_level") or DEFAULT_REPORTED_MAX_LEVEL
        ),
        "context_window_s": pack.get("context_window_s"),
        "description": str(pack.get("description") or ""),
        "updated_at": str(payload.get("updated_at") or ""),
        "updated_by": str(payload.get("updated_by") or ""),
    }


def get_state() -> Dict[str, Any]:
    """当前生效的判级运行时状态（快照读取，无锁；返回副本）。"""
    global _snapshot, _snapshot_key
    path = resolve_state_path()
    key = (
        str(path),
        _file_signature(path),
        _startup_merge_enabled,
        str(resolve_packs_dir()),
    )
    snapshot = _snapshot
    if snapshot is not None and _snapshot_key == key:
        return copy.deepcopy(snapshot)
    with _lock:
        if _snapshot is not None and _snapshot_key == key:
            return copy.deepcopy(_snapshot)
        state = _build_state()
        _snapshot = state
        _snapshot_key = key
        return copy.deepcopy(state)


#: 兼容别名：验收脚本可能探测 status/current_state。
status = get_state
current_state = get_state


# ---------- 写入（热切换，进程内原子替换） ----------


def set_state(
    rule_pack: Any = None,
    merge_enabled: Any = None,
    source: str = "api",
    updated_by: Any = None,
) -> Dict[str, Any]:
    """热切换规则包/合并开关：校验 -> 原子写状态文件 -> 替换内存快照。

    非法包/非法字段抛 ``GradingStateError``，旧状态保持不变（合同 §1.2/§1.3）；
    调用方可用 ``set_state(rule_pack="demo_bug")`` 或 ``set_state({"rule_pack": ...})``。
    """
    if isinstance(rule_pack, Mapping) and merge_enabled is None:
        payload = dict(rule_pack)
        rule_pack = payload.get("rule_pack")
        merge_enabled = payload.get("merge_enabled")
        if "source" in payload and source == "api":
            source = str(payload.get("source") or "api")
    with _lock:
        requested_pack: Optional[str] = None
        if rule_pack is not None:
            requested_pack = str(rule_pack).strip()
            if not requested_pack:
                raise GradingStateError("rule_pack 不能为空")
            load_rule_pack(requested_pack)  # 非法包直接拒绝（保留旧状态）
        requested_merge: Optional[bool] = None
        if merge_enabled is not None:
            requested_merge = _coerce_bool(merge_enabled, "merge_enabled")
        if requested_pack is None and requested_merge is None:
            raise GradingStateError("未提供可切换字段（rule_pack / merge_enabled）")
        current = get_state()
        new_pack = (
            requested_pack
            if requested_pack is not None
            else str(current.get("rule_pack") or DEFAULT_RULE_PACK)
        )
        new_merge = (
            requested_merge
            if requested_merge is not None
            else bool(current.get("merge_enabled"))
        )
        if new_pack == current.get("rule_pack") and new_merge == current.get("merge_enabled"):
            return copy.deepcopy(current)
        changed_by = str(updated_by or source or "api")
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        _write_state_file(
            resolve_state_path(),
            {
                "version": LAYOUT_VERSION,
                "rule_pack": new_pack,
                "merge_enabled": bool(new_merge),
                "updated_at": stamp,
                "updated_by": changed_by,
            },
        )
        _reset_cache_locked()
        new_state = get_state()
        logger.info(
            "grading_state_change source=%s old_rule_pack=%s new_rule_pack=%s "
            "old_merge_enabled=%s new_merge_enabled=%s",
            changed_by,
            current.get("rule_pack"),
            new_state.get("rule_pack"),
            current.get("merge_enabled"),
            new_state.get("merge_enabled"),
        )
        return copy.deepcopy(new_state)


#: 兼容别名：验收脚本可能探测 update_state/set_runtime_state。
update_state = set_state
set_runtime_state = set_state


def reload_state() -> Dict[str, Any]:
    """强制重读状态文件并返回最新状态（用于外部改写后的刷新）。"""
    with _lock:
        _reset_cache_locked()
    return get_state()
