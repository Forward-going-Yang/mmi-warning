"""大屏「板子录音」开关（8502 免登录）。

背景（2026-12-20）：
- 8501 设备页已有「板子录音」按钮（POST /api/recording scope=board，root/leader）；
- 8502 大屏需要一个按钮，只停「当前选中监室/犯人」的板子录音，绝不能控制边缘采集
  （边缘 /admin/pause|resume 仍是全局层，只留在 8501 / recording_ctl）；
- 大屏、后台、所有页面秒级同步：大屏本接口 1s 轮询、后台 GET /api/recording 1s 轮询，
  都直接读板子固件 /recording 的真实状态（不缓存、不伪造），所以任一页面切换后，
  其它页面下一轮就能看到真实状态。

接口（公开，与 /api/screen/* 同权限；内部复用 recording._board_results 同一套板子控制）：
- GET  /api/screen/recording?cell_id=&inmate_id=&device_id=
- POST /api/screen/recording {"enabled": bool, "cell_id"?, "inmate_id"?, "device_id"?}
  - 选中犯人：只控制绑定该犯人的那台设备（inmate_id 优先，忽略同时传入的 cell_id）；
  - 选中监室：只控制该监室的板子（device.cell_id；旧数据 cell_id 为空时按绑定犯人监室兜底）；
  - device_id：单台设备，现场联调；
  - POST 必须带范围（cell_id / inmate_id / device_id 至少一个），免登录接口禁止全局关板子。

返回结构（失败不抛 500，逐台 error）：
    {"ok": bool, "available": bool, "state": "on"|"off"|"mixed"|"none"|"unknown",
     "enabled": bool|null, "scope": {"cell_id","inmate_id","device_id"},
     "targets": int, "boards": [{device_id,device_sn,node_id,ip,ok,recording,error}],
     "error": str|null, "updated_at": ms}
聚合口径（前端据此决定能否回填开关，失败不得假切换）：
- 全部目标 ok：on（全部在录）/ off（全部已关）/ mixed（部分在录）；available=true；
- 任一目标失败 / 无匹配设备：state=unknown 或 none、available=false、error 可读；
- 无范围（仅 GET）：返回空结果 + error=请选择监室/犯人，不探测设备、不控制任何板子。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel

from ..errors import PortalError
from . import common, recording

router = APIRouter(prefix="/screen/recording", tags=["screen"])

#: 状态文案：前端直接展示，避免前端猜语义
STATE_ON = "on"
STATE_OFF = "off"
STATE_MIXED = "mixed"
STATE_NONE = "none"
STATE_UNKNOWN = "unknown"

NO_SCOPE_ERROR = "请选择监室/犯人"
NO_DEVICE_ERROR = "当前范围未绑定板子设备"


class ScreenRecordingPayload(BaseModel):
    """POST /api/screen/recording 请求体。"""

    enabled: bool
    cell_id: Optional[str] = None
    inmate_id: Optional[str] = None
    device_id: Optional[str] = None


def _clean(value: Optional[str]) -> Optional[str]:
    """归一外部参数：去空白，空串按未传处理。"""
    text = str(value or "").strip()
    return text or None


def _scope(
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
    device_id: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """归一控制范围；选中犯人时忽略 cell_id（犯人 1:1 绑定床位设备，避免旧数据漏匹配）。"""
    cell = _clean(cell_id)
    inmate = _clean(inmate_id)
    device = _clean(device_id)
    if inmate:
        cell = None
    return {"cell_id": cell, "inmate_id": inmate, "device_id": device}


def _has_scope(scope: Dict[str, Optional[str]]) -> bool:
    return bool(scope["cell_id"] or scope["inmate_id"] or scope["device_id"])


def _scope_target(scope: Dict[str, Optional[str]]) -> str:
    """审计 target：cell:C-03 / inmate:P-001 / device:DV-008。"""
    for key, prefix in (("inmate_id", "inmate"), ("cell_id", "cell"), ("device_id", "device")):
        value = scope.get(key)
        if value:
            return "%s:%s" % (prefix, value)
    return "none"


def _board_error(board: Dict[str, Any]) -> str:
    name = board.get("device_sn") or board.get("device_id") or board.get("ip") or "板子"
    return "%s：%s" % (name, board.get("error") or "不可用")


def _aggregate(
    boards: List[Dict[str, Any]],
    scope: Dict[str, Optional[str]],
    requested: Optional[bool] = None,
) -> Dict[str, Any]:
    """把逐台板子结果聚合成大屏按钮可用的状态（不可用时不编造 on/off）。"""
    available = False
    state = STATE_UNKNOWN
    enabled: Optional[bool] = None
    error: Optional[str] = None
    if not _has_scope(scope):
        state = STATE_NONE
        error = NO_SCOPE_ERROR
    elif not boards:
        state = STATE_NONE
        error = NO_DEVICE_ERROR
    else:
        failed = [item for item in boards if not item.get("ok")]
        if failed:
            # 只要有一台没读到/没切动，就不回填聚合开关：前端显示错误、保持不可用
            state = STATE_UNKNOWN
            error = "；".join(_board_error(item) for item in failed)
        else:
            available = True
            on_count = sum(1 for item in boards if item.get("recording") is True)
            if on_count == len(boards):
                state, enabled = STATE_ON, True
            elif on_count == 0:
                state, enabled = STATE_OFF, False
            else:
                state, enabled = STATE_MIXED, None
    result: Dict[str, Any] = {
        "ok": available,
        "available": available,
        "state": state,
        "enabled": enabled,
        "scope": scope,
        "targets": len(boards),
        "boards": boards,
        "error": error,
        "updated_at": int(time.time() * 1000),
    }
    if requested is not None:
        result["requested"] = requested
    return result


@router.get("")
def get_screen_recording(
    request: Request,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """读当前选中范围的板子录音真实状态（只读，不控制边缘）。"""
    scope = _scope(cell_id, inmate_id, device_id)
    if not _has_scope(scope):
        return _aggregate([], scope)
    boards = recording._board_results(
        request,
        None,
        device_id=scope["device_id"],
        cell_id=scope["cell_id"],
        inmate_id=scope["inmate_id"],
    )
    return _aggregate(boards, scope)


@router.post("")
def set_screen_recording(
    body: ScreenRecordingPayload,
    request: Request,
) -> Dict[str, Any]:
    """只切当前选中范围的板子录音；失败逐台返回 error，不伪造成功。"""
    scope = _scope(body.cell_id, body.inmate_id, body.device_id)
    if not _has_scope(scope):
        raise PortalError(
            "E_INVALID",
            "必须指定 cell_id / inmate_id / device_id（大屏不允许全局控制板子）",
            400,
        )
    enabled = bool(body.enabled)
    boards = recording._board_results(
        request,
        enabled,
        device_id=scope["device_id"],
        cell_id=scope["cell_id"],
        inmate_id=scope["inmate_id"],
    )
    result = _aggregate(boards, scope, requested=enabled)
    # 审计：大屏免登录，但谁在什么时候停了哪个范围的板子必须留痕
    try:
        common.audit(
            common.get_db(request),
            "screen",
            "screen.recording.set",
            _scope_target(scope),
            {
                "enabled": enabled,
                "scope": scope,
                "available": result["available"],
                "state": result["state"],
                "targets": result["targets"],
                "boards": [
                    {
                        "device_id": item.get("device_id"),
                        "ok": item.get("ok"),
                        "recording": item.get("recording"),
                        "error": item.get("error"),
                    }
                    for item in boards
                ],
            },
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响开关结果
        pass
    return result
