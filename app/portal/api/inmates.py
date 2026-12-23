"""犯人管理接口：列表 / 下拉选项 / 详情 + v2 新增/编辑/软删。

写操作仅 root/leader；软删前校验仍绑定未删除设备时返回 409 E_INMATE_HAS_DEVICE。
契约见 docs/portal-api.md §5 / §11.3。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/inmates", tags=["inmates"])

logger = logging.getLogger(__name__)

#：防测试/垃圾数据混入：姓名至少 2 字且含中文；编号 6–12 位数字。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_INMATE_NO_RE = re.compile(r"^\d{6,12}$")


class InmatePayload(BaseModel):
    """POST/PUT /api/inmates 请求体（日期为 YYYY-MM-DD）。"""

    inmate_no: str
    name: str
    gender: Optional[str] = None
    birth_date: Optional[str] = None
    crime: Optional[str] = None
    sentence_start: Optional[str] = None
    sentence_end: Optional[str] = None
    area_id: Optional[str] = None
    #: v4：监室（cell）。传入时 area_id 由 cell 自动推导，可省略 area_id。
    cell_id: Optional[str] = None
    room: Optional[str] = None
    bed: Optional[str] = None
    risk_level: Optional[str] = None
    status: Optional[str] = None

    @field_validator("inmate_no")
    @classmethod
    def _check_inmate_no(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not _INMATE_NO_RE.fullmatch(text):
            raise ValueError("犯人编号需为 6-12 位数字")
        return text

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: Any) -> str:
        text = str(value or "").strip()
        if len(text) < 2 or not _CJK_RE.search(text):
            raise ValueError("姓名需包含中文且至少 2 个字")
        return text


def _check_inmate_no_unique(
    db: Any, inmate_no: str, exclude_id: Optional[str] = None
) -> None:
    """犯人编号唯一（软删的不算）。"""
    sql = "SELECT inmate_id FROM inmate WHERE inmate_no = %s AND deleted_at IS NULL"
    params: list = [inmate_no]
    if exclude_id:
        sql += " AND inmate_id <> %s"
        params.append(str(exclude_id))
    if db.fetch_one(sql, params) is not None:
        raise PortalError("E_DUPLICATE", "犯人编号已存在", 409)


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


def _resolve_cell_id(db: Any, value: Any) -> Optional[Dict[str, Any]]:
    """校验 cell_id 存在且未删除；返回 cell 行（含 area_id），空 -> None。"""
    cell_id = common.clean_text(value)
    if not cell_id:
        return None
    row = db.fetch_one(
        "SELECT c.cell_id, c.area_id, c.name FROM cell c "
        "JOIN prison_area a ON a.area_id = c.area_id "
        "WHERE c.cell_id = %s AND c.deleted_at IS NULL AND a.deleted_at IS NULL",
        (cell_id,),
    )
    if row is None:
        raise PortalError(
            "E_INVALID_PAYLOAD", "监室不存在或已删除：%s" % cell_id, 400
        )
    return row


def _fields(db: Any, body: InmatePayload) -> Dict[str, Any]:
    """请求体 -> 数据库字段（含日期/监区/监室校验；有监室时 area_id 由监室推导）。"""
    cell = _resolve_cell_id(db, body.cell_id)
    if cell is not None:
        # 契约 §A：cell 内的监区是唯一事实，忽略/覆盖请求里的 area_id
        area_id = common.clean_text(cell.get("area_id")) or _resolve_area_id(
            db, body.area_id
        )
    else:
        area_id = _resolve_area_id(db, body.area_id)
    return {
        "inmate_no": body.inmate_no,
        "name": body.name,
        "gender": common.clean_text(body.gender),
        "birth_date": common.parse_date_value(body.birth_date, "birth_date"),
        "crime": common.clean_text(body.crime),
        "sentence_start": common.parse_date_value(
            body.sentence_start, "sentence_start"
        ),
        "sentence_end": common.parse_date_value(body.sentence_end, "sentence_end"),
        "area_id": area_id,
        "cell_id": common.clean_text(cell.get("cell_id")) if cell else None,
        "room": common.clean_text(body.room),
        "bed": common.clean_text(body.bed),
        "risk_level": common.clean_text(body.risk_level),
        "status": common.clean_text(body.status) or "in_custody",
    }


def _audit_detail(fields: Dict[str, Any]) -> Dict[str, Any]:
    detail = dict(fields)
    for key in ("birth_date", "sentence_start", "sentence_end"):
        value = detail.get(key)
        detail[key] = value.isoformat() if hasattr(value, "isoformat") else value
    return detail


def _sync_device_after_transfer(
    db: Any,
    inmate_id: str,
    current: Dict[str, Any],
    fields: Dict[str, Any],
) -> None:
    """犯人换监/换床后让已绑定设备跟随（需求 §2.1 规则 5，b 方案）。

    只在监区/监室/床位发生变化时触发：绑定保留，同步设备 area/cell/location，
    node_id 不变，写 audit_log(action=device.follow_transfer, actor=系统)。
    设备跟随失败不阻断犯人编辑（旧库未迁移时仍可正常保存），只记 warning。
    """
    old = (
        common.clean_text(current.get("area_id")),
        common.clean_text(current.get("cell_id")),
        common.clean_text(current.get("bed")),
    )
    new = (
        common.clean_text(fields.get("area_id")),
        common.clean_text(fields.get("cell_id")),
        common.clean_text(fields.get("bed")),
    )
    if old == new:
        return
    try:
        # 延迟导入：devices 模块体量较大（含基线与探测依赖），避免模块加载互相影响
        from . import devices as devices_api

        devices_api.follow_inmate_transfer(
            db,
            inmate_id,
            old_area_id=old[0],
            old_cell_id=old[1],
            old_bed=old[2],
            new_area_id=new[0],
            new_cell_id=new[1],
            new_bed=new[2],
        )
    except Exception as exc:  # 设备跟随失败不影响犯人数据保存
        logger.warning("犯人换监后设备跟随失败 inmate=%s: %s", inmate_id, exc)


@router.get("")
def list_inmates(
    request: Request,
    user: CurrentUser,
    q: Optional[str] = Query(default=None, description="按姓名/编号/ID 模糊搜索"),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
    cell_id: Optional[str] = Query(default=None, description="按监室过滤"),
) -> dict:
    items = common.list_inmates(
        common.get_db(request), q=q, area_id=area_id, cell_id=cell_id
    )
    return {"items": items, "total": len(items)}


@router.get("/options")
def inmate_options(request: Request, user: CurrentUser) -> dict:
    """设备改绑下拉：只返回未删除犯人的常用字段。"""
    rows = common.get_db(request).fetch_all(
        "SELECT i.inmate_id, i.inmate_no, i.name, i.cell_id, "
        "a.name AS area_name, c.name AS cell_name "
        "FROM inmate i LEFT JOIN prison_area a ON a.area_id = i.area_id "
        "LEFT JOIN cell c ON c.cell_id = i.cell_id AND c.deleted_at IS NULL "
        "WHERE i.deleted_at IS NULL "
        "ORDER BY a.code NULLS LAST, i.inmate_no"
    )
    items = [
        {
            "inmate_id": row.get("inmate_id"),
            "inmate_no": row.get("inmate_no"),
            "name": row.get("name"),
            "area_name": row.get("area_name"),
            "cell_id": row.get("cell_id"),
            "cell_name": row.get("cell_name"),
        }
        for row in rows
    ]
    return {"items": items}


@router.post("")
def create_inmate(
    request: Request,
    body: InmatePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增犯人。"""
    db = common.get_db(request)
    _check_inmate_no_unique(db, body.inmate_no)
    fields = _fields(db, body)
    inmate_id = common.insert_with_id(
        db,
        "inmate",
        "inmate_id",
        "P",
        3,
        lambda new_id: (
            "INSERT INTO inmate (inmate_id, inmate_no, name, gender, birth_date, "
            "crime, sentence_start, sentence_end, area_id, cell_id, room, bed, "
            "risk_level, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s)",
            (
                new_id,
                fields["inmate_no"],
                fields["name"],
                fields["gender"],
                fields["birth_date"],
                fields["crime"],
                fields["sentence_start"],
                fields["sentence_end"],
                fields["area_id"],
                fields["cell_id"],
                fields["room"],
                fields["bed"],
                fields["risk_level"],
                fields["status"],
            ),
        ),
    )
    common.audit(db, user.get("sub"), "inmate.create", inmate_id, _audit_detail(fields))
    return common.get_inmate(db, inmate_id) or {}


@router.put("/{inmate_id}")
def update_inmate(
    inmate_id: str,
    request: Request,
    body: InmatePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑犯人。"""
    db = common.get_db(request)
    if common.get_inmate(db, inmate_id) is None:
        raise PortalError("E_NOT_FOUND", "犯人不存在或已删除", 404)
    _check_inmate_no_unique(db, body.inmate_no, exclude_id=inmate_id)
    current = common.get_inmate(db, inmate_id) or {}
    fields = _fields(db, body)
    # 兼容旧前端/旧缓存：PUT 未显式提供 cell_id 时保留原监室，避免静默清空
    if "cell_id" not in getattr(body, "model_fields_set", set()):
        fields["cell_id"] = current.get("cell_id")
    # 契约 §A：监室所属监区是唯一事实。旧前端只改 area_id 时以监室监区为准，
    # 避免 inmate.area_id 与 cell_id 不一致，并进而写坏换监跟随后的设备位置。
    if fields.get("cell_id"):
        cell_row = _resolve_cell_id(db, fields["cell_id"])
        if cell_row is not None:
            fields["area_id"] = (
                common.clean_text(cell_row.get("area_id")) or fields["area_id"]
            )
    common.execute_checked(
        db,
        "UPDATE inmate SET inmate_no = %s, name = %s, gender = %s, "
        "birth_date = %s, crime = %s, sentence_start = %s, sentence_end = %s, "
        "area_id = %s, cell_id = %s, room = %s, bed = %s, risk_level = %s, "
        "status = %s WHERE inmate_id = %s AND deleted_at IS NULL",
        (
            fields["inmate_no"],
            fields["name"],
            fields["gender"],
            fields["birth_date"],
            fields["crime"],
            fields["sentence_start"],
            fields["sentence_end"],
            fields["area_id"],
            fields["cell_id"],
            fields["room"],
            fields["bed"],
            fields["risk_level"],
            fields["status"],
            str(inmate_id),
        ),
    )
    # 换监跟随：绑定保留，设备 area/cell/location 同步到新监室/床位（node_id 不变）
    _sync_device_after_transfer(db, inmate_id, current, fields)
    common.audit(
        db, user.get("sub"), "inmate.update", inmate_id, _audit_detail(fields)
    )
    return common.get_inmate(db, inmate_id) or {}


@router.delete("/{inmate_id}")
def delete_inmate(
    inmate_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """软删犯人；仍绑定未删除设备时 409 E_INMATE_HAS_DEVICE。"""
    db = common.get_db(request)
    if common.get_inmate(db, inmate_id) is None:
        raise PortalError("E_NOT_FOUND", "犯人不存在或已删除", 404)
    bound = db.fetch_one(
        "SELECT device_id FROM device "
        "WHERE inmate_id = %s AND deleted_at IS NULL LIMIT 1",
        (str(inmate_id),),
    )
    if bound is not None:
        raise PortalError(
            "E_INMATE_HAS_DEVICE",
            "犯人仍绑定设备（%s），请先解绑" % bound.get("device_id"),
            409,
        )
    common.execute_checked(
        db,
        "UPDATE inmate SET deleted_at = %s "
        "WHERE inmate_id = %s AND deleted_at IS NULL",
        (common.now_ms(), str(inmate_id)),
    )
    common.audit(
        db, user.get("sub"), "inmate.delete", inmate_id, {"deleted": True}
    )
    return {"ok": True}


@router.get("/{inmate_id}")
def inmate_detail(inmate_id: str, request: Request, user: CurrentUser) -> dict:
    db = common.get_db(request)
    inmate = common.get_inmate(db, inmate_id)
    if inmate is None:
        raise PortalError("E_NOT_FOUND", "犯人不存在或已删除", 404)
    return {
        "inmate": inmate,
        "recent_messages": common.list_inmate_messages(db, inmate_id, limit=20),
        "recent_verdicts": common.list_inmate_verdicts(db, inmate_id, limit=20),
    }
