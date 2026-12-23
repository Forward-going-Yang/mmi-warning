"""8501 服务状态/启停 API（接口合同 §5、任务书 §3.5）。

端点（由 app/portal/main.py 统一挂到 /api 前缀下）：

- GET  /services                     -> 200 服务状态列表（8 服务，字段严格合同 §5）
- POST /services/{service_id}/start  -> 202 {'job_id': str}
- POST /services/{service_id}/stop   -> 202 {'job_id': str}
- GET  /services/jobs/{job_id}       -> 200 job 快照；未知 404
- POST /services/preset              -> 200 {'preset', 'on', 'off', 'file'}
- GET  /services/consistency         -> 200 {'expected': [...], 'actual': [...]}

设计要点：
- 只依赖 fastapi/pydantic 与 app.service_registry；不 import ..common，避免经 common 拉入
  psycopg 等 DB 依赖；
- 启停只发起后台 job（service_registry.run_action），接口本身不等待 job 结束；
- RegistryError 统一转成 PortalError：注册表/期望文件故障 500，服务/job/preset 类错误
  按接口约定映射 400/404/409。
"""

from __future__ import annotations

from typing import Any, Dict, List, NoReturn, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from app import model_cards
from app import service_registry as registry

from ..auth import CurrentUser
from ..errors import PortalError

__all__ = ["PROBE_TIMEOUT_S", "PresetPayload", "router"]

router = APIRouter(prefix="/services", tags=["services"])

# 状态探测 HTTP /health 超时（秒）；模块常量，测试可 monkeypatch。
PROBE_TIMEOUT_S: float = 2.0

# RegistryError.code -> HTTP 状态码；未列出的注册表/期望文件故障统一 500。
_ERROR_STATUS: Dict[str, int] = {
    "E_SERVICE_UNKNOWN": 404,
    "E_JOB_UNKNOWN": 404,
    "E_SERVICE_ALWAYS_ON": 409,
    "E_SERVICE_NOT_CONTROLLABLE": 409,
    "E_PRESET_UNKNOWN": 400,
    "E_PRESET_SERVICES_REQUIRED": 400,
}


class PresetPayload(BaseModel):
    """预设应用请求体：preset 必填；preset=custom 时必须给 services。"""

    preset: str
    services: Optional[List[str]] = None


def _raise_portal_error(exc: "registry.RegistryError") -> NoReturn:
    """把 service_registry.RegistryError 转成带 HTTP 状态码的 PortalError。"""
    raise PortalError(exc.code, exc.message, _ERROR_STATUS.get(exc.code, 500))


def _start_job(action: str, service_id: str) -> Dict[str, str]:
    """同步校验服务可控后发起启停 job，立即返回 {'job_id': str}（不等待 job 结束）。"""
    try:
        registry.get_registry().require_controllable(service_id)
        job = registry.run_action(action, [service_id])
    except registry.RegistryError as exc:
        _raise_portal_error(exc)
    return {"job_id": job.job_id}


# ---------- 路由（静态路径放在动态路径之前） ----------


@router.get("")
def list_services() -> List[Dict[str, Any]]:
    """GET /api/services：返回 8 个服务状态；字段严格等于合同 §5（id/state/host/port/
    healthy/backend/requires/always_on）。"""
    try:
        return registry.collect_status(timeout=PROBE_TIMEOUT_S)
    except registry.RegistryError as exc:
        _raise_portal_error(exc)


@router.get("/models")
def list_models() -> List[Dict[str, Any]]:
    """GET /api/services/models：模型卡片子行（7B 主判 / 4B 复核），真实探测 /v1/models。

    不是独立服务：语义服务一个开关，4B 随语义常开；本接口只上报每行在线状态，
    探测失败返回 healthy=false，不伪造在线。
    """
    return model_cards.collect_models()


@router.post("/preset")
def apply_preset(payload: PresetPayload, user: CurrentUser) -> Dict[str, Any]:
    """POST /api/services/preset：只写期望状态文件，绝不启停服务。"""
    try:
        return registry.apply_preset(payload.preset, payload.services)
    except registry.RegistryError as exc:
        _raise_portal_error(exc)


@router.get("/consistency")
def get_consistency() -> Dict[str, Any]:
    """GET /api/services/consistency：期望开启 vs 实际 running 的服务 id 列表。"""
    try:
        return registry.consistency()
    except registry.RegistryError as exc:
        _raise_portal_error(exc)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, user: CurrentUser) -> Dict[str, Any]:
    """GET /api/services/jobs/{job_id}：job 快照；未知或已淘汰返回 404 E_JOB_UNKNOWN。"""
    job = registry.get_job(str(job_id or "").strip())
    if job is None:
        raise PortalError("E_JOB_UNKNOWN", "任务不存在或已过期：%s" % job_id, 404)
    return job


@router.post("/{service_id}/start", status_code=202)
def start_service(service_id: str, user: CurrentUser) -> Dict[str, str]:
    """启动单个服务：202 立即返回 job_id；未知服务 404，不可控服务 409。"""
    return _start_job("start", service_id)


@router.post("/{service_id}/stop", status_code=202)
def stop_service(service_id: str, user: CurrentUser) -> Dict[str, str]:
    """停止单个服务：202 立即返回 job_id；always_on 409，未知服务 404。"""
    return _start_job("stop", service_id)
