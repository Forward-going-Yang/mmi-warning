"""大屏语音采集开关代理（8502 免登录）。

- GET  /api/screen/capture -> 边缘 ingest 当前采集状态；
- POST /api/screen/capture {enabled: bool} -> /admin/resume | /admin/pause。

只代理边缘（edge）采集，不控制板子固件；失败返回 available=false，不抛 500。
"""
from __future__ import annotations

from typing import Any, Dict

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel

from . import common

router = APIRouter(prefix="/screen/capture", tags=["screen"])

TIMEOUT_S = 3.0


class CapturePayload(BaseModel):
    enabled: bool


def _edge_base(request: Request) -> str:
    return str(common.get_config(request).edge_api or "").rstrip("/")


def _state(request: Request) -> Dict[str, Any]:
    base = _edge_base(request)
    if not base:
        return {"enabled": None, "paused": None, "available": False, "error": "边缘 API 未配置"}
    try:
        response = httpx.get(
            base + "/admin/state",
            timeout=httpx.Timeout(TIMEOUT_S, connect=TIMEOUT_S),
            trust_env=False,
        )
        payload = response.json() if response.status_code == 200 else {}
    except Exception as exc:  # noqa: BLE001
        return {"enabled": None, "paused": None, "available": False, "error": str(exc)[:160]}
    data = payload.get("data") if isinstance(payload, dict) else None
    source = data if isinstance(data, dict) else payload
    if not isinstance(source, dict) or "paused" not in source:
        return {"enabled": None, "paused": None, "available": False, "error": "边缘状态缺少 paused 字段"}
    paused = bool(source.get("paused"))
    return {"enabled": not paused, "paused": paused, "available": True, "error": None}


@router.get("")
def get_capture(request: Request) -> Dict[str, Any]:
    return _state(request)


@router.post("")
def set_capture(request: Request, body: CapturePayload) -> Dict[str, Any]:
    base = _edge_base(request)
    if not base:
        return {"enabled": body.enabled, "paused": not body.enabled, "available": False, "error": "边缘 API 未配置"}
    path = "/admin/resume" if body.enabled else "/admin/pause"
    try:
        response = httpx.post(
            base + path,
            timeout=httpx.Timeout(TIMEOUT_S, connect=TIMEOUT_S),
            trust_env=False,
        )
        if response.status_code != 200:
            return {"enabled": body.enabled, "paused": not body.enabled, "available": False, "error": "HTTP %d" % response.status_code}
    except Exception as exc:  # noqa: BLE001
        return {"enabled": body.enabled, "paused": not body.enabled, "available": False, "error": str(exc)[:160]}
    return _state(request)

