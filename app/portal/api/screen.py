"""大屏接口（免登录，仅内网）：状态快照（ETag/304）+ 已读回执。

GET /api/screen/state 的 ETag 按"去掉 generated_at 的响应体 JSON"计算 sha1 前 16 位，
这样同一份数据重复轮询可以命中 304；generated_at 只用于前端展示取数时间。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import clues, common
from .common import (
    DAY_MS,
    MESSAGE_SELECT,
    VERDICT_SELECT,
    int_or_none,
    message_item,
    now_ms,
    verdict_item,
)

router = APIRouter(prefix="/screen", tags=["screen"])


def _screen_inmates(db: Any) -> List[Dict[str, Any]]:
    """犯人卡数据：基础信息 + 主设备 + 未读分级 + 最近消息。"""
    inmates = common.list_inmates(db)
    if not inmates:
        return []
    ids = [str(item["inmate_id"]) for item in inmates]
    unread_rows = db.fetch_all(
        "SELECT inmate_id, level, COUNT(*) AS cnt FROM message "
        "WHERE NOT is_read AND inmate_id = ANY(%s) "
        "GROUP BY inmate_id, level",
        (ids,),
    )
    unread: Dict[str, Dict[str, int]] = {}
    for row in unread_rows:
        key = str(row.get("inmate_id"))
        bucket = unread.setdefault(key, {"l1": 0, "l2": 0, "l3": 0})
        level = int_or_none(row.get("level"))
        count = int_or_none(row.get("cnt")) or 0
        if level in (1, 2, 3):
            bucket["l%d" % level] = count
    result: List[Dict[str, Any]] = []
    for item in inmates:
        key = str(item["inmate_id"])
        bucket = unread.get(key) or {"l1": 0, "l2": 0, "l3": 0}
        result.append(
            {
                "inmate_id": item.get("inmate_id"),
                "inmate_no": item.get("inmate_no"),
                "name": item.get("name"),
                "area_name": item.get("area_name"),
                "room": item.get("room"),
                "bed": item.get("bed"),
                "risk_level": item.get("risk_level"),
                "device": common.pick_primary_device(item.get("devices") or []),
                "message_count": item.get("message_count") or 0,
                "unread_count": item.get("unread_count") or 0,
                "unread": {
                    "l1": int(bucket.get("l1") or 0),
                    "l2": int(bucket.get("l2") or 0),
                    "l3": int(bucket.get("l3") or 0),
                },
                "last_message_at": item.get("last_message_at"),
                "last_level": item.get("last_level"),
            }
        )
    return result


def _screen_messages(
    db: Any, inmate_id: Optional[str], limit: int
) -> List[Dict[str, Any]]:
    sql = MESSAGE_SELECT
    params: List[Any] = []
    if inmate_id:
        sql += " WHERE m.inmate_id = %s"
        params.append(inmate_id)
    sql += " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    params.append(int(limit))
    items = [message_item(row) for row in db.fetch_all(sql, params)]
    # P3：补 clue_id（node_id+ts 关联 core.clues）与 acoustic_tags（暂空数组）
    return clues.attach_message_clues(db, items)


def _screen_verdicts(db: Any) -> List[Dict[str, Any]]:
    """最近 30 条三级判断；过滤软删犯人的判断，未分配(inmate_id null)的保留。"""
    rows = db.fetch_all(
        VERDICT_SELECT
        + " WHERE v.inmate_id IS NULL OR i.deleted_at IS NULL "
        "ORDER BY v.ts DESC, v.clue_id DESC LIMIT 30"
    )
    return [verdict_item(row) for row in rows]


def _screen_stats(db: Any) -> Dict[str, int]:
    since = now_ms() - DAY_MS
    rows = db.fetch_all(
        "SELECT level, COUNT(*) AS cnt FROM message WHERE ts >= %s GROUP BY level",
        (since,),
    )
    stats = {"l1": 0, "l2": 0, "l3": 0, "total": 0}
    for row in rows:
        level = int_or_none(row.get("level"))
        count = int_or_none(row.get("cnt")) or 0
        stats["total"] += count
        if level in (1, 2, 3):
            stats["l%d" % level] = count
    return stats


def build_screen_state(
    db: Any, inmate_id: Optional[str], limit: int
) -> Dict[str, Any]:
    return {
        "inmate_id": inmate_id or None,
        "inmates": _screen_inmates(db),
        "messages": _screen_messages(db, inmate_id, limit),
        "verdicts": _screen_verdicts(db),
        "stats": _screen_stats(db),
        # P3：待复核线索（与 GET /api/clues?status=pending&limit=30 同结构）
        "clues": clues.list_clues(db, status="pending", limit=30),
    }


def _etag_for(payload: Dict[str, Any]) -> str:
    raw = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return '"%s"' % hashlib.sha1(raw).hexdigest()[:16]


def _etag_matches(header: str, etag: str) -> bool:
    target = str(etag or "").strip()
    bare = target[1:-1] if target.startswith('"') and target.endswith('"') else target
    for part in str(header or "").split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.startswith('"') and token.endswith('"'):
            token = token[1:-1]
        if token and (token == bare or token == target):
            return True
    return False


@router.get("/state")
def screen_state(
    request: Request,
    inmate_id: Optional[str] = Query(default=None, description="可选：只看某个犯人"),
    limit: int = Query(default=60, ge=1, le=200, description="消息条数上限"),
) -> Response:
    db = common.get_db(request)
    target = str(inmate_id).strip() if inmate_id is not None else ""
    payload = build_screen_state(db, target or None, int(limit))
    etag = _etag_for(payload)
    if _etag_matches(request.headers.get("if-none-match") or "", etag):
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )
    body = {"generated_at": now_ms()}
    body.update(payload)
    return JSONResponse(
        body, headers={"ETag": etag, "Cache-Control": "no-cache"}
    )


class ReadIn(BaseModel):
    """大屏点击犯人时上报的已读对象。"""

    inmate_id: str = Field(min_length=1, max_length=64)


@router.post("/read")
def screen_read(request: Request, body: ReadIn) -> dict:
    """把该犯人未读消息置为已读。"""
    updated = common.get_db(request).execute(
        "UPDATE message SET is_read = TRUE WHERE inmate_id = %s AND NOT is_read",
        (str(body.inmate_id).strip(),),
    )
    return {"ok": True, "updated": int(updated or 0)}
