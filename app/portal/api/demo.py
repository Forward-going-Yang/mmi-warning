"""演示案例接口（P5）：后台「演示案例」页的只读数据源。

数据来源与口径
--------------
- 主表：core.clues（与 pipeline 同一 PostgreSQL 实例的 core schema，查询显式带 core. 前缀）；
- 只读 core.clues.demo = 1 的线索（演示注入的"案例回放"数据，与真实线索隔离）；
- 关联：core.clues.node_id -> public.device.node_id（未软删）-> public.device.inmate_id
  -> public.inmate（姓名 / 监室），与 app/portal/api/clues.py 的口径一致；
- 排序：事件时间 ts DESC（同一时间按 clue_id DESC 稳定排序）；limit 默认 50，最大 200。

契约（前端按此对接）
--------------------
- GET /api/demo/cases?limit=50
  * 后台接口，鉴权与其它 admin 接口一致：需 JWT（CurrentUser），否则 401 E_AUTH_REQUIRED；
  * 返回 {"items": [DemoCaseItem], "total": <demo=1 总条数>}；
  * DemoCaseItem = {clue_id, ts, level, risk_dir, risk_label, room, inmate_name,
    chair_summary, context_refs, grade_status, demo, evidence:[{factor, label, weight, detail}]}；
  * 演示案例只读，不提供复核 / 编辑 / 音频接口。
"""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Query, Request

from ..auth import CurrentUser
from . import clues, common

router = APIRouter(prefix="/demo", tags=["demo"])

#: 默认 / 最大返回条数（复用线索列表口径：默认 50，超过 200 截断）。
DEFAULT_LIMIT = clues.DEFAULT_LIMIT
MAX_LIMIT = clues.MAX_LIMIT

#: 演示案例固定过滤条件（core.clues.demo INTEGER，1 表示案例回放数据）。
DEMO_WHERE = " WHERE c.demo = 1"

#: 判级 v3 演示案例会用到的风险方向（线索口径未覆盖的部分在演示页需可读）。
DEMO_RISK_LABELS: Dict[str, str] = {
    "escape": "逃跑风险",
    "contraband": "违禁品风险",
    "meeting": "串供/会面风险",
    "lookout": "望风风险",
    "violence": "暴力风险",
}


def demo_risk_label(risk_dir: Any) -> str:
    """risk_dir -> 演示页中文标签：优先演示口径，其余复用 clues.risk_label。"""
    key = str(risk_dir or "none").strip().lower() or "none"
    return DEMO_RISK_LABELS.get(key) or clues.risk_label(key)

#: 与 clues.py 相同的 device / inmate 关联方式（device 软删排除，缺失字段为 NULL）。
DEMO_FROM = (
    " FROM core.clues c "
    "LEFT JOIN public.device d ON d.node_id = c.node_id AND d.deleted_at IS NULL "
    "LEFT JOIN public.inmate i ON i.inmate_id = d.inmate_id"
)

#: 演示案例列表字段：只取后台演示页需要的列，不触发音频 / 复核等副作用查询。
DEMO_SELECT = (
    "SELECT c.clue_id, c.ts, c.level, c.risk_dir, c.chair_summary, c.grade_status, "
    "c.demo, c.context_refs, COALESCE(c.room, i.room) AS room_display, "
    "i.name AS inmate_name"
    + DEMO_FROM
)


def demo_case_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """core.clues(+device/inmate) 行 -> 演示案例契约项（字段与需求逐项对齐）。"""
    risk_dir = str(row.get("risk_dir") or "none").strip().lower() or "none"
    return {
        "clue_id": row.get("clue_id"),
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "risk_dir": risk_dir,
        "risk_label": demo_risk_label(risk_dir),
        "room": row.get("room_display") or row.get("room"),
        "inmate_name": row.get("inmate_name"),
        "chair_summary": str(row.get("chair_summary") or ""),
        "context_refs": clues.parse_context_refs(row.get("context_refs")),
        "grade_status": str(row.get("grade_status") or "").strip() or clues.GRADE_PENDING,
        "demo": True,
        "evidence": clues.build_evidence(row),
    }


def list_demo_cases(db: Any, limit: int = DEFAULT_LIMIT) -> Dict[str, Any]:
    """演示案例列表：core.clues WHERE demo = 1，ts DESC，返回 items/total。"""
    limit_value = int(limit)
    count_row = (
        db.fetch_one("SELECT COUNT(*) AS total FROM core.clues c" + DEMO_WHERE)
        or {}
    )
    rows: List[Dict[str, Any]] = db.fetch_all(
        DEMO_SELECT + DEMO_WHERE + " ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s",
        [limit_value],
    )
    return {
        "items": [demo_case_item(row) for row in rows],
        "total": common.int_or_none(count_row.get("total")) or 0,
    }


@router.get("/cases")
def demo_cases(
    request: Request,
    user: CurrentUser,
    limit: int = Query(
        default=DEFAULT_LIMIT,
        description="返回条数，默认 50，最大 200",
    ),
) -> dict:
    """演示案例列表（后台只读；需登录）。"""
    return list_demo_cases(
        common.get_db(request), limit=clues.normalize_limit(limit)
    )
