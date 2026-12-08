"""线索复核接口（P3）：列表 / 详情 / 复核回写 / 音频占位。

数据来源与口径
--------------
- 主表：core.clues（pipeline 主库，与 portal 同一 PostgreSQL 实例的 core schema，
  查询全部显式带 core. 前缀）；
- 关联：core.clues.node_id -> public.device.node_id（未软删）-> public.device.inmate_id
  -> public.inmate（姓名 / 监室）；device 或 inmate 缺失时对应字段为 null；
- 展示状态：grade_status 为 NULL/空/pending/待复核 一律归一为「待复核」；
  复核后写「已复核」/「关闭」；
- 复核审计：写 portal 自己的 public.audit_log（不改 pipeline 的 core.audit/ledger）。

契约（前端按此对接）
--------------------
- GET  /api/clues?status=all|pending|reviewed|closed&level=1|2|3&room=xxx&only_new=1&limit=50
  * only_new=1 只返回 grade_status 非 NULL 的新规则（判级 v3）线索，默认 0 不过滤；
- GET  /api/clues/{clue_id}
- POST /api/clues/{clue_id}/review  body {"status":"reviewed"|"closed","note":"可选"}
  * admin 模式（WSCF_PORTAL_MODE=admin / 8501）：必须登录（JWT），否则 401 E_AUTH_REQUIRED；
  * screen 模式（WSCF_PORTAL_MODE=screen / 8502，大屏免登录）：允许匿名复核，审计 actor 记为 "screen"。
- GET  /api/clues/{clue_id}/audio   代理边缘片段 GET {WSCF_EDGE_API}/v1/clips/{clip_ref}
  * clip_ref 取 core.clues.audio_ref，为空时回退 core.events（event_ids[0] -> event_id -> clip_ref）；
    仍无 -> 404 E_NO_AUDIO；
  * 边缘 404 -> 404 E_AUDIO_NOT_FOUND；410 -> 404 E_AUDIO_EXPIRED；403/5xx/不可达 -> 502 E_AUDIO_UNAVAILABLE；
  * 成功回放写 public.audit_log（action="audio.play"，screen 模式 actor="screen"，admin 模式取 police_id）；
  * screen 模式免登录；admin 模式需 CurrentUser（与 review 一致）。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel

from ..auth import current_user
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/clues", tags=["clues"])

# ---------- 常量 / 口径 ----------

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
VALID_STATUS_FILTERS = ("all", "pending", "reviewed", "closed")
VALID_LEVELS = (1, 2, 3)

#: 复核状态写入 core.clues.grade_status 的取值（与 pipeline v3 的中文口径一致）。
GRADE_PENDING = "待复核"
GRADE_REVIEWED = "已复核"
GRADE_CLOSED = "关闭"

#: 归一为「待复核」的库内取值（英文 pending / 中文待复核 / NULL / 空串）。
PENDING_GRADE_VALUES = ("pending", "待复核")
#: status=closed 过滤用的库内取值。
CLOSED_GRADE_VALUES = ("closed", "关闭", "已关闭")

#: screen 模式（大屏免登录）复核 / 播放时写入 reviewed_by / 审计 actor 的固定标识。
SCREEN_ACTOR = "screen"

# ---------- 音频代理常量（P4） ----------

#: 边缘片段 API 默认地址（边缘与 portal 同机部署时）；部署时可用 WSCF_EDGE_API 覆盖。
DEFAULT_EDGE_API = "http://127.0.0.1:8765"
EDGE_API_ENV = "WSCF_EDGE_API"
#: 边缘片段 API 鉴权头（边缘配置 WSCF_EDGE_CLIP_TOKEN 时带上）。
EDGE_CLIP_TOKEN_ENV = "WSCF_EDGE_CLIP_TOKEN"
EDGE_CLIP_TOKEN_HEADER = "X-Edge-Token"
#: 代理边缘的超时（契约 5s，避免大屏轮询被慢边缘拖住）。
AUDIO_PROXY_TIMEOUT_S = 5.0
AUDIO_MEDIA_TYPE = "audio/wav"

#: risk_dir -> 中文标签（前端卡片色/文案用；未知值回退「风险方向待判」）。
RISK_LABELS: Dict[str, str] = {
    "suicide": "自杀风险",
    "self_harm": "自伤风险",
    "assault": "伤人风险",
    "none": "无风险指向",
}


def _sql_in_list(values: Tuple[str, ...]) -> str:
    """常量白名单 -> SQL IN 列表（只拼接内部常量，无用户输入）。"""
    return ", ".join("'%s'" % value for value in values)


#: SQL 片段：待复核 / 已关闭。reviewed 用 NOT 待复核 表达（契约里「其余」）。
GRADE_PENDING_SQL = (
    "(c.grade_status IS NULL OR btrim(c.grade_status) = '' "
    "OR lower(btrim(c.grade_status)) IN (" + _sql_in_list(PENDING_GRADE_VALUES) + "))"
)
GRADE_CLOSED_SQL = (
    "lower(btrim(c.grade_status)) IN (" + _sql_in_list(CLOSED_GRADE_VALUES) + ")"
)

#: only_new=1：只返回新规则（判级 v3）线索；旧线索 grade_status 为 NULL/空。
ONLY_NEW_SQL = "(c.grade_status IS NOT NULL AND btrim(c.grade_status) <> '')"

#: 取 core.clues.event_ids（TEXT JSON 数组）里的首个 event_id；脏值不参与兜底。
FIRST_EVENT_ID_SQL = (
    "(CASE WHEN btrim(c.event_ids) ~ '^\\[' THEN c.event_ids::jsonb ->> 0 END)"
)
#: 音频片段引用：优先 core.clues.audio_ref，为空时回退首个事件在 core.events.clip_ref。
AUDIO_REF_SQL = (
    "COALESCE(NULLIF(btrim(c.audio_ref), ''), "
    "(SELECT NULLIF(btrim(e.clip_ref), '') FROM core.events e "
    "WHERE e.event_id = " + FIRST_EVENT_ID_SQL + " LIMIT 1))"
)

#: 线索主查询（列表与详情共用；room 优先取线索自身，回退犯人档案）。
CLUE_FROM = (
    "FROM core.clues c "
    "LEFT JOIN public.device d ON d.node_id = c.node_id AND d.deleted_at IS NULL "
    "LEFT JOIN public.inmate i ON i.inmate_id = d.inmate_id"
)
CLUE_SELECT = (
    "SELECT c.clue_id, c.ts, c.level, c.risk_dir, c.room, c.node_id, "
    "c.chair_summary, c.grade_status, c.demo, " + AUDIO_REF_SQL + " AS audio_ref, "
    "c.context_refs, "
    "c.session_id, c.review_result, c.reviewed_by, c.reviewed_at, "
    "COALESCE(c.room, i.room) AS room_display, "
    "d.inmate_id AS device_inmate_id, i.inmate_id AS inmate_id, "
    "i.name AS inmate_name "
    + CLUE_FROM
)


# ---------- 纯函数：参数校验 / 归一（离线单测直接覆盖） ----------


def risk_label(risk_dir: Any) -> str:
    """risk_dir -> 中文风险标签。"""
    key = str(risk_dir or "none").strip().lower()
    return RISK_LABELS.get(key, "风险方向待判")


def normalize_status_filter(value: Any) -> str:
    """status 查询参数 -> all|pending|reviewed|closed；非法值 400 E_INVALID_PAYLOAD。"""
    text = str(value or "").strip().lower()
    if not text or text == "all":
        return "all"
    if text in VALID_STATUS_FILTERS:
        return text
    raise PortalError(
        "E_INVALID_PAYLOAD", "status 只支持 all/pending/reviewed/closed", 400
    )


def normalize_level(value: Any) -> Optional[int]:
    """level 查询参数 -> 1/2/3 或 None；非法值 400 E_INVALID_PAYLOAD。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        level = int(value)
    except (TypeError, ValueError) as exc:
        raise PortalError("E_INVALID_PAYLOAD", "level 只支持 1/2/3", 400) from exc
    if level not in VALID_LEVELS:
        raise PortalError("E_INVALID_PAYLOAD", "level 只支持 1/2/3", 400)
    return level


def normalize_limit(value: Any) -> int:
    """limit 查询参数：默认 50，上限 200（超过按 200 截断）；非正整数 400。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_LIMIT
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise PortalError("E_INVALID_PAYLOAD", "limit 需为正整数", 400) from exc
    if limit < 1:
        raise PortalError("E_INVALID_PAYLOAD", "limit 需为正整数", 400)
    return min(limit, MAX_LIMIT)


def normalize_only_new(value: Any) -> bool:
    """only_new 查询参数 -> bool（0/1，兼容 true/false）；非法值 400 E_INVALID_PAYLOAD。"""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("", "0", "false", "no", "off"):
        return False
    if text in ("1", "true", "yes", "on"):
        return True
    raise PortalError("E_INVALID_PAYLOAD", "only_new 只支持 0/1", 400)


def build_filters(
    status: str,
    level: Optional[int],
    room: Optional[str],
    only_new: bool = False,
) -> Tuple[str, List[Any]]:
    """构造 WHERE 子句与参数（status / only_new 已归一）。"""
    clauses: List[str] = []
    params: List[Any] = []
    if status == "pending":
        clauses.append(GRADE_PENDING_SQL)
    elif status == "reviewed":
        clauses.append("NOT " + GRADE_PENDING_SQL)
    elif status == "closed":
        clauses.append(GRADE_CLOSED_SQL)
    if only_new:
        clauses.append(ONLY_NEW_SQL)
    if level is not None:
        clauses.append("c.level = %s")
        params.append(int(level))
    room_text = common.clean_text(room)
    if room_text:
        clauses.append("COALESCE(c.room, i.room) = %s")
        params.append(room_text)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def parse_context_refs(value: Any) -> List[Dict[str, Any]]:
    """context_refs 原样返回（JSONB 可能是 list / JSON 字符串 / None，防御性解析）。"""
    if value is None or value == "":
        return []
    data = value
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return []


def _hour_of_ms(ts: Any) -> Optional[int]:
    """毫秒时间戳 -> 本地小时（容器时区 Asia/Shanghai）。"""
    value = common.int_or_none(ts)
    if value is None:
        return None
    import datetime as _dt
    return int(_dt.datetime.fromtimestamp(value / 1000.0).hour)


def _is_night_hour(hour: Optional[int]) -> bool:
    """夜间口径：21:00-06:00（与 grading.night_hours 一致）。"""
    return hour is not None and (hour >= 21 or hour < 6)


def load_evidence_map(db: Any, clue_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """批量取 core.evidence（用于展示判级因子/声学/黑话等真实证据链）。"""
    ids = [str(item) for item in (clue_ids or []) if item]
    if not ids:
        return {}
    rows = db.fetch_all(
        "SELECT clue_id, etype, proposition, reliability FROM core.evidence "
        "WHERE clue_id = ANY(%s) ORDER BY created_at, eid",
        (ids,),
    )
    result: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        result.setdefault(str(row.get("clue_id")), []).append(row)
    return result


def build_evidence(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 risk_dir / chair_summary 生成 1~2 条证据摘要（weight 为 0~1 展示权重）。"""
    real_rows = row.get("_evidence") or []
    if real_rows:
        evidence: List[Dict[str, Any]] = []
        for item in real_rows[:4]:
            proposition = common.clean_text(item.get("proposition")) or ""
            etype = str(item.get("etype") or "evidence")
            evidence.append(
                {
                    "factor": etype,
                    "label": proposition[:24] or etype,
                    "weight": round(float(item.get("reliability") or 0.5), 2),
                    "detail": proposition,
                }
            )
        return evidence
    level = common.int_or_none(row.get("level"))
    weight = {1: 0.8, 2: 0.6, 3: 0.4}.get(level, 0.4)
    evidence: List[Dict[str, Any]] = []
    risk_dir = str(row.get("risk_dir") or "none").strip().lower() or "none"
    if risk_dir != "none":
        evidence.append(
            {
                "factor": "risk_dir",
                "label": risk_label(risk_dir),
                "weight": weight,
                "detail": "风险方向判定为「%s」" % risk_label(risk_dir),
            }
        )
    summary = common.clean_text(row.get("chair_summary"))
    if summary:
        evidence.append(
            {
                "factor": "chair_summary",
                "label": "判级摘要",
                "weight": 0.5,
                "detail": summary,
            }
        )
    if not evidence:
        evidence.append(
            {
                "factor": "level",
                "label": "线索等级",
                "weight": weight,
                "detail": "L%s 线索，暂无摘要与风险方向"
                % (level if level is not None else "-"),
            }
        )
    return evidence[:2]


def clue_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """core.clues(+设备/犯人) 行 -> 列表契约 ClueItem。"""
    risk_dir = str(row.get("risk_dir") or "none").strip().lower() or "none"
    audio_ref = common.clean_text(row.get("audio_ref"))
    return {
        "clue_id": row.get("clue_id"),
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "risk_dir": risk_dir,
        "risk_label": risk_label(risk_dir),
        "room": row.get("room_display") or row.get("room"),
        "inmate_id": row.get("inmate_id") or row.get("device_inmate_id"),
        "inmate_name": row.get("inmate_name"),
        "chair_summary": str(row.get("chair_summary") or ""),
        "grade_status": str(row.get("grade_status") or "").strip() or GRADE_PENDING,
        "demo": bool(common.int_or_none(row.get("demo")) or 0),
        "audio_available": bool(audio_ref),
        "context_refs": parse_context_refs(row.get("context_refs")),
        "session_id": row.get("session_id"),
        "night": _is_night_hour(_hour_of_ms(row.get("ts"))),
        "rule_version": "v3" if str(row.get("grade_status") or "").strip() else "legacy",
        "time_label": "夜间" if _is_night_hour(_hour_of_ms(row.get("ts"))) else "",
        "evidence": build_evidence(row),
    }


def clue_detail_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """详情契约：列表字段 + 复核信息 + node_id。"""
    item = clue_item(row)
    item["node_id"] = row.get("node_id")
    item["review_result"] = row.get("review_result")
    item["reviewed_by"] = row.get("reviewed_by")
    item["reviewed_at"] = common.int_or_none(row.get("reviewed_at"))
    return item


def normalize_review_status(value: Any) -> str:
    """复核 body.status -> reviewed|closed；非法值 400 E_INVALID_PAYLOAD。"""
    text = str(value or "").strip().lower()
    if text not in ("reviewed", "closed"):
        raise PortalError(
            "E_INVALID_PAYLOAD", "status 只支持 reviewed/closed", 400
        )
    return text


def grade_status_for_review(status: str) -> str:
    """复核动作 -> 写入 core.clues.grade_status 的中文取值。"""
    return GRADE_CLOSED if status == "closed" else GRADE_REVIEWED


def review_result_for(status: str, note: Optional[str]) -> str:
    """复核结论：优先用备注，未填则记录状态中文（避免 review_result 为空）。"""
    return common.clean_text(note) or grade_status_for_review(status)


# ---------- 查询 / 写入（db 只需 fetch_all/fetch_one/execute） ----------


def list_clues(
    db: Any,
    status: str = "all",
    level: Optional[int] = None,
    room: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    only_new: bool = False,
) -> Dict[str, Any]:
    """线索列表：ts DESC；only_new=True 只返回 grade_status 非空的新规则线索。"""
    where, params = build_filters(status, level, room, only_new)
    count_row = db.fetch_one(
        "SELECT COUNT(*) AS total " + CLUE_FROM + where, params
    ) or {}
    rows = db.fetch_all(
        CLUE_SELECT + where + " ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s",
        list(params) + [int(limit)],
    )
    evidence_map = load_evidence_map(db, [row.get("clue_id") for row in rows])
    for row in rows:
        row["_evidence"] = evidence_map.get(str(row.get("clue_id")))
    return {
        "items": [clue_item(row) for row in rows],
        "total": common.int_or_none(count_row.get("total")) or 0,
    }


def get_clue_row(db: Any, clue_id: str) -> Optional[Dict[str, Any]]:
    """按 clue_id 取原始行（含设备/犯人关联）。"""
    rows = db.fetch_all(CLUE_SELECT + " WHERE c.clue_id = %s", (str(clue_id),))
    return rows[0] if rows else None


def find_clue_message(
    db: Any, clue_id: str, node_id: Any, ts: Any
) -> Optional[Dict[str, Any]]:
    """尽力关联 public.message：先按 clue_id，再回退 node_id+ts；无则 None。"""
    row = db.fetch_one(
        common.MESSAGE_SELECT
        + " WHERE m.clue_id = %s ORDER BY m.ts DESC, m.message_id DESC LIMIT 1",
        (str(clue_id),),
    )
    ts_value = common.int_or_none(ts)
    if row is None and node_id and ts_value is not None:
        row = db.fetch_one(
            common.MESSAGE_SELECT
            + " WHERE m.node_id = %s AND m.ts = %s "
            "ORDER BY m.message_id DESC LIMIT 1",
            (str(node_id), int(ts_value)),
        )
    return common.message_item(row) if row else None


def get_clue(db: Any, clue_id: str) -> Optional[Dict[str, Any]]:
    """线索详情（含 evidence/context_refs/关联 message/复核信息）。"""
    row = get_clue_row(db, clue_id)
    if row is None:
        return None
    evidence_map = load_evidence_map(db, [str(clue_id)])
    row["_evidence"] = evidence_map.get(str(clue_id))
    item = clue_detail_item(row)
    item["message"] = find_clue_message(
        db, clue_id, row.get("node_id"), row.get("ts")
    )
    return item


def apply_review(
    db: Any,
    clue_id: str,
    status: str,
    note: Optional[str],
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """复核回写 core.clues + 写 public.audit_log，返回更新后的详情。"""
    row = get_clue_row(db, clue_id)
    if row is None:
        raise PortalError("E_NOT_FOUND", "线索不存在", 404)
    grade_status = grade_status_for_review(status)
    review_result = review_result_for(status, note)
    reviewed_at = common.now_ms()
    actor = str(user.get("name") or user.get("sub") or "")
    db.execute(
        "UPDATE core.clues SET grade_status = %s, review_result = %s, "
        "reviewed_by = %s, reviewed_at = %s WHERE clue_id = %s",
        (grade_status, review_result, actor, reviewed_at, str(clue_id)),
    )
    common.audit(
        db,
        actor,
        "clue.review",
        str(clue_id),
        {
            "status": status,
            "grade_status": grade_status,
            "review_result": review_result,
            "note": common.clean_text(note),
        },
    )
    return get_clue(db, clue_id) or {}


# ---------- 音频代理（P4：portal 代理边缘片段） ----------


def edge_api_base() -> str:
    """边缘 API 基址：WSCF_EDGE_API > 默认 http://127.0.0.1:8765（不带尾斜杠）。"""
    text = common.clean_text(os.environ.get(EDGE_API_ENV))
    return (text or DEFAULT_EDGE_API).rstrip("/")


def build_clip_url(clip_ref: str, edge_api: Optional[str] = None) -> str:
    """clip_ref -> 边缘片段 URL（clip_ref 内的路径斜杠保留，其余字符转义）。"""
    base = (common.clean_text(edge_api) or edge_api_base()).rstrip("/")
    ref = str(clip_ref or "").lstrip("/")
    return base + "/v1/clips/" + urllib.parse.quote(ref, safe="/")


def edge_clip_token() -> Optional[str]:
    """边缘片段鉴权 token；未配置返回 None（不发送鉴权头）。"""
    return common.clean_text(os.environ.get(EDGE_CLIP_TOKEN_ENV))


def audio_proxy_error(status: int) -> PortalError:
    """边缘状态码 -> 契约错误：404/410 -> 404（不可回放）；403/5xx -> 502。"""
    if status == 404:
        return PortalError(
            "E_AUDIO_NOT_FOUND", "音频不存在或已过期（保留 7 天）", 404
        )
    if status == 410:
        return PortalError("E_AUDIO_EXPIRED", "音频已过期（仅保留 7 天）", 404)
    return PortalError("E_AUDIO_UNAVAILABLE", "音频服务暂不可用，请稍后重试", 502)


def fetch_edge_clip(
    clip_ref: str,
    edge_api: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = AUDIO_PROXY_TIMEOUT_S,
) -> bytes:
    """用 urllib 拉取边缘音频字节（不引入新依赖）；失败翻译成契约错误。"""
    url = build_clip_url(clip_ref, edge_api)
    request = urllib.request.Request(
        url, method="GET", headers={"Accept": AUDIO_MEDIA_TYPE}
    )
    auth_token = edge_clip_token() if token is None else common.clean_text(token)
    if auth_token:
        request.add_header(EDGE_CLIP_TOKEN_HEADER, auth_token)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
    except urllib.error.HTTPError as exc:  # 先于 URLError：HTTPError 是其子类
        raise audio_proxy_error(int(getattr(exc, "code", 0) or 0)) from exc
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        raise PortalError(
            "E_AUDIO_UNAVAILABLE", "音频服务暂不可用，请稍后重试", 502
        ) from exc
    return bytes(data or b"")


def audio_filename(clue_id: Any) -> str:
    """inline 回放文件名：仅保留安全字符，避免响应头注入。"""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(clue_id or "")).strip("._")
    return (safe or "audio") + ".wav"


def audio_actor(user: Dict[str, Any]) -> str:
    """播放审计 actor：admin 模式优先 police_id；screen 模式固定记 "screen"。"""
    payload = user or {}
    for key in ("police_id", "sub", "name"):
        text = common.clean_text(payload.get(key))
        if text:
            return text
    return SCREEN_ACTOR


def first_event_id(value: Any) -> Optional[str]:
    """core.clues.event_ids（TEXT JSON 数组 / list）-> 首个非空 event_id。"""
    if not value:
        return None
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return None
    if isinstance(data, (list, tuple)):
        for item in data:
            text = common.clean_text(item)
            if text:
                return text
    return None


def resolve_audio_ref(db: Any, clue_id: str) -> str:
    """取线索可回放的 clip_ref：audio_ref 优先，为空回退事件 clip_ref；无则 404。

    兜底链：core.clues.audio_ref -> core.clues.event_ids[0] -> core.events.event_id
    -> core.events.clip_ref（与 CLUE_SELECT 的 AUDIO_REF_SQL 口径一致）。
    """
    rows = db.fetch_all(
        "SELECT c.clue_id, c.audio_ref, c.event_ids "
        "FROM core.clues c WHERE c.clue_id = %s",
        (str(clue_id),),
    )
    row = rows[0] if rows else None
    if row is None:
        raise PortalError("E_NOT_FOUND", "线索不存在", 404)
    clip_ref = common.clean_text(row.get("audio_ref"))
    if clip_ref:
        return clip_ref
    event_id = first_event_id(row.get("event_ids"))
    if event_id:
        event = db.fetch_one(
            "SELECT clip_ref FROM core.events WHERE event_id = %s", (event_id,)
        )
        clip_ref = common.clean_text(event.get("clip_ref")) if event else None
        if clip_ref:
            return clip_ref
    raise PortalError("E_NO_AUDIO", "该线索没有音频片段", 404)


def attach_message_clues(db: Any, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """给 message_item 补 clue_id（未挂时按 node_id+ts 关联 core.clues）与 acoustic_tags。

    大屏 messages 用：public.message.clue_id 由 ingest 挂载，但慢路径新线索可能尚未回填；
    这里按 (node_id, ts) 精确匹配 core.clues 兜底，acoustic_tags 暂为空数组（P4 再填）。
    """
    if not items:
        return items
    pairs: List[Tuple[str, int]] = []
    for item in items:
        item.setdefault("acoustic_tags", [])
        if item.get("clue_id") or not item.get("node_id"):
            continue
        ts = common.int_or_none(item.get("ts"))
        if ts is None:
            continue
        pairs.append((str(item["node_id"]), ts))
    if pairs:
        node_ids = sorted({pair[0] for pair in pairs})
        timestamps = sorted({pair[1] for pair in pairs})
        rows = db.fetch_all(
            "SELECT clue_id, node_id, ts FROM core.clues "
            "WHERE node_id = ANY(%s) AND ts = ANY(%s)",
            (node_ids, timestamps),
        )
        mapping: Dict[Tuple[str, int], Any] = {}
        for row in rows:
            key = (
                str(row.get("node_id") or ""),
                common.int_or_none(row.get("ts")) or 0,
            )
            mapping.setdefault(key, row.get("clue_id"))
        for item in items:
            if item.get("clue_id"):
                continue
            key = (
                str(item.get("node_id") or ""),
                common.int_or_none(item.get("ts")) or 0,
            )
            item["clue_id"] = mapping.get(key)
    return items


# ---------- 路由 ----------


def review_user(request: Request) -> Dict[str, Any]:
    """复核操作者：screen 模式免登录（记 "screen"）；admin 模式必须 JWT，否则 401。"""
    config = common.get_config(request)
    if str(getattr(config, "mode", "") or "").strip().lower() == "screen":
        return {"name": SCREEN_ACTOR, "sub": SCREEN_ACTOR, "role": SCREEN_ACTOR}
    return current_user(request)


@router.get("")
def clues_list(
    request: Request,
    status: str = Query(default="all", description="all|pending|reviewed|closed"),
    level: Optional[int] = Query(default=None, description="1|2|3"),
    room: Optional[str] = Query(default=None, description="按监室过滤"),
    only_new: Optional[str] = Query(
        default=None, description="1=只看新规则（判级 v3）线索"
    ),
    limit: int = Query(default=DEFAULT_LIMIT, description="条数上限，默认 50，最大 200"),
) -> dict:
    """线索列表（ts DESC）。only_new=1 时只返回 grade_status 非空的新规则线索。"""
    return list_clues(
        common.get_db(request),
        status=normalize_status_filter(status),
        level=normalize_level(level),
        room=common.clean_text(room),
        limit=normalize_limit(limit),
        only_new=normalize_only_new(only_new),
    )


class ReviewIn(BaseModel):
    """POST /api/clues/{clue_id}/review 请求体。"""

    status: str
    note: Optional[str] = None


@router.get("/{clue_id}/audio")
def clue_audio(
    clue_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(review_user),
) -> Response:
    """播放线索音频：portal 代理边缘片段，成功回放写 public.audit_log。

    - screen 模式免登录（actor="screen"）；admin 模式需 CurrentUser（与 review 一致）；
    - 音频字节原样返回 audio/wav + Content-Disposition: inline；
    - 边缘 404/410 -> 404 E_AUDIO_NOT_FOUND / E_AUDIO_EXPIRED；403/5xx/不可达 -> 502。
    """
    db = common.get_db(request)
    clip_ref = resolve_audio_ref(db, clue_id)
    data = fetch_edge_clip(clip_ref)
    common.audit(
        db,
        audio_actor(user),
        "audio.play",
        str(clue_id),
        {"clip_ref": clip_ref, "bytes": len(data)},
    )
    return Response(
        content=data,
        media_type=AUDIO_MEDIA_TYPE,
        headers={
            "Content-Disposition": 'inline; filename="%s"' % audio_filename(clue_id),
            "Cache-Control": "no-store",
        },
    )


@router.post("/{clue_id}/review")
def clue_review(
    clue_id: str,
    body: ReviewIn,
    request: Request,
    user: Dict[str, Any] = Depends(review_user),
) -> dict:
    """民警复核：写 grade_status/review_result/reviewed_by/reviewed_at + 审计日志。

    screen 模式（大屏 8502）免登录，actor="screen"；admin 模式（8501）仍要求 JWT。
    """
    status = normalize_review_status(body.status)
    return apply_review(
        common.get_db(request), clue_id, status, body.note, user
    )


@router.get("/{clue_id}")
def clue_detail(clue_id: str, request: Request) -> dict:
    """线索详情。"""
    item = get_clue(common.get_db(request), clue_id)
    if item is None:
        raise PortalError("E_NOT_FOUND", "线索不存在", 404)
    return item
