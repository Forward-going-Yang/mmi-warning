# -*- coding: utf-8 -*-
"""双人基线对照：选两条档案覆盖 A/B 基线，同一段样本分别打分。

- 基线来源：sy_data/emotion_demo/profiles/<name>/baseline.json（只读，不改档案）
- 样本来源：同目录 samples.jsonl 里已提取的 features（不重算音频，结果稳定可复现）
- 临时状态只存进程内存，30 分钟 TTL，不写库、不覆盖设备正式基线
- 兼容现场录制：/record、/build 仍保留，作为档案不可用时的兜底
"""
from __future__ import annotations

import json
import os
import threading
import time
from urllib.parse import quote
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel

from app import emotion_baseline

from ..auth import RequireManager
from ..errors import PortalError
from . import common, devices

router = APIRouter(prefix="/emotion", tags=["emotion-compare"])

RECORD_SECONDS = 5
MIN_SAMPLES = emotion_baseline.MIN_BASELINE_SAMPLES
DIRECTION_LABEL_THRESHOLD = 2.0
_DIMS = ("f0_median", "f0_iqr", "rms_db_mean")
_TTL_SECONDS = 30 * 60
_LOCK = threading.Lock()
_SLOTS: Dict[str, Dict[str, Any]] = {
    slot: {"samples": [], "baseline": None, "source": "", "updated_at": 0}
    for slot in ("A", "B")
}


# ---------------- 公共小工具 ----------------

def _slot(slot: str) -> Dict[str, Any]:
    key = str(slot or "").strip().upper()
    if key not in _SLOTS:
        raise PortalError("E_INVALID", "slot 只能是 A 或 B", 400)
    return _SLOTS[key]


def _prune() -> None:
    now = time.time()
    for item in _SLOTS.values():
        if item.get("updated_at") and now - float(item["updated_at"]) > _TTL_SECONDS:
            item.update({"samples": [], "baseline": None, "source": "", "updated_at": 0})


def _profiles_root() -> str:
    return os.path.abspath(devices._demo_profiles_root())


def _profile_dir(name: str) -> str:
    """档案目录（防目录穿越）；不存在直接 404。"""
    root = _profiles_root()
    folder = os.path.abspath(os.path.join(root, str(name or "").strip()))
    if not folder.startswith(root + os.sep) or not os.path.isdir(folder):
        raise PortalError("E_NOT_FOUND", "档案不存在：%s" % (name or ""), 404)
    return folder


def _load_profile_baseline(name: str) -> Dict[str, Any]:
    folder = _profile_dir(name)
    path = os.path.join(folder, "baseline.json")
    if not os.path.exists(path):
        raise PortalError("E_NOT_FOUND", "档案缺少 baseline.json：%s" % name, 404)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PortalError("E_BAD_PROFILE", "档案读取失败：%s" % exc, 400) from exc
    baseline = payload.get("baseline") if isinstance(payload, dict) else None
    if not isinstance(baseline, dict):
        baseline = payload if isinstance(payload, dict) else {}
    if not (baseline.get("feature_stats") or {}):
        raise PortalError("E_BAD_PROFILE", "档案缺少 feature_stats：%s" % name, 400)
    return baseline


def _profile_sample_features(name: str, index: Optional[int]) -> Dict[str, Any]:
    """取档案 samples.jsonl 里的第 index 段特征（默认最后一段）。"""
    folder = _profile_dir(name)
    path = os.path.join(folder, "samples.jsonl")
    if not os.path.exists(path):
        raise PortalError("E_NOT_FOUND", "档案没有样本：%s" % name, 404)
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                features = item.get("features") if isinstance(item, dict) else None
                if isinstance(features, dict) and features.get("usable", True):
                    rows.append(features)
    except OSError as exc:
        raise PortalError("E_BAD_PROFILE", "档案样本读取失败：%s" % exc, 400) from exc
    if not rows:
        raise PortalError("E_NO_SAMPLES", "档案没有可用样本：%s" % name, 400)
    position = len(rows) - 1 if index is None else int(index)
    if position < 0 or position >= len(rows):
        raise PortalError("E_INVALID", "样本序号越界：%d（共 %d 段）" % (position, len(rows)), 400)
    return rows[position]


def _ranges(baseline: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    stats = (baseline or {}).get("feature_stats") or {}
    out: Dict[str, Dict[str, float]] = {}
    for name in _DIMS:
        stat = stats.get(name) or {}
        try:
            median = float(stat.get("median"))
            mad = abs(float(stat.get("mad") or 0.0))
        except (TypeError, ValueError):
            continue
        scale = max(mad, float(emotion_baseline.FEATURE_SCALE_FLOORS.get(name, 1.0)))
        out[name] = {
            "median": round(median, 1),
            "low": round(median - 2 * scale, 1),
            "high": round(median + 2 * scale, 1),
        }
    return out


def _slot_status(slot: str) -> Dict[str, Any]:
    item = _SLOTS[slot]
    baseline = item.get("baseline")
    return {
        "slot": slot,
        "sample_count": len(item["samples"]),
        "quality": (baseline or {}).get("quality") or ("ok" if baseline else "missing"),
        "usable": bool(baseline),
        "source": str(item.get("source") or ""),
        "ranges": _ranges(baseline),
        "updated_at": int(item.get("updated_at") or 0),
    }


def _label(scored: Dict[str, Any]) -> str:
    if not scored.get("usable"):
        return "未评估"
    if str(scored.get("level")) not in ("warn", "alarm"):
        return "正常"
    direction = float(scored.get("direction") or 0.0)
    if direction >= DIRECTION_LABEL_THRESHOLD:
        return "亢奋"
    if direction <= -DIRECTION_LABEL_THRESHOLD:
        return "低落"
    return "正常"


def _score_all(features: Dict[str, Any]) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for slot in ("A", "B"):
        baseline = _SLOTS[slot].get("baseline")
        if not baseline:
            results.append({"slot": slot, "label": "未评估", "deviation": None,
                            "direction": None, "level": None, "quality": "missing"})
            continue
        scored = emotion_baseline.score_features(features, baseline)
        results.append({
            "slot": slot,
            "label": _label(scored),
            "deviation": scored.get("deviation"),
            "direction": scored.get("direction"),
            "level": scored.get("level"),
            "quality": scored.get("baseline_quality"),
        })
    return results


def _record_features(request: Request, seconds: int) -> Dict[str, Any]:
    record_api = os.environ.get("WSCF_RECORD_API") or common.get_config(request).edge_api
    payload = devices._call_edge_record(record_api, int(seconds))
    wav_bytes = devices._decode_record_payload(payload)
    features = emotion_baseline.extract_features(wav_bytes=wav_bytes)
    if not features.get("usable"):
        raise PortalError(
            "E_RECORD_WEAK",
            "本段质量不达标：%s" % (features.get("reason") or "请靠近节点重试"),
            400,
        )
    return features


# ---------------- 实时消息音频 ----------------

_RECENT_VOICE_SQL = """
SELECT m.message_id, m.ts, m.text, m.level, m.node_id,
       (SELECT e.clip_ref FROM core.events e
         WHERE e.node_id = m.node_id AND e.ts = m.ts
           AND COALESCE(btrim(e.clip_ref), '') <> ''
         ORDER BY e.created_at DESC LIMIT 1) AS clip_ref
  FROM public.message m
 WHERE m.ts > %s AND COALESCE(btrim(m.text), '') <> ''
 ORDER BY m.ts DESC
 LIMIT %s
"""


def _recent_voice_rows(request: Request, limit: int) -> List[Dict[str, Any]]:
    """最近一段时间的消息 + 对应音频片段（按 node_id + ts 对齐）。"""
    db = common.get_db(request)
    since = int(time.time() * 1000) - 6 * 3600 * 1000
    rows = db.fetch_all(_RECENT_VOICE_SQL, (since, max(1, min(50, int(limit)))))
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        clip = str(row.get("clip_ref") or "").strip()
        out.append({
            "message_id": int(row.get("message_id") or 0),
            "ts": int(row.get("ts") or 0),
            "text": str(row.get("text") or "")[:80],
            "level": int(row["level"]) if row.get("level") is not None else None,
            "node_id": str(row.get("node_id") or ""),
            "has_audio": bool(clip),
        })
    return out


def _fetch_clip_wav(request: Request, clip_ref: str) -> bytes:
    """从边缘取回该片段的 WAV（与线索回放同一通道）。"""
    edge_api = str(
        os.environ.get("WSCF_CLIP_API") or common.get_config(request).edge_api or ""
    ).strip().rstrip("/")
    if not edge_api:
        raise PortalError("E_EDGE_UNAVAILABLE", "未配置边缘 API，无法取回音频", 502)
    url = "%s/v1/clips/%s" % (edge_api, quote(str(clip_ref).lstrip("/"), safe="/"))
    headers = {}
    token = str(os.environ.get("WSCF_EDGE_CLIP_TOKEN") or "").strip()
    if token:
        headers["X-Edge-Token"] = token
    try:
        response = httpx.get(url, headers=headers, timeout=httpx.Timeout(8.0, connect=3.0),
                             trust_env=False)
    except httpx.HTTPError as exc:
        raise PortalError("E_EDGE_UNAVAILABLE", "边缘片段取回失败：%s" % exc, 502) from exc
    if response.status_code != 200:
        raise PortalError(
            "E_CLIP_GONE",
            "该段音频已过期或不可用（HTTP %d）" % response.status_code,
            404,
        )
    return response.content


def _message_features(request: Request, message_id: int) -> Tuple[Dict[str, Any], str]:
    db = common.get_db(request)
    row = db.fetch_one(
        "SELECT m.message_id, m.ts, m.node_id, "
        "(SELECT e.clip_ref FROM core.events e "
        " WHERE e.node_id = m.node_id AND e.ts = m.ts "
        "   AND COALESCE(btrim(e.clip_ref), '') <> '' "
        " ORDER BY e.created_at DESC LIMIT 1) AS clip_ref "
        " FROM public.message m WHERE m.message_id = %s",
        (int(message_id),),
    )
    if not row:
        raise PortalError("E_NOT_FOUND", "消息不存在：%s" % message_id, 404)
    clip = str(row.get("clip_ref") or "").strip()
    if not clip:
        raise PortalError("E_CLIP_GONE", "这条消息没有可用音频（可能已过期）", 404)
    wav_bytes = _fetch_clip_wav(request, clip)
    features = emotion_baseline.extract_features(wav_bytes=wav_bytes)
    warning = ""
    if not features.get("usable"):
        reason = str(features.get("reason") or "")
        # 只有「没人声 / 太短」才拒绝；削波、偏响、信噪比低这类问题继续比对，仅提示。
        blocking = ("voiced_ratio" in reason) or ("duration" in reason) or ("静音" in reason)
        if blocking:
            raise PortalError(
                "E_RECORD_WEAK",
                "这段录音里人声太少，换一段更完整的再试（%s）" % (reason or "片段过短"),
                400,
            )
        warning = reason.replace("质量门控未通过: ", "").replace("质量门控未通过：", "")
        features = dict(features)
        features["usable"] = True
    return features, warning


# ---------------- 特征缓存（演示期间同一消息只取一次音频） ----------------

_FEATURE_CACHE: Dict[int, Dict[str, Any]] = {}
_FEATURE_CACHE_TTL = 10 * 60


def _cached_message_features(request: Request, message_id: int) -> Tuple[Dict[str, Any], str]:
    now = time.time()
    hit = _FEATURE_CACHE.get(int(message_id))
    if hit and now - float(hit.get("at") or 0) < _FEATURE_CACHE_TTL:
        return hit["features"], hit.get("warning", "")
    features, warning = _message_features(request, message_id)
    _FEATURE_CACHE[int(message_id)] = {"features": features, "warning": warning, "at": now}
    return features, warning


def _contrast_rows(request: Request, limit: int) -> List[Dict[str, Any]]:
    """扫描最近带音频的消息，找出「A 基线正常、B 基线偏离」的那一条（对比最明显）。"""
    rows = _recent_voice_rows(request, limit)
    candidates: List[Dict[str, Any]] = []
    for item in rows:
        if not item.get("has_audio"):
            continue
        try:
            features, warning = _cached_message_features(request, item["message_id"])
        except PortalError:
            continue
        results = _score_all(features)
        by_slot = {result["slot"]: result for result in results}
        a = by_slot.get("A") or {}
        b = by_slot.get("B") or {}
        a_label = str(a.get("label") or "")
        b_label = str(b.get("label") or "")
        if a_label != "正常" or b_label not in ("亢奋", "低落"):
            continue
        candidates.append({
            "message_id": item["message_id"],
            "ts": item["ts"],
            "text": item["text"],
            "results": results,
            "warning": warning,
            "strength": abs(float(b.get("deviation") or 0.0)),
        })
    candidates.sort(key=lambda row: row["strength"], reverse=True)
    return candidates


# ---------------- 请求体 ----------------

class RecordPayload(BaseModel):
    seconds: Optional[int] = RECORD_SECONDS


class LoadPayload(BaseModel):
    profile: str


class ProbePayload(BaseModel):
    profile: str
    index: Optional[int] = None


class MessageProbePayload(BaseModel):
    message_id: int


# ---------------- 路由：档案覆盖基线 ----------------

@router.get("/profiles")
def list_profiles(user: Dict[str, Any] = RequireManager) -> dict:
    """可用的对照档案（含样本可用段数）。"""
    root = _profiles_root()
    items: List[Dict[str, Any]] = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            folder = os.path.join(root, name)
            if not os.path.isdir(folder):
                continue
            quality = "missing"
            baseline_path = os.path.join(folder, "baseline.json")
            if os.path.exists(baseline_path):
                try:
                    with open(baseline_path, "r", encoding="utf-8") as handle:
                        payload = json.load(handle)
                    baseline = payload.get("baseline") if isinstance(payload, dict) else {}
                    quality = str((baseline or {}).get("quality") or "missing")
                except (OSError, ValueError):
                    quality = "?"
            usable = 0
            jsonl = os.path.join(folder, "samples.jsonl")
            if os.path.exists(jsonl):
                try:
                    with open(jsonl, "r", encoding="utf-8") as handle:
                        for line in handle:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                features = (json.loads(line) or {}).get("features") or {}
                            except ValueError:
                                continue
                            if features.get("usable", True):
                                usable += 1
                except OSError:
                    pass
            items.append({"name": name, "quality": quality, "samples": usable})
    return {"ok": True, "data": {"items": items}}


@router.post("/temp-baselines/{slot}/load")
def load_temp_baseline(slot: str, body: LoadPayload,
                       user: Dict[str, Any] = RequireManager) -> dict:
    """用档案 baseline.json 覆盖 A/B 临时基线（现场不录制）。"""
    name = str(body.profile or "").strip()
    baseline = _load_profile_baseline(name)
    item = _slot(slot)
    with _LOCK:
        _prune()
        item.update({"baseline": baseline, "samples": [], "source": name,
                     "updated_at": time.time()})
        status = _slot_status(str(slot).upper())
    return {"ok": True, "data": status}


@router.post("/compare-sample")
def compare_sample(body: ProbePayload, user: Dict[str, Any] = RequireManager) -> dict:
    """用档案里的一段样本特征，分别按 A/B 两条基线打分。"""
    features = _profile_sample_features(body.profile, body.index)
    with _LOCK:
        _prune()
        results = _score_all(features)
        ranges = {slot: _ranges(_SLOTS[slot].get("baseline")) for slot in ("A", "B")}
    return {"ok": True, "data": {"results": results, "ranges": ranges,
                                 "probe": {"profile": body.profile, "index": body.index}}}


# ---------------- 路由：实时消息音频 ----------------

@router.get("/recent-voice")
def recent_voice(request: Request, limit: int = 15,
                 user: Dict[str, Any] = RequireManager) -> dict:
    """最近的消息（带音频片段标记），供现场直接选用。"""
    return {"ok": True, "data": {"items": _recent_voice_rows(request, limit)}}


@router.post("/compare-message")
def compare_message(body: MessageProbePayload, request: Request,
                    user: Dict[str, Any] = RequireManager) -> dict:
    """用一条实时消息的原始录音，分别按 A/B 两条基线打分。"""
    features, warning = _message_features(request, body.message_id)
    with _LOCK:
        _prune()
        results = _score_all(features)
        ranges = {slot: _ranges(_SLOTS[slot].get("baseline")) for slot in ("A", "B")}
    return {"ok": True, "data": {"results": results, "ranges": ranges, "warning": warning}}


@router.post("/find-contrast")
def find_contrast(request: Request, limit: int = 12,
                  user: Dict[str, Any] = RequireManager) -> dict:
    """自动挑一条「A 正常、B 偏离」的实时消息（点一次就有最强对比）。"""
    with _LOCK:
        _prune()
        if not (_SLOTS["A"].get("baseline") and _SLOTS["B"].get("baseline")):
            raise PortalError("E_SLOTS", "请先为 A、B 各选一条档案", 400)
    rows = _contrast_rows(request, max(4, min(30, int(limit))))
    if not rows:
        raise PortalError(
            "E_NO_CONTRAST",
            "最近消息里没有「A 正常、B 偏离」的片段，请让同一人再说一句完整的话",
            404,
        )
    best = rows[0]
    with _LOCK:
        ranges = {slot: _ranges(_SLOTS[slot].get("baseline")) for slot in ("A", "B")}
    return {"ok": True, "data": {
        "message_id": best["message_id"],
        "ts": best["ts"],
        "text": best["text"],
        "results": best["results"],
        "ranges": ranges,
        "warning": best["warning"],
        "scanned": len(rows),
    }}


# ---------------- 路由：现场录制兜底 ----------------

@router.post("/temp-baselines/{slot}/record")
def record_temp_sample(slot: str, request: Request,
                       body: Optional[RecordPayload] = None,
                       user: Dict[str, Any] = RequireManager) -> dict:
    item = _slot(slot)
    seconds = max(2, min(10, int((body.seconds if body else RECORD_SECONDS) or RECORD_SECONDS)))
    features = _record_features(request, seconds)
    with _LOCK:
        _prune()
        item["samples"].append(features)
        item["baseline"] = None
        item["source"] = ""
        item["updated_at"] = time.time()
        count = len(item["samples"])
    return {"ok": True, "data": {"slot": str(slot).upper(), "sample_count": count,
                                 "quality": "ok" if count >= MIN_SAMPLES else "insufficient",
                                 "usable": count >= MIN_SAMPLES, "reason": None}}


@router.post("/temp-baselines/{slot}/build")
def build_temp_baseline(slot: str, user: Dict[str, Any] = RequireManager) -> dict:
    item = _slot(slot)
    with _LOCK:
        _prune()
        count = len(item["samples"])
        if count < MIN_SAMPLES:
            raise PortalError("E_SAMPLES", "样本不足：%d/%d" % (count, MIN_SAMPLES), 400)
        item["baseline"] = emotion_baseline.build_baseline(item["samples"])
        item["source"] = "record"
        item["updated_at"] = time.time()
        status = _slot_status(str(slot).upper())
    return {"ok": True, "data": status}


@router.get("/temp-baselines")
def temp_baselines(user: Dict[str, Any] = RequireManager) -> dict:
    with _LOCK:
        _prune()
        slots = {slot: _slot_status(slot) for slot in ("A", "B")}
    return {"ok": True, "data": {"slots": slots}}


@router.post("/compare-record")
def compare_record(request: Request, body: Optional[RecordPayload] = None,
                   user: Dict[str, Any] = RequireManager) -> dict:
    seconds = max(2, min(10, int((body.seconds if body else RECORD_SECONDS) or RECORD_SECONDS)))
    features = _record_features(request, seconds)
    with _LOCK:
        _prune()
        results = _score_all(features)
        ranges = {slot: _ranges(_SLOTS[slot].get("baseline")) for slot in ("A", "B")}
    return {"ok": True, "data": {"results": results, "ranges": ranges}}


@router.post("/temp-baselines/reset")
def reset_temp_baselines(user: Dict[str, Any] = RequireManager) -> dict:
    with _LOCK:
        for item in _SLOTS.values():
            item.update({"samples": [], "baseline": None, "source": "", "updated_at": 0})
    return {"ok": True, "data": {}}
