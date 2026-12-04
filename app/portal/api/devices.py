"""设备管理接口：列表 / 新增 / 编辑 / 软删 / 绑定（仅 root、leader）。

v2 设备统一为拾音终端（type='microphone'）：ip_address 必填且唯一（软删的不算），
node_id 自动 = ip_address；设备↔犯人严格 1:1；删除为软删（deleted_at + status='retired'），
消息历史保留。设备既按 node_id 也按 IP 参与现场节点匹配（见 ingest._load_devices）。
契约见 docs/portal-api.md §6 / §11.4。
"""

from __future__ import annotations

import re
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/devices", tags=["devices"])


class DevicePayload(BaseModel):
    """POST/PUT /api/devices 请求体（PUT 为全量更新）。"""

    device_sn: str
    name: Optional[str] = None
    ip_address: str
    #: 现场节点标识（固件上报的 node_id，如 cell-07-bed-01）；留空则默认等于 IP。
    node_id: Optional[str] = None
    area_id: Optional[str] = None
    inmate_id: Optional[str] = None
    location: Optional[str] = None
    model: Optional[str] = None

    @field_validator("device_sn")
    @classmethod
    def _sn_not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("不能为空")
        return text


class BindIn(BaseModel):
    """inmate_id 传 null 表示解绑。"""

    inmate_id: Optional[str] = None


NODE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")


def _normalize_node_id(value: Any, fallback: str) -> str:
    """校验现场节点标识；留空回退到 fallback（默认 IP）。

    现场固件上报的 node_id 常常不是 IP（如 cell-07-bed-01），必须允许手填，
    否则音频按 node_id 匹配不到设备，消息会挂在空 device_id 上。
    """
    text = common.clean_text(value)
    if not text:
        return fallback
    if not NODE_ID_PATTERN.match(text):
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "节点标识 node_id 只能包含字母、数字、点、下划线、冒号、横线（≤64 字符）",
            400,
        )
    return text


def _resolve_area_id(db: Any, value: Any) -> Optional[str]:
    """校验 area_id 存在且未删除；空 -> None。"""
    area_id = common.clean_text(value)
    if not area_id:
        return None
    row = db.fetch_one(
        "SELECT area_id FROM prison_area WHERE area_id = %s AND deleted_at IS NULL",
        (area_id,),
    )
    if row is None:
        raise PortalError(
            "E_INVALID_PAYLOAD", "监区不存在或已删除：%s" % area_id, 400
        )
    return area_id


def _load_inmate(db: Any, inmate_id: str) -> Dict[str, Any]:
    """按 ID 取未删除犯人；不存在 404 E_NOT_FOUND。"""
    row = db.fetch_one(
        "SELECT inmate_id, name, area_id FROM inmate "
        "WHERE inmate_id = %s AND deleted_at IS NULL",
        (str(inmate_id),),
    )
    if row is None:
        raise PortalError("E_NOT_FOUND", "犯人不存在或已删除", 404)
    return row


def _inmate_device(db: Any, inmate_id: str, exclude_device_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """目标犯人当前绑定的未删除设备（排除自身）。"""
    sql = "SELECT device_id FROM device WHERE inmate_id = %s AND deleted_at IS NULL"
    params: list = [str(inmate_id)]
    if exclude_device_id:
        sql += " AND device_id <> %s"
        params.append(str(exclude_device_id))
    return db.fetch_one(sql + " LIMIT 1", params)


def _check_unique(db: Any, device_sn: str, ip_address: str, exclude_id: Optional[str] = None) -> None:
    """设备编号 / IP 唯一（软删的不算）。"""
    clauses = []
    params: list = []
    if exclude_id:
        clauses.append("device_id <> %s")
        params.append(str(exclude_id))
    base = "SELECT device_id, device_sn, ip_address FROM device WHERE deleted_at IS NULL"
    extra = (" AND " + " AND ".join(clauses)) if clauses else ""
    row = db.fetch_one(
        base + " AND device_sn = %s" + extra,
        [device_sn] + params,
    )
    if row is not None:
        raise PortalError("E_DUPLICATE", "设备编号已存在", 409)
    row = db.fetch_one(
        base + " AND lower(ip_address) = lower(%s)" + extra,
        [ip_address] + params,
    )
    if row is not None:
        raise PortalError("E_DUPLICATE", "IP 地址已被占用", 409)


def _audit_detail(
    body: DevicePayload,
    ip_address: str,
    node_id: Optional[str],
    area_id: Optional[str],
    inmate_id: Optional[str],
) -> Dict[str, Any]:
    return {
        "device_sn": body.device_sn,
        "name": common.clean_text(body.name),
        "ip_address": ip_address,
        "node_id": node_id,
        "area_id": area_id,
        "inmate_id": inmate_id,
        "location": common.clean_text(body.location),
        "model": common.clean_text(body.model),
    }


@router.get("")
def list_devices(
    request: Request,
    user: CurrentUser,
    q: Optional[str] = Query(default=None, description="按 SN/名称/节点/IP/位置模糊搜索"),
    inmate_id: Optional[str] = Query(default=None, description="按绑定犯人过滤"),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
) -> dict:
    items = common.list_devices(
        common.get_db(request), q=q, inmate_id=inmate_id, area_id=area_id
    )
    return {"items": items, "total": len(items)}


@router.post("")
def create_device(
    request: Request,
    body: DevicePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增拾音终端：IPv4 校验、SN/IP 唯一、node_id 自动=IP、可选 1:1 绑定。"""
    db = common.get_db(request)
    ip_address = common.normalize_ipv4(body.ip_address)
    node_id = _normalize_node_id(body.node_id, ip_address)
    _check_unique(db, body.device_sn, ip_address)
    inmate_id = common.clean_text(body.inmate_id)
    inmate_row: Optional[Dict[str, Any]] = None
    if inmate_id:
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
    area_id = _resolve_area_id(db, body.area_id)
    if not area_id and inmate_row is not None:
        area_id = inmate_row.get("area_id")
    device_id = common.insert_with_id(
        db,
        "device",
        "device_id",
        "DV",
        3,
        lambda new_id: (
            "INSERT INTO device (device_id, device_sn, name, type, model, "
            "node_id, ip_address, area_id, inmate_id, location, status) "
            "VALUES (%s, %s, %s, 'microphone', %s, %s, %s, %s, %s, %s, 'offline')",
            (
                new_id,
                body.device_sn,
                common.clean_text(body.name),
                common.clean_text(body.model),
                node_id,
                ip_address,
                area_id,
                inmate_id,
                common.clean_text(body.location),
            ),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "device.create",
        device_id,
        _audit_detail(body, ip_address, node_id, area_id, inmate_id),
    )
    return common.get_device(db, device_id) or {}


@router.put("/{device_id}/bind")
def bind_device(
    device_id: str,
    request: Request,
    body: BindIn,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """绑定/解绑犯人；严格 1:1：目标犯人已有设备或设备已绑他人 -> 409。"""
    db = common.get_db(request)
    current = common.get_device(db, device_id)
    if current is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    inmate_id = common.clean_text(body.inmate_id)
    if inmate_id:
        if current.get("inmate_id") and str(current.get("inmate_id")) != inmate_id:
            raise PortalError(
                "E_BINDING_CONFLICT",
                "设备已绑定其他犯人，请先解绑",
                409,
            )
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id, exclude_device_id=str(device_id)) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
        common.execute_checked(
            db,
            "UPDATE device SET inmate_id = %s, area_id = %s "
            "WHERE device_id = %s AND deleted_at IS NULL",
            (inmate_id, inmate_row.get("area_id"), str(device_id)),
        )
    else:
        common.execute_checked(
            db,
            "UPDATE device SET inmate_id = NULL "
            "WHERE device_id = %s AND deleted_at IS NULL",
            (str(device_id),),
        )
    common.audit(
        db, user.get("sub"), "device.bind", device_id, {"inmate_id": inmate_id}
    )
    return common.get_device(db, device_id) or {}


@router.put("/{device_id}")
def update_device(
    device_id: str,
    request: Request,
    body: DevicePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑设备：仅 IP 变化时同步 node_id，保持 SN/IP 唯一与 1:1 绑定约束。

    现有硬件的 node_id 可能是 cell-07-bed-01 这类旧标识，改名称/位置/IP 未变时
    必须保留原 node_id，避免把现场音频链路映射打断。
    """
    db = common.get_db(request)
    current = common.get_device(db, device_id)
    if current is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    ip_address = common.normalize_ipv4(body.ip_address)
    current_ip = common.clean_text(current.get("ip_address"))
    current_node_id = common.clean_text(current.get("node_id"))
    explicit_node_id = common.clean_text(body.node_id)
    if explicit_node_id:
        # 显式填写优先（现场固件 node_id 与 IP 不一致时必须走这条）
        node_id = _normalize_node_id(explicit_node_id, ip_address)
    elif current_ip is not None and current_ip.lower() == ip_address.lower():
        node_id = current_node_id or ip_address  # IP 未变：保留原 node_id
    else:
        node_id = ip_address  # IP 变化且未填 node_id：同步为新 IP
    _check_unique(db, body.device_sn, ip_address, exclude_id=str(device_id))
    inmate_id = common.clean_text(body.inmate_id)
    current_inmate_id = common.clean_text(current.get("inmate_id"))
    inmate_row: Optional[Dict[str, Any]] = None
    if inmate_id:
        if current_inmate_id and current_inmate_id != inmate_id:
            raise PortalError(
                "E_BINDING_CONFLICT",
                "设备已绑定其他犯人，请先解绑",
                409,
            )
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id, exclude_device_id=str(device_id)) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
    area_id = _resolve_area_id(db, body.area_id)
    if not area_id:
        if inmate_row is not None and inmate_row.get("area_id"):
            area_id = inmate_row.get("area_id")
        else:
            area_id = current.get("area_id")
    common.execute_checked(
        db,
        "UPDATE device SET device_sn = %s, name = %s, ip_address = %s, "
        "node_id = %s, area_id = %s, inmate_id = %s, location = %s, model = %s "
        "WHERE device_id = %s AND deleted_at IS NULL",
        (
            body.device_sn,
            common.clean_text(body.name),
            ip_address,
            node_id,
            area_id,
            inmate_id,
            common.clean_text(body.location),
            common.clean_text(body.model),
            str(device_id),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "device.update",
        device_id,
        _audit_detail(body, ip_address, node_id, area_id, inmate_id),
    )
    return common.get_device(db, device_id) or {}


# ---------- 主动在线探测 ----------
# 说明：ingest 的心跳逻辑（最近 10 分钟有消息 -> online）保持不变；本接口用于
# 人工/联调后按真实网络可达性纠正 device.status，探测结果立即写回 PostgreSQL。

PING_TIMEOUT_S = 2.0
TCP_PROBE_TIMEOUT_S = 0.8
TCP_PROBE_PORTS = (80, 8765, 443, 8080)
PROBE_MAX_WORKERS = 8


def _ping_online(ip: str) -> bool:
    """ICMP 探测：ping -c 1 -W 1 <ip>，返回码 0 视为在线。

    ping 不存在 / 超时 / 无权限等异常一律视为「未确认」，交给 TCP 兜底。
    """
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", "1", ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PING_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _tcp_online(ip: str) -> bool:
    """TCP 兜底探测：依次 connect 80/8765/443/8080，任一成功即在线。"""
    for port in TCP_PROBE_PORTS:
        try:
            with socket.create_connection((ip, port), timeout=TCP_PROBE_TIMEOUT_S):
                return True
        except OSError:
            continue
    return False


def _probe_device(target: Dict[str, Any]) -> Dict[str, Any]:
    """探测单台设备：优先 ping，失败再 TCP 兜底；返回 {device_id, ip, online, method}。"""
    ip = str(target.get("ip_address") or "")
    online = False
    method = "none"
    if _ping_online(ip):
        online, method = True, "ping"
    elif _tcp_online(ip):
        online, method = True, "tcp"
    return {
        "device_id": target.get("device_id"),
        "ip": ip,
        "online": online,
        "method": method,
    }


@router.get("/suggest")
def suggest_device(
    request: Request,
    user: CurrentUser,
    area_id: Optional[str] = Query(default=None, description="目标监区（可空）"),
    inmate_id: Optional[str] = Query(default=None, description="要绑定的犯人（用于自动生成节点标识）"),
) -> dict:
    """为「新增设备」提供自动填充建议，避免手填 IP / 编号 / 节点标识出错。

    - ip_address：同网段下一个空闲地址（默认从 .100 起，跳过已占用）；
    - device_sn：按现有 XIAO-S3-XXX 序号递增；
    - node_id：按犯人监室/床位生成 cell-07-bed-01（无犯人时为空 = 使用 IP）。
    """
    del user  # 只读建议，登录即可
    db = common.get_db(request)
    rows = db.fetch_all(
        "SELECT device_sn, ip_address, node_id FROM device WHERE deleted_at IS NULL"
    ) or []

    # ---- IP：同网段下一个空闲 ----
    prefix = "192.168.1"
    used: set = set()
    for row in rows:
        ip = str(row.get("ip_address") or "").strip()
        if not ip:
            continue
        parts = ip.split(".")
        if len(parts) == 4:
            prefix = ".".join(parts[:3])
            try:
                used.add(int(parts[3]))
            except ValueError:
                continue
    next_octet = None
    for octet in range(100, 200):
        if octet not in used:
            next_octet = octet
            break
    if next_octet is None:
        for octet in range(2, 254):
            if octet not in used:
                next_octet = octet
                break
    suggested_ip = "%s.%d" % (prefix, next_octet) if next_octet is not None else ""

    # ---- 设备编号：XIAO-S3-XXX 递增 ----
    max_seq = 0
    for row in rows:
        sn = str(row.get("device_sn") or "")
        match = re.search(r"(\d+)\s*$", sn)
        if match:
            try:
                max_seq = max(max_seq, int(match.group(1)))
            except ValueError:
                continue
    suggested_sn = "XIAO-S3-%03d" % (max_seq + 1)

    # ---- 节点标识：按犯人监室/床位生成 cell-XX-bed-YY ----
    suggested_node = ""
    inmate_text = common.clean_text(inmate_id)
    if inmate_text:
        inmate = db.fetch_one(
            "SELECT room, bed FROM inmate WHERE inmate_id = %s AND deleted_at IS NULL",
            (inmate_text,),
        ) or {}
        room_digits = re.findall(r"\d+", str(inmate.get("room") or ""))
        bed_digits = re.findall(r"\d+", str(inmate.get("bed") or ""))
        if room_digits and bed_digits:
            suggested_node = "cell-%02d-bed-%02d" % (
                int(room_digits[0]),
                int(bed_digits[0]),
            )
    _ = area_id  # 预留：将来可按监区分配网段
    return {
        "ip_address": suggested_ip,
        "device_sn": suggested_sn,
        "node_id": suggested_node,
        "taken_ips": ["%s.%d" % (prefix, octet) for octet in sorted(used)],
    }


@router.post("/probe")
def probe_devices(
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """主动探测全部未删除设备的在线状态，并写回 device.status。

    - 多台设备用线程池并发探测；单台先 ping -c 1 -W 1 <ip>（2s 超时），
      ping 失败/不可用时兜底 TCP connect 80/8765/443/8080（0.8s 超时，通一个即在线）。
    - 只更新 status，不改 last_seen_at（保留 ingest 心跳字段与既有逻辑）。
    - 返回 items[{device_id, ip, online, method}] 与总数/在线数，便于前端提示。
    """
    db = common.get_db(request)
    rows = db.fetch_all(
        "SELECT device_id, ip_address FROM device "
        "WHERE deleted_at IS NULL AND ip_address IS NOT NULL "
        "AND btrim(ip_address) <> '' ORDER BY device_id"
    )
    targets: List[Dict[str, Any]] = []
    for row in rows:
        ip = common.clean_text(row.get("ip_address"))
        if not ip:
            continue
        targets.append({"device_id": str(row["device_id"]), "ip_address": ip})
    started = time.perf_counter()
    results: List[Dict[str, Any]] = []
    if targets:
        workers = min(PROBE_MAX_WORKERS, len(targets))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="device-probe"
        ) as pool:
            results = list(pool.map(_probe_device, targets))
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    online_ids = [str(item["device_id"]) for item in results if item["online"]]
    offline_ids = [str(item["device_id"]) for item in results if not item["online"]]
    if online_ids:
        db.execute(
            "UPDATE device SET status = 'online' "
            "WHERE device_id = ANY(%s) AND deleted_at IS NULL",
            (online_ids,),
        )
    if offline_ids:
        db.execute(
            "UPDATE device SET status = 'offline' "
            "WHERE device_id = ANY(%s) AND deleted_at IS NULL",
            (offline_ids,),
        )
    common.audit(
        db,
        user.get("sub"),
        "device.probe",
        "",
        {
            "total": len(results),
            "online_count": len(online_ids),
            "offline_count": len(offline_ids),
            "elapsed_ms": elapsed_ms,
        },
    )
    return {
        "items": results,
        "total": len(results),
        "online_count": len(online_ids),
        "offline_count": len(offline_ids),
        "elapsed_ms": elapsed_ms,
        "probed_at": common.now_ms(),
    }


@router.delete("/{device_id}")
def delete_device(
    device_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """软删设备：deleted_at=now、status='retired'、inmate_id=NULL，消息历史保留。"""
    db = common.get_db(request)
    if common.get_device(db, device_id) is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    common.execute_checked(
        db,
        "UPDATE device SET deleted_at = %s, status = 'retired', inmate_id = NULL "
        "WHERE device_id = %s AND deleted_at IS NULL",
        (common.now_ms(), str(device_id)),
    )
    common.audit(
        db, user.get("sub"), "device.delete", device_id, {"deleted": True}
    )
    return {"ok": True}
