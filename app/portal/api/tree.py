"""监室（cell）与层级树接口（2026-12-07 契约 §A）。

路由（挂在 /api 下，main.py 统一 include；本模块 router 不带 prefix）：
- GET    /api/cells?area_id=      监室列表（含在押人数）
- POST   /api/cells               新增监室（root/leader）
- GET    /api/cells/{cell_id}     监室详情（含该监室犯人）
- PUT    /api/cells/{cell_id}     编辑监室（root/leader，部分字段）
- DELETE /api/cells/{cell_id}     软删监室；仍有关联犯人时 409 E_CELL_NOT_EMPTY
- GET    /api/tree                监区→监室→犯人 三级树（大屏 8502 免登录使用）

数据约定：public.cell 软删（deleted_at）；同一监区内未删除监室名唯一；
inmate.cell_id 指向监室，inmate.area_id 由后端按监室推导（见 inmates.py）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from ..auth import RequireManager
from ..errors import PortalError
from . import common

#: 不带 prefix：main.py 用同一个 /api router 直接 include，路径见模块 docstring。
router = APIRouter(tags=["cells", "tree"])

CELL_PREFIX = "C"
CELL_ID_WIDTH = 3


class CellCreatePayload(BaseModel):
    """POST /api/cells 请求体。"""

    area_id: str
    name: str
    capacity: Optional[int] = None
    status: Optional[str] = None

    @field_validator("area_id", "name")
    @classmethod
    def _not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("不能为空")
        return text


class CellUpdatePayload(BaseModel):
    """PUT /api/cells/{id} 请求体（未出现的字段保持原值）。"""

    name: Optional[str] = None
    capacity: Optional[int] = None
    status: Optional[str] = None


# ---------- 校验辅助 ----------


def _resolve_area(db: Any, value: Any) -> str:
    """校验监区存在且未删除。"""
    area_id = common.clean_text(value)
    if not area_id:
        raise PortalError("E_INVALID_PAYLOAD", "监区必填", 400)
    row = db.fetch_one(
        "SELECT area_id FROM prison_area WHERE area_id = %s AND deleted_at IS NULL",
        (area_id,),
    )
    if row is None:
        raise PortalError(
            "E_INVALID_PAYLOAD", "监区不存在或已删除：%s" % area_id, 400
        )
    return area_id


def _check_name_unique(
    db: Any, area_id: str, name: str, exclude_cell_id: Optional[str] = None
) -> None:
    """同一监区内未删除监室名唯一。"""
    sql = (
        "SELECT cell_id FROM cell "
        "WHERE area_id = %s AND name = %s AND deleted_at IS NULL"
    )
    params: List[Any] = [area_id, name]
    if exclude_cell_id:
        sql += " AND cell_id <> %s"
        params.append(str(exclude_cell_id))
    if db.fetch_one(sql, params) is not None:
        raise PortalError("E_DUPLICATE", "该监区下监室名称已存在", 409)


def _cell_or_404(db: Any, cell_id: str) -> Dict[str, Any]:
    cell = common.get_cell(db, cell_id)
    if cell is None:
        raise PortalError("E_NOT_FOUND", "监室不存在或已删除", 404)
    return cell


def _status_value(value: Any, default: str = "normal") -> str:
    return common.clean_text(value) or default


# ---------- 监室 CRUD ----------


@router.get("/cells")
def list_cells(
    request: Request,
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
) -> dict:
    """监室列表（含在押人数）；软删的不返回。"""
    items = common.list_cells(common.get_db(request), area_id=area_id)
    return {"items": items, "total": len(items)}


@router.post("/cells")
def create_cell(
    request: Request,
    body: CellCreatePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增监室：area 必填且存在，同监区内名称唯一。"""
    db = common.get_db(request)
    area_id = _resolve_area(db, body.area_id)
    name = common.require_text(body.name, "监室名称")
    capacity = common.parse_int_value(body.capacity, "capacity", minimum=0)
    status = _status_value(body.status)
    _check_name_unique(db, area_id, name)
    cell_id = common.insert_with_id(
        db,
        "cell",
        "cell_id",
        CELL_PREFIX,
        CELL_ID_WIDTH,
        lambda new_id: (
            "INSERT INTO cell (cell_id, area_id, name, capacity, status) "
            "VALUES (%s, %s, %s, %s, %s)",
            (new_id, area_id, name, capacity, status),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "cell.create",
        cell_id,
        {"area_id": area_id, "name": name, "capacity": capacity, "status": status},
    )
    return common.get_cell(db, cell_id) or {}


@router.get("/cells/{cell_id}")
def cell_detail(cell_id: str, request: Request) -> dict:
    """监室详情：监室字段 + 该监室犯人。"""
    db = common.get_db(request)
    cell = _cell_or_404(db, cell_id)
    return {"cell": cell, "inmates": common.list_inmates(db, cell_id=cell_id)}


@router.put("/cells/{cell_id}")
def update_cell(
    cell_id: str,
    request: Request,
    body: CellUpdatePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑监室（部分字段）：name/capacity/status 未传或为 null 时保留原值。"""
    db = common.get_db(request)
    current = _cell_or_404(db, cell_id)
    provided = set(body.model_fields_set)

    area_id = str(current.get("area_id") or "")
    name = str(current.get("name") or "")
    capacity = current.get("capacity")
    status = str(current.get("status") or "normal")
    if "name" in provided:
        name = common.require_text(body.name, "监室名称")
        if name != current.get("name"):
            _check_name_unique(db, area_id, name, exclude_cell_id=cell_id)
    if "capacity" in provided:
        capacity = common.parse_int_value(body.capacity, "capacity", minimum=0)
    if "status" in provided:
        status = _status_value(body.status)
    common.execute_checked(
        db,
        "UPDATE cell SET name = %s, capacity = %s, status = %s "
        "WHERE cell_id = %s AND deleted_at IS NULL",
        (name, capacity, status, str(cell_id)),
    )
    common.audit(
        db,
        user.get("sub"),
        "cell.update",
        cell_id,
        {"area_id": area_id, "name": name, "capacity": capacity, "status": status},
    )
    return common.get_cell(db, cell_id) or {}


@router.delete("/cells/{cell_id}")
def delete_cell(
    cell_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """软删监室；仍有未删除犯人时 409 E_CELL_NOT_EMPTY。"""
    db = common.get_db(request)
    _cell_or_404(db, cell_id)
    row = db.fetch_one(
        "SELECT COUNT(*) AS inmates FROM inmate "
        "WHERE cell_id = %s AND deleted_at IS NULL",
        (str(cell_id),),
    ) or {}
    count = int(common.int_or_none(row.get("inmates")) or 0)
    if count:
        raise PortalError(
            "E_CELL_NOT_EMPTY",
            "监室仍有 %d 名未删除犯人，无法删除" % count,
            409,
        )
    # 条件更新 + NOT EXISTS：与"犯人分配进来"并发时不会误删有人的监室
    updated = common.execute_checked(
        db,
        "UPDATE cell SET deleted_at = %s WHERE cell_id = %s AND deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM inmate i WHERE i.cell_id = %s AND i.deleted_at IS NULL)",
        (common.now_ms(), str(cell_id), str(cell_id)),
    )
    if not updated:
        row = db.fetch_one(
            "SELECT COUNT(*) AS inmates FROM inmate WHERE cell_id = %s AND deleted_at IS NULL",
            (str(cell_id),),
        ) or {}
        count = int(common.int_or_none(row.get("inmates")) or 0)
        if count:
            raise PortalError(
                "E_CELL_NOT_EMPTY",
                "监室仍有 %d 名未删除犯人，无法删除" % count,
                409,
            )
        raise PortalError("E_NOT_FOUND", "监室不存在或已删除", 404)
    common.audit(db, user.get("sub"), "cell.delete", cell_id, {"deleted": True})
    return {"ok": True}


# ---------- 层级树 ----------


def build_tree(db: Any) -> List[Dict[str, Any]]:
    """监区→监室→犯人 三级树（只含未删除数据；未分配监室的犯人不进树）。"""
    area_rows = db.fetch_all(
        "SELECT area_id, code, name FROM prison_area "
        "WHERE deleted_at IS NULL ORDER BY code"
    ) or []
    cell_rows = db.fetch_all(
        "SELECT cell_id, area_id, name, status FROM cell "
        "WHERE deleted_at IS NULL ORDER BY name"
    ) or []
    inmate_rows = db.fetch_all(
        "SELECT inmate_id, inmate_no, name, status, risk_level, cell_id "
        "FROM inmate WHERE deleted_at IS NULL ORDER BY inmate_no"
    ) or []

    inmates_by_cell: Dict[str, List[Dict[str, Any]]] = {}
    for row in inmate_rows:
        cell_id = str(row.get("cell_id") or "").strip()
        if not cell_id:
            continue
        inmates_by_cell.setdefault(cell_id, []).append(
            {
                "inmate_id": row.get("inmate_id"),
                "inmate_no": row.get("inmate_no"),
                "name": row.get("name"),
                "status": row.get("status"),
                "risk_level": row.get("risk_level"),
            }
        )

    cells_by_area: Dict[str, List[Dict[str, Any]]] = {}
    for row in cell_rows:
        area_id = str(row.get("area_id") or "").strip()
        cell_id = str(row.get("cell_id") or "").strip()
        if not area_id or not cell_id:
            continue
        cells_by_area.setdefault(area_id, []).append(
            {
                "cell_id": cell_id,
                "name": row.get("name"),
                "status": str(row.get("status") or "normal"),
                "inmates": inmates_by_cell.get(cell_id, []),
            }
        )

    tree: List[Dict[str, Any]] = []
    for row in area_rows:
        area_id = str(row.get("area_id") or "").strip()
        tree.append(
            {
                "area_id": area_id,
                "code": row.get("code"),
                "name": row.get("name"),
                "cells": cells_by_area.get(area_id, []),
            }
        )
    return tree


@router.get("/tree")
def get_tree(request: Request) -> list:
    """监区→监室→犯人 三级树（大屏左侧树使用；与 /api/cells GET 同为免登录）。"""
    return build_tree(common.get_db(request))
