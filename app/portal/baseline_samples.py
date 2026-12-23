"""声线基准样本库（8501 /voice 页「样本」区块的后端存储）。

为什么要单独存样本：
- 旧实现 record-baseline / PUT baseline 是「覆盖式」——录一段就用 1 段重建基线，
  sample_count 永远是 1，质量只能是 insufficient；
- 改成「先累积样本、再显式建基线」后，录 5 段再建，质量才是 ok。

存储布局（默认在 emotion_store.baseline_dir() 下，可用 WSCF_EMOTION_BASELINE_DIR 覆盖）：
    <baseline_dir>/samples/<key>/
        <sample_id>.wav     原始 16k 单声道 WAV
        <sample_id>.json    {sample_id, created_at, seconds, source, usable, reason, features}

约定：
- key 由调用方按设备 node_id/IP 生成（见 devices._baseline_key），这里只做路径消毒；
- 特征在入库时算一次并落盘，建基线时直接读 json，避免重复解码；
- 坏文件/坏 JSON 跳过，不阻塞列表与建基线；
- 不可用样本保留（便于排查），build_baseline 会自动忽略 usable=False。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app import emotion_baseline, emotion_store

logger = logging.getLogger(__name__)

#: 建基线建议的最少可用样本数（与 emotion_baseline.build_baseline 的 ok 阈值一致）。
MIN_REQUIRED_SAMPLES = 5
#: 单设备样本上限：演示/现场统一 5 段；超过时由调用方确认覆盖最早一条。
MAX_SAMPLES = 5
#: 单段样本最大字节数（WAV 容器，约 8MB -> 4 分钟 16k mono）。
MAX_SAMPLE_BYTES = 8 * 1024 * 1024


def _safe_key(key: Any) -> str:
    """把设备 key 消毒成单层目录名（禁止路径分隔符 / ..）。"""
    raw = str(key or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError("设备 key 不合法：%r" % raw)
    safe = re.sub(r"[^0-9A-Za-z_.\-\u4e00-\u9fff]", "_", raw).strip("._")
    if not safe or safe in (".", ".."):
        raise ValueError("设备 key 不合法：%r" % raw)
    return safe[:96]


def samples_root() -> Path:
    """样本库根目录 <baseline_dir>/samples。"""
    return Path(os.path.expanduser(emotion_store.baseline_dir())) / "samples"


def sample_dir(key: Any) -> Path:
    """单设备样本目录；不存在时抛出 ValueError（由调用方翻译 400）。"""
    return samples_root() / _safe_key(key)


def _ensure_dir(key: Any) -> Path:
    folder = sample_dir(key)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _sample_id() -> str:
    return "%d-%s" % (int(time.time() * 1000), secrets.token_hex(3))


def _wav_path(folder: Path, sample_id: str) -> Path:
    return folder / (sample_id + ".wav")


def _meta_path(folder: Path, sample_id: str) -> Path:
    return folder / (sample_id + ".json")


def _valid_sample_id(sample_id: Any) -> str:
    raw = str(sample_id or "").strip()
    if not re.fullmatch(r"[0-9]{10,16}-[0-9a-f]{6}", raw):
        raise ValueError("sample_id 不合法：%r" % raw)
    return raw


def _read_meta(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_meta(path: Path, payload: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.replace(tmp, path)


def list_samples(key: Any) -> List[Dict[str, Any]]:
    """列出某设备已存样本（按创建时间升序）；坏文件跳过。"""
    try:
        folder = sample_dir(key)
    except ValueError:
        return []
    if not folder.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    for path in folder.glob("*.json"):
        payload = _read_meta(path)
        if not payload:
            continue
        sample_id = str(payload.get("sample_id") or path.stem)
        if not _wav_path(folder, sample_id).is_file():
            continue
        items.append(
            {
                "sample_id": sample_id,
                "created_at": int(payload.get("created_at") or 0),
                "seconds": float(payload.get("seconds") or 0.0),
                "source": str(payload.get("source") or ""),
                "usable": bool(payload.get("usable")),
                "reason": payload.get("reason"),
            }
        )
    items.sort(key=lambda item: (item["created_at"], item["sample_id"]))
    return items


def counts(key: Any) -> Tuple[int, int]:
    """返回 (总段数, 可用段数)。"""
    items = list_samples(key)
    return len(items), sum(1 for item in items if item["usable"])


def add_sample(
    key: Any,
    wav_bytes: bytes,
    *,
    source: str = "device-page:record",
    seconds: Optional[float] = None,
    overwrite_oldest: bool = False,
) -> Dict[str, Any]:
    """追加一段样本：落 WAV + 提取特征落 JSON，返回样本摘要。

    - WAV 解析失败抛 ValueError（调用方翻译 400）；
    - 特征不可用（静音/过短/信噪比低）也入库，usable=False + reason，便于排查。
    """
    if not wav_bytes:
        raise ValueError("空音频")
    if len(wav_bytes) > MAX_SAMPLE_BYTES:
        raise ValueError("音频过大（超过 %d MB）" % (MAX_SAMPLE_BYTES // 1024 // 1024))
    total, _ = counts(key)
    if total >= MAX_SAMPLES:
        if not overwrite_oldest:
            raise ValueError("该设备样本已达上限 %d 段，请确认是否覆盖最早一条" % MAX_SAMPLES)
        # 覆盖最早：删除足够多的最旧样本，给本次写入腾位置。
        for item in list_samples(key)[: total - MAX_SAMPLES + 1]:
            delete_sample(key, item["sample_id"])
    try:
        features = emotion_baseline.extract_features(wav_bytes=wav_bytes)
    except Exception as exc:  # noqa: BLE001 - 解析失败统一翻成 ValueError
        raise ValueError("音频解析失败：%s" % exc) from exc

    folder = _ensure_dir(key)
    sample_id = _sample_id()
    wav_path = _wav_path(folder, sample_id)
    with open(wav_path, "wb") as handle:
        handle.write(wav_bytes)
    duration_s = float(seconds or 0.0)
    if duration_s <= 0:
        try:
            duration_s = float(features.get("input_duration_ms") or 0) / 1000.0
        except (TypeError, ValueError):
            duration_s = 0.0
    payload = {
        "sample_id": sample_id,
        "created_at": int(time.time() * 1000),
        "seconds": round(duration_s, 3),
        "source": str(source or ""),
        "usable": bool(features.get("usable")),
        "reason": features.get("reason"),
        "features": features,
    }
    _write_meta(_meta_path(folder, sample_id), payload)
    return {
        "sample_id": sample_id,
        "created_at": payload["created_at"],
        "seconds": payload["seconds"],
        "source": payload["source"],
        "usable": payload["usable"],
        "reason": payload["reason"],
    }


def delete_sample(key: Any, sample_id: Any) -> bool:
    """删除一段样本（WAV + JSON）；不存在返回 False。"""
    folder = sample_dir(key)
    sid = _valid_sample_id(sample_id)
    meta = _meta_path(folder, sid)
    wav = _wav_path(folder, sid)
    existed = meta.exists() or wav.exists()
    for path in (meta, wav):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return existed


def clear_samples(key: Any) -> int:
    """清空某设备全部样本，返回删除段数。"""
    items = list_samples(key)
    for item in items:
        try:
            delete_sample(key, item["sample_id"])
        except (ValueError, OSError):
            continue
    return len(items)


def load_features(key: Any) -> List[Dict[str, Any]]:
    """读取全部样本特征（含不可用样本；build_baseline 会自动忽略不可用）。"""
    try:
        folder = sample_dir(key)
    except ValueError:
        return []
    if not folder.is_dir():
        return []
    features: List[Dict[str, Any]] = []
    for item in list_samples(key):
        payload = _read_meta(_meta_path(folder, item["sample_id"]))
        if not payload:
            continue
        value = payload.get("features")
        if isinstance(value, dict):
            features.append(value)
    return features


def build_baseline(key: Any) -> Dict[str, Any]:
    """用已存样本构建基线（纯计算，不落盘）。"""
    return emotion_baseline.build_baseline(load_features(key))


def summary(key: Any) -> Dict[str, Any]:
    """样本库摘要（页面顶部展示用）。"""
    items = list_samples(key)
    usable = sum(1 for item in items if item["usable"])
    return {
        "total": len(items),
        "usable": usable,
        "min_required": MIN_REQUIRED_SAMPLES,
        "samples": items,
        "warning": None
        if usable >= MIN_REQUIRED_SAMPLES
        else "可用样本 %d/%d 段，建议录满 %d 段再建基线（否则 quality=insufficient）"
        % (usable, MIN_REQUIRED_SAMPLES, MIN_REQUIRED_SAMPLES),
    }
