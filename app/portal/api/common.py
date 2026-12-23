"""API 公共查询与序列化辅助：集中 SQL 映射，保持各路由字段与 docs/portal-api.md 一致。"""

from __future__ import annotations

import ipaddress
import json
import logging
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import psycopg
from fastapi import Request

from ..config import PortalConfig
from ..db import PortalDB
from ..errors import PortalError

logger = logging.getLogger(__name__)

DAY_MS = 24 * 60 * 60 * 1000


# ---------- 基础工具 ----------


def now_ms() -> int:
    """当前 Unix 毫秒时间戳。"""
    import time

    return int(time.time() * 1000)


def date_str(value: Any) -> Optional[str]:
    """DATE/DATETIME -> YYYY-MM-DD 字符串。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def int_or_none(value: Any) -> Optional[int]:
    """安全转 int；None/非法值返回 None。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def acoustic_tags_list(value: Any) -> List[Any]:
    """JSONB acoustic_tags -> 数组（缺字段/None/坏值均返回 []，保证前端拿到数组）。"""
    if not value:
        return []
    data = value
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, list):
        return []
    return list(data)


def slang_list(value: Any) -> List[Dict[str, str]]:
    """JSONB slang -> [{term, meaning}]（最多 3 条，防御性解析）。"""
    if not value:
        return []
    data = value
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, list):
        return []
    items: List[Dict[str, str]] = []
    seen = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        if not term or term in seen:
            continue
        seen.add(term)
        items.append({"term": term, "meaning": str(item.get("meaning") or "")})
        if len(items) >= 3:
            break
    return items


# ---------- 参数校验 ----------


def clean_text(value: Any) -> Optional[str]:
    """None/空白字符串 -> None；否则返回去首尾空白的文本。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def require_text(value: Any, label: str) -> str:
    """必填文本；缺失时抛 E_INVALID_PAYLOAD。"""
    text = clean_text(value)
    if not text:
        raise PortalError("E_INVALID_PAYLOAD", "%s 必填" % label, 400)
    return text


def normalize_ipv4(value: Any) -> str:
    """校验并规范化 IPv4（拒绝非法地址，返回 x.x.x.x 形式）。"""
    text = require_text(value, "IP 地址")
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "IP 地址格式不合法：%s" % text, 400
        ) from exc


def parse_date_value(value: Any, label: str) -> Optional[date]:
    """YYYY-MM-DD -> date；None/空 -> None；非法格式抛 E_INVALID_PAYLOAD。"""
    text = clean_text(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "%s 需为 YYYY-MM-DD 日期" % label, 400
        ) from exc


def parse_int_value(
    value: Any, label: str, minimum: Optional[int] = None
) -> Optional[int]:
    """可空整数校验；非法值抛 E_INVALID_PAYLOAD。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PortalError("E_INVALID_PAYLOAD", "%s 需为整数" % label, 400) from exc
    if minimum is not None and number < minimum:
        raise PortalError(
            "E_INVALID_PAYLOAD", "%s 不能小于 %d" % (label, minimum), 400
        )
    return number


# ---------- 数据库写入辅助 ----------

# 唯一索引/约束名 -> 面向用户的中文错误文案（v2 软删后为部分唯一索引）。
DUPLICATE_MESSAGES: Dict[str, str] = {
    "uq_staff_police_no_active": "警号已存在",
    "staff_police_no_key": "警号已存在",
    "uq_area_code_active": "监区编号已存在",
    "prison_area_code_key": "监区编号已存在",
    "uq_inmate_no_active": "犯人编号已存在",
    "inmate_inmate_no_key": "犯人编号已存在",
    "uq_device_sn_active": "设备编号已存在",
    "uq_device_ip_active": "IP 地址已被占用",
    "uq_device_node_active": "节点标识 node_id 已被占用",
    "uq_cell_area_name_active": "该监区下监室名称已存在",
}


def _constraint_name(exc: Exception) -> str:
    diag = getattr(exc, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def duplicate_error(exc: Exception) -> PortalError:
    """唯一冲突 -> 契约错误（设备↔犯人 1:1 冲突单独映射）。"""
    name = _constraint_name(exc)
    if name == "uq_device_inmate_active":
        return PortalError("E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409)
    message = DUPLICATE_MESSAGES.get(name) or "编号/唯一字段冲突"
    return PortalError("E_DUPLICATE", message, 409)


def is_pk_conflict(exc: Exception, table: str) -> bool:
    name = _constraint_name(exc)
    return bool(name) and name == table + "_pkey"


def execute_checked(
    db: PortalDB, sql: str, params: Optional[Sequence[Any]] = None
) -> int:
    """执行写语句并把唯一/外键/检查约束冲突翻译成契约错误。"""
    try:
        return db.execute(sql, params)
    except psycopg.errors.UniqueViolation as exc:
        raise duplicate_error(exc) from exc
    except psycopg.errors.ForeignKeyViolation as exc:
        raise PortalError("E_INVALID_PAYLOAD", "关联对象不存在或已删除", 400) from exc
    except psycopg.errors.CheckViolation as exc:
        raise PortalError("E_INVALID_PAYLOAD", "字段取值不合法", 400) from exc


def next_id(db: PortalDB, table: str, id_column: str, prefix: str, width: int = 3) -> str:
    """按 <prefix>-<数字> 规则生成下一个业务 ID（内部常量拼接，无用户输入）。"""
    sql = (
        "SELECT MAX(CAST(SUBSTRING("
        + id_column
        + " FROM '^"
        + prefix
        + "-([0-9]+)$') AS INTEGER)) AS max_seq FROM "
        + table
        + " WHERE "
        + id_column
        + " ~ '^"
        + prefix
        + "-[0-9]+$'"
    )
    row = db.fetch_one(sql)
    current = int_or_none((row or {}).get("max_seq")) or 0
    return "%s-%0*d" % (prefix, int(width), current + 1)


def insert_with_id(
    db: PortalDB,
    table: str,
    id_column: str,
    prefix: str,
    width: int,
    build_sql: Callable[[str], Tuple[str, Sequence[Any]]],
    retries: int = 4,
) -> str:
    """生成业务 ID 并插入；主键撞车时重试，唯一冲突翻译成契约错误。"""
    for _ in range(max(1, int(retries))):
        new_id = next_id(db, table, id_column, prefix, width)
        sql, params = build_sql(new_id)
        try:
            db.execute(sql, params)
            return new_id
        except psycopg.errors.UniqueViolation as exc:
            if is_pk_conflict(exc, table):
                continue
            raise duplicate_error(exc) from exc
        except psycopg.errors.ForeignKeyViolation as exc:
            raise PortalError(
                "E_INVALID_PAYLOAD", "关联对象不存在或已删除", 400
            ) from exc
    raise PortalError("E_DUPLICATE", "编号生成冲突，请重试", 409)


def audit(
    db: PortalDB,
    actor: Any,
    action: str,
    target: str,
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """写操作审计日志；审计失败只告警，不影响业务结果。"""
    try:
        db.execute(
            "INSERT INTO audit_log (ts, actor, action, target, detail) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                now_ms(),
                str(actor or ""),
                str(action or ""),
                str(target or ""),
                json.dumps(detail or {}, ensure_ascii=False, default=str),
            ),
        )
    except Exception as exc:  # 审计失败不影响业务结果
        logger.warning("写审计日志失败 action=%s target=%s: %s", action, target, exc)


# ---------- 应用状态 ----------


def get_state(request: Request) -> Any:
    state = getattr(request.app.state, "portal", None)
    if state is None:
        raise PortalError("E_INTERNAL", "服务尚未就绪", 500)
    return state


def get_db(request: Request) -> PortalDB:
    return get_state(request).db


def get_config(request: Request) -> PortalConfig:
    return get_state(request).config


def get_auth(request: Request) -> Any:
    return get_state(request).auth


# ---------- SQL 片段 ----------

INMATE_COLUMNS = (
    "i.inmate_id, i.inmate_no, i.name, i.gender, i.birth_date, i.area_id, "
    "i.room, i.cell_id, i.bed, i.crime, i.sentence_start, i.sentence_end, "
    "i.risk_level, i.status, a.name AS area_name, a.code AS area_code, "
    "c.name AS cell_name"
)
INMATE_FROM = (
    "FROM inmate i LEFT JOIN prison_area a ON a.area_id = i.area_id "
    "LEFT JOIN cell c ON c.cell_id = i.cell_id AND c.deleted_at IS NULL"
)

CELL_COLUMNS = (
    "c.cell_id, c.area_id, c.name, c.capacity, c.status, c.created_at, "
    "a.code AS area_code, a.name AS area_name, "
    "(SELECT COUNT(*) FROM inmate i WHERE i.cell_id = c.cell_id "
    " AND i.deleted_at IS NULL) AS inmate_count"
)
CELL_FROM = (
    "FROM cell c LEFT JOIN prison_area a ON a.area_id = c.area_id"
)
CELL_SELECT = "SELECT " + CELL_COLUMNS + " " + CELL_FROM

DEVICE_COLUMNS = (
    "d.device_id, d.device_sn, d.name, d.type, d.model, d.node_id, d.ip_address, "
    "d.location, d.status, d.last_seen_at, d.area_id, d.cell_id, d.inmate_id"
)
DEVICE_FROM = (
    "FROM device d "
    "LEFT JOIN prison_area a ON a.area_id = d.area_id "
    "LEFT JOIN inmate i ON i.inmate_id = d.inmate_id"
)
DEVICE_SELECT = (
    "SELECT " + DEVICE_COLUMNS + ", i.inmate_no AS inmate_no, "
    "i.name AS inmate_name, a.name AS area_name " + DEVICE_FROM
)

MESSAGE_SELECT = (
    "SELECT m.message_id, m.ts, m.text, m.source, m.level, m.category, m.category_zh, "
    "m.inmate_id, m.device_id, m.node_id, m.emotion, m.emotion_score, "
    "m.emotion_detail, m.slang, m.acoustic_tags, "
    "m.clue_id, m.is_read, "
    "i.name AS inmate_name, d.device_sn "
    "FROM message m "
    "LEFT JOIN inmate i ON i.inmate_id = m.inmate_id "
    "LEFT JOIN device d ON d.device_id = m.device_id"
)

VERDICT_SELECT = (
    "SELECT v.clue_id, v.ts, v.level, v.category, v.category_zh, v.summary, "
    "v.inmate_id, v.status, v.acked, i.name AS inmate_name, i.room AS room "
    "FROM verdict v LEFT JOIN inmate i ON i.inmate_id = v.inmate_id"
)

STAFF_COLUMNS = (
    "s.staff_id, s.police_no, s.name, s.gender, s.rank, s.role, s.phone, "
    "s.status, s.joined_at"
)

AREA_SELECT = (
    "SELECT a.area_id, a.code, a.name, a.building, a.floor, a.capacity, a.description, "
    "(SELECT COUNT(*) FROM inmate i WHERE i.area_id = a.area_id "
    " AND i.deleted_at IS NULL) AS inmate_count, "
    "(SELECT COUNT(*) FROM device d WHERE d.area_id = a.area_id "
    " AND d.deleted_at IS NULL) AS device_count, "
    "(SELECT COUNT(*) FROM device d WHERE d.area_id = a.area_id "
    " AND d.status = 'online' AND d.deleted_at IS NULL) AS online_device_count, "
    "(SELECT COUNT(*) FROM staff_area sa JOIN staff s ON s.staff_id = sa.staff_id "
    " WHERE sa.area_id = a.area_id AND s.deleted_at IS NULL) AS staff_count, "
    "(SELECT COUNT(*) FROM message m JOIN inmate i ON i.inmate_id = m.inmate_id "
    " WHERE i.area_id = a.area_id AND i.deleted_at IS NULL AND NOT m.is_read) "
    "AS unread_count, "
    "(SELECT COUNT(*) FROM message m JOIN inmate i ON i.inmate_id = m.inmate_id "
    " WHERE i.area_id = a.area_id AND i.deleted_at IS NULL AND m.level = 1 "
    " AND m.ts >= %s) AS l1_count "
    "FROM prison_area a"
)


# ---------- 序列化映射 ----------


def device_brief(row: Dict[str, Any]) -> Dict[str, Any]:
    """device 行 -> DeviceBrief。"""
    status = str(row.get("status") or "offline")
    return {
        "device_id": row.get("device_id"),
        "device_sn": row.get("device_sn"),
        "name": row.get("name"),
        "type": row.get("type"),
        "model": row.get("model"),
        "node_id": row.get("node_id"),
        "ip_address": row.get("ip_address"),
        "location": row.get("location"),
        "status": status,
        "online": status == "online",
        "last_seen_at": int_or_none(row.get("last_seen_at")),
        "area_id": row.get("area_id"),
        #: 设备所在监室（v6；旧设备可能为空，按 node_id / location 兜底解析）
        "cell_id": row.get("cell_id"),
        "inmate_id": row.get("inmate_id"),
    }


def device_with_inmate(row: Dict[str, Any]) -> Dict[str, Any]:
    """device 行 -> DeviceWithInmate（DeviceBrief + 犯人/监区名）。"""
    item = device_brief(row)
    item["inmate_no"] = row.get("inmate_no")
    item["inmate_name"] = row.get("inmate_name")
    item["area_name"] = row.get("area_name")
    return item


def message_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """message 行 -> 契约 MessageItem。"""
    return {
        "message_id": int_or_none(row.get("message_id")),
        "ts": int_or_none(row.get("ts")) or 0,
        "text": str(row.get("text") or ""),
        # 消息来源：transcript/edge=真实语音；clue=判级系统摘要（大屏已隐藏，见 screen.py）。
        "source": row.get("source") or "transcript",
        "level": int_or_none(row.get("level")),
        "category": row.get("category"),
        "category_zh": row.get("category_zh"),
        "inmate_id": row.get("inmate_id"),
        "inmate_name": row.get("inmate_name"),
        "device_id": row.get("device_id"),
        "device_sn": row.get("device_sn"),
        "node_id": row.get("node_id"),
        "emotion": row.get("emotion"),
        "emotion_score": float(row.get("emotion_score")) if row.get("emotion_score") is not None else None,
        # 情绪五分类倾向（v10）：{primary, confidence, ranking, evidence, dims, ...}
        "emotion_detail": row.get("emotion_detail") if isinstance(row.get("emotion_detail"), (dict, list)) else None,
        "slang": slang_list(row.get("slang")),
        # 声学事件标签（v5）：JSONB 数组，旧库/缺字段时为空数组，不阻断序列化。
        "acoustic_tags": acoustic_tags_list(row.get("acoustic_tags")),
        "clue_id": row.get("clue_id"),
        "is_read": bool(row.get("is_read")),
    }


def verdict_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """verdict 行 -> 契约 VerdictItem。"""
    return {
        "clue_id": row.get("clue_id"),
        "ts": int_or_none(row.get("ts")) or 0,
        "level": int_or_none(row.get("level")),
        "category": row.get("category"),
        "category_zh": row.get("category_zh"),
        "summary": row.get("summary"),
        "inmate_id": row.get("inmate_id"),
        "inmate_name": row.get("inmate_name"),
        "room": row.get("room"),
        "status": row.get("status"),
        "acked": bool(row.get("acked")),
    }


def area_brief(row: Dict[str, Any]) -> Dict[str, Any]:
    """area 聚合行 -> AreaBrief。"""
    return {
        "area_id": row.get("area_id"),
        "code": row.get("code"),
        "name": row.get("name"),
        "building": row.get("building"),
        "floor": row.get("floor"),
        "capacity": int_or_none(row.get("capacity")),
        "description": row.get("description"),
        "inmate_count": int_or_none(row.get("inmate_count")) or 0,
        "device_count": int_or_none(row.get("device_count")) or 0,
        "online_device_count": int_or_none(row.get("online_device_count")) or 0,
        "staff_count": int_or_none(row.get("staff_count")) or 0,
        "unread_count": int_or_none(row.get("unread_count")) or 0,
        "l1_count": int_or_none(row.get("l1_count")) or 0,
    }


def cell_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """cell 行（含监区名与在押人数）-> CellItem。"""
    return {
        "cell_id": row.get("cell_id"),
        "area_id": row.get("area_id"),
        "area_code": row.get("area_code"),
        "area_name": row.get("area_name"),
        "name": row.get("name"),
        "capacity": int_or_none(row.get("capacity")),
        "status": str(row.get("status") or "normal"),
        "inmate_count": int_or_none(row.get("inmate_count")) or 0,
        "created_at": int_or_none(row.get("created_at")),
    }


# ---------- 犯人 ----------


def list_inmates(
    db: PortalDB,
    q: Optional[str] = None,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """犯人列表（含设备与消息计数，InmateWithDevices）；默认过滤软删。"""
    clauses = ["i.deleted_at IS NULL"]
    params: List[Any] = []
    needle = str(q or "").strip()
    if needle:
        pattern = "%" + needle + "%"
        clauses.append(
            "(i.name ILIKE %s OR i.inmate_no ILIKE %s OR i.inmate_id ILIKE %s)"
        )
        params.extend([pattern, pattern, pattern])
    if area_id:
        clauses.append("i.area_id = %s")
        params.append(str(area_id))
    if cell_id:
        clauses.append("i.cell_id = %s")
        params.append(str(cell_id))
    sql = (
        "SELECT " + INMATE_COLUMNS + " " + INMATE_FROM + " WHERE "
        + " AND ".join(clauses)
        + " ORDER BY a.code NULLS LAST, i.inmate_no"
    )
    rows = db.fetch_all(sql, params)
    return attach_inmate_extras(db, rows)


def get_inmate(db: PortalDB, inmate_id: str) -> Optional[Dict[str, Any]]:
    """按 ID 取单个犯人（InmateWithDevices）。"""
    sql = (
        "SELECT " + INMATE_COLUMNS + " " + INMATE_FROM
        + " WHERE i.inmate_id = %s AND i.deleted_at IS NULL"
    )
    rows = db.fetch_all(sql, (str(inmate_id),))
    items = attach_inmate_extras(db, rows)
    return items[0] if items else None


def attach_inmate_extras(
    db: PortalDB, rows: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """给犯人基础行附加设备列表、消息计数、最近消息等级。"""
    if not rows:
        return []
    ids = [str(row["inmate_id"]) for row in rows]
    device_rows = db.fetch_all(
        "SELECT " + DEVICE_COLUMNS + " FROM device d "
        "WHERE d.inmate_id = ANY(%s) AND d.deleted_at IS NULL "
        "ORDER BY d.device_id",
        (ids,),
    )
    devices_by: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in device_rows:
        devices_by[str(item.get("inmate_id"))].append(device_brief(item))
    stats_rows = db.fetch_all(
        "SELECT inmate_id, COUNT(*) AS message_count, "
        "COUNT(*) FILTER (WHERE NOT is_read) AS unread_count, "
        "MAX(ts) AS last_message_at "
        "FROM message WHERE inmate_id = ANY(%s) GROUP BY inmate_id",
        (ids,),
    )
    stats = {str(row["inmate_id"]): row for row in stats_rows}
    last_rows = db.fetch_all(
        "SELECT DISTINCT ON (inmate_id) inmate_id, level FROM message "
        "WHERE inmate_id = ANY(%s) "
        "ORDER BY inmate_id, ts DESC, message_id DESC",
        (ids,),
    )
    last_levels = {str(row["inmate_id"]): row.get("level") for row in last_rows}
    result: List[Dict[str, Any]] = []
    for row in rows:
        key = str(row["inmate_id"])
        stat = stats.get(key) or {}
        result.append(
            {
                "inmate_id": row.get("inmate_id"),
                "inmate_no": row.get("inmate_no"),
                "name": row.get("name"),
                "gender": row.get("gender"),
                "birth_date": date_str(row.get("birth_date")),
                "area_id": row.get("area_id"),
                "area_name": row.get("area_name"),
                "area_code": row.get("area_code"),
                "room": row.get("room"),
                "cell_id": row.get("cell_id"),
                "cell_name": row.get("cell_name"),
                "bed": row.get("bed"),
                "crime": row.get("crime"),
                "sentence_start": date_str(row.get("sentence_start")),
                "sentence_end": date_str(row.get("sentence_end")),
                "risk_level": row.get("risk_level"),
                "status": row.get("status"),
                "devices": devices_by.get(key, []),
                "message_count": int_or_none(stat.get("message_count")) or 0,
                "unread_count": int_or_none(stat.get("unread_count")) or 0,
                "last_message_at": int_or_none(stat.get("last_message_at")),
                "last_level": last_levels.get(key),
            }
        )
    return result


def pick_primary_device(devices: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """大屏犯人卡只显示一台设备：优先有 node_id 的拾音终端。"""
    if not devices:
        return None
    def sort_key(device: Dict[str, Any]):
        return (
            0 if device.get("node_id") else 1,
            0 if str(device.get("type") or "") == "microphone" else 1,
            str(device.get("device_id") or ""),
        )
    return dict(sorted(devices, key=sort_key)[0])


# ---------- 设备 ----------


def list_devices(
    db: PortalDB,
    q: Optional[str] = None,
    inmate_id: Optional[str] = None,
    area_id: Optional[str] = None,
    unbound_only: bool = False,
    with_inmate: bool = True,
) -> List[Dict[str, Any]]:
    """设备列表（默认 DeviceWithInmate）；默认过滤软删。"""
    clauses = ["d.deleted_at IS NULL"]
    params: List[Any] = []
    needle = str(q or "").strip()
    if needle:
        pattern = "%" + needle + "%"
        clauses.append(
            "(d.device_sn ILIKE %s OR d.name ILIKE %s OR d.node_id ILIKE %s "
            "OR d.ip_address ILIKE %s OR d.location ILIKE %s)"
        )
        params.extend([pattern, pattern, pattern, pattern, pattern])
    if inmate_id:
        clauses.append("d.inmate_id = %s")
        params.append(str(inmate_id))
    if area_id:
        clauses.append("d.area_id = %s")
        params.append(str(area_id))
    if unbound_only:
        clauses.append("d.inmate_id IS NULL")
    sql = DEVICE_SELECT + " WHERE " + " AND ".join(clauses) + " ORDER BY d.device_id"
    rows = db.fetch_all(sql, params)
    if with_inmate:
        return [device_with_inmate(row) for row in rows]
    return [device_brief(row) for row in rows]


def get_device(db: PortalDB, device_id: str) -> Optional[Dict[str, Any]]:
    """按 ID 取单个设备（DeviceWithInmate）。"""
    rows = db.fetch_all(
        DEVICE_SELECT + " WHERE d.device_id = %s AND d.deleted_at IS NULL",
        (str(device_id),),
    )
    return device_with_inmate(rows[0]) if rows else None


# ---------- 狱警 ----------


def normalize_staff_areas(
    db: PortalDB,
    area_ids: Optional[Sequence[Any]],
    primary_area_id: Any,
    fallback_primary: Any = None,
) -> Tuple[List[str], Optional[str]]:
    """去重/校验 staff_area 列表，返回 (area_ids, primary_area_id)。"""
    ids: List[str] = []
    seen = set()
    for raw in area_ids or []:
        area_id = clean_text(raw)
        if not area_id or area_id in seen:
            continue
        seen.add(area_id)
        ids.append(area_id)
    primary = clean_text(primary_area_id)
    if not primary:
        # PUT 未传 primary 时保留原主监区，但仅当它仍在本次 area_ids 内
        fallback = clean_text(fallback_primary)
        if fallback and fallback in seen:
            primary = fallback
    if primary and primary not in seen:
        ids.append(primary)
        seen.add(primary)
    if not ids:
        return [], None
    rows = db.fetch_all(
        "SELECT area_id FROM prison_area "
        "WHERE area_id = ANY(%s) AND deleted_at IS NULL",
        (ids,),
    )
    existing = {str(row.get("area_id")) for row in rows}
    missing = [item for item in ids if item not in existing]
    if missing:
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "监区不存在或已删除：%s" % ", ".join(missing),
            400,
        )
    if not primary:
        primary = ids[0]
    return ids, primary


def write_staff_areas(cur: Any, staff_id: str, area_ids: List[str], primary: Optional[str]) -> None:
    """全量替换某狱警的 staff_area 关联（调用方负责事务）。"""
    cur.execute("DELETE FROM staff_area WHERE staff_id = %s", (staff_id,))
    rows = [
        (staff_id, area_id, bool(primary) and area_id == primary)
        for area_id in area_ids
    ]
    if rows:
        cur.executemany(
            "INSERT INTO staff_area (staff_id, area_id, is_primary) "
            "VALUES (%s, %s, %s)",
            rows,
        )


# ---------- 狱警脱敏（2026-12-07 契约 §A） ----------
# 只改接口返回，不改库：root 全量（masked=false），其他角色 张* / 900*** / 138****1234
# （masked=true）。POST/PUT 入参语义不变。


def staff_is_unmasked(user: Any) -> bool:
    """root 角色返回全量；user 缺省按脱敏处理（fail-closed）。"""
    return str((user or {}).get("role") or "") == "root"


def mask_name(value: Any) -> Optional[str]:
    """姓名脱敏：保留姓氏，其余用 *（张某某 -> 张*）。"""
    text = clean_text(value)
    if not text:
        return None
    return text[:1] + "*"


def mask_police_no(value: Any) -> Optional[str]:
    """警号脱敏：保留前 3 位（900101 -> 900***）。"""
    text = clean_text(value)
    if not text:
        return None
    return (text[:3] if len(text) > 3 else "") + "***"


def mask_phone(value: Any) -> Optional[str]:
    """手机号脱敏：前 3 位 + **** + 后 4 位（13800000101 -> 138****0101）。"""
    text = clean_text(value)
    if not text:
        return None
    if len(text) >= 8:
        return text[:3] + "****" + text[-4:]
    return text[:1] + "***"


def mask_staff_items(
    items: Sequence[Dict[str, Any]], user: Any = None
) -> List[Dict[str, Any]]:
    """按当前账号角色脱敏狱警列表/详情；每项都带 masked 布尔。"""
    unmasked = staff_is_unmasked(user)
    result: List[Dict[str, Any]] = []
    for item in items:
        row = dict(item)
        row["masked"] = not unmasked
        if not unmasked:
            row["name"] = mask_name(row.get("name"))
            row["police_no"] = mask_police_no(row.get("police_no"))
            row["phone"] = mask_phone(row.get("phone"))
        # 契约措辞用 police_id，现有前端用 police_no：两个字段都给（值一致）。
        row["police_id"] = row.get("police_no")
        result.append(row)
    return result


def list_staff(
    db: PortalDB,
    q: Optional[str] = None,
    area_id: Optional[str] = None,
    staff_ids: Optional[Sequence[str]] = None,
    user: Any = None,
) -> List[Dict[str, Any]]:
    """狱警列表（StaffBrief，按角色脱敏）；默认过滤软删。"""
    clauses = ["s.deleted_at IS NULL"]
    params: List[Any] = []
    if staff_ids is not None:
        ids = [str(item) for item in staff_ids]
        if not ids:
            return []
        clauses.append("s.staff_id = ANY(%s)")
        params.append(ids)
    needle = str(q or "").strip()
    if needle:
        pattern = "%" + needle + "%"
        clauses.append(
            "(s.name ILIKE %s OR s.police_no ILIKE %s OR s.staff_id ILIKE %s)"
        )
        params.extend([pattern, pattern, pattern])
    if area_id:
        clauses.append(
            "EXISTS (SELECT 1 FROM staff_area sa WHERE sa.staff_id = s.staff_id "
            "AND sa.area_id = %s)"
        )
        params.append(str(area_id))
    sql = (
        "SELECT " + STAFF_COLUMNS + " FROM staff s WHERE "
        + " AND ".join(clauses)
        + " ORDER BY s.staff_id"
    )
    rows = db.fetch_all(sql, params)
    return mask_staff_items(attach_staff_extras(db, rows), user)


def get_staff(
    db: PortalDB, staff_id: str, user: Any = None
) -> Optional[Dict[str, Any]]:
    """按 ID 取单个狱警（StaffBrief，按角色脱敏）。"""
    items = list_staff(db, staff_ids=[str(staff_id)], user=user)
    return items[0] if items else None


def staff_areas(db: PortalDB, staff_id: str) -> List[Dict[str, Any]]:
    """狱警负责的监区（简要）。"""
    rows = db.fetch_all(
        "SELECT a.area_id, a.code, a.name FROM staff_area sa "
        "JOIN prison_area a ON a.area_id = sa.area_id "
        "WHERE sa.staff_id = %s AND a.deleted_at IS NULL ORDER BY a.code",
        (str(staff_id),),
    )
    return [
        {"area_id": row.get("area_id"), "code": row.get("code"), "name": row.get("name")}
        for row in rows
    ]


def attach_staff_extras(
    db: PortalDB, rows: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """给狱警基础行附加监区与统计计数。"""
    if not rows:
        return []
    ids = [str(row["staff_id"]) for row in rows]
    area_rows = db.fetch_all(
        "SELECT sa.staff_id, a.area_id, a.code, a.name FROM staff_area sa "
        "JOIN prison_area a ON a.area_id = sa.area_id "
        "WHERE sa.staff_id = ANY(%s) AND a.deleted_at IS NULL ORDER BY a.code",
        (ids,),
    )
    areas_by: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in area_rows:
        areas_by[str(item.get("staff_id"))].append(
            {
                "area_id": item.get("area_id"),
                "code": item.get("code"),
                "name": item.get("name"),
            }
        )
    count_rows = db.fetch_all(
        "SELECT sa.staff_id, "
        "COUNT(DISTINCT i.inmate_id) AS inmate_count, "
        "COUNT(DISTINCT d.device_id) AS device_count, "
        "COUNT(DISTINCT d.device_id) FILTER (WHERE d.status = 'online') "
        "AS online_device_count "
        "FROM staff_area sa "
        "LEFT JOIN inmate i ON i.area_id = sa.area_id AND i.deleted_at IS NULL "
        "LEFT JOIN device d ON d.area_id = sa.area_id AND d.deleted_at IS NULL "
        "WHERE sa.staff_id = ANY(%s) GROUP BY sa.staff_id",
        (ids,),
    )
    counts = {str(row["staff_id"]): row for row in count_rows}
    result: List[Dict[str, Any]] = []
    for row in rows:
        key = str(row["staff_id"])
        stat = counts.get(key) or {}
        result.append(
            {
                "staff_id": row.get("staff_id"),
                "police_no": row.get("police_no"),
                "name": row.get("name"),
                "gender": row.get("gender"),
                "rank": row.get("rank"),
                "role": row.get("role"),
                "phone": row.get("phone"),
                "status": row.get("status"),
                "joined_at": int_or_none(row.get("joined_at")),
                "areas": areas_by.get(key, []),
                "inmate_count": int_or_none(stat.get("inmate_count")) or 0,
                "device_count": int_or_none(stat.get("device_count")) or 0,
                "online_device_count": int_or_none(stat.get("online_device_count")) or 0,
            }
        )
    return result


# ---------- 监区 ----------


def list_areas(db: PortalDB) -> List[Dict[str, Any]]:
    """监区列表（AreaBrief；l1_count 为最近 24h 一级消息数）。"""
    rows = db.fetch_all(
        AREA_SELECT + " WHERE a.deleted_at IS NULL ORDER BY a.code",
        (now_ms() - DAY_MS,),
    )
    return [area_brief(row) for row in rows]


def get_area(db: PortalDB, area_id: str) -> Optional[Dict[str, Any]]:
    """按 ID 取单个监区（AreaBrief）。"""
    rows = db.fetch_all(
        AREA_SELECT + " WHERE a.area_id = %s AND a.deleted_at IS NULL",
        (now_ms() - DAY_MS, str(area_id)),
    )
    return area_brief(rows[0]) if rows else None


# ---------- 监室 ----------


def list_cells(
    db: PortalDB, area_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """监室列表（默认过滤软删）；可按 area_id 过滤。"""
    sql = CELL_SELECT + " WHERE c.deleted_at IS NULL AND a.deleted_at IS NULL"
    params: List[Any] = []
    if area_id:
        sql += " AND c.area_id = %s"
        params.append(str(area_id))
    sql += " ORDER BY a.code NULLS LAST, c.name"
    rows = db.fetch_all(sql, params)
    return [cell_item(row) for row in rows]


def get_cell(db: PortalDB, cell_id: str) -> Optional[Dict[str, Any]]:
    """按 ID 取单个监室（CellItem）。"""
    rows = db.fetch_all(
        CELL_SELECT
        + " WHERE c.cell_id = %s AND c.deleted_at IS NULL AND a.deleted_at IS NULL",
        (str(cell_id),),
    )
    return cell_item(rows[0]) if rows else None


# ---------- 消息 / 判断 ----------


def list_inmate_messages(
    db: PortalDB, inmate_id: str, limit: int = 20
) -> List[Dict[str, Any]]:
    """犯人最近消息（时间倒序）。"""
    rows = db.fetch_all(
        MESSAGE_SELECT + " WHERE m.inmate_id = %s "
        "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s",
        (str(inmate_id), int(limit)),
    )
    return [message_item(row) for row in rows]


def list_inmate_verdicts(
    db: PortalDB, inmate_id: str, limit: int = 20
) -> List[Dict[str, Any]]:
    """犯人最近三级判断（时间倒序）。"""
    rows = db.fetch_all(
        VERDICT_SELECT + " WHERE v.inmate_id = %s "
        "ORDER BY v.ts DESC, v.clue_id DESC LIMIT %s",
        (str(inmate_id), int(limit)),
    )
    return [verdict_item(row) for row in rows]
