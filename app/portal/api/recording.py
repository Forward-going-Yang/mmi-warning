"""录音开关接口：统一控制「边缘节点收集」与「板子录音」。

为什么需要：
- 现场演示/检修时，需要一键暂停音频采集（避免把调试对话写进大屏/线索）；
- 恢复时同样一键，不用登录两台机器改配置或重启服务。

两个层级（可单控，也可一起）：
1. **edge**：边缘 ingest 的全局采集开关（/admin/pause|resume 的语义封装），
   关闭后节点仍在上传，但边缘丢弃、不识别、不上报。
2. **board**：节点板子自身的录音开关（固件 /recording?enabled=0|1），
   关闭后板子只读 I2S 不上传，最彻底、也最省电/省流量。

接口（仅 root / leader）：
- GET  /api/recording                 查当前状态（边缘 + 所有在线设备板子）
- POST /api/recording                 控制，body：
    {"enabled": true|false, "scope": "edge"|"board"|"all", "device_id": "DV-008"(可选)}
  - scope=edge：只切边缘收集
  - scope=board：只切板子录音（默认全部设备；传 device_id 只切一台）
  - scope=all：两者一起切

返回统一结构：
    {"ok": bool, "enabled": bool, "scope": str,
     "edge": {"ok": bool, "recording": bool|null, "error": str|null},
     "boards": [{"device_id","node_id","ip","ok","recording","error"}]}
失败不抛 500：逐目标返回 error，便于现场判断是哪一层没通。
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/recording", tags=["recording"])

#: 探测/控制超时（秒）：板子在弱网时也别把门户请求挂住
TIMEOUT_S = 3.0
#: 并发探测/控制板子的线程数：10 台逐台 3s 超时会把 1s 轮询拖死，改成并发后最坏约 3s
BOARD_WORKERS = 16
#: 板子录音开关路径（固件实现）
BOARD_PATH = "/recording"
#: 边缘录音开关路径（ingest_server 实现）
EDGE_PATH = "/admin/recording"


class RecordingPayload(BaseModel):
    """POST /api/recording 请求体。"""

    enabled: bool
    scope: str = "all"
    device_id: Optional[str] = None


def _edge_base(request: Request) -> str:
    """边缘 API 基址（portal.env 的 WSCF_EDGE_API）。"""
    return str(common.get_config(request).edge_api or "").rstrip("/")


def _board_base(device: Dict[str, Any]) -> str:
    """板子基址：优先 WSCF_RECORD_API（现场单板调试），否则按设备 IP 拼。"""
    override = str(os.environ.get("WSCF_RECORD_API") or "").strip().rstrip("/")
    if override:
        return override
    ip = str(device.get("ip_address") or "").strip()
    return ("http://" + ip) if ip else ""


def _call(method: str, url: str, enabled: Optional[bool] = None) -> Dict[str, Any]:
    """调用边缘/板子开关；返回 {ok, recording, error}，不抛异常。"""
    if not url:
        return {"ok": False, "recording": None, "error": "地址未配置"}
    params = None if enabled is None else {"enabled": "1" if enabled else "0"}
    try:
        response = httpx.request(
            method,
            url,
            params=params,
            timeout=httpx.Timeout(TIMEOUT_S, connect=TIMEOUT_S),
            trust_env=False,
        )
    except httpx.TimeoutException:
        return {"ok": False, "recording": None, "error": "超时（%.0fs）" % TIMEOUT_S}
    except httpx.HTTPError as exc:
        return {"ok": False, "recording": None, "error": "不可达：%s" % exc}
    if response.status_code == 404:
        # 板子可达但没这个路由：旧固件（未实现 /recording），需要重新刷机
        return {
            "ok": False,
            "recording": None,
            "error": "固件未升级（缺少 /recording），需刷入新固件",
        }
    if response.status_code != 200:
        return {
            "ok": False,
            "recording": None,
            "error": "HTTP %d" % response.status_code,
        }
    try:
        payload = response.json()
    except ValueError:
        return {"ok": False, "recording": None, "error": "返回非 JSON"}
    data = payload.get("data") if isinstance(payload, dict) else None
    source = data if isinstance(data, dict) else payload
    recording = None
    if isinstance(source, dict):
        if "recording" in source:
            recording = bool(source.get("recording"))
        elif "paused" in source:
            recording = not bool(source.get("paused"))
    if recording is None:
        return {"ok": False, "recording": None, "error": "返回缺少 recording 字段"}
    return {"ok": True, "recording": recording, "error": None}


def _devices(
    request: Request,
    device_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """取需要控制的设备（未软删、有 IP），可按设备/监室/犯人过滤。

    8502 大屏只控制「当前选中监室/犯人」的板子，因此设备查询必须能按范围收窄：
    - cell_id：设备物理归属监室；旧数据 device.cell_id 为空时，按「绑定犯人所在监室」
      兜底（设备绑定/换监时会同步 cell_id，这里只补历史数据，避免漏停同一监室的板子）；
    - inmate_id：设备 1:1 绑定的犯人（床位级设备）；
    - device_id：单台设备（现场联调）。
    多个条件同时给出时按 AND 处理（调用方一般只传其中一层）。
    """
    db = common.get_db(request)
    sql = (
        "SELECT device_id, node_id, ip_address, device_sn FROM device"
        " WHERE deleted_at IS NULL AND ip_address IS NOT NULL"
    )
    params: List[Any] = []
    if device_id:
        sql += " AND device_id = %s"
        params.append(device_id)
    if cell_id:
        sql += (
            " AND (cell_id = %s OR inmate_id IN ("
            "SELECT inmate_id FROM inmate WHERE cell_id = %s AND deleted_at IS NULL))"
        )
        params.extend([cell_id, cell_id])
    if inmate_id:
        sql += " AND inmate_id = %s"
        params.append(inmate_id)
    try:
        return [dict(row) for row in db.fetch_all(sql + " ORDER BY device_id", params)]
    except Exception as exc:  # noqa: BLE001 - 查询失败按空列表返回
        raise PortalError("E_DB_UNAVAILABLE", "设备列表读取失败：%s" % exc, 503) from exc


def _edge_result(request: Request, enabled: Optional[bool]) -> Dict[str, Any]:
    base = _edge_base(request)
    if not base:
        return {"ok": False, "recording": None, "error": "未配置 WSCF_EDGE_API"}
    # 查询用 GET，控制用 POST（两种方式边缘都支持）
    method = "GET" if enabled is None else "POST"
    return _call(method, base + EDGE_PATH, enabled)


def _probe_board(device: Dict[str, Any], enabled: Optional[bool]) -> Dict[str, Any]:
    """探测/切换单台板子；异常已在 _call 内归一成 error，不向外抛。"""
    base = _board_base(device)
    outcome = _call("GET", base + BOARD_PATH, enabled)
    return {
        "device_id": device.get("device_id"),
        "device_sn": device.get("device_sn"),
        "node_id": device.get("node_id"),
        "ip": device.get("ip_address"),
        "ok": outcome["ok"],
        "recording": outcome["recording"],
        "error": outcome["error"],
    }


def _board_results(
    request: Request,
    enabled: Optional[bool],
    device_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """并发探测/切换范围内的板子，返回逐台结果（顺序按 device_id）。

    返回值语义不变：{device_id,device_sn,node_id,ip,ok,recording,error}。
    某台失败不影响其它台；全部失败也只是逐台 error，由调用方决定聚合。
    """
    devices = _devices(request, device_id, cell_id, inmate_id)
    if not devices:
        return []
    workers = min(BOARD_WORKERS, len(devices))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda item: _probe_board(item, enabled), devices))


@router.get("")
def get_recording_state(
    request: Request,
    user: CurrentUser,
) -> dict:
    """查询边缘收集与各板子录音的当前开关状态。"""
    edge = _edge_result(request, None)
    boards = _board_results(request, None)
    return {
        "ok": bool(edge.get("ok")) or any(item["ok"] for item in boards),
        "enabled": edge.get("recording"),
        "scope": "state",
        "edge": edge,
        "boards": boards,
    }


@router.post("")
def set_recording_state(
    body: RecordingPayload,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """一键开启/关闭录音：scope=edge|board|all，board 可只切单台设备。"""
    scope = str(body.scope or "all").strip().lower()
    if scope not in ("edge", "board", "all"):
        raise PortalError("E_INVALID", "scope 只能是 edge / board / all", 400)
    enabled = bool(body.enabled)
    edge: Optional[Dict[str, Any]] = None
    boards: List[Dict[str, Any]] = []
    if scope in ("edge", "all"):
        edge = _edge_result(request, enabled)
    if scope in ("board", "all"):
        boards = _board_results(request, enabled, body.device_id)

    # 审计：谁在什么时候把哪一层关/开了
    try:
        db = common.get_db(request)
        common.audit(
            db,
            user.get("sub"),
            "recording.set",
            body.device_id or scope,
            {"enabled": enabled, "scope": scope, "edge": edge, "boards": len(boards)},
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响开关结果
        pass

    edge_ok = bool(edge and edge.get("ok"))
    boards_ok = bool(boards) and all(item.get("ok") for item in boards)
    ok = (edge_ok if scope == "edge" else boards_ok if scope == "board" else edge_ok and boards_ok)
    return {
        "ok": ok,
        "enabled": enabled,
        "scope": scope,
        "edge": edge,
        "boards": boards,
    }
