"""狱警管理接口：列表 / 详情（逐级下钻）+ v2 新增/编辑/软删。

写操作仅 root/leader，全部软删（deleted_at）并写 audit_log；列表/详情默认过滤软删。
契约见 docs/portal-api.md §3 / §11.1。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import psycopg
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/staff", tags=["staff"])


class StaffPayload(BaseModel):
    """POST/PUT /api/staff 请求体（POST/PUT 同构）。"""

    police_no: str
    name: str
    gender: Optional[str] = None
    rank: Optional[str] = None
    role: Optional[str] = None
    phone: Optional[str] = None
    status: Optional[str] = None
    area_ids: Optional[List[str]] = None
    primary_area_id: Optional[str] = None

    @field_validator("police_no", "name")
    @classmethod
    def _not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("不能为空")
        return text


def _check_police_no_unique(db: Any, police_no: str, exclude_id: Optional[str] = None) -> None:
    """警号唯一（软删的不算）。"""
    sql = "SELECT staff_id FROM staff WHERE police_no = %s AND deleted_at IS NULL"
    params: List[Any] = [police_no]
    if exclude_id:
        sql += " AND staff_id <> %s"
        params.append(str(exclude_id))
    if db.fetch_one(sql, params) is not None:
        raise PortalError("E_DUPLICATE", "警号已存在", 409)


def _update_audit_detail(body: StaffPayload, area_ids: List[str], primary: Optional[str]) -> Dict[str, Any]:
    return {
        "police_no": body.police_no,
        "name": body.name,
        "role": body.role,
        "status": body.status,
        "area_ids": area_ids,
        "primary_area_id": primary,
    }


@router.get("")
def list_staff(
    request: Request,
    user: CurrentUser,
    q: Optional[str] = Query(default=None, description="按姓名/警号/ID 模糊搜索"),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
) -> dict:
    items = common.list_staff(
        common.get_db(request), q=q, area_id=area_id, user=user
    )
    return {"items": items, "total": len(items)}


@router.post("")
def create_staff(
    request: Request,
    body: StaffPayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增狱警（含管理监区）。"""
    db = common.get_db(request)
    _check_police_no_unique(db, body.police_no)
    area_ids, primary = common.normalize_staff_areas(
        db, body.area_ids, body.primary_area_id
    )
    profile = (
        common.clean_text(body.gender),
        common.clean_text(body.rank),
        common.clean_text(body.role),
        common.clean_text(body.phone),
        common.clean_text(body.status) or "on_duty",
    )
    staff_id = ""
    for _ in range(4):
        candidate = common.next_id(db, "staff", "staff_id", "S", 3)
        try:
            with db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO staff (staff_id, police_no, name, gender, rank, "
                        "role, phone, status, joined_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (candidate, body.police_no, body.name) + profile
                        + (common.now_ms(),),
                    )
                    common.write_staff_areas(cur, candidate, area_ids, primary)
            staff_id = candidate
            break
        except psycopg.errors.UniqueViolation as exc:
            if common.is_pk_conflict(exc, "staff"):
                continue
            raise common.duplicate_error(exc) from exc
        except psycopg.errors.ForeignKeyViolation as exc:
            raise PortalError("E_INVALID_PAYLOAD", "关联对象不存在或已删除", 400) from exc
    if not staff_id:
        raise PortalError("E_DUPLICATE", "编号生成冲突，请重试", 409)
    common.audit(
        db,
        user.get("sub"),
        "staff.create",
        staff_id,
        _update_audit_detail(body, area_ids, primary),
    )
    return common.get_staff(db, staff_id, user=user) or {}


@router.put("/{staff_id}")
def update_staff(
    staff_id: str,
    request: Request,
    body: StaffPayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑狱警（staff_area 全量替换）。"""
    db = common.get_db(request)
    current = common.get_staff(db, staff_id)
    if current is None:
        raise PortalError("E_NOT_FOUND", "狱警不存在或已删除", 404)
    # 脱敏视图回写防御：非 root 不接受含 * 的占位值，避免把 "张*"/"900***" 写回库
    if not common.staff_is_unmasked(user):
        masked_fields = [
            label
            for field, label in (("name", "姓名"), ("police_no", "警号"), ("phone", "手机"))
            if "*" in str(getattr(body, field, "") or "")
        ]
        if masked_fields:
            raise PortalError(
                "E_MASKED_INPUT",
                "脱敏视图不可编辑（%s），请使用 root 账号" % "、".join(masked_fields),
                400,
            )
    _check_police_no_unique(db, body.police_no, exclude_id=staff_id)
    primary_row = db.fetch_one(
        "SELECT area_id FROM staff_area WHERE staff_id = %s AND is_primary LIMIT 1",
        (str(staff_id),),
    )
    fallback_primary = (primary_row or {}).get("area_id")
    area_ids, primary = common.normalize_staff_areas(
        db, body.area_ids, body.primary_area_id, fallback_primary
    )
    try:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE staff SET police_no = %s, name = %s, gender = %s, "
                    "rank = %s, role = %s, phone = %s, status = %s "
                    "WHERE staff_id = %s AND deleted_at IS NULL",
                    (
                        body.police_no,
                        body.name,
                        common.clean_text(body.gender),
                        common.clean_text(body.rank),
                        common.clean_text(body.role),
                        common.clean_text(body.phone),
                        common.clean_text(body.status) or "on_duty",
                        str(staff_id),
                    ),
                )
                common.write_staff_areas(cur, str(staff_id), area_ids, primary)
    except psycopg.errors.UniqueViolation as exc:
        raise common.duplicate_error(exc) from exc
    except psycopg.errors.ForeignKeyViolation as exc:
        raise PortalError("E_INVALID_PAYLOAD", "关联对象不存在或已删除", 400) from exc
    common.audit(
        db,
        user.get("sub"),
        "staff.update",
        staff_id,
        _update_audit_detail(body, area_ids, primary),
    )
    return common.get_staff(db, staff_id, user=user) or {}


@router.delete("/{staff_id}")
def delete_staff(
    staff_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """软删狱警。"""
    db = common.get_db(request)
    if common.get_staff(db, staff_id) is None:
        raise PortalError("E_NOT_FOUND", "狱警不存在或已删除", 404)
    common.execute_checked(
        db,
        "UPDATE staff SET deleted_at = %s WHERE staff_id = %s AND deleted_at IS NULL",
        (common.now_ms(), str(staff_id)),
    )
    common.audit(db, user.get("sub"), "staff.delete", staff_id, {"deleted": True})
    return {"ok": True}


@router.get("/{staff_id}")
def staff_detail(staff_id: str, request: Request, user: CurrentUser) -> dict:
    db = common.get_db(request)
    brief = common.get_staff(db, staff_id, user=user)
    if brief is None:
        raise PortalError("E_NOT_FOUND", "狱警不存在或已删除", 404)
    areas_out = []
    for area in common.staff_areas(db, staff_id):
        areas_out.append(
            {
                "area_id": area.get("area_id"),
                "code": area.get("code"),
                "name": area.get("name"),
                "inmates": common.list_inmates(db, area_id=area.get("area_id")),
                "devices": common.list_devices(
                    db,
                    area_id=area.get("area_id"),
                    unbound_only=True,
                    with_inmate=False,
                ),
            }
        )
    result = dict(brief)
    result["areas"] = areas_out
    return result
