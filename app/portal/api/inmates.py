"""犯人管理接口：列表 / 下拉选项 / 详情 + v2 新增/编辑/软删。

写操作仅 root/leader；软删前校验仍绑定未删除设备时返回 409 E_INMATE_HAS_DEVICE。
契约见 docs/portal-api.md §5 / §11.3。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/inmates", tags=["inmates"])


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
    room: Optional[str] = None
    bed: Optional[str] = None
    risk_level: Optional[str] = None
    status: Optional[str] = None

    @field_validator("inmate_no", "name")
    @classmethod
    def _not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("不能为空")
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


def _fields(db: Any, body: InmatePayload) -> Dict[str, Any]:
    """请求体 -> 数据库字段（含日期/监区校验）。"""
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
        "area_id": _resolve_area_id(db, body.area_id),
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


@router.get("")
def list_inmates(
    request: Request,
    user: CurrentUser,
    q: Optional[str] = Query(default=None, description="按姓名/编号/ID 模糊搜索"),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
) -> dict:
    items = common.list_inmates(common.get_db(request), q=q, area_id=area_id)
    return {"items": items, "total": len(items)}


@router.get("/options")
def inmate_options(request: Request, user: CurrentUser) -> dict:
    """设备改绑下拉：只返回未删除犯人的常用字段。"""
    rows = common.get_db(request).fetch_all(
        "SELECT i.inmate_id, i.inmate_no, i.name, a.name AS area_name "
        "FROM inmate i LEFT JOIN prison_area a ON a.area_id = i.area_id "
        "WHERE i.deleted_at IS NULL "
        "ORDER BY a.code NULLS LAST, i.inmate_no"
    )
    items = [
        {
            "inmate_id": row.get("inmate_id"),
            "inmate_no": row.get("inmate_no"),
            "name": row.get("name"),
            "area_name": row.get("area_name"),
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
            "crime, sentence_start, sentence_end, area_id, room, bed, risk_level, "
            "status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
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
    fields = _fields(db, body)
    common.execute_checked(
        db,
        "UPDATE inmate SET inmate_no = %s, name = %s, gender = %s, "
        "birth_date = %s, crime = %s, sentence_start = %s, sentence_end = %s, "
        "area_id = %s, room = %s, bed = %s, risk_level = %s, status = %s "
        "WHERE inmate_id = %s AND deleted_at IS NULL",
        (
            fields["inmate_no"],
            fields["name"],
            fields["gender"],
            fields["birth_date"],
            fields["crime"],
            fields["sentence_start"],
            fields["sentence_end"],
            fields["area_id"],
            fields["room"],
            fields["bed"],
            fields["risk_level"],
            fields["status"],
            str(inmate_id),
        ),
    )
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
