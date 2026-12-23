"""设备管理接口：列表 / 新增 / 编辑 / 软删 / 绑定（仅 root、leader）。

v2 设备统一为拾音终端（type='microphone'）：ip_address 必填且唯一（软删的不算），
node_id 自动 = ip_address；设备↔犯人严格 1:1；删除为软删（deleted_at + status='retired'），
消息历史保留。设备既按 node_id 也按 IP 参与现场节点匹配（见 ingest._load_devices）。
契约见 docs/portal-api.md §6 / §11.4。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import socket
import subprocess
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from app import emotion_baseline, emotion_store

from .. import baseline_samples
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
    #: 设备所在监室（v6 床位级设备；监区由监室带出，前端级联选择）。
    cell_id: Optional[str] = None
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
#: 现场固件节点命名规则：cell-<监室号>-bed-<床号>（如 cell-07-bed-01）。
NODE_ID_CELL_BED_PATTERN = re.compile(r"cell[-_]?\s*(\d+)[-_]?bed[-_]?\s*(\d+)", re.IGNORECASE)
_DIGITS_PATTERN = re.compile(r"(\d+)")

#: 犯人换监跟随时写审计的 actor（需求 §2.1：actor=系统）。
FOLLOW_TRANSFER_ACTOR = "系统"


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


# ---------- 监区 / 监室 / 床位解析（绑定规则：床位级设备，见需求 §2） ----------


def _load_area(db: Any, area_id: Any) -> Optional[Dict[str, Any]]:
    """按 ID 取未删除监区；空/不存在返回 None。"""
    text = common.clean_text(area_id)
    if not text:
        return None
    return db.fetch_one(
        "SELECT area_id, name FROM prison_area WHERE area_id = %s AND deleted_at IS NULL",
        (text,),
    )


def _resolve_area_id(db: Any, value: Any) -> Optional[str]:
    """校验 area_id 存在且未删除；空 -> None。"""
    area_id = common.clean_text(value)
    if not area_id:
        return None
    row = _load_area(db, area_id)
    if row is None:
        raise PortalError(
            "E_INVALID_PAYLOAD", "监区不存在或已删除：%s" % area_id, 400
        )
    return area_id


def _load_cell(
    db: Any, cell_id: Any, *, include_deleted: bool = False
) -> Optional[Dict[str, Any]]:
    """按 ID 取监室（cell_id/area_id/name）；默认只取未删除，空/不存在返回 None。"""
    text = common.clean_text(cell_id)
    if not text:
        return None
    sql = "SELECT cell_id, area_id, name FROM cell WHERE cell_id = %s"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    return db.fetch_one(sql, (text,))


def _resolve_cell_id(db: Any, value: Any) -> Optional[Dict[str, Any]]:
    """校验监室存在且未删除；空 -> None，非法 -> 400。"""
    cell_id = common.clean_text(value)
    if not cell_id:
        return None
    row = _load_cell(db, cell_id)
    if row is None:
        raise PortalError(
            "E_INVALID_PAYLOAD", "监室不存在或已删除：%s" % cell_id, 400
        )
    return row


def _normalize_bed(value: Any) -> Optional[str]:
    """床号归一化为两位数字（"01床"/"1" -> "01"）；解析不到 -> None。"""
    text = common.clean_text(value)
    if not text:
        return None
    match = _DIGITS_PATTERN.search(text)
    if match is None:
        return None
    try:
        return "%02d" % int(match.group(1))
    except ValueError:
        return None


def _bed_from_node_id(node_id: Any) -> Optional[str]:
    """从节点标识解析床号：cell-07-bed-01 -> 01。"""
    text = common.clean_text(node_id)
    if not text:
        return None
    match = re.search(r"bed[-_]?\s*(\d+)", text, re.IGNORECASE)
    return _normalize_bed(match.group(1)) if match else None


def _bed_from_location(location: Any) -> Optional[str]:
    """从安装位置解析床号：07监室-01床 -> 01。"""
    text = common.clean_text(location)
    if not text:
        return None
    match = re.search(r"(\d+)\s*床", text)
    return _normalize_bed(match.group(1)) if match else None


def _cells_in_area(db: Any, area_id: Any) -> List[Dict[str, Any]]:
    """取监区内未删除监室；area_id 为空时取全部（旧设备没有监区时的兜底）。"""
    area_text = common.clean_text(area_id)
    if area_text:
        rows = db.fetch_all(
            "SELECT cell_id, area_id, name FROM cell "
            "WHERE area_id = %s AND deleted_at IS NULL",
            (area_text,),
        )
    else:
        rows = db.fetch_all(
            "SELECT cell_id, area_id, name FROM cell WHERE deleted_at IS NULL"
        )
    return rows or []


def _find_cell_by_number(
    db: Any, area_id: Any, number: Any
) -> Optional[Dict[str, Any]]:
    """按监室号匹配监室名（07 -> "07监室"）；有监区时只在该监区内查找。"""
    text = common.clean_text(number)
    if not text:
        return None
    match = _DIGITS_PATTERN.search(text)
    if match is None:
        return None
    target = int(match.group(1))
    scope = area_id if common.clean_text(area_id) else None
    for row in _cells_in_area(db, scope):
        name_match = _DIGITS_PATTERN.search(str(row.get("name") or ""))
        if name_match is not None and int(name_match.group(1)) == target:
            return row
    return None


def _find_cell_from_location(
    db: Any, area_id: Any, location: Any
) -> Optional[Dict[str, Any]]:
    """从安装位置匹配监室：优先监室名前缀（"07监室-01床"），其次监室号。"""
    text = common.clean_text(location)
    if not text:
        return None
    for row in _cells_in_area(db, area_id):
        name = str(row.get("name") or "").strip()
        if name and text.startswith(name):
            return row
    match = re.search(r"(\d+)\s*监室", text)
    if match is not None:
        return _find_cell_by_number(db, area_id, match.group(1))
    return None


def _device_binding_context(
    db: Any, device: Dict[str, Any], cell: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """设备记录 -> 绑定校验上下文（监区/监室/床位，能解析多少算多少）。

    解析优先级：device.cell_id > location（07监室-01床）> node_id（cell-07-bed-01）。
    location 是设备当前所在监室/床位；node_id 是物理安装标识，换监跟随不更新，
    仅在 location 缺失时兜底。旧设备没有 cell_id 也能参与「同监室/同床位」校验。
    """
    area_id = common.clean_text(device.get("area_id"))
    cell_id = common.clean_text(device.get("cell_id"))
    node_id = common.clean_text(device.get("node_id"))
    location = common.clean_text(device.get("location"))
    resolved = cell
    if resolved is None and cell_id:
        resolved = _load_cell(db, cell_id)
    # 床位以 location 为准：犯人换监后 node_id 保留旧床位（物理标识不变），
    # location 才是设备当前所在监室/床位（需求 §2.1）。
    bed = _bed_from_location(location) or _bed_from_node_id(node_id)
    if resolved is None and location:
        resolved = _find_cell_from_location(db, area_id, location)
    if resolved is None and node_id:
        match = NODE_ID_CELL_BED_PATTERN.search(node_id)
        if match is not None:
            resolved = _find_cell_by_number(db, area_id, match.group(1))
            if resolved is not None and not area_id:
                area_id = common.clean_text(resolved.get("area_id"))
    if resolved is not None:
        cell_id = common.clean_text(resolved.get("cell_id")) or cell_id
        area_id = area_id or common.clean_text(resolved.get("area_id"))
    cell_area_id = common.clean_text(resolved.get("area_id")) if resolved else None
    area = _load_area(db, area_id)
    return {
        "area_id": area_id,
        "area_name": (area or {}).get("name") or area_id,
        "cell_id": cell_id,
        "cell_name": (resolved or {}).get("name") or cell_id,
        "cell_area_id": cell_area_id,
        "bed": bed,
    }


def _inmate_binding_context(db: Any, inmate: Dict[str, Any]) -> Dict[str, Any]:
    """犯人记录 -> 绑定校验上下文（监区/监室/床位）。

    旧数据可能只有 room 文本（"07监室"）没有 cell_id：按监室名/监室号解析；
    仍解析不到时 cell_id 为空，由 _validate_binding 决定是否降级为监区级校验。
    """
    area_id = common.clean_text(inmate.get("area_id"))
    cell_id = common.clean_text(inmate.get("cell_id"))
    cell = _load_cell(db, cell_id) if cell_id else None
    if cell is None:
        room = common.clean_text(inmate.get("room"))
        if room:
            cell = _find_cell_from_location(db, area_id, room) or _find_cell_by_number(
                db, area_id, room
            )
    if cell is not None:
        cell_id = common.clean_text(cell.get("cell_id")) or cell_id
        area_id = area_id or common.clean_text(cell.get("area_id"))
    area = _load_area(db, area_id)
    return {
        "area_id": area_id,
        "area_name": (area or {}).get("name") or area_id,
        "cell_id": common.clean_text(cell.get("cell_id")) if cell else cell_id,
        "cell_name": (cell or {}).get("name") or cell_id,
        "bed": _normalize_bed(inmate.get("bed")),
    }


def _validate_device_cell_area(device_ctx: Dict[str, Any]) -> None:
    """设备自身监区与监室必须一致（需求 §2 第 2 条）。"""
    area_id = device_ctx.get("area_id")
    cell_area_id = device_ctx.get("cell_area_id")
    if area_id and cell_area_id and str(area_id) != str(cell_area_id):
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "设备监区（%s）与监室（%s）不一致，请按监室重新选择监区"
            % (device_ctx.get("area_name") or area_id, device_ctx.get("cell_name") or ""),
            400,
        )


def _validate_binding(device_ctx: Dict[str, Any], inmate_ctx: Dict[str, Any]) -> None:
    """设备只能绑定同一监室、同一床位的犯人（需求 §1 规则 3、§2 第 3 条）。

    - 设备与犯人都有监室：必须同监室；双方床位都能解析时还必须同床位；
    - 设备有监室、犯人未分配监室：无法校验同监室，400（不放宽为同监区）；
    - 设备只有监区（旧设备）：至少同监区；
    - 设备既无监区也无监室：不做跨区拦截（旧接口/旧数据行为兼容）。
    """
    device_cell = device_ctx.get("cell_id")
    inmate_cell = inmate_ctx.get("cell_id")
    if device_cell and not inmate_cell:
        # 设备是床位级：已知监室时必须同监室；犯人未分配监室无法校验 -> 400
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "犯人尚未分配监室，不能绑定床位级设备，请先为犯人选择监室",
            400,
        )
    if device_cell and inmate_cell:
        if str(device_cell) != str(inmate_cell):
            raise PortalError(
                "E_INVALID_PAYLOAD",
                "设备属于%s，不能绑定%s犯人"
                % (
                    device_ctx.get("cell_name") or "当前监室",
                    inmate_ctx.get("cell_name") or "该监室",
                ),
                400,
            )
        device_bed = device_ctx.get("bed")
        inmate_bed = inmate_ctx.get("bed")
        if device_bed and inmate_bed and device_bed != inmate_bed:
            raise PortalError(
                "E_INVALID_PAYLOAD",
                "设备床位为%s床，不能绑定%s床犯人" % (device_bed, inmate_bed),
                400,
            )
        return
    device_area = device_ctx.get("area_id")
    inmate_area = inmate_ctx.get("area_id")
    if device_area and inmate_area and str(device_area) != str(inmate_area):
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "设备属于%s，不能绑定%s犯人"
            % (
                device_ctx.get("area_name") or device_area,
                inmate_ctx.get("area_name") or inmate_area,
            ),
            400,
        )


def _build_location(cell_name: Any, bed: Any) -> Optional[str]:
    """按 "<监室名>-<床号>床" 生成安装位置（如 07监室-01床）。"""
    name = common.clean_text(cell_name)
    bed_text = _normalize_bed(bed)
    if name and bed_text:
        return "%s-%s床" % (name, bed_text)
    return name


def _resolve_payload_position(
    db: Any, body: DevicePayload, current: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """解析创建/编辑请求体里的设备位置（监区/监室），并校验监区与监室一致。

    - 显式传了 cell_id：监区以监室所属监区为准；显式 area_id 与之冲突 -> 400；
    - 旧前端未传 cell_id：编辑时保留原监室，新增时为空（不强制，旧接口兼容）。
    """
    provided = set(getattr(body, "model_fields_set", set()))
    cell_id = common.clean_text(body.cell_id)
    if "cell_id" in provided:
        cell = _load_cell(db, cell_id)
        if cell is None and cell_id:
            # 编辑时允许保留设备原有的（可能已被软删的）监室，避免旧设备无法保存
            unchanged = current is not None and cell_id == common.clean_text(
                current.get("cell_id")
            )
            cell = _load_cell(db, cell_id, include_deleted=True) if unchanged else None
            if cell is None:
                raise PortalError(
                    "E_INVALID_PAYLOAD", "监室不存在或已删除：%s" % cell_id, 400
                )
        cell_id = common.clean_text(cell.get("cell_id")) if cell else None
    elif current is not None:
        cell_id = common.clean_text(current.get("cell_id"))
        cell = _load_cell(db, cell_id) if cell_id else None
    else:
        cell = None
    area_id = _resolve_area_id(db, body.area_id)
    cell_area_id = common.clean_text(cell.get("area_id")) if cell else None
    if cell_area_id:
        if area_id and area_id != cell_area_id:
            area = _load_area(db, area_id) or {}
            raise PortalError(
                "E_INVALID_PAYLOAD",
                "设备监区（%s）与监室（%s）不一致，请按监室重新选择监区"
                % (area.get("name") or area_id, cell.get("name") or ""),
                400,
            )
        area_id = cell_area_id
    if not area_id and current is not None:
        area_id = common.clean_text(current.get("area_id"))
    return {"area_id": area_id, "cell_id": cell_id, "cell": cell}


def _load_inmate(db: Any, inmate_id: str) -> Dict[str, Any]:
    """按 ID 取未删除犯人（含监室/床位，绑定校验用）；不存在 404 E_NOT_FOUND。"""
    row = db.fetch_one(
        "SELECT inmate_id, inmate_no, name, area_id, cell_id, room, bed FROM inmate "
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


def _check_node_unique(
    db: Any, node_id: Optional[str], exclude_id: Optional[str] = None
) -> None:
    """节点标识唯一（软删的不算）；重复返回 409 E_DUPLICATE（需求 §2 第 1 条）。"""
    text = common.clean_text(node_id)
    if not text:
        return
    sql = "SELECT device_id FROM device WHERE deleted_at IS NULL AND node_id = %s"
    params: list = [text]
    if exclude_id:
        sql += " AND device_id <> %s"
        params.append(str(exclude_id))
    if db.fetch_one(sql, params) is not None:
        raise PortalError("E_DUPLICATE", "节点标识 node_id 已被占用", 409)


def _audit_detail(
    body: DevicePayload,
    ip_address: str,
    node_id: Optional[str],
    area_id: Optional[str],
    cell_id: Optional[str],
    inmate_id: Optional[str],
) -> Dict[str, Any]:
    return {
        "device_sn": body.device_sn,
        "name": common.clean_text(body.name),
        "ip_address": ip_address,
        "node_id": node_id,
        "area_id": area_id,
        "cell_id": cell_id,
        "inmate_id": inmate_id,
        "location": common.clean_text(body.location),
        "model": common.clean_text(body.model),
    }


# ---------- 犯人换监跟随（需求 §2.1 / 规则 5：b 方案） ----------


def follow_inmate_transfer(
    db: Any,
    inmate_id: str,
    *,
    old_area_id: Any = None,
    old_cell_id: Any = None,
    old_bed: Any = None,
    new_area_id: Any = None,
    new_cell_id: Any = None,
    new_bed: Any = None,
) -> Optional[Dict[str, Any]]:
    """犯人调监/换床时让已绑定设备跟随（b 方案）。

    - 保留 device.inmate_id（绑定跟着犯人走）；
    - 同步 device.area_id / cell_id / location 到新监室床位；
    - node_id 不变（物理安装位置不变，改了会破坏音频匹配）；
    - 写 public.audit_log：actor=系统，action=device.follow_transfer。

    返回更新后的设备快照；犯人未绑定设备时返回 None。
    """
    device = db.fetch_one(
        "SELECT device_id, node_id, area_id, cell_id, location FROM device "
        "WHERE inmate_id = %s AND deleted_at IS NULL LIMIT 1",
        (str(inmate_id),),
    )
    if device is None:
        return None
    new_cell_id_text = common.clean_text(new_cell_id)
    cell = _load_cell(db, new_cell_id_text) if new_cell_id_text else None
    area_id = common.clean_text(new_area_id) or (
        common.clean_text(cell.get("area_id")) if cell else None
    )
    cell_name = common.clean_text(cell.get("name")) if cell else None
    location = _build_location(cell_name, new_bed)
    if location is None:
        # 无监室/床位可解析时保留原位置，避免换监后位置被清空
        location = common.clean_text(device.get("location"))
    cell_id = common.clean_text(cell.get("cell_id")) if cell else new_cell_id_text
    common.execute_checked(
        db,
        "UPDATE device SET area_id = %s, cell_id = %s, location = %s "
        "WHERE device_id = %s AND deleted_at IS NULL",
        (area_id, cell_id, location, str(device.get("device_id"))),
    )
    common.audit(
        db,
        FOLLOW_TRANSFER_ACTOR,
        "device.follow_transfer",
        str(device.get("device_id")),
        {
            "inmate_id": str(inmate_id),
            "node_id": common.clean_text(device.get("node_id")),
            "from": {
                "area_id": common.clean_text(device.get("area_id")),
                "cell_id": common.clean_text(device.get("cell_id")),
                "location": common.clean_text(device.get("location")),
            },
            "to": {"area_id": area_id, "cell_id": cell_id, "location": location},
        },
    )
    return {
        "device_id": str(device.get("device_id")),
        "node_id": common.clean_text(device.get("node_id")),
        "area_id": area_id,
        "cell_id": cell_id,
        "location": location,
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
    # 附带基准线摘要（列表一次取全，避免每行一次 IO）
    try:
        records = {str(row.get("key")): row for row in emotion_store.list_records()}
    except Exception:
        records = {}
    for item in items:
        key = _baseline_key(item)
        item["baseline"] = _baseline_summary(records.get(key)) if key else None
        # 契约 §B：设备列表直接带绑定犯人对象，前端选设备后无需再查犯人
        if item.get("inmate_id"):
            item["inmate"] = {
                "inmate_id": item.get("inmate_id"),
                "inmate_no": item.get("inmate_no"),
                "name": item.get("inmate_name"),
            }
        else:
            item["inmate"] = None
    return {"items": items, "total": len(items)}


@router.post("")
def create_device(
    request: Request,
    body: DevicePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增拾音终端：SN/IP/node_id 唯一、监室床位级绑定校验、可选 1:1 绑定。

    绑定规则见 plan/设备绑定规则-需求-2026-12-15.md §2：设备是床位级设备，
    只能绑定同监室（且床位能对上）的犯人；不绑定允许（空床/新装/测试设备）。
    """
    db = common.get_db(request)
    ip_address = common.normalize_ipv4(body.ip_address)
    node_id = _normalize_node_id(body.node_id, ip_address)
    _check_unique(db, body.device_sn, ip_address)
    _check_node_unique(db, node_id)
    position = _resolve_payload_position(db, body)
    area_id = position["area_id"]
    cell_id = position["cell_id"]
    cell = position["cell"]
    location = common.clean_text(body.location)
    if not location:
        location = _build_location((cell or {}).get("name"), _bed_from_node_id(node_id))
    inmate_id = common.clean_text(body.inmate_id)
    if inmate_id:
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
        device_ctx = _device_binding_context(
            db,
            {
                "area_id": area_id,
                "cell_id": cell_id,
                "node_id": node_id,
                "location": location,
            },
            cell=cell,
        )
        _validate_device_cell_area(device_ctx)
        inmate_ctx = _inmate_binding_context(db, inmate_row)
        _validate_binding(device_ctx, inmate_ctx)
        # 旧前端/新装设备没选监室时，按通过校验的犯人监室补全设备归属，便于后续换监跟随
        area_id = area_id or inmate_ctx.get("area_id")
        if not cell_id:
            cell_id = inmate_ctx.get("cell_id")
            cell = _load_cell(db, cell_id) if cell_id else None
        if not location:
            location = _build_location(
                (cell or {}).get("name"),
                device_ctx.get("bed") or inmate_ctx.get("bed"),
            )
    device_id = common.insert_with_id(
        db,
        "device",
        "device_id",
        "DV",
        3,
        lambda new_id: (
            "INSERT INTO device (device_id, device_sn, name, type, model, "
            "node_id, ip_address, area_id, cell_id, inmate_id, location, status) "
            "VALUES (%s, %s, %s, 'microphone', %s, %s, %s, %s, %s, %s, %s, 'offline')",
            (
                new_id,
                body.device_sn,
                common.clean_text(body.name),
                common.clean_text(body.model),
                node_id,
                ip_address,
                area_id,
                cell_id,
                inmate_id,
                location,
            ),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "device.create",
        device_id,
        _audit_detail(body, ip_address, node_id, area_id, cell_id, inmate_id),
    )
    return common.get_device(db, device_id) or {}


@router.put("/{device_id}/bind")
def bind_device(
    device_id: str,
    request: Request,
    body: BindIn,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """绑定/解绑犯人；1:1 + 同监室（床位级）+ 不绑定允许。

    - 绑定：设备已绑他人 / 目标犯人已有设备 -> 409 E_BINDING_CONFLICT；
      设备与犯人不在同一监室、床位对不上 -> 400 E_INVALID_PAYLOAD；
    - 解绑：inmate_id=null 允许（设备仍在原监室，位置字段保留）。
    """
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
        device_ctx = _device_binding_context(db, current)
        inmate_ctx = _inmate_binding_context(db, inmate_row)
        current_inmate_id = common.clean_text(current.get("inmate_id"))
        if current_inmate_id == inmate_id:
            # 已绑定同一犯人：幂等重绑，以犯人当前位置同步设备，不因历史脏数据报错
            area_id = inmate_ctx.get("area_id") or common.clean_text(
                current.get("area_id")
            )
            cell_id = inmate_ctx.get("cell_id") or common.clean_text(
                current.get("cell_id")
            )
        else:
            _validate_device_cell_area(device_ctx)
            _validate_binding(device_ctx, inmate_ctx)
            area_id = device_ctx.get("area_id") or inmate_ctx.get("area_id")
            cell_id = device_ctx.get("cell_id") or inmate_ctx.get("cell_id")
        cell = _load_cell(db, cell_id) if cell_id else None
        location = _build_location(
            (cell or {}).get("name"), device_ctx.get("bed") or inmate_ctx.get("bed")
        )
        location = location or common.clean_text(current.get("location"))
        common.execute_checked(
            db,
            "UPDATE device SET inmate_id = %s, area_id = %s, cell_id = %s, location = %s "
            "WHERE device_id = %s AND deleted_at IS NULL",
            (inmate_id, area_id, cell_id, location, str(device_id)),
        )
    else:
        # 解绑允许；设备仍在原监室，area/cell/location 保持不动
        common.execute_checked(
            db,
            "UPDATE device SET inmate_id = NULL "
            "WHERE device_id = %s AND deleted_at IS NULL",
            (str(device_id),),
        )
        area_id = common.clean_text(current.get("area_id"))
        cell_id = common.clean_text(current.get("cell_id"))
        location = common.clean_text(current.get("location"))
    common.audit(
        db,
        user.get("sub"),
        "device.bind",
        device_id,
        {
            "inmate_id": inmate_id,
            "area_id": area_id,
            "cell_id": cell_id,
            "location": location,
        },
    )
    return common.get_device(db, device_id) or {}


@router.put("/{device_id}")
def update_device(
    device_id: str,
    request: Request,
    body: DevicePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑设备：保持 SN/IP/node_id 唯一、1:1 与同监室床位绑定约束。

    现有硬件的 node_id 可能是 cell-07-bed-01 这类旧标识，改名称/位置/IP 未变时
    必须保留原 node_id，避免把现场音频链路映射打断。已绑定犯人的设备更换
    监室/床位会返回 400，要求先解绑（需求 §3.2）。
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
    _check_node_unique(db, node_id, exclude_id=str(device_id))
    position = _resolve_payload_position(db, body, current)
    area_id = position["area_id"]
    cell_id = position["cell_id"]
    cell = position["cell"]
    location = common.clean_text(body.location) or common.clean_text(
        current.get("location")
    )
    inmate_id = common.clean_text(body.inmate_id)
    current_inmate_id = common.clean_text(current.get("inmate_id"))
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
        device_ctx = _device_binding_context(
            db,
            {
                "area_id": area_id,
                "cell_id": cell_id,
                "node_id": node_id,
                "location": location,
            },
            cell=cell,
        )
        _validate_device_cell_area(device_ctx)
        inmate_ctx = _inmate_binding_context(db, inmate_row)
        if current_inmate_id == inmate_id:
            # 已绑定犯人：换监室/换床必须先解绑（§3.2）；旧数据位置缺失时按犯人补全
            device_cell = device_ctx.get("cell_id")
            inmate_cell = inmate_ctx.get("cell_id")
            if device_cell and inmate_cell and str(device_cell) != str(inmate_cell):
                raise PortalError(
                    "E_BINDING_CONFLICT",
                    "设备已绑定该犯人，更换监室/床位需先解绑",
                    400,
                )
            device_bed = device_ctx.get("bed")
            inmate_bed = inmate_ctx.get("bed")
            if device_bed and inmate_bed and device_bed != inmate_bed:
                raise PortalError(
                    "E_BINDING_CONFLICT",
                    "设备已绑定该犯人，更换监室/床位需先解绑",
                    400,
                )
        else:
            _validate_binding(device_ctx, inmate_ctx)
        # 旧设备/旧前端没选监室时，按通过校验的犯人监室补全设备归属
        area_id = area_id or inmate_ctx.get("area_id")
        if not cell_id:
            cell_id = inmate_ctx.get("cell_id")
            cell = _load_cell(db, cell_id) if cell_id else None
        if not location:
            location = _build_location(
                (cell or {}).get("name"),
                device_ctx.get("bed") or inmate_ctx.get("bed"),
            )
    elif not area_id:
        # 解绑允许：没有新监区时保留原设备位置（设备仍在原监室）
        area_id = common.clean_text(current.get("area_id"))
    common.execute_checked(
        db,
        "UPDATE device SET device_sn = %s, name = %s, ip_address = %s, "
        "node_id = %s, area_id = %s, cell_id = %s, inmate_id = %s, "
        "location = %s, model = %s "
        "WHERE device_id = %s AND deleted_at IS NULL",
        (
            body.device_sn,
            common.clean_text(body.name),
            ip_address,
            node_id,
            area_id,
            cell_id,
            inmate_id,
            location,
            common.clean_text(body.model),
            str(device_id),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "device.update",
        device_id,
        _audit_detail(body, ip_address, node_id, area_id, cell_id, inmate_id),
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


# ---------------------------------------------------------------------------
# 基准线（device ↔ baseline 1:1，2026-12-04）
#
# 数据位置：<cwd>/sy_data/emotion_baselines/（由 app.emotion_store 统一管理）
# key：device.node_id（缺省回退 ip_address / device_id），与流水线
#      app.pipeline.baseline_key_for_event 的口径一致。
# 校准来源两种：
#   ① 上传 1~10 段 WAV（base64 JSON，避免引入 python-multipart 新依赖）
#   ② 从 sy_data/emotion_demo/profiles/<名字>/baseline.json 导入（Demo 采的档案）
# ---------------------------------------------------------------------------

BASELINE_FEATURE_META: Dict[str, Dict[str, str]] = {
    "f0_median": {"label": "音高", "unit": "Hz"},
    "f0_iqr": {"label": "语调起伏", "unit": "Hz"},
    "f0_std": {"label": "音高波动", "unit": "Hz"},
    "syllable_rate": {"label": "语速", "unit": "个/秒"},
    "rms_db_mean": {"label": "音量", "unit": "dB"},
    "rms_db_std": {"label": "音量波动", "unit": "dB"},
    "pause_ratio": {"label": "停顿占比", "unit": "比例"},
    "voiced_ratio": {"label": "有声占比", "unit": "比例"},
    "spectral_centroid_mean": {"label": "音色亮度", "unit": "Hz"},
    "peak_db": {"label": "峰值", "unit": "dBFS"},
    "clipping_ratio": {"label": "削波占比", "unit": "比例"},
    "duration_s": {"label": "片段时长", "unit": "s"},
    "char_rate": {"label": "字速", "unit": "字/秒"},
}
BASELINE_MAX_FILES = 10
BASELINE_MAX_BYTES = 8 * 1024 * 1024


def _baseline_key(device: Dict[str, Any]) -> str:
    """设备 -> 基线 key（与流水线一致：node_id 优先，其次 ip，最后 device_id）。"""
    return str(
        device.get("node_id") or device.get("ip_address") or device.get("device_id") or ""
    ).strip()


def _baseline_summary(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not record:
        return None
    return {
        "key": record.get("key"),
        "node_id": record.get("node_id"),
        "inmate_id": record.get("inmate_id"),
        "source": record.get("source"),
        "sample_count": int(record.get("sample_count") or 0),
        "quality": record.get("quality") or "",
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _baseline_dims(baseline: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """基线 feature_stats -> 可读的四维/全部特征行（给设备页弹窗看）。"""
    stats = (baseline or {}).get("feature_stats") or {}
    rows: List[Dict[str, Any]] = []
    if not isinstance(stats, dict):
        return rows
    for name, stat in stats.items():
        if not isinstance(stat, dict):
            continue
        meta = BASELINE_FEATURE_META.get(name) or {"label": name, "unit": ""}
        rows.append(
            {
                "name": name,
                "label": meta["label"],
                "unit": meta["unit"],
                "median": stat.get("median"),
                "mad": stat.get("mad"),
            }
        )
    order = {name: index for index, name in enumerate(BASELINE_FEATURE_META)}
    rows.sort(key=lambda row: order.get(str(row["name"]), 99))
    return rows


def _baseline_dimensions(record: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """基线记录 -> 契约 §B 的四维/全部特征行 [{key,label,median,unit}]。"""
    baseline = (record or {}).get("baseline") or {}
    rows: List[Dict[str, Any]] = []
    for item in _baseline_dims(baseline):
        rows.append(
            {
                "key": item.get("name"),
                "label": item.get("label"),
                "median": item.get("median"),
                "unit": item.get("unit"),
                "mad": item.get("mad"),
            }
        )
    return rows


def _device_brief(device: Dict[str, Any]) -> Dict[str, Any]:
    """设备 -> 契约 §B 的 device 摘要。"""
    return {
        "device_id": device.get("device_id"),
        "node_id": device.get("node_id"),
        "inmate_id": device.get("inmate_id"),
        "inmate_name": device.get("inmate_name"),
    }


def _inmate_brief(device: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """设备绑定犯人摘要；未绑定返回 None。"""
    if not device.get("inmate_id"):
        return None
    return {
        "inmate_id": device.get("inmate_id"),
        "inmate_no": device.get("inmate_no"),
        "name": device.get("inmate_name"),
    }


def _demo_profiles_root() -> str:
    return os.path.abspath(os.path.join(os.getcwd(), "sy_data", "emotion_demo", "profiles"))


def _demo_profile_dir(name: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "_", str(name or "")).strip("_")[:48]
    if not safe:
        raise PortalError("E_INVALID", "档案名不合法", 400)
    root = _demo_profiles_root()
    path = os.path.abspath(os.path.join(root, safe))
    if path != root and not path.startswith(root + os.sep):
        raise PortalError("E_INVALID", "档案名不合法", 400)
    return path


class BaselineWavItem(BaseModel):
    """一段 WAV 的 base64（调用方读文件后转 base64 放进来）。"""

    name: Optional[str] = None
    b64: str


class BaselinePayload(BaseModel):
    """PUT /api/devices/{id}/baseline 请求体。"""

    #: profile = 从 Demo 档案导入；wav = 上传若干段 WAV 现场校准
    source: str = "profile"
    profile: Optional[str] = None
    files: Optional[List[BaselineWavItem]] = None


# ---------------------------------------------------------------------------
# 板子录制建基线（2026-12-07 契约 §B）
#
# 服务端调边缘 GET <WSCF_EDGE_API>/record?seconds=N（中心机默认 127.0.0.1:8765），
# 边缘返回 JSON：{audio_b64, format: "pcm_s16le", sample_rate: 16000, channels: 1}。
# portal 把裸 PCM 封成 16k/mono/16bit WAV（若 audio_b64 已是 WAV 容器则直接用），
# 再复用 emotion_baseline.extract_features/build_baseline + emotion_store.save_baseline。
# 错误码：E_EDGE_TIMEOUT(504) / E_EDGE_UNAVAILABLE(502) / E_EDGE_ERROR(502) /
#        E_EDGE_BAD_RESPONSE(502) / E_RECORD_INVALID(400) / E_RECORD_LOW_QUALITY(400)。
# ---------------------------------------------------------------------------

RECORD_DEFAULT_SECONDS = 6
RECORD_MAX_SECONDS = 30
RECORD_CONNECT_TIMEOUT_S = 3.0
RECORD_TIMEOUT_PAD_S = 8.0


class RecordBaselinePayload(BaseModel):
    """POST /api/devices/{id}/record-baseline 请求体（seconds 默认 6）。"""

    seconds: Optional[int] = RECORD_DEFAULT_SECONDS
    overwrite_oldest: bool = False


class BaselineProfilePayload(BaseModel):
    """POST /api/devices/{id}/baseline-profile 请求体：把当前样本+基线存成可复用档案。"""

    name: Optional[str] = None


def _record_seconds(value: Any) -> int:
    """录制时长校验：默认 6 秒，范围 1~30 秒。"""
    seconds = common.parse_int_value(value, "seconds", minimum=1)
    if seconds is None:
        seconds = RECORD_DEFAULT_SECONDS
    if seconds > RECORD_MAX_SECONDS:
        raise PortalError(
            "E_INVALID_PAYLOAD", "seconds 不能大于 %d" % RECORD_MAX_SECONDS, 400
        )
    return int(seconds)


def _pcm_to_wav(
    pcm: bytes, sample_rate: int = 16000, channels: int = 1, sample_width: int = 2
) -> bytes:
    """裸 PCM -> WAV 容器字节（16bit 小端，默认 16k/mono）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(int(channels))
        handle.setsampwidth(int(sample_width))
        handle.setframerate(int(sample_rate))
        handle.writeframes(pcm)
    return buffer.getvalue()


def _decode_record_payload(payload: Dict[str, Any]) -> bytes:
    """边缘 /record JSON -> WAV 字节；非法/缺字段 502 E_EDGE_BAD_RESPONSE。"""
    raw = payload.get("audio_b64")
    if not isinstance(raw, str) or not raw.strip():
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制返回缺少 audio_b64", 502
        )
    try:
        audio = base64.b64decode(raw.strip(), validate=False)
    except Exception as exc:
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制 audio_b64 解码失败：%s" % exc, 502
        ) from exc
    if not audio:
        raise PortalError("E_EDGE_BAD_RESPONSE", "边缘录制返回空音频", 502)
    if audio[:4] == b"RIFF":
        return audio  # 已经是 WAV 容器
    try:
        sample_rate = (
            common.parse_int_value(
                payload.get("sample_rate", 16000), "sample_rate", minimum=1
            )
            or 16000
        )
        channels = (
            common.parse_int_value(
                payload.get("channels", 1), "channels", minimum=1
            )
            or 1
        )
    except PortalError as exc:
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制采样参数不合法：%s" % exc.message, 502
        ) from exc
    if channels not in (1, 2):
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制声道数不支持：%s" % channels, 502
        )
    audio_format = str(
        payload.get("format") or payload.get("audio_format") or "pcm_s16le"
    ).lower()
    if "s16" not in audio_format and "16" not in audio_format:
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制音频格式不支持：%s" % audio_format, 502
        )
    return _pcm_to_wav(audio, sample_rate=sample_rate, channels=channels)


def _call_edge_record(edge_api: str, seconds: int) -> Dict[str, Any]:
    """调用边缘 /record；超时/不可达/非 200/非 JSON 均翻译成明确错误码。"""
    base = str(edge_api or "").strip().rstrip("/")
    if not base:
        raise PortalError("E_EDGE_UNAVAILABLE", "未配置边缘 API（WSCF_EDGE_API）", 502)
    timeout = httpx.Timeout(
        float(seconds) + RECORD_TIMEOUT_PAD_S, connect=RECORD_CONNECT_TIMEOUT_S
    )
    try:
        response = httpx.get(
            base + "/record",
            params={"seconds": int(seconds)},
            timeout=timeout,
            trust_env=False,
        )
    except httpx.TimeoutException as exc:
        raise PortalError(
            "E_EDGE_TIMEOUT",
            "边缘录制超时（%d 秒），请检查板子连接后重试" % seconds,
            504,
        ) from exc
    except httpx.HTTPError as exc:
        raise PortalError(
            "E_EDGE_UNAVAILABLE", "边缘不可达：%s" % exc, 502
        ) from exc
    if response.status_code != 200:
        raise PortalError(
            "E_EDGE_ERROR", "边缘录制失败（HTTP %d）" % response.status_code, 502
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制返回非 JSON 数据", 502
        ) from exc
    if not isinstance(payload, dict):
        raise PortalError(
            "E_EDGE_BAD_RESPONSE", "边缘录制返回格式不对（需 JSON 对象）", 502
        )
    return payload


@router.get("/baseline-profiles")
def list_baseline_profiles(
    request: Request,
    user: CurrentUser,
) -> dict:
    """可导入的 Demo 档案列表（sy_data/emotion_demo/profiles）。"""
    root = _demo_profiles_root()
    items: List[Dict[str, Any]] = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            folder = os.path.join(root, name)
            if not os.path.isdir(folder):
                continue
            samples = usable = 0
            jsonl = os.path.join(folder, "samples.jsonl")
            if os.path.exists(jsonl):
                try:
                    with open(jsonl, "r", encoding="utf-8") as handle:
                        for line in handle:
                            line = line.strip()
                            if not line:
                                continue
                            samples += 1
                            try:
                                if bool((json.loads(line).get("features") or {}).get("usable")):
                                    usable += 1
                            except ValueError:
                                continue
                except OSError:
                    pass
            quality = "-"
            baseline_path = os.path.join(folder, "baseline.json")
            if os.path.exists(baseline_path):
                try:
                    with open(baseline_path, "r", encoding="utf-8") as handle:
                        quality = str((json.load(handle).get("baseline") or {}).get("quality") or "-")
                except (OSError, ValueError):
                    quality = "?"
            items.append(
                {"name": name, "samples": samples, "usable": usable, "quality": quality}
            )
    return {"items": items, "total": len(items), "root": root}


@router.get("/{device_id}/baseline")
def get_device_baseline(
    device_id: str,
    request: Request,
    user: CurrentUser,
) -> dict:
    """查看一台设备的基准线（一台设备最多一份）。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    record = emotion_store.load_record(key) if key else None
    return {
        "device_id": device_id,
        "key": key,
        "exists": bool(record),
        "record": _baseline_summary(record),
        "dims": _baseline_dims((record or {}).get("baseline")),
    }


@router.get("/{device_id}/baseline-info")
def device_baseline_info(
    device_id: str,
    request: Request,
    user: CurrentUser,
) -> dict:
    """声线基准页数据（契约 §B）：设备/绑定犯人/基线四维；无基线也返回 200。

    baseline 为 null 表示该设备还没建基线；dimensions 供前端画四维/特征表。
    """
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    record = emotion_store.load_record(key) if key else None
    baseline: Optional[Dict[str, Any]] = None
    if record:
        baseline = {
            "key": record.get("key"),
            "quality": record.get("quality") or "",
            "sample_count": int(record.get("sample_count") or 0),
            "updated_at": record.get("updated_at"),
            "created_at": record.get("created_at"),
            "source": record.get("source"),
            "dimensions": _baseline_dimensions(record),
        }
    sample_summary = baseline_samples.summary(key) if key else None
    return {
        "device": _device_brief(device),
        "inmate": _inmate_brief(device),
        "baseline": baseline,
        # 样本库摘要（页面「样本」区块用；total/usable/min_required/warning）
        "samples": (
            {
                "total": sample_summary["total"],
                "usable": sample_summary["usable"],
                "min_required": sample_summary["min_required"],
                "warning": sample_summary["warning"],
            }
            if sample_summary
            else {"total": 0, "usable": 0, "min_required": 5, "warning": None}
        ),
    }


@router.post("/{device_id}/record-baseline")
def record_device_baseline(
    device_id: str,
    request: Request,
    body: Optional[RecordBaselinePayload] = None,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """板子录制 N 秒（默认 6s）→ 建/覆盖该设备基线（契约 §B）。

    流程：边缘 GET /record?seconds=N → audio_b64（pcm_s16le/16k/mono）解成 WAV →
    emotion_baseline.extract_features + build_baseline → emotion_store.save_baseline。
    超时/边缘故障/返回格式错误分别返回 E_EDGE_TIMEOUT / E_EDGE_UNAVAILABLE /
    E_EDGE_ERROR / E_EDGE_BAD_RESPONSE；录制到静音等质量不过返回 E_RECORD_LOW_QUALITY。
    """
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    if not key:
        raise PortalError("E_INVALID", "设备缺少 node_id/IP，无法绑定基准线", 400)
    seconds = _record_seconds(body.seconds if body is not None else None)
    # 录制目标：板子 /record（边缘 ingest 未实现 /record）。
    # 现场板子地址用 WSCF_RECORD_API 配置；未配置时沿用 edge_api（兼容旧测试/部署）。
    record_api = os.environ.get("WSCF_RECORD_API") or common.get_config(request).edge_api
    payload = _call_edge_record(record_api, seconds)
    wav_bytes = _decode_record_payload(payload)
    # 兼容旧入口：单段录制直接重建基线（覆盖式）。需要「多段累积」请用
    # POST /baseline-samples/record + POST /baseline-build（页面的样本库流程）。
    try:
        features = emotion_baseline.extract_features(wav_bytes=wav_bytes)
    except Exception as exc:
        raise PortalError(
            "E_RECORD_INVALID", "录制音频解析失败：%s" % exc, 400
        ) from exc
    baseline = emotion_baseline.build_baseline([features])
    if not (baseline.get("feature_stats") or {}):
        reason = str(features.get("reason") or "样本不可用")
        raise PortalError(
            "E_RECORD_LOW_QUALITY",
            "录制样本质量不达标（%s），请重录" % reason,
            400,
        )
    record = emotion_store.save_baseline(
        key,
        baseline,
        node_id=str(device.get("node_id") or key),
        inmate_id=str(device.get("inmate_id") or ""),
        source="device-page:record",
    )
    common.audit(
        db,
        user.get("sub"),
        "device.baseline.record",
        device_id,
        {
            "key": key,
            "seconds": seconds,
            "sample_count": record.get("sample_count"),
            "quality": record.get("quality"),
        },
    )
    return {
        "ok": True,
        "device_id": device_id,
        "key": key,
        "baseline": _baseline_summary(record),
        "dimensions": _baseline_dimensions(record),
        "quality": record.get("quality"),
        "sample_count": record.get("sample_count"),
        "samples": dict(zip(("total", "usable"), baseline_samples.counts(key), strict=False)),
        "device": _device_brief(device),
        "warning": None
        if record.get("quality") == "ok"
        else "可用样本不足 5 段，基线只能作参考（quality=%s）" % record.get("quality"),
    }


@router.put("/{device_id}/baseline")
def save_device_baseline(
    device_id: str,
    body: BaselinePayload,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """校准（新建/覆盖）一台设备的基准线。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    if not key:
        raise PortalError("E_INVALID", "设备缺少 node_id/IP，无法绑定基准线", 400)

    source = str(body.source or "").strip().lower()
    origin = ""
    if source == "profile":
        name = str(body.profile or "").strip()
        if not name:
            raise PortalError("E_INVALID", "请选择要导入的档案", 400)
        folder = _demo_profile_dir(name)
        baseline_path = os.path.join(folder, "baseline.json")
        if not os.path.exists(baseline_path):
            raise PortalError("E_NOT_FOUND", "档案不存在或还没建基线：%s" % name, 404)
        try:
            with open(baseline_path, "r", encoding="utf-8") as handle:
                baseline = (json.load(handle) or {}).get("baseline")
        except (OSError, ValueError) as exc:
            raise PortalError("E_INVALID", "档案基线读取失败：%s" % exc, 400) from exc
        if not isinstance(baseline, dict):
            raise PortalError("E_INVALID", "档案基线格式不对", 400)
        origin = "profile:%s" % name
    elif source == "wav":
        files = body.files or []
        if not files:
            raise PortalError("E_INVALID", "至少上传 1 段 WAV", 400)
        if len(files) > BASELINE_MAX_FILES:
            raise PortalError("E_INVALID", "一次最多 %d 段" % BASELINE_MAX_FILES, 400)
        features: List[Dict[str, Any]] = []
        for index, item in enumerate(files):
            try:
                raw = base64.b64decode(item.b64 or "", validate=False)
            except Exception:
                raise PortalError(
                    "E_INVALID", "第 %d 段 base64 解码失败" % (index + 1), 400
                ) from None
            if not raw:
                raise PortalError("E_INVALID", "第 %d 段是空文件" % (index + 1), 400)
            if len(raw) > BASELINE_MAX_BYTES:
                raise PortalError("E_INVALID", "第 %d 段超过 %d MB" % (index + 1, BASELINE_MAX_BYTES // 1024 // 1024), 400)
            try:
                features.append(emotion_baseline.extract_features(wav_bytes=raw))
            except Exception as exc:
                raise PortalError(
                    "E_INVALID", "第 %d 段解析失败：%s" % (index + 1, exc), 400
                ) from exc
        baseline = emotion_baseline.build_baseline(features)
        origin = "upload"
    else:
        raise PortalError("E_INVALID", "source 只能是 profile 或 wav", 400)

    stats = baseline.get("feature_stats") or {}
    if not stats:
        raise PortalError("E_INVALID", "没有可用样本（检查时长/有声比/信噪比）", 400)
    record = emotion_store.save_baseline(
        key,
        baseline,
        node_id=str(device.get("node_id") or key),
        inmate_id=str(device.get("inmate_id") or ""),
        source="device-page:%s" % origin,
    )
    common.audit(
        db,
        user.get("sub"),
        "device.baseline.save",
        device_id,
        {"key": key, "source": origin, "sample_count": record.get("sample_count")},
    )
    return {
        "ok": True,
        "device_id": device_id,
        "key": key,
        "record": _baseline_summary(record),
        "dims": _baseline_dims(baseline),
        "warning": None
        if record.get("quality") == "ok"
        else "可用样本少于 5 段，基线只能作参考（quality=%s）" % record.get("quality"),
    }


@router.delete("/{device_id}/baseline")
def delete_device_baseline(
    device_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """删除设备基准线；删除后该设备不再产生偏离证据（流水线按无基线处理）。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    if not key or emotion_store.load_record(key) is None:
        raise PortalError("E_NOT_FOUND", "该设备还没有基准线", 404)
    emotion_store.delete_baseline(key)
    common.audit(db, user.get("sub"), "device.baseline.delete", device_id, {"key": key})
    return {"ok": True, "device_id": device_id, "key": key}


# ---------------------------------------------------------------------------
# 声线样本库（2026-12-09）：先追加样本、再显式建基线
#
# 为什么加：旧入口 record-baseline / PUT baseline 是覆盖式，录一段就重建 1 段基线，
# 页面看起来“永远只能录一段”。这里把「采集样本」与「建基线」拆开：
#   POST /baseline-samples/record   板子录一段 -> 追加样本（不重建基线）
#   POST /baseline-samples/upload   上传 WAV -> 追加样本
#   POST /baseline-build            用当前全部样本重建基线（显式动作）
#   POST /baseline-profile          把当前样本+基线存成可复用档案
#   DELETE /baseline-samples/{id}   删除单段；DELETE /baseline-samples 清空
# ---------------------------------------------------------------------------


class BaselineSamplesUploadPayload(BaseModel):
    """POST /api/devices/{id}/baseline-samples/upload 请求体（JSON + base64）。"""

    files: Optional[List[BaselineWavItem]] = None
    overwrite_oldest: bool = False


def _require_baseline_device(request: Request, device_id: str) -> Dict[str, Any]:
    """取设备并校验能生成基线 key；返回 device。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    if not _baseline_key(device):
        raise PortalError("E_INVALID", "设备缺少 node_id/IP，无法绑定基准线", 400)
    return device


def _samples_payload(device_id: str, key: str) -> Dict[str, Any]:
    """样本列表响应体（GET 与写操作复用）。"""
    data = baseline_samples.summary(key)
    return {
        "device_id": device_id,
        "key": key,
        "total": data["total"],
        "usable": data["usable"],
        "min_required": data["min_required"],
        "limit": baseline_samples.MAX_SAMPLES,
        "samples": data["samples"],
        "warning": data["warning"],
    }


@router.get("/{device_id}/baseline-samples")
def list_device_baseline_samples(
    device_id: str,
    request: Request,
    user: CurrentUser,
) -> dict:
    """列出该设备已存基准样本（新→旧由前端排序；此处按时间升序）。"""
    device = _require_baseline_device(request, device_id)
    return _samples_payload(device_id, _baseline_key(device))


@router.post("/{device_id}/baseline-samples/record")
def record_device_baseline_sample(
    device_id: str,
    request: Request,
    body: Optional[RecordBaselinePayload] = None,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """板子录制 N 秒（默认 6）→ 追加一段样本；不重建基线（由 baseline-build 显式触发）。"""
    device = _require_baseline_device(request, device_id)
    key = _baseline_key(device)
    seconds = _record_seconds(body.seconds if body is not None else None)
    record_api = os.environ.get("WSCF_RECORD_API") or common.get_config(request).edge_api
    payload = _call_edge_record(record_api, seconds)
    wav_bytes = _decode_record_payload(payload)
    overwrite_oldest = bool(body.overwrite_oldest) if body is not None else False
    total, _ = baseline_samples.counts(key)
    if total >= baseline_samples.MAX_SAMPLES and not overwrite_oldest:
        raise PortalError(
            "E_SAMPLE_LIMIT",
            "该设备样本已达上限 %d 段，请确认是否覆盖最早一条" % baseline_samples.MAX_SAMPLES,
            400,
        )
    try:
        sample = baseline_samples.add_sample(
            key,
            wav_bytes,
            source="device-page:record-sample",
            seconds=seconds,
            overwrite_oldest=overwrite_oldest,
        )
    except ValueError as exc:
        raise PortalError("E_RECORD_INVALID", "录制音频解析失败：%s" % exc, 400) from exc
    common.audit(
        db := common.get_db(request),
        user.get("sub"),
        "device.baseline.sample.record",
        device_id,
        {"key": key, "seconds": seconds, "sample_id": sample["sample_id"]},
    )
    result = _samples_payload(device_id, key)
    result.update({"ok": True, "device_id": device_id, "key": key, "sample": sample})
    return result


@router.post("/{device_id}/baseline-samples/upload")
def upload_device_baseline_samples(
    device_id: str,
    body: BaselineSamplesUploadPayload,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """上传 1~10 段 WAV 追加为样本（JSON + base64，单段 <= 8MB）。"""
    device = _require_baseline_device(request, device_id)
    key = _baseline_key(device)
    files = body.files or []
    if not files:
        raise PortalError("E_INVALID", "至少上传 1 段 WAV", 400)
    if len(files) > BASELINE_MAX_FILES:
        raise PortalError("E_INVALID", "一次最多 %d 段" % BASELINE_MAX_FILES, 400)
    total, _ = baseline_samples.counts(key)
    if total + len(files) > baseline_samples.MAX_SAMPLES and not body.overwrite_oldest:
        raise PortalError(
            "E_SAMPLE_LIMIT",
            "该设备样本已达上限 %d 段，请确认是否覆盖最早一条" % baseline_samples.MAX_SAMPLES,
            400,
        )
    added = 0
    failed: List[Dict[str, str]] = []
    for index, item in enumerate(files):
        name = str(item.name or ("第 %d 段" % (index + 1)))
        try:
            raw = base64.b64decode(item.b64 or "", validate=False)
        except Exception:
            failed.append({"name": name, "reason": "base64 解码失败"})
            continue
        if not raw:
            failed.append({"name": name, "reason": "空文件"})
            continue
        if len(raw) > BASELINE_MAX_BYTES:
            failed.append({"name": name, "reason": "超过 8MB"})
            continue
        try:
            baseline_samples.add_sample(
                key, raw, source="device-page:upload-sample", overwrite_oldest=body.overwrite_oldest
            )
            added += 1
        except ValueError as exc:
            failed.append({"name": name, "reason": str(exc)})
    if added == 0 and failed:
        raise PortalError(
            "E_INVALID", "全部样本入库失败：%s" % failed[0]["reason"], 400
        )
    common.audit(
        common.get_db(request),
        user.get("sub"),
        "device.baseline.sample.upload",
        device_id,
        {"key": key, "added": added, "failed": len(failed)},
    )
    result = _samples_payload(device_id, key)
    result.update({"ok": True, "device_id": device_id, "key": key, "added": added, "failed": failed})
    return result


@router.delete("/{device_id}/baseline-samples/{sample_id}")
def delete_device_baseline_sample(
    device_id: str,
    sample_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """删除一段基准样本。"""
    device = _require_baseline_device(request, device_id)
    key = _baseline_key(device)
    try:
        removed = baseline_samples.delete_sample(key, sample_id)
    except ValueError as exc:
        raise PortalError("E_INVALID", str(exc), 400) from exc
    if not removed:
        raise PortalError("E_NOT_FOUND", "样本不存在：%s" % sample_id, 404)
    common.audit(
        common.get_db(request),
        user.get("sub"),
        "device.baseline.sample.delete",
        device_id,
        {"key": key, "sample_id": sample_id},
    )
    result = _samples_payload(device_id, key)
    result.update({"ok": True, "device_id": device_id, "key": key, "sample_id": sample_id})
    return result


@router.delete("/{device_id}/baseline-samples")
def clear_device_baseline_samples(
    device_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """清空该设备全部样本（不影响已建基线）。"""
    device = _require_baseline_device(request, device_id)
    key = _baseline_key(device)
    removed = baseline_samples.clear_samples(key)
    common.audit(
        common.get_db(request),
        user.get("sub"),
        "device.baseline.sample.clear",
        device_id,
        {"key": key, "removed": removed},
    )
    result = _samples_payload(device_id, key)
    result.update({"ok": True, "device_id": device_id, "key": key, "removed": removed})
    return result


@router.post("/{device_id}/baseline-build")
def build_device_baseline(
    device_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """用当前全部样本重建该设备基线（显式动作；覆盖旧基线）。"""
    device = _require_baseline_device(request, device_id)
    key = _baseline_key(device)
    total, usable = baseline_samples.counts(key)
    if total == 0:
        raise PortalError(
            "E_BASELINE_NO_SAMPLES", "还没有样本，请先录制或上传 WAV", 400
        )
    if usable == 0:
        raise PortalError(
            "E_BASELINE_NO_SAMPLES",
            "已存 %d 段样本但都不合格（静音/过短/噪声），请重录" % total,
            400,
        )
    baseline = baseline_samples.build_baseline(key)
    if not (baseline.get("feature_stats") or {}):
        raise PortalError("E_INVALID", "样本特征为空，无法建基线", 400)
    record = emotion_store.save_baseline(
        key,
        baseline,
        node_id=str(device.get("node_id") or key),
        inmate_id=str(device.get("inmate_id") or ""),
        source="device-page:samples",
    )
    common.audit(
        common.get_db(request),
        user.get("sub"),
        "device.baseline.build",
        device_id,
        {"key": key, "sample_count": record.get("sample_count"), "quality": record.get("quality")},
    )
    return {
        "ok": True,
        "device_id": device_id,
        "key": key,
        "quality": record.get("quality"),
        "sample_count": record.get("sample_count"),
        "usable": usable,
        "total": total,
        "dimensions": _baseline_dimensions(record),
        "warning": None
        if record.get("quality") == "ok"
        else "可用样本 %d 段（<5），基线只能作参考（quality=%s）"
        % (usable, record.get("quality")),
    }


@router.post("/{device_id}/baseline-profile")
def save_device_baseline_profile(
    device_id: str,
    request: Request,
    body: Optional[BaselineProfilePayload] = None,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """把该设备当前样本+基线存成可复用档案（供其他设备 PUT baseline source=profile 导入）。"""
    device = _require_baseline_device(request, device_id)
    key = _baseline_key(device)
    total, usable = baseline_samples.counts(key)
    if total == 0:
        raise PortalError("E_BASELINE_NO_SAMPLES", "还没有样本，无法建立档案", 400)
    baseline = baseline_samples.build_baseline(key)
    if not (baseline.get("feature_stats") or {}):
        raise PortalError("E_INVALID", "样本特征为空，无法建立档案", 400)
    default_name = "%s-%s" % (
        str(device.get("device_sn") or device.get("node_id") or "device"),
        time.strftime("%Y%m%d-%H%M"),
    )
    name = str((body.name if body is not None else None) or default_name).strip()
    folder = _demo_profile_dir(name)
    os.makedirs(folder, exist_ok=True)
    # baseline.json：与 PUT baseline source=profile 的读取口径一致
    with open(os.path.join(folder, "baseline.json"), "w", encoding="utf-8") as handle:
        json.dump({"baseline": baseline}, handle, ensure_ascii=False)
    # samples.jsonl：与 GET /baseline-profiles 的统计口径一致
    features = baseline_samples.load_features(key)
    with open(os.path.join(folder, "samples.jsonl"), "w", encoding="utf-8") as handle:
        for item in features:
            handle.write(json.dumps({"features": item}, ensure_ascii=False) + "\n")
    # 原始 WAV 归档（可选，导入只依赖 baseline.json）
    try:
        src = baseline_samples.sample_dir(key)
        dst = os.path.join(folder, "samples")
        os.makedirs(dst, exist_ok=True)
        for path in src.glob("*.wav"):
            with open(path, "rb") as handle:
                raw = handle.read()
            with open(os.path.join(dst, path.name), "wb") as handle:
                handle.write(raw)
    except (OSError, ValueError):
        pass
    common.audit(
        common.get_db(request),
        user.get("sub"),
        "device.baseline.profile",
        device_id,
        {"key": key, "name": os.path.basename(folder), "samples": total},
    )
    return {
        "ok": True,
        "device_id": device_id,
        "key": key,
        "name": os.path.basename(folder),
        "samples": total,
        "usable": usable,
        "has_baseline": True,
    }
