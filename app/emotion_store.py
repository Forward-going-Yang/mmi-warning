"""个人基线偏离：基线文件的跨进程存储。

portal（8501）负责“校准/录入”并写文件；wscf-api 流水线（8080）只读加载并打分。
同一台中心机、同一用户，文件路径默认 <cwd>/sy_data/emotion_baselines/
（2026-12-04 起；旧 data/emotion_baselines/ 首次访问自动迁移）。

设计目标：
- 不侵入现有 SQLite schema（不新增表、不加写锁）；
- 原子写（临时文件 + os.replace），读取带 mtime 缓存，适合每段音频读取；
- key 用节点标识：优先 device.node_id（如 cell-07-bed-01），没有则用 device_id/ip。

对外函数：
    save_baseline(key, baseline, node_id=..., inmate_id=..., source="live") -> record
    load_record(key, max_age_s=None) -> dict | None
    load_baseline(key) -> dict | None            # 只返回 baseline 本体
    list_records() -> list[dict]
    delete_baseline(key) -> bool
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ENV_DIR = "WSCF_EMOTION_BASELINE_DIR"
#: 数据根统一放项目下的 sy_data/（2026-12-04 起）：现场数据与代码分离，备份/迁移只看这一个目录。
DEFAULT_SUBDIR = os.path.join("sy_data", "emotion_baselines")
#: 旧位置，首次访问时自动迁移（只搬文件，不删旧目录以外的任何东西）。
LEGACY_SUBDIR = os.path.join("data", "emotion_baselines")

_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_LOCK = threading.RLock()


def _migrate_legacy_dir(target: Path) -> None:
    """把 data/emotion_baselines 下的 *.json 搬到 sy_data/emotion_baselines（只搬一次）。"""
    if os.environ.get(ENV_DIR):
        return  # 用户显式指定了目录，不猜
    legacy = Path(os.path.expanduser(os.path.join(os.getcwd(), LEGACY_SUBDIR))).resolve()
    if not legacy.is_dir() or legacy == target:
        return
    moved = 0
    for item in legacy.glob("*.json"):
        dest = target / item.name
        if dest.exists():
            continue
        try:
            os.replace(str(item), str(dest))
            moved += 1
        except OSError:
            continue
    if moved:
        print("[emotion_store] 已把 %d 份基线从 %s 迁移到 %s" % (moved, legacy, target))


def baseline_dir() -> str:
    """基线目录（默认 <cwd>/sy_data/emotion_baselines，可用 WSCF_EMOTION_BASELINE_DIR 覆盖）。"""
    raw = os.environ.get(ENV_DIR) or os.path.join(os.getcwd(), DEFAULT_SUBDIR)
    path = Path(os.path.expanduser(str(raw))).resolve()
    path.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_dir(path)
    return str(path)


def _file_for(key: str) -> str:
    digest = hashlib.sha1(str(key or "").encode("utf-8")).hexdigest()[:20]
    return os.path.join(baseline_dir(), digest + ".json")


def _normalize_key(key: Any) -> str:
    text = str(key or "").strip()
    if not text:
        raise ValueError("基线 key 不能为空")
    if len(text) > 128:
        raise ValueError("基线 key 过长")
    return text


def save_baseline(
    key: str,
    baseline: Dict[str, Any],
    *,
    node_id: str = "",
    inmate_id: str = "",
    source: str = "live",
) -> Dict[str, Any]:
    """原子写入一份基线；返回保存后的记录（含元信息）。"""
    key = _normalize_key(key)
    if not isinstance(baseline, dict) or not baseline.get("feature_stats"):
        raise ValueError("baseline 缺少 feature_stats")
    now = int(time.time() * 1000)
    path = _file_for(key)
    existing = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            existing = json.load(fh)
    except (OSError, ValueError):
        existing = None
    record = {
        "version": 1,
        "key": key,
        "node_id": str(node_id or key),
        "inmate_id": str(inmate_id or ""),
        "source": str(source or "live"),
        "sample_count": int(baseline.get("sample_count") or 0),
        "quality": str(baseline.get("quality") or ""),
        "baseline": baseline,
        "created_at": int((existing or {}).get("created_at") or now),
        "updated_at": now,
    }
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    with _CACHE_LOCK:
        _CACHE[key] = {"mtime": os.stat(path).st_mtime_ns, "record": record}
    return record


def load_record(key: str, max_age_s: Optional[float] = None) -> Optional[Dict[str, Any]]:
    key = _normalize_key(key)
    path = _file_for(key)
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        with _CACHE_LOCK:
            _CACHE.pop(key, None)
        return None
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached and cached.get("mtime") == mtime:
        record = cached.get("record")
    else:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, ValueError):
            return None
        with _CACHE_LOCK:
            _CACHE[key] = {"mtime": mtime, "record": record}
    if not isinstance(record, dict):
        return None
    if max_age_s is not None:
        age = (time.time() * 1000 - int(record.get("updated_at") or 0)) / 1000.0
        if age > float(max_age_s):
            return None
    return record


def load_baseline(key: str) -> Optional[Dict[str, Any]]:
    record = load_record(key)
    if not record:
        return None
    baseline = record.get("baseline")
    return baseline if isinstance(baseline, dict) else None


def list_records() -> List[Dict[str, Any]]:
    directory = baseline_dir()
    records: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("key"):
            records.append({
                "key": record.get("key"),
                "node_id": record.get("node_id"),
                "inmate_id": record.get("inmate_id"),
                "sample_count": record.get("sample_count"),
                "quality": record.get("quality"),
                "created_at": record.get("created_at"),
                "updated_at": record.get("updated_at"),
            })
    return records


def delete_baseline(key: str) -> bool:
    key = _normalize_key(key)
    path = _file_for(key)
    try:
        os.remove(path)
        removed = True
    except OSError:
        removed = False
    with _CACHE_LOCK:
        _CACHE.pop(key, None)
    return removed
