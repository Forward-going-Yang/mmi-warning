"""监区管理接口：列表 / 详情 + v2 新增/编辑/软删。

写操作仅 root/leader；软删前校验监区仍被未删除的犯人/设备/狱警引用时返回 409 E_AREA_IN_USE。
契约见 docs/portal-api.md §4 / §11.2。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel, field_validator

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/areas", tags=["areas"])


class AreaPayload(BaseModel):
    """POST/PUT /api/areas 请求体。"""

    code: str
    name: str
    building: Optional[str] = None
    floor: Optional[str] = None
    capacity: Optional[int] = None
    description: Optional[str] = None

    @field_validator("code", "name")
    @classmethod
    def _not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("不能为空")
        return text


def _check_code_unique(db: Any, code: str, exclude_id: Optional[str] = None) -> None:
    """监区编号唯一（软删的不算）。"""
    sql = "SELECT area_id FROM prison_area WHERE code = %s AND deleted_at IS NULL"
    params: list = [code]
    if exclude_id:
        sql += " AND area_id <> %s"
        params.append(str(exclude_id))
    if db.fetch_one(sql, params) is not None:
        raise PortalError("E_DUPLICATE", "监区编号已存在", 409)


def _detail(body: AreaPayload) -> Dict[str, Any]:
    return {
        "code": body.code,
        "name": body.name,
        "building": common.clean_text(body.building),
        "floor": common.clean_text(body.floor),
        "capacity": common.parse_int_value(body.capacity, "capacity", minimum=0),
        "description": common.clean_text(body.description),
    }


@router.get("")
def list_areas(request: Request, user: CurrentUser) -> dict:
    items = common.list_areas(common.get_db(request))
    return {"items": items}


@router.post("")
def create_area(
    request: Request,
    body: AreaPayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增监区。"""
    db = common.get_db(request)
    _check_code_unique(db, body.code)
    fields = _detail(body)
    area_id = common.insert_with_id(
        db,
        "prison_area",
        "area_id",
        "A",
        2,
        lambda new_id: (
            "INSERT INTO prison_area (area_id, code, name, building, floor, "
            "capacity, description) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                new_id,
                fields["code"],
                fields["name"],
                fields["building"],
                fields["floor"],
                fields["capacity"],
                fields["description"],
            ),
        ),
    )
    common.audit(db, user.get("sub"), "area.create", area_id, fields)
    return common.get_area(db, area_id) or {}


@router.put("/{area_id}")
def update_area(
    area_id: str,
    request: Request,
    body: AreaPayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑监区。"""
    db = common.get_db(request)
    if common.get_area(db, area_id) is None:
        raise PortalError("E_NOT_FOUND", "监区不存在或已删除", 404)
    _check_code_unique(db, body.code, exclude_id=area_id)
    fields = _detail(body)
    common.execute_checked(
        db,
        "UPDATE prison_area SET code = %s, name = %s, building = %s, floor = %s, "
        "capacity = %s, description = %s WHERE area_id = %s AND deleted_at IS NULL",
        (
            fields["code"],
            fields["name"],
            fields["building"],
            fields["floor"],
            fields["capacity"],
            fields["description"],
            str(area_id),
        ),
    )
    common.audit(db, user.get("sub"), "area.update", area_id, fields)
    return common.get_area(db, area_id) or {}


@router.delete("/{area_id}")
def delete_area(
    area_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """软删监区；仍有未删除的犯人/设备/狱警时 409 E_AREA_IN_USE。"""
    db = common.get_db(request)
    if common.get_area(db, area_id) is None:
        raise PortalError("E_NOT_FOUND", "监区不存在或已删除", 404)
    row = db.fetch_one(
        "SELECT "
        "(SELECT COUNT(*) FROM inmate WHERE area_id = %s AND deleted_at IS NULL) "
        "AS inmates, "
        "(SELECT COUNT(*) FROM device WHERE area_id = %s AND deleted_at IS NULL) "
        "AS devices, "
        "(SELECT COUNT(*) FROM staff_area sa JOIN staff s "
        " ON s.staff_id = sa.staff_id WHERE sa.area_id = %s "
        " AND s.deleted_at IS NULL) AS staff",
        (str(area_id), str(area_id), str(area_id)),
    ) or {}
    used = {
        key: int(common.int_or_none(row.get(key)) or 0)
        for key in ("inmates", "devices", "staff")
    }
    if any(used.values()):
        raise PortalError(
            "E_AREA_IN_USE",
            "监区仍有未删除的犯人/设备/狱警，无法删除",
            409,
        )
    common.execute_checked(
        db,
        "UPDATE prison_area SET deleted_at = %s "
        "WHERE area_id = %s AND deleted_at IS NULL",
        (common.now_ms(), str(area_id)),
    )
    common.audit(db, user.get("sub"), "area.delete", area_id, used)
    return {"ok": True}


@router.get("/{area_id}")
def area_detail(area_id: str, request: Request, user: CurrentUser) -> dict:
    db = common.get_db(request)
    area = common.get_area(db, area_id)
    if area is None:
        raise PortalError("E_NOT_FOUND", "监区不存在或已删除", 404)
    return {
        "area": area,
        "staff": common.list_staff(db, area_id=area_id, user=user),
        "cells": common.list_cells(db, area_id=area_id),
        "inmates": common.list_inmates(db, area_id=area_id),
        "devices": common.list_devices(db, area_id=area_id),
    }
