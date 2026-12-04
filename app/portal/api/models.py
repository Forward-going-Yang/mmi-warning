"""模型上线状态：中心 /v1/health + 边缘 /health + nvidia-smi，结果缓存 3 秒。

前 4 个模型状态取中心 /v1/health 的 flags（llm/asr/emotion/vector），
后 2 个取边缘 /health 是否可达；探测失败不抛错，返回状态并在 detail 写原因。
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Query, Request

from ..auth import CurrentUser
from .common import get_config, get_db, now_ms

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["models"])

FLAG_KEYS = ("llm", "asr", "emotion", "vector", "edge", "db")

DEFAULT_MODELS: List[Dict[str, Any]] = [
    {"code": "llm", "name": "Qwen2.5-7B-Instruct-AWQ", "role": "大模型研判", "location": "center", "port": 8000},
    {"code": "asr", "name": "SenseVoice-Small", "role": "语音转写", "location": "center", "port": 8080},
    {"code": "emotion", "name": "情绪基准线（个人基线偏离）", "role": "声学偏离研判 · 内置 DSP", "location": "center", "port": 8080},
    {"code": "vector", "name": "bge-m3", "role": "黑话向量检索", "location": "center", "port": 8080},
    {"code": "kws", "name": "sherpa-onnx KWS", "role": "关键词唤醒", "location": "edge", "port": 8765},
    {"code": "aed", "name": "PANNs CNN14", "role": "声学事件", "location": "edge", "port": 8765},
]

DEFAULT_ORDER = {item["code"]: index for index, item in enumerate(DEFAULT_MODELS)}

ONLINE_DETAIL = {
    "llm": "vLLM 推理服务",
    "asr": "CPU 推理",
    "emotion": "内置 DSP · 个人基线偏离",
    "vector": "CPU 推理",
    "kws": "边缘盒在线",
    "aed": "边缘盒在线",
}

_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


def _to_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _probe_http(url: str, timeout_s: float) -> Dict[str, Any]:
    """GET 探测：返回 reachable/healthy/status_code/elapsed_ms/payload/error。"""
    started = time.monotonic()
    try:
        response = httpx.get(
            url, timeout=httpx.Timeout(timeout_s), trust_env=False
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        payload: Any = None
        try:
            payload = response.json()
        except Exception:
            payload = None
        if response.status_code != 200:
            return {
                "reachable": True,
                "healthy": False,
                "status_code": response.status_code,
                "elapsed_ms": elapsed_ms,
                "payload": payload,
                "error": "HTTP %d" % response.status_code,
            }
        return {
            "reachable": True,
            "healthy": True,
            "status_code": response.status_code,
            "elapsed_ms": elapsed_ms,
            "payload": payload,
            "error": None,
        }
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        detail = ("%s: %s" % (type(exc).__name__, exc))[:200]
        return {
            "reachable": False,
            "healthy": False,
            "status_code": None,
            "elapsed_ms": elapsed_ms,
            "payload": None,
            "error": detail,
        }


def _inner_payload(payload: Any) -> Dict[str, Any]:
    """兼容 {"ok":true,"data":{...}} 与直接对象两种健康响应。"""
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            return data
        return payload
    return {}


def _center_view(probe: Dict[str, Any]) -> Dict[str, Any]:
    payload = probe.get("payload")
    inner = _inner_payload(payload)
    flags_src = inner.get("flags")
    if not isinstance(flags_src, dict):
        flags_src = inner
    flags = {key: bool(flags_src.get(key)) for key in FLAG_KEYS}
    healthy = bool(probe.get("reachable") and probe.get("healthy"))
    error = probe.get("error")
    if isinstance(payload, dict) and payload.get("ok") is False:
        healthy = False
        error = error or "中心服务返回 ok=false"
    ready = inner.get("ready")
    if ready is not None and not bool(ready):
        healthy = False
    if not probe.get("reachable"):
        flags = {key: False for key in FLAG_KEYS}
    return {
        "healthy": healthy,
        "version": str(inner.get("version")) if inner.get("version") is not None else None,
        "uptime_s": _to_int(inner.get("uptime_s")),
        "flags": flags,
        "error": error,
        "_reachable": bool(probe.get("reachable")),
        "_latency_ms": _to_int(probe.get("elapsed_ms")),
    }


def _edge_view(probe: Dict[str, Any]) -> Dict[str, Any]:
    payload = probe.get("payload")
    inner = _inner_payload(payload)
    healthy = bool(probe.get("reachable") and probe.get("healthy"))
    error = probe.get("error")
    if isinstance(payload, dict) and payload.get("ok") is False:
        healthy = False
        error = error or "边缘盒返回 ok=false"
    if inner.get("ok") is False:
        healthy = False
    ready = inner.get("ready")
    if ready is not None and not bool(ready):
        healthy = False
    return {
        "healthy": healthy,
        "uptime_s": _to_int(inner.get("uptime_s")),
        "error": error,
        "_reachable": bool(probe.get("reachable")),
        "_latency_ms": _to_int(probe.get("elapsed_ms")),
    }


def _probe_gpu(timeout_s: float = 2.0) -> Optional[Dict[str, Any]]:
    """nvidia-smi 查询 GPU；不可用时返回 null（不抛错）。"""
    command = [
        "nvidia-smi",
        "--query-gpu=name,memory.total,memory.used,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout_s
        )
    except Exception as exc:
        logger.debug("nvidia-smi 探测失败: %s", exc)
        return None
    if completed.returncode != 0:
        logger.debug("nvidia-smi 返回码 %s", completed.returncode)
        return None
    for line in str(completed.stdout or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            return {
                "name": parts[0],
                "used_mib": int(float(parts[2])),
                "total_mib": int(float(parts[1])),
                "util": int(float(parts[3])),
            }
        except (TypeError, ValueError):
            continue
    return None


def _load_models(db: Any) -> List[Dict[str, Any]]:
    """模型元数据以 model_service 表为准；表不可用时回退内置默认值。"""
    rows: List[Dict[str, Any]] = []
    try:
        rows = db.fetch_all(
            "SELECT code, name, role, location, port FROM model_service "
            "WHERE enabled = TRUE ORDER BY sort_order, code"
        )
    except Exception as exc:
        logger.warning("读取 model_service 失败（使用内置默认模型表）: %s", exc)
    defaults = {item["code"]: dict(item) for item in DEFAULT_MODELS}
    models: List[Dict[str, Any]] = []
    if rows:
        for row in rows:
            code = str(row.get("code") or "")
            item = dict(defaults.get(code) or {"code": code})
            for key in ("code", "name", "role", "location", "port"):
                if row.get(key) is not None:
                    item[key] = row.get(key)
            models.append(item)
    else:
        models = [dict(item) for item in DEFAULT_MODELS]
    existing = {str(item.get("code")) for item in models}
    for item in DEFAULT_MODELS:
        if item["code"] not in existing:
            models.append(dict(item))
    models.sort(key=lambda item: DEFAULT_ORDER.get(str(item.get("code")), 99))
    return models


def _model_entry(
    item: Dict[str, Any], center: Dict[str, Any], edge: Dict[str, Any]
) -> Dict[str, Any]:
    code = str(item.get("code") or "")
    location = str(item.get("location") or "center")
    if location == "edge":
        latency = edge.get("_latency_ms")
        if not edge.get("_reachable"):
            status = "offline"
            detail = "边缘盒不可达：%s" % (edge.get("error") or "连接失败")
        elif edge.get("healthy"):
            status = "online"
            detail = ONLINE_DETAIL.get(code) or "边缘盒在线"
        else:
            status = "degraded"
            detail = "边缘盒降级：%s" % (edge.get("error") or "健康检查未通过")
    else:
        latency = center.get("_latency_ms")
        if not center.get("_reachable"):
            status = "unknown"
            detail = "中心服务不可达：%s" % (center.get("error") or "连接失败")
        elif bool(center.get("flags", {}).get(code)):
            if center.get("healthy"):
                status = "online"
                detail = ONLINE_DETAIL.get(code) or "服务在线"
            else:
                status = "degraded"
                detail = "中心服务降级：%s" % (center.get("error") or "部分能力未就绪")
        else:
            status = "offline"
            detail = "模型未就绪（flags.%s=false）" % code
    return {
        "code": code,
        "name": item.get("name") or code,
        "role": item.get("role") or "",
        "location": location,
        "port": _to_int(item.get("port")),
        "status": status,
        "detail": detail,
        "latency_ms": latency,
    }


def build_status(config: Any, db: Any) -> Dict[str, Any]:
    """实时探测并组装 /api/models/status 响应体。"""
    center = _center_view(
        _probe_http(config.center_health_url, config.probe_timeout_s)
    )
    edge = _edge_view(_probe_http(config.edge_health_url, config.probe_timeout_s))
    gpu = _probe_gpu(config.probe_timeout_s)
    models = [
        _model_entry(item, center, edge) for item in _load_models(db)
    ]
    return {
        "generated_at": now_ms(),
        "center": {
            "healthy": bool(center.get("healthy")),
            "version": center.get("version"),
            "uptime_s": center.get("uptime_s"),
            "flags": dict(center.get("flags") or {}),
            "error": center.get("error"),
        },
        "edge": {
            "healthy": bool(edge.get("healthy")),
            "uptime_s": edge.get("uptime_s"),
            "error": edge.get("error"),
        },
        "gpu": gpu,
        "models": models,
    }


@router.get("/status")
def models_status(
    request: Request,
    user: CurrentUser,
    force: bool = Query(
        default=False,
        description="force=1 跳过 3 秒探测缓存，强制重新探测中心/边缘/GPU",
    ),
) -> dict:
    """6 个模型的上线状态（默认 3 秒缓存；force=1 时强制重新探测）。"""
    config = get_config(request)
    db = get_db(request)
    key = (config.center_health_url, config.edge_health_url)
    ttl = max(0.5, float(config.model_cache_ttl_s or 3.0))
    if not force:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
            if cached is not None and now - cached[0] < ttl:
                return cached[1]
    result = build_status(config, db)
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), result)
    return result
