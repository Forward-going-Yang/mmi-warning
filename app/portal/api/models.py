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
from urllib.parse import urlparse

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

# 组 -> 卡片集合（F-001 契约 §4）：组状态仅供页面展示，启停结果仍以真实探测为准。
GROUP_DEFS: List[Dict[str, Any]] = [
    {"id": "m7b", "label": "大模型 7B", "cards": ["llm"]},
    {"id": "mcpu", "label": "中心 CPU 三件套", "cards": ["asr", "emotion", "vector"]},
    {"id": "medge", "label": "边缘识别", "cards": ["kws", "aed"]},
]

_STATE_TEXT = {
    "online": "在线",
    "partial": "部分在线",
    "offline": "离线",
    "degraded": "降级",
    "unknown": "未知",
}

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


def _group_state(spec: Dict[str, Any], states: Dict[str, str]) -> str:
    """按组内卡片状态汇总组状态：mcpu 有 partial 态，m7b/medge 只有 online/offline。"""
    cards = [str(code) for code in spec.get("cards") or []]
    card_states = [states.get(code, "unknown") for code in cards]
    online = sum(1 for state in card_states if state == "online")
    if spec.get("id") == "mcpu":
        if cards and online == len(cards):
            return "online"
        if any(state in ("online", "degraded") for state in card_states):
            return "partial"
        return "offline"
    return "online" if cards and online == len(cards) else "offline"


def _group_detail(cards: List[str], states: Dict[str, str], state: str) -> str:
    """生成组 state 的中文说明（全在线时只给总数，否则逐卡列明）。"""
    if state == "online":
        return "全部 %d 张卡片在线" % len(cards)
    return "；".join(
        "%s %s" % (code, _STATE_TEXT.get(states.get(code, "unknown"), "未知"))
        for code in cards
    )


def _build_groups(models: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把逐卡状态聚合成 3 个组（只新增 groups 字段，旧字段与语义不动）。"""
    states = {
        str(item.get("code") or ""): str(item.get("status") or "unknown") for item in models
    }
    groups: List[Dict[str, Any]] = []
    for spec in GROUP_DEFS:
        cards = [str(code) for code in spec.get("cards") or []]
        state = _group_state(spec, states)
        groups.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "cards": cards,
                "state": state,
                "detail": _group_detail(cards, states, state),
            }
        )
    return groups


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


# GPU 探测（任务书 §6.8）：中心机 .156 本机 + 判断机 .142 SSH；失败返回不可达，不抛错。
GPU_QUERY_FIELDS = (
    "name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw"
)
GPU_CACHE_TTL_S = 3.0
_GPU_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_GPU_CACHE_LOCK = threading.Lock()


def _to_float(value: Any) -> Optional[float]:
    """安全转 float（功耗等可能为 [N/A]）；失败返回 None。"""
    if value is None:
        return None
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _parse_nvidia_smi(text: str) -> Optional[Dict[str, Any]]:
    """解析 nvidia-smi CSV（name,total,used,util,temp,power），取第一张卡。"""
    for line in str(text or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 6:
            continue
        total = _to_int(parts[1])
        used = _to_int(parts[2])
        if total is None or used is None:
            continue
        temperature = _to_float(parts[4])
        return {
            "name": parts[0],
            "total_mib": total,
            "used_mib": used,
            "util": _to_int(parts[3]),
            "temp_c": int(round(temperature)) if temperature is not None else None,
            "power_w": _to_float(parts[5]),
        }
    return None


def _probe_gpu_local(timeout_s: float) -> Dict[str, Any]:
    """中心机 .156 本机 nvidia-smi；失败返回 reachable=False + error。"""
    command = [
        "nvidia-smi",
        "--query-gpu=" + GPU_QUERY_FIELDS,
        "--format=csv,noheader,nounits",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_s)),
        )
    except Exception as exc:
        logger.debug("本机 nvidia-smi 探测失败: %s", exc)
        return {"reachable": False, "error": ("%s: %s" % (type(exc).__name__, exc))[:200]}
    if completed.returncode != 0:
        detail = (str(completed.stderr or "").strip() or "返回码 %s" % completed.returncode)[:200]
        return {"reachable": False, "error": "nvidia-smi 失败：" + detail}
    parsed = _parse_nvidia_smi(str(completed.stdout or ""))
    if parsed is None:
        return {"reachable": False, "error": "nvidia-smi 无输出"}
    return {"reachable": True, "error": None, **parsed}


def _probe_gpu_remote(config: Any, timeout_s: float) -> Dict[str, Any]:
    """判断机 .142：复用 portal 的 wscf -> xb 免密 SSH（与 model_control 同一条通道）。"""
    target = str(getattr(config, "model_ctl_xb_target", "") or "xb@192.168.1.142")
    remote_command = "nvidia-smi --query-gpu=%s --format=csv,noheader,nounits" % GPU_QUERY_FIELDS
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=3",
        target,
        remote_command,
    ]
    timeout = max(5.0, float(timeout_s) + 3.0)
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:
        logger.debug("判断机 GPU 探测失败: %s", exc)
        return {"reachable": False, "error": ("%s: %s" % (type(exc).__name__, exc))[:200]}
    if completed.returncode != 0:
        detail = (str(completed.stderr or "").strip() or "返回码 %s" % completed.returncode)[:200]
        return {"reachable": False, "error": "SSH/nvidia-smi 失败：" + detail}
    parsed = _parse_nvidia_smi(str(completed.stdout or ""))
    if parsed is None:
        return {"reachable": False, "error": "判断机 nvidia-smi 无输出"}
    return {"reachable": True, "error": None, **parsed}


def build_gpu_cards(config: Any) -> List[Dict[str, Any]]:
    """返回两张 GPU 卡数据（中心机本机 / 判断机 SSH），3 秒缓存。"""
    target = str(getattr(config, "model_ctl_xb_target", "") or "xb@192.168.1.142")
    now = time.monotonic()
    with _GPU_CACHE_LOCK:
        cached = _GPU_CACHE.get(target)
        if cached is not None and now - cached[0] < GPU_CACHE_TTL_S:
            return [dict(item) for item in cached[1]]
    timeout_s = float(getattr(config, "probe_timeout_s", 2.0) or 2.0)
    cards = [
        {"id": "center", "label": "中心机 .156", "host": "local", **_probe_gpu_local(timeout_s)},
        {"id": "judge", "label": "判断机 .142", "host": target, **_probe_gpu_remote(config, timeout_s)},
    ]
    with _GPU_CACHE_LOCK:
        _GPU_CACHE[target] = (time.monotonic(), cards)
    return [dict(item) for item in cards]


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


def _probe_llm_vllm(config: Any) -> Dict[str, Any]:
    """直接探测中心 vLLM（:8000），用于中心 API 未就绪时也能反映 7B 是否已起。"""
    try:
        parsed = urlparse(str(config.center_health_url or ""))
    except Exception:
        return {"reachable": False, "error": "center_health_url 解析失败"}
    if not parsed.hostname:
        return {"reachable": False, "error": "center host 为空"}
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    url = "http://%s:8000/v1/models" % host
    probe = _probe_http(url, config.probe_timeout_s)
    return {
        "reachable": bool(probe.get("reachable")),
        "error": probe.get("error"),
        "latency_ms": _to_int(probe.get("elapsed_ms")),
        "url": url,
        "body": probe.get("body"),
    }


def _model_entry(
    item: Dict[str, Any], center: Dict[str, Any], edge: Dict[str, Any],
    llm_probe: Optional[Dict[str, Any]] = None,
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
        if code == "llm" and llm_probe and llm_probe.get("reachable"):
            # 7B 直接探 vLLM：中心 API 还没起时也能显示“已上线”
            status = "online"
            detail = "vLLM 在线（中心 API 未就绪时也可识别）"
            latency = llm_probe.get("latency_ms") or latency
        elif not center.get("_reachable"):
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
    gpu_cards = build_gpu_cards(config)
    center_gpu = gpu_cards[0] if gpu_cards else {}
    # 旧字段 gpu 保留给既有调用方（只反映中心机本机）；新前端用 gpus 双卡。
    gpu: Optional[Dict[str, Any]] = None
    if center_gpu.get("reachable"):
        gpu = {
            "name": center_gpu.get("name"),
            "used_mib": center_gpu.get("used_mib"),
            "total_mib": center_gpu.get("total_mib"),
            "util": center_gpu.get("util"),
        }
    llm_probe = _probe_llm_vllm(config)
    models = [
        _model_entry(item, center, edge, llm_probe) for item in _load_models(db)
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
        "gpus": gpu_cards,
        "models": models,
        "groups": _build_groups(models),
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
