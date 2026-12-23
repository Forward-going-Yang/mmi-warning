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
  * risk_dir / risk_dirs（同义，可逗号分隔或重复参数，两者可同时传并合并）命中主方向
    c.risk_dir 或次方向 explain.risk_dirs 任一；与 level/levels 等其余条件取交集（AND），
    非法值 400 E_INVALID_PAYLOAD；不传时不过滤（旧客户端行为不变），取值见 RISK_DIRS；
  * 列表/详情 item 新增 risk_dirs（主方向在前、去重、最多 MAX_RISK_DIRS=3 个）与
    risk_labels（与 risk_dirs 一一对应的中文标签）；旧线索无 explain.risk_dirs 时
    risk_dirs == [risk_dir]；risk_dir / risk_label 仍为主方向单值（向后兼容）；
- GET  /api/clues/{clue_id}
- POST /api/clues/{clue_id}/review  body {"status":"reviewed"|"closed","note":"可选"}
  * admin 模式（WSCF_PORTAL_MODE=admin / 8501）：必须登录（JWT），否则 401 E_AUTH_REQUIRED；
  * screen 模式（WSCF_PORTAL_MODE=screen / 8502，大屏免登录）：允许匿名复核，审计 actor 记为 "screen"。
- GET  /api/clues/{clue_id}/audio   代理边缘片段 GET {WSCF_EDGE_API}/v1/clips/{clip_ref}
  * clip_ref 取 core.clues.audio_ref；为空时回退 core.events（event_ids[0] -> event_id -> clip_ref）；
    仍无且 event_ids 为空时，合并卡回退 explain.context.merged_from[0] -> core.events.clip_ref；
    仍无 -> 404 E_NO_AUDIO；
  * 2026-12-20 音频源回退：边缘 404/410/连接失败时再请求中心
    {WSCF_CENTER_API}/v1/evidence/{clip_ref}（X-Service-Token）；两边都无 -> 404，
    中心不可达 -> 502 E_AUDIO_UNAVAILABLE；
  * 边缘 404 -> 404 E_AUDIO_NOT_FOUND；410 -> 404 E_AUDIO_EXPIRED；403/5xx/不可达 -> 502 E_AUDIO_UNAVAILABLE；
  * 成功回放写 public.audit_log（action="audio.play"，screen 模式 actor="screen"，admin 模式取 police_id）；
  * screen 模式免登录；admin 模式需 CurrentUser（与 review 一致）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel

logger = logging.getLogger(__name__)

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

#: P2 风险方向 -> 中文标签（未知值降级 danger）。
RISK_DIRS: Tuple[str, ...] = (
    "suicide", "self_harm", "assault", "danger",
    "escape", "contraband", "collusion", "none",
)
RISK_LABELS: Dict[str, str] = {
    "suicide": "自杀风险",
    "self_harm": "自伤风险",
    "assault": "伤人风险",
    "danger": "危险",
    "escape": "越狱风险",
    "contraband": "违禁品",
    "collusion": "串供风险",
    "none": "无风险指向",
}
#: 多风险方向契约上限（总计划 §1.1：主方向 + 次方向，最多 3 个）。
MAX_RISK_DIRS = 3


def normalize_risk_dir(value: Any) -> str:
    """未知 risk_dir 降级 danger；空/none 保持 none。"""
    key = str(value or "none").strip().lower()
    if not key or key == "none":
        return "none"
    return key if key in RISK_DIRS else "danger"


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

#: 多风险筛选（总计划 §1.1）：主方向命中 c.risk_dir，次方向命中 explain.risk_dirs。
#: 两处 %s 传同一份方向数组（SQL 全参数化，用户输入不进 SQL 文本）；
#: CASE 先判 jsonb 类型再展开，旧线索 explain 为 NULL / 非数组 / 脏值都不会报错。
#: 列表、历史、大屏共用这一份口径（history.py 直接引用，避免两处漂移）。
RISK_DIRS_FILTER_SQL = (
    "(c.risk_dir = ANY(%s) OR EXISTS ("
    "SELECT 1 FROM jsonb_array_elements_text("
    "CASE WHEN jsonb_typeof(c.explain->'risk_dirs') = 'array' "
    "THEN c.explain->'risk_dirs' ELSE '[]'::jsonb END) d "
    "WHERE d = ANY(%s)))"
)

#: 取 core.clues.event_ids（TEXT JSON 数组）里的首个 event_id；脏值不参与兜底。
FIRST_EVENT_ID_SQL = (
    "(CASE WHEN btrim(c.event_ids) ~ '^\\[' THEN c.event_ids::jsonb ->> 0 END)"
)
#: 合并卡首个事件 id：explain.context.merged_from[0]（仅数组、非空时）。
MERGED_FIRST_EVENT_ID_SQL = (
    "(CASE WHEN jsonb_typeof(c.explain->'context'->'merged_from') = 'array' "
    "THEN NULLIF(btrim(c.explain->'context'->'merged_from'->>0), '') END)"
)
#: 合并卡首个事件在 core.events.clip_ref（2026-12-20 §2.5 历史回听兜底）。
MERGED_AUDIO_REF_SQL = (
    "(SELECT NULLIF(btrim(e.clip_ref), '') FROM core.events e "
    "WHERE e.event_id = " + MERGED_FIRST_EVENT_ID_SQL + " LIMIT 1)"
)
#: 音频片段引用：audio_ref -> event_ids[0] 事件 clip_ref -> 合并卡 merged_from[0] 事件 clip_ref。
#: 第三段仅在 event_ids 为空时生效（保留「无音频」语义）；与 clues.resolve_audio_ref 口径一致。
AUDIO_REF_SQL = (
    "COALESCE(NULLIF(btrim(c.audio_ref), ''), "
    "(SELECT NULLIF(btrim(e.clip_ref), '') FROM core.events e "
    "WHERE e.event_id = " + FIRST_EVENT_ID_SQL + " LIMIT 1), "
    "CASE WHEN " + FIRST_EVENT_ID_SQL + " IS NULL THEN "
    + MERGED_AUDIO_REF_SQL + " END)"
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
    "c.explain, "
    "c.session_id, c.review_result, c.reviewed_by, c.reviewed_at, "
    "COALESCE(c.room, i.room) AS room_display, "
    "d.inmate_id AS device_inmate_id, i.inmate_id AS inmate_id, "
    "i.name AS inmate_name "
    + CLUE_FROM
)


# ---------- 纯函数：参数校验 / 归一（离线单测直接覆盖） ----------

#: 合并卡原始消息：explain.context.merged_from 可能是事件 id（SIM-/BOX01- 等）、
#: 数字 message_id 或 source_id；事件 id 走 core.events.event_id -> (node_id, ts)
#: -> public.message 解析（2026-12-20 §2.4：P0-2 合并卡成员消息的 source_id 是数字，
#: 只按 source_id 匹配会全部落空），数字/文本 source_id 与 message_id 仍兼容。
MERGED_MESSAGES_LIMIT = 20

MERGED_MESSAGE_SELECT = (
    "SELECT m.message_id, m.source_id, m.ts, m.text, m.level, m.category, "
    "m.category_zh, m.inmate_id, m.node_id, m.emotion, m.emotion_score, "
    "m.emotion_detail, m.acoustic_tags, i.name AS inmate_name, "
    "(SELECT ARRAY_AGG(e.event_id ORDER BY e.event_id) FROM core.events e "
    "WHERE e.node_id = m.node_id AND e.ts = m.ts) AS event_ids "
    "FROM message m LEFT JOIN inmate i ON i.inmate_id = m.inmate_id "
    "WHERE m.message_id = ANY(%s::bigint[]) OR m.source_id = ANY(%s) "
    "OR EXISTS (SELECT 1 FROM core.events e "
    "WHERE e.event_id = ANY(%s) AND e.node_id = m.node_id AND e.ts = m.ts) "
    "ORDER BY COALESCE(m.source = 'clue', FALSE), m.message_id"
)


def _merged_id_params(ids: Sequence[str]) -> tuple:
    """merged_from 列表 -> (事件 id 列表, 数字 message_id 列表)，两条路径都走索引。"""
    textual: List[str] = []
    numeric: List[int] = []
    for item in ids:
        text = str(item).strip()
        if not text:
            continue
        if text.isdigit():
            numeric.append(int(text))
        else:
            textual.append(text)
    return textual, numeric


def merged_id_params(ids: Sequence[str]) -> tuple:
    """公开版 _merged_id_params（供 screen 相关消息等模块复用同一分类口径）。"""
    return _merged_id_params(ids)


def merged_query_params(ids: Sequence[str]) -> tuple:
    """合并卡查询参数 -> (数字 message_id 列表, 全部文本 id 列表, 事件 id 列表)。

    - 数字 message_id 列表：m.message_id = ANY(%s::bigint[])；
    - 全部文本 id 列表：m.source_id = ANY(%s)（兼容数字 source_id 与事件 id）；
    - 事件 id 列表：core.events.event_id = ANY(%s) -> (node_id, ts) -> message。
    """
    textual, numeric = _merged_id_params(ids)
    textual = list(dict.fromkeys(textual))
    numeric = list(dict.fromkeys(numeric))
    all_text: List[str] = []
    for item in ids:
        text = str(item).strip()
        if text and text not in all_text:
            all_text.append(text)
    return numeric, all_text, textual


def parse_merged_from(
    explain: Any, limit: Optional[int] = MERGED_MESSAGES_LIMIT
) -> List[str]:
    """explain.context.merged_from -> 去重后的 id 列表（普通卡/旧线索返回 []）。

    limit 默认 MERGED_MESSAGES_LIMIT（合并卡时间线最多 20 条）；传 None 不截断
    （大屏点卡相关消息用，避免超过 20 条成员时被截断）。
    """
    if not isinstance(explain, dict):
        explain = parse_explain(explain)
    if not isinstance(explain, dict):
        return []
    context = explain.get("context")
    raw = context.get("merged_from") if isinstance(context, dict) else None
    if not isinstance(raw, list):
        return []
    ids: List[str] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, (str, int)):
            text = str(item).strip()
            if text and text not in ids:
                ids.append(text)
    if limit is not None:
        ids = ids[: max(0, int(limit))]
    return ids


def merged_message_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """public.message 行 -> 合并卡时间线消息（只保留展示必需字段）。"""
    return {
        "message_id": common.int_or_none(row.get("message_id")),
        "ts": common.int_or_none(row.get("ts")) or 0,
        "text": str(row.get("text") or ""),
        "inmate_name": row.get("inmate_name"),
        "emotion": row.get("emotion"),
        "acoustic_tags": common.acoustic_tags_list(row.get("acoustic_tags")),
        "level": common.int_or_none(row.get("level")),
        "category": row.get("category"),
        "category_zh": row.get("category_zh"),
    }


def _merged_message_lookup(
    rows: Optional[Sequence[Any]],
) -> Dict[str, Dict[str, Any]]:
    """message 行 -> {message_id / source_id / 关联事件 id -> item} 查找表。

    event_ids 来自 MERGED_MESSAGE_SELECT 的 ARRAY_AGG(core.events.event_id)；
    这样 explain.context.merged_from 里的 event_id 也能按事件定位到消息，同时保留
    merged_from 原始顺序（_ordered_merged_messages 按 id 顺序取）。
    """
    lookup: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = merged_message_item(row)
        message_id = item.get("message_id")
        if message_id is not None:
            lookup.setdefault(str(message_id), item)
        source_id = common.clean_text(row.get("source_id"))
        if source_id:
            lookup.setdefault(str(source_id), item)
        for event_id in _event_id_values(row.get("event_ids")):
            lookup.setdefault(event_id, item)
    return lookup


def _event_id_values(value: Any) -> List[str]:
    """ARRAY_AGG 结果（list）/ JSON 数组字符串 -> 去重事件 id 列表；脏值静默跳过。"""
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, (list, tuple, set)):
        return []
    result: List[str] = []
    for entry in data:
        text = common.clean_text(entry)
        if text and text not in result:
            result.append(text)
    return result


def _ordered_merged_messages(
    ids: Sequence[str], rows: Optional[Sequence[Any]]
) -> List[Dict[str, Any]]:
    lookup = _merged_message_lookup(rows)
    result: List[Dict[str, Any]] = []
    seen: set = set()
    for key in ids:
        item = lookup.get(str(key))
        if item is None:
            continue
        message_id = item.get("message_id")
        if message_id in seen:
            continue
        seen.add(message_id)
        result.append(item)
    return result


def load_merged_messages(db: Any, explain: Any) -> List[Dict[str, Any]]:
    """按 explain.context.merged_from 查 public.message；缺失/非法 id 静默跳过。"""
    ids = parse_merged_from(explain)
    if not ids:
        return []
    try:
        rows = db.fetch_all(MERGED_MESSAGE_SELECT, merged_query_params(ids))
    except Exception as exc:
        logger.warning("合并卡消息查询失败（降级为空）: %s", exc)
        return []
    return _ordered_merged_messages(ids, rows)


def attach_merged_messages(
    db: Any, items: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """批量给 ClueItem 补 merged_messages（一次查询；缺失 message 的线索不加字段）。"""
    if not items:
        return items
    id_lists = [parse_merged_from(item.get("explain")) for item in items]
    wanted: List[str] = []
    for ids in id_lists:
        for merged_id in ids:
            if merged_id not in wanted:
                wanted.append(merged_id)
    if not wanted:
        return items
    try:
        rows = db.fetch_all(MERGED_MESSAGE_SELECT, merged_query_params(wanted))
    except Exception as exc:
        logger.warning("合并卡消息批量查询失败（降级）: %s", exc)
        return items
    lookup = _merged_message_lookup(rows)
    for item, ids in zip(items, id_lists, strict=False):
        selected: List[Dict[str, Any]] = []
        seen: set = set()
        for merged_id in ids:
            row_item = lookup.get(str(merged_id))
            if row_item is None:
                continue
            message_id = row_item.get("message_id")
            if message_id in seen:
                continue
            seen.add(message_id)
            selected.append(row_item)
        if selected:
            item["merged_messages"] = selected
    return items



def risk_label(risk_dir: Any) -> str:
    """risk_dir -> 中文风险标签（未知值按 danger）。"""
    key = normalize_risk_dir(risk_dir)
    return RISK_LABELS.get(key, RISK_LABELS["danger"])


def risk_dirs_from_explain(explain: Any, risk_dir: Any = None) -> List[str]:
    """多风险方向列表（主方向在第一位，总计划 §1.1）。

    - 主方向取 core.clues.risk_dir（归一后固定第一位）；
    - 次方向取 explain.risk_dirs：只收 RISK_DIRS 合法值，去重、忽略 none；
    - 旧线索无该字段 -> [risk_dir]；
    - explain 为 None / JSON 字符串 / 非对象时不抛异常（旧数据兼容）。
    """
    main = normalize_risk_dir(risk_dir)
    dirs: List[str] = [main]
    data = explain if isinstance(explain, dict) else parse_explain(explain)
    raw = data.get("risk_dirs") if isinstance(data, dict) else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except (TypeError, ValueError):
                raw = [text]
        else:
            raw = [text]
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, bool):
                continue
            text = str(item if item is not None else "").strip().lower()
            if not text or text == "none" or text not in RISK_DIRS:
                continue
            if text in dirs:
                continue
            dirs.append(text)
            if len(dirs) >= MAX_RISK_DIRS:
                break
    return dirs


def risk_labels_for(risk_dirs: Sequence[Any]) -> List[str]:
    """风险方向列表 -> 一一对应的中文标签列表（未知值按 danger）。"""
    return [risk_label(item) for item in risk_dirs]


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


def normalize_levels(value: Any) -> Optional[List[int]]:
    """levels 查询参数 -> 去重升序的 [1,2,3]；None/空 -> None（不筛等级）。

    同时兼容两种客户端写法：
    - 逗号分隔：levels=1,2（FastAPI 收到 ["1,2"]）；
    - 重复参数：levels=1&levels=2（FastAPI 收到 ["1","2"]）。
    非法等级 / 非法文本一律 400 E_INVALID_PAYLOAD（与 normalize_level 同口径）。
    """
    if value is None:
        return None
    if isinstance(value, (str, int)) or not isinstance(value, (list, tuple, set)):
        values: Sequence[Any] = [value]
    else:
        values = list(value)
    levels: List[int] = []
    for item in values:
        for part in str(item if item is not None else "").split(","):
            text = part.strip()
            if not text:
                continue
            try:
                level = int(text)
            except (TypeError, ValueError) as exc:
                raise PortalError(
                    "E_INVALID_PAYLOAD",
                    "levels 只支持 1/2/3（逗号分隔或重复参数）",
                    400,
                ) from exc
            if level not in VALID_LEVELS:
                raise PortalError(
                    "E_INVALID_PAYLOAD",
                    "levels 只支持 1/2/3（逗号分隔或重复参数）",
                    400,
                )
            if level not in levels:
                levels.append(level)
    return sorted(levels) or None


def normalize_risk_dirs(value: Any) -> Optional[List[str]]:
    """risk_dir 查询参数 -> 去重后的合法方向列表；None/空 -> None（不筛风险方向）。

    兼容两种客户端写法（与 levels 同口径）：
    - 逗号分隔：risk_dir=escape,contraband（FastAPI 收到 ["escape,contraband"]）；
    - 重复参数：risk_dir=escape&risk_dir=contraband（FastAPI 收到 ["escape","contraband"]）。
    合法值见 RISK_DIRS（P2 七类 + none，大小写/空白已归一）；
    非法值一律 400 E_INVALID_PAYLOAD（旧客户端不传时不过滤，行为不变）。
    """
    if value is None:
        return None
    if isinstance(value, (str, int)) or not isinstance(value, (list, tuple, set)):
        values: Sequence[Any] = [value]
    else:
        values = list(value)
    message = "risk_dir 只支持 %s（逗号分隔或重复参数）" % "/".join(RISK_DIRS)
    dirs: List[str] = []
    for item in values:
        for part in str(item if item is not None else "").split(","):
            text = part.strip().lower()
            if not text:
                continue
            if text not in RISK_DIRS:
                raise PortalError("E_INVALID_PAYLOAD", message, 400)
            if text not in dirs:
                dirs.append(text)
    return dirs or None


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
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
    levels: Optional[Sequence[int]] = None,
    risk_dirs: Optional[Sequence[str]] = None,
) -> Tuple[str, List[Any]]:
    """构造 WHERE 子句与参数（status / only_new 已归一）。

    levels 优先于单个 level：传入非空等级集合时按 c.level = ANY(...) 多选过滤（R2），
    否则保留旧的 level 单值过滤（向后兼容 /api/clues?level=1）。
    risk_dirs 非空时按 RISK_DIRS_FILTER_SQL 过滤（主方向 c.risk_dir 或次方向
    explain.risk_dirs 任一命中），与等级条件 AND（取交集）。
    """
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
    # 防御：levels 已由 normalize_levels 归一，这里再容忍脏值（直接调用 build_filters 的单测）。
    selected_levels = sorted(
        {
            level
            for level in (common.int_or_none(item) for item in (levels or []))
            if level in VALID_LEVELS
        }
    )
    if selected_levels:
        clauses.append("c.level = ANY(%s)")
        params.append(selected_levels)
    elif level is not None:
        clauses.append("c.level = %s")
        params.append(int(level))
    # 防御：risk_dirs 已由 normalize_risk_dirs 归一，这里再容忍脏值（直接调用的单测）。
    selected_risk_dirs: List[str] = []
    for item in risk_dirs or []:
        text = str(item or "").strip().lower()
        if text in RISK_DIRS and text not in selected_risk_dirs:
            selected_risk_dirs.append(text)
    if selected_risk_dirs:
        clauses.append(RISK_DIRS_FILTER_SQL)
        # 两处 %s 传同一份方向数组：主方向看 c.risk_dir，次方向看 explain.risk_dirs。
        params.extend([selected_risk_dirs, list(selected_risk_dirs)])
    room_text = common.clean_text(room)
    if room_text:
        clauses.append("COALESCE(c.room, i.room) = %s")
        params.append(room_text)
    # 8502 左树范围过滤：area/cell/inmate 与 /api/screen/state 同名参数
    area_text = common.clean_text(area_id)
    if area_text:
        clauses.append("i.area_id = %s")
        params.append(area_text)
    cell_text = common.clean_text(cell_id)
    if cell_text:
        clauses.append("i.cell_id = %s")
        params.append(cell_text)
    inmate_text = common.clean_text(inmate_id)
    if inmate_text:
        clauses.append("i.inmate_id = %s")
        params.append(inmate_text)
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


def parse_explain(value: Any) -> Optional[Dict[str, Any]]:
    """core.clues.explain 原样透传（ExplainV1 dict / JSON 字符串 / NULL）。

    F-002：后端是唯一解释来源，前端只渲染；旧线索（无 explain）返回 None，前端降级。
    """
    if value is None or value == "":
        return None
    data = value
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return None
    return data if isinstance(data, dict) else None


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
    risk_dir = normalize_risk_dir(row.get("risk_dir"))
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
    risk_dir = normalize_risk_dir(row.get("risk_dir"))
    explain = parse_explain(row.get("explain"))
    # 多风险（总计划 §1.1）：主方向在第一位；旧线索无 explain.risk_dirs 时 = [risk_dir]。
    risk_dirs = risk_dirs_from_explain(explain, risk_dir)
    audio_ref = common.clean_text(row.get("audio_ref"))
    return {
        "clue_id": row.get("clue_id"),
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "risk_dir": risk_dir,
        "risk_label": risk_label(risk_dir),
        "risk_dirs": risk_dirs,
        "risk_labels": risk_labels_for(risk_dirs),
        "room": row.get("room_display") or row.get("room"),
        "inmate_id": row.get("inmate_id") or row.get("device_inmate_id"),
        "inmate_name": row.get("inmate_name"),
        "chair_summary": str(row.get("chair_summary") or ""),
        "grade_status": str(row.get("grade_status") or "").strip() or GRADE_PENDING,
        "demo": bool(common.int_or_none(row.get("demo")) or 0),
        "audio_available": bool(audio_ref),
        "context_refs": parse_context_refs(row.get("context_refs")),
        # F-002：统一解释对象原样透传（旧线索为 None）
        "explain": explain,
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


def ack_clue_pushes(
    db: Any, clue_id: str, actor: str, note: Optional[str] = None
) -> int:
    """复核即签收：把该线索的 pending/escalated 推送写入 core.acks，并回写 pushes/verdict。

    与 pipeline 的 ack_push 语义一致：同一 push 只保留一条 ack；签收后 pushes.status=acked、
    acked_at/acked_by 回写；public.verdict.acked 同步置 true。失败只记日志，不阻断复核。
    """
    try:
        rows = db.fetch_all(
            "SELECT push_id FROM core.pushes "
            "WHERE clue_id = %s AND status IN ('pending','escalated') "
            "ORDER BY created_at",
            (str(clue_id),),
        )
    except Exception:
        logger.warning("查询待签收推送失败 clue=%s", clue_id, exc_info=True)
        return 0
    moment = common.now_ms()
    actor_text = str(actor or "")
    note_text = common.clean_text(note)
    acked = 0
    for row in rows:
        push_id = str(row.get("push_id") or "")
        if not push_id:
            continue
        try:
            existing = db.fetch_one(
                "SELECT id FROM core.acks WHERE push_id = %s ORDER BY id LIMIT 1",
                (push_id,),
            )
            if existing is not None:
                db.execute(
                    "UPDATE core.acks SET staff_id=%s, action='accept', note=%s, ts=%s WHERE id=%s",
                    (actor_text, note_text, moment, int(existing["id"])),
                )
            else:
                db.execute(
                    "INSERT INTO core.acks (push_id, staff_id, action, note, ts) "
                    "VALUES (%s,%s,'accept',%s,%s)",
                    (push_id, actor_text, note_text, moment),
                )
            db.execute(
                "UPDATE core.pushes SET status='acked', acked_at=%s, acked_by=%s WHERE push_id=%s",
                (moment, actor_text, push_id),
            )
            acked += 1
        except Exception:
            logger.warning("签收回写失败 push=%s clue=%s", push_id, clue_id, exc_info=True)
    try:
        db.execute("UPDATE public.verdict SET acked = TRUE WHERE clue_id = %s", (str(clue_id),))
    except Exception:
        logger.debug("verdict acked 回写失败 clue=%s", clue_id, exc_info=True)
    return acked


# ---------- 查询 / 写入（db 只需 fetch_all/fetch_one/execute） ----------


def list_clues(
    db: Any,
    status: str = "all",
    level: Optional[int] = None,
    room: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    only_new: bool = False,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
    levels: Optional[Sequence[int]] = None,
    risk_dirs: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """线索列表：ts DESC；only_new=True 只返回 grade_status 非空的新规则线索。

    levels 非空时按多选等级过滤（与 count 共用同一份 WHERE，total 一致）。
    risk_dirs 非空时按风险方向过滤（主方向 c.risk_dir 或次方向 explain.risk_dirs
    任一命中），与等级/范围条件 AND（取交集）。
    """
    where, params = build_filters(
        status, level, room, only_new, area_id, cell_id, inmate_id, levels, risk_dirs
    )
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
    items = [clue_item(row) for row in rows]
    attach_merged_messages(db, items)
    return {
        "items": items,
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
    attach_merged_messages(db, [item])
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
    acked_pushes = ack_clue_pushes(db, clue_id, actor, note)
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
            "pushes_acked": acked_pushes,
        },
    )
    return get_clue(db, clue_id) or {}


# ---------- 音频代理（P4：portal 代理边缘片段 + 2026-12-20 中心 evidence 回退） ----------

#: 中心 evidence 回退（2026-12-20 音频源决定）：边缘 split 模式不缓存 12/17 之后片段，
#: 需回退中心 GET /v1/evidence/{clip_ref}（带 X-Service-Token）。
CENTER_API_ENV = "WSCF_CENTER_API"
CENTER_SERVICE_TOKEN_ENV = "WSCF_CENTER_SERVICE_TOKEN"
DEFAULT_CENTER_API = "http://192.168.1.142:8080"
DEFAULT_SERVICE_TOKEN = "wscf-service-local"
CENTER_SERVICE_TOKEN_HEADER = "X-Service-Token"
CENTER_EVIDENCE_PATH = "/v1/evidence/"


def edge_api_base() -> str:
    """边缘 API 基址：WSCF_EDGE_API > 默认 http://127.0.0.1:8765（不带尾斜杠）。"""
    text = common.clean_text(os.environ.get(EDGE_API_ENV))
    return (text or DEFAULT_EDGE_API).rstrip("/")


def center_api_base() -> str:
    """中心 API 基址：WSCF_CENTER_API > portal config.center_api（不带尾斜杠）。"""
    text = common.clean_text(os.environ.get(CENTER_API_ENV))
    if text:
        return text.rstrip("/")
    try:
        from ..config import get_config

        configured = str(getattr(get_config(), "center_api", "") or "").strip()
    except Exception:  # pragma: no cover - 配置初始化异常时退回默认中心地址
        configured = ""
    return (configured or DEFAULT_CENTER_API).rstrip("/")


def center_service_token() -> str:
    """中心服务令牌：WSCF_CENTER_SERVICE_TOKEN > 默认 wscf-service-local。"""
    return common.clean_text(os.environ.get(CENTER_SERVICE_TOKEN_ENV)) or DEFAULT_SERVICE_TOKEN


def build_clip_url(clip_ref: str, edge_api: Optional[str] = None) -> str:
    """clip_ref -> 边缘片段 URL（clip_ref 内的路径斜杠保留，其余字符转义）。"""
    base = (common.clean_text(edge_api) or edge_api_base()).rstrip("/")
    ref = str(clip_ref or "").lstrip("/")
    return base + "/v1/clips/" + urllib.parse.quote(ref, safe="/")


def build_center_evidence_url(
    clip_ref: str, center_api: Optional[str] = None
) -> str:
    """clip_ref -> 中心 evidence URL（GET {center}/v1/evidence/{clip_ref}）。"""
    base = (common.clean_text(center_api) or center_api_base()).rstrip("/")
    ref = str(clip_ref or "").lstrip("/")
    return base + CENTER_EVIDENCE_PATH + urllib.parse.quote(ref, safe="/")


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
    center_api: Optional[str] = None,
    service_token: Optional[str] = None,
) -> bytes:
    """用 urllib 拉取音频片段（先边缘、失败回退中心 evidence）；失败翻译成契约错误。

    2026-12-20 音频源决定：边缘 split 模式不缓存 12/17–12/20 片段（edge 404/410 或
    连接失败），此时回退中心 GET {WSCF_CENTER_API}/v1/evidence/{clip_ref}（带
    X-Service-Token）：
    - 边缘 200 直接返回；边缘 404/410/连接失败 -> 中心 200 则返回音频；
    - 中心 404：边缘 410 -> 404 E_AUDIO_EXPIRED，否则 404 E_AUDIO_NOT_FOUND；
    - 中心 410 -> 404 E_AUDIO_EXPIRED；中心 403/5xx/不可达 -> 502 E_AUDIO_UNAVAILABLE；
    - 边缘 403/5xx -> 直接 502 E_AUDIO_UNAVAILABLE（不回退中心）。
    """
    edge_url = build_clip_url(clip_ref, edge_api)
    edge_headers: Dict[str, str] = {"Accept": AUDIO_MEDIA_TYPE}
    auth_token = edge_clip_token() if token is None else common.clean_text(token)
    if auth_token:
        edge_headers[EDGE_CLIP_TOKEN_HEADER] = auth_token
    edge_status: Optional[int] = None
    try:
        return _request_clip_bytes(edge_url, edge_headers, timeout)
    except urllib.error.HTTPError as exc:  # 先于 URLError：HTTPError 是其子类
        edge_status = int(getattr(exc, "code", 0) or 0)
        if edge_status not in (404, 410):
            raise audio_proxy_error(edge_status) from exc
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        edge_status = None  # 边缘连接失败：同样回退中心

    center_url = build_center_evidence_url(clip_ref, center_api)
    center_headers: Dict[str, str] = {
        "Accept": AUDIO_MEDIA_TYPE,
        CENTER_SERVICE_TOKEN_HEADER: (
            common.clean_text(service_token) or center_service_token()
        ),
    }
    try:
        return _request_clip_bytes(center_url, center_headers, timeout)
    except urllib.error.HTTPError as exc:
        center_status = int(getattr(exc, "code", 0) or 0)
        if center_status == 404:
            if edge_status == 410:
                raise PortalError(
                    "E_AUDIO_EXPIRED", "音频已过期（仅保留 7 天）", 404
                ) from exc
            raise PortalError(
                "E_AUDIO_NOT_FOUND", "音频不存在或已过期（保留 7 天）", 404
            ) from exc
        if center_status == 410:
            raise PortalError("E_AUDIO_EXPIRED", "音频已过期（仅保留 7 天）", 404) from exc
        raise PortalError(
            "E_AUDIO_UNAVAILABLE", "音频服务暂不可用，请稍后重试", 502
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        raise PortalError(
            "E_AUDIO_UNAVAILABLE", "音频服务暂不可用，请稍后重试", 502
        ) from exc


def _request_clip_bytes(url: str, headers: Dict[str, str], timeout: float) -> bytes:
    """发起一次音频 GET 请求并读取字节（供边缘/中心两段复用；异常交给调用方映射）。"""
    request = urllib.request.Request(url, method="GET", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return bytes(response.read() or b"")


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


def parse_event_ids(value: Any) -> List[str]:
    """core.clues.event_ids（TEXT JSON 数组 / list）-> 去重后的 event_id 列表。"""
    if not value:
        return []
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, (list, tuple)):
        return []
    ids: List[str] = []
    for item in data:
        text = common.clean_text(item)
        if text and text not in ids:
            ids.append(text)
    return ids


def first_event_id(value: Any) -> Optional[str]:
    """core.clues.event_ids（TEXT JSON 数组 / list）-> 首个非空 event_id。"""
    ids = parse_event_ids(value)
    return ids[0] if ids else None


def resolve_audio_ref(db: Any, clue_id: str) -> str:
    """取线索可回放的 clip_ref：audio_ref -> event_ids[0] -> merged_from[0]；无则 404。

    兜底链（与 CLUE_SELECT 的 AUDIO_REF_SQL 口径一致）：
    1) core.clues.audio_ref；
    2) core.clues.event_ids[0] -> core.events.clip_ref；
    3) 仅当 event_ids 为空且 explain.context.merged_from 非空时：
       merged_from[0] -> core.events.clip_ref（合并卡回听，2026-12-20 §2.5）。
    仍无音频 -> 404 E_NO_AUDIO；线索不存在 -> 404 E_NOT_FOUND。
    """
    rows = db.fetch_all(
        "SELECT c.clue_id, c.audio_ref, c.event_ids, c.explain "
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
    merged_ids = parse_merged_from(parse_explain(row.get("explain")), limit=None)
    merged_event_id = merged_ids[0] if merged_ids else None
    if merged_event_id:
        event = db.fetch_one(
            "SELECT clip_ref FROM core.events WHERE event_id = %s",
            (merged_event_id,),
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
    level: Optional[int] = Query(default=None, description="1|2|3（单值，兼容保留）"),
    levels: Optional[List[str]] = Query(  # noqa: B008 - FastAPI 依赖注入惯例
        default=None,
        description="多选等级：levels=1,2（逗号分隔）或 levels=1&levels=2",
    ),
    risk_dir: Optional[List[str]] = Query(  # noqa: B008 - FastAPI 依赖注入惯例
        default=None,
        description="风险方向：risk_dir=escape（单值）或 risk_dir=escape,contraband（逗号分隔多值）",
    ),
    risk_dirs: Optional[List[str]] = Query(  # noqa: B008 - FastAPI 依赖注入惯例
        default=None,
        description="风险方向（与 risk_dir 同义，可逗号分隔/重复参数，合并后命中主或次任一）",
    ),
    room: Optional[str] = Query(default=None, description="按监室过滤"),
    only_new: Optional[str] = Query(
        default=None, description="1=只看新规则（判级 v3）线索"
    ),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
    cell_id: Optional[str] = Query(default=None, description="按监室过滤"),
    inmate_id: Optional[str] = Query(default=None, description="按犯人过滤"),
    limit: int = Query(default=DEFAULT_LIMIT, description="条数上限，默认 50，最大 200"),
) -> dict:
    """线索列表（ts DESC）。only_new=1 时只返回 grade_status 非空的新规则线索。

    risk_dir 与 risk_dirs 同义：合并后归一，命中主方向 c.risk_dir 或次方向
    explain.risk_dirs 任一即返回（非法值仍 400，且不查库）。
    """
    merged_risk_dirs: List[str] = list(risk_dir or []) + list(risk_dirs or [])
    return list_clues(
        common.get_db(request),
        status=normalize_status_filter(status),
        level=normalize_level(level),
        room=common.clean_text(room),
        limit=normalize_limit(limit),
        only_new=normalize_only_new(only_new),
        area_id=common.clean_text(area_id),
        cell_id=common.clean_text(cell_id),
        inmate_id=common.clean_text(inmate_id),
        levels=normalize_levels(levels),
        risk_dirs=normalize_risk_dirs(merged_risk_dirs or None),
    )


class ReviewIn(BaseModel):
    """POST /api/clues/{clue_id}/review 请求体。"""

    status: str
    note: Optional[str] = None


@router.get("/{clue_id}/audio")
def clue_audio(
    clue_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(review_user),  # noqa: B008 - FastAPI 依赖注入惯例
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
    user: Dict[str, Any] = Depends(review_user),  # noqa: B008 - FastAPI 依赖注入惯例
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
