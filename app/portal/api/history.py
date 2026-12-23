"""值班历史记录接口（2026-12-15）：线索 / 消息 / 规则命中 + CSV 导出。

需求：plan/大屏去规则化与历史记录-需求-2026-12-15.md §3。

- 只读，不改表结构：
  * 线索判级：core.clues（alias c）左连 public.device / public.inmate / cell / prison_area；
  * 消息：public.message（alias m），显式排除 source='clue' 的系统判级摘要；
  * 规则命中：从 core.clues.explain（JSONB）在 Python 侧聚合，不新增表；旧线索 explain 为空按空处理。
- 三个 tab 共用筛选：from_ms/to_ms、area_id、cell_id、inmate_name（ILIKE 模糊）、
  levels/level（多选）、risk_dir（多选，主/次风险方向任一命中）、status（复核状态）；
  SQL 全部参数化。
- 分页 page/page_size；导出 ≤5000 行，CSV 带 UTF-8 BOM；空数据返回 0 不伪造。
- 多风险（2026-12-16）：item 带 risk_dirs/risk_labels（主方向在前，旧线索回退单方向）；
  导出「风险方向」为主/次中文标签拼接，其后「风险方向列表」为英文方向 key 拼接。
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from ..errors import PortalError
from . import clues as clues_api
from . import common

router = APIRouter(prefix="/history", tags=["history"])

#: 分页默认 / 上限（前端消息 tab 50/页）。
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500
#: 单次导出上限（需求 §2.5）。
EXPORT_LIMIT = 5000
#: 规则趋势天数与每条规则最近样例数。
TREND_DAYS = 30
RECENT_PER_RULE = 5
#: 消息 tab 排除的系统判级摘要 source。
CLUE_MESSAGE_SOURCE = "clue"
#: CSV UTF-8 BOM（Excel 打开中文不乱码）。
UTF8_BOM = chr(0xFEFF)

# ---------- 规则目录（explain 聚合口径） ----------

#: 九类护栏：explain.guards 键 -> (规则 key, 中文标签)。
GUARD_RULES: Tuple[Tuple[str, str], ...] = (
    ("negation", "guard_negation"),
    ("quotation", "guard_quotation"),
    ("media", "guard_media"),
    ("dream", "guard_dream"),
    ("hypothetical", "guard_hypothetical"),
    ("past", "guard_past"),
    ("joke", "guard_joke"),
    ("third_person", "guard_third_person"),
    ("attempted", "guard_attempted"),
)

#: 规则清单顺序（规则命中 tab 的固定展示顺序）。
RULE_ORDER: Tuple[str, ...] = (
    "hard_signal",
    "guard_negation",
    "guard_quotation",
    "guard_media",
    "guard_dream",
    "guard_hypothetical",
    "guard_past",
    "guard_joke",
    "guard_third_person",
    "guard_attempted",
    "cap",
    "floor_l2",
    "rule_fallback",
    "merged",
    "scene_gate",
    "kws_only",
    "low_confidence",
)

RULE_META: Dict[str, Tuple[str, str]] = {
    "hard_signal": ("硬信号", "factors"),
    "guard_negation": ("护栏·否定", "guards"),
    "guard_quotation": ("护栏·引用", "guards"),
    "guard_media": ("护栏·影视", "guards"),
    "guard_dream": ("护栏·梦境", "guards"),
    "guard_hypothetical": ("护栏·假设", "guards"),
    "guard_past": ("护栏·过去时", "guards"),
    "guard_joke": ("护栏·玩笑", "guards"),
    "guard_third_person": ("护栏·第三人称", "guards"),
    "guard_attempted": ("护栏·未遂", "guards"),
    "cap": ("封顶", "corrections"),
    "floor_l2": ("兜底 L2", "corrections"),
    "rule_fallback": ("规则兜底（AI 不可用）", "corrections"),
    "merged": ("合并", "corrections"),
    "scene_gate": ("场景门控", "scene"),
    "kws_only": ("KWS-only", "fast_path"),
    "low_confidence": ("置信度不足", "confidence"),
}

#: 复核状态中文标签（线索判级 tab / 导出）。
REVIEW_STATUS_LABELS: Dict[str, str] = {
    "pending": "待复核",
    "reviewed": "已复核",
    "closed": "已关闭",
}

#: 前端下拉可能直接传中文/别名的筛选值 -> 接口口径（列表项仍按 API 常量返回）。
STATUS_ALIASES: Dict[str, str] = {
    "all": "all",
    "全部": "all",
    "所有": "all",
    "pending": "pending",
    "待复核": "pending",
    "reviewed": "reviewed",
    "复核": "reviewed",
    "已复核": "reviewed",
    "closed": "closed",
    "关闭": "closed",
    "已关闭": "closed",
}
RISK_ALIASES: Dict[str, str] = {
    label: key for key, label in clues_api.RISK_LABELS.items()
}
RISK_ALIASES.update(
    {
        "自杀": "suicide",
        "自伤": "self_harm",
        "伤人": "assault",
        "危险": "danger",
        "越狱": "escape",
        "违禁": "contraband",
        "串供": "collusion",
        "无风险": "none",
    }
)


# ---------- 参数归一（非法值统一 400 E_INVALID_PAYLOAD） ----------


def normalize_ms(value: Any, label: str = "时间") -> Optional[int]:
    """毫秒时间戳参数 -> int 或 None；非法值 400。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = int(float(text))
    except (TypeError, ValueError) as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "%s 需为毫秒时间戳" % label, 400
        ) from exc
    if number < 0:
        raise PortalError("E_INVALID_PAYLOAD", "%s 不能为负数" % label, 400)
    return number


def normalize_page(value: Any) -> int:
    """页码：默认 1，必须为正整数。"""
    if value is None or (isinstance(value, str) and not str(value).strip()):
        return 1
    try:
        page = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise PortalError("E_INVALID_PAYLOAD", "page 需为正整数", 400) from exc
    if page < 1:
        raise PortalError("E_INVALID_PAYLOAD", "page 需为正整数", 400)
    return page


def normalize_page_size(value: Any) -> int:
    """每页条数：默认 50，上限 500；非正整数 400。"""
    if value is None or (isinstance(value, str) and not str(value).strip()):
        return DEFAULT_PAGE_SIZE
    try:
        size = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "page_size 需为正整数", 400
        ) from exc
    if size < 1:
        raise PortalError("E_INVALID_PAYLOAD", "page_size 需为正整数", 400)
    return min(size, MAX_PAGE_SIZE)


def _param_values(value: Any) -> List[str]:
    """兼容逗号分隔 / 重复参数 / 单个值 -> 去空白的字符串列表。"""
    if value is None:
        return []
    if isinstance(value, (str, int)) or not isinstance(value, (list, tuple, set)):
        values: Sequence[Any] = [value]
    else:
        values = list(value)
    items: List[str] = []
    for item in values:
        for part in str(item if item is not None else "").split(","):
            text = part.strip()
            if text:
                items.append(text)
    return items


def normalize_status_value(value: Any) -> str:
    """复核状态：兼容中文标签/别名 -> all|pending|reviewed|closed。"""
    text = str(value or "").strip()
    if not text:
        return "all"
    mapped = STATUS_ALIASES.get(text) or STATUS_ALIASES.get(text.lower()) or text
    return clues_api.normalize_status_filter(mapped)


def normalize_levels_filter(levels: Any, level: Any = None) -> Optional[List[int]]:
    """等级多选（levels，兼容 level 单值）-> 去重升序 [1,2,3] 或 None。"""
    candidates = [
        item for item in _param_values(levels) if item.lower() not in ("all", "全部")
    ]
    if not candidates and level is not None:
        single = str(level).strip()
        if single and single.lower() not in ("all", "全部"):
            candidates = [single]
    return clues_api.normalize_levels(candidates or None)


def normalize_risk_filter(risk_dir: Any, risk_dirs: Any = None) -> Optional[List[str]]:
    """风险方向多选（risk_dir，兼容 risk_dirs 与中文标签）-> 合法方向列表或 None。"""
    values: List[str] = []
    for item in _param_values(risk_dir) + _param_values(risk_dirs):
        if item.lower() in ("all", "全部"):
            continue
        mapped = RISK_ALIASES.get(item) or item.lower()
        if mapped not in values:
            values.append(mapped)
    return clues_api.normalize_risk_dirs(values or None)


def normalize_inmate_name(value: Any) -> Optional[str]:
    """犯人姓名模糊匹配：去空白；空 -> None（不筛）。"""
    return common.clean_text(value)


def validate_range(from_ms: Optional[int], to_ms: Optional[int]) -> None:
    """起止时间校验：from_ms 不能晚于 to_ms。"""
    if from_ms is not None and to_ms is not None and from_ms > to_ms:
        raise PortalError(
            "E_INVALID_PAYLOAD", "from_ms 不能晚于 to_ms", 400
        )


def normalize_export_type(value: Any) -> str:
    """导出类型：clues|messages|rules；非法值 400。"""
    text = str(value or "clues").strip().lower()
    if text not in ("clues", "messages", "rules"):
        raise PortalError(
            "E_INVALID_PAYLOAD", "type 只支持 clues/messages/rules", 400
        )
    return text


# ---------- 共用筛选（三个 tab 同一套条件） ----------


def build_history_filters(
    *,
    from_ms: Optional[int] = None,
    to_ms: Optional[int] = None,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_name: Optional[str] = None,
    levels: Optional[Sequence[int]] = None,
    risk_dirs: Optional[Sequence[str]] = None,
    status: str = "all",
    ts_column: str = "c.ts",
    level_column: str = "c.level",
    status_requires_clue: bool = False,
) -> Tuple[str, List[Any]]:
    """构造 WHERE 子句与参数（线索/消息/规则共用，SQL 全部参数化）。

    status_requires_clue=True 用于消息 tab：没有关联线索的消息没有复核状态，
    过滤 pending 时排除（否则 c.grade_status IS NULL 会被误判为待复核）。
    """
    clauses: List[str] = []
    params: List[Any] = []
    if from_ms is not None:
        clauses.append(ts_column + " >= %s")
        params.append(int(from_ms))
    if to_ms is not None:
        clauses.append(ts_column + " <= %s")
        params.append(int(to_ms))
    if status == "pending":
        if status_requires_clue:
            clauses.append("c.clue_id IS NOT NULL")
        clauses.append(clues_api.GRADE_PENDING_SQL)
    elif status == "reviewed":
        clauses.append("NOT " + clues_api.GRADE_PENDING_SQL)
    elif status == "closed":
        clauses.append(clues_api.GRADE_CLOSED_SQL)
    selected_levels = [int(item) for item in (levels or [])]
    if selected_levels:
        clauses.append(level_column + " = ANY(%s)")
        params.append(selected_levels)
    selected_risks = [str(item) for item in (risk_dirs or [])]
    if selected_risks:
        # 多风险（总计划 §1.1）：主方向 c.risk_dir 或次方向 explain.risk_dirs 任一命中。
        # RISK_DIRS_FILTER_SQL 里两处 %s 传同一份方向数组（方向值只进参数，不进 SQL 文本）。
        clauses.append(clues_api.RISK_DIRS_FILTER_SQL)
        params.append(selected_risks)
        params.append(selected_risks)
    name_text = common.clean_text(inmate_name)
    if name_text:
        clauses.append("i.name ILIKE %s")
        params.append("%" + name_text + "%")
    area_text = common.clean_text(area_id)
    if area_text:
        clauses.append("i.area_id = %s")
        params.append(area_text)
    cell_text = common.clean_text(cell_id)
    if cell_text:
        clauses.append("i.cell_id = %s")
        params.append(cell_text)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


# ---------- SQL 片段 ----------

#: 线索 FROM：线索 -> 设备(node_id) -> 犯人 -> 监室 -> 监区。
CLUE_FROM = (
    " FROM core.clues c "
    " LEFT JOIN public.device d ON d.node_id = c.node_id AND d.deleted_at IS NULL "
    " LEFT JOIN public.inmate i ON i.inmate_id = d.inmate_id "
    " LEFT JOIN public.cell ce ON ce.cell_id = i.cell_id AND ce.deleted_at IS NULL "
    " LEFT JOIN public.prison_area a ON a.area_id = i.area_id AND a.deleted_at IS NULL"
)

CLUE_SELECT = (
    "SELECT c.clue_id, c.ts, c.level, c.risk_dir, c.room, c.node_id, "
    "c.chair_summary, c.suggested_action, c.grade_status, c.session_id, "
    "c.review_result, c.reviewed_by, c.reviewed_at, c.context_refs, c.explain, "
    + clues_api.AUDIO_REF_SQL + " AS audio_ref, "
    "COALESCE(c.room, i.room) AS room_display, "
    "d.device_id AS device_id, d.inmate_id AS device_inmate_id, "
    "i.inmate_id AS inmate_id, i.inmate_no, i.name AS inmate_name, "
    "i.area_id, i.cell_id, a.name AS area_name, ce.name AS cell_name"
    + CLUE_FROM
)

#: 规则聚合行：只取 explain 与样例展示所需列（不分页）。
RULE_ROW_SELECT = (
    "SELECT c.clue_id, c.ts, c.level, c.risk_dir, c.chair_summary, c.explain, "
    "COALESCE(c.room, i.room) AS room_display, i.name AS inmate_name, "
    "i.inmate_no, i.area_id, i.cell_id, a.name AS area_name, ce.name AS cell_name"
    + CLUE_FROM
)

#: 消息 FROM：消息 -> 关联线索(等级/风险/复核状态) -> 犯人 -> 设备 -> 监室 -> 监区。
MESSAGE_FROM = (
    " FROM public.message m "
    " LEFT JOIN core.clues c ON c.clue_id = m.clue_id "
    " LEFT JOIN public.inmate i ON i.inmate_id = m.inmate_id "
    " LEFT JOIN public.device d ON d.device_id = m.device_id AND d.deleted_at IS NULL "
    " LEFT JOIN public.cell ce ON ce.cell_id = i.cell_id AND ce.deleted_at IS NULL "
    " LEFT JOIN public.prison_area a ON a.area_id = i.area_id AND a.deleted_at IS NULL"
)

MESSAGE_SELECT = (
    "SELECT m.message_id, m.ts, m.source, m.text, m.level, m.clue_id, "
    "m.emotion, m.emotion_score, m.emotion_detail, m.acoustic_tags, m.is_read, "
    "COALESCE(c.level, m.level) AS link_level, "
    "i.inmate_id, i.inmate_no, i.name AS inmate_name, i.area_id, i.cell_id, "
    "i.room, a.name AS area_name, ce.name AS cell_name, "
    "d.device_sn"
    + MESSAGE_FROM
)


def message_where(where: str, params: Sequence[Any]) -> Tuple[str, List[Any]]:
    """在共用 WHERE 后面追加「排除 source='clue'」条件（消息 tab）。"""
    exclude = "COALESCE(m.source, '') <> %s"
    if where:
        return where + " AND " + exclude, list(params) + [CLUE_MESSAGE_SOURCE]
    return " WHERE " + exclude, [CLUE_MESSAGE_SOURCE]


# ---------- 序列化 ----------


def format_ts(value: Any) -> str:
    """毫秒时间戳 -> 本地 YYYY-MM-DD HH:MM:SS（CSV）。"""
    number = common.int_or_none(value)
    if number is None:
        return ""
    try:
        return datetime.fromtimestamp(number / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def day_of_ms(value: Any) -> str:
    """毫秒时间戳 -> 本地日期 YYYY-MM-DD（规则趋势）。"""
    number = common.int_or_none(value)
    if number is None:
        return ""
    try:
        return datetime.fromtimestamp(number / 1000.0).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def review_status_fields(grade_status: Any) -> Dict[str, str]:
    """core.clues.grade_status -> {review_status, review_status_label}。"""
    text = str(grade_status or "").strip().lower()
    if not text or text in clues_api.PENDING_GRADE_VALUES:
        key = "pending"
    elif text in clues_api.CLOSED_GRADE_VALUES:
        key = "closed"
    else:
        key = "reviewed"
    return {"review_status": key, "review_status_label": REVIEW_STATUS_LABELS[key]}


def source_version(explain: Any, grade_status: Any) -> str:
    """来源版本：explain.standard_version（v2）/ 历史重跑 / 旧 v1。

    历史重跑线索（scripts/db/regrade_clues.py）虽会写 standard_version=v2，
    但同时写 regraded_at/regrade 标记，优先识别为「历史重跑」。
    """
    data = clues_api.parse_explain(explain)
    if isinstance(data, dict):
        if data.get("regraded_at") or data.get("regrade"):
            return "历史重跑"
        version = common.clean_text(data.get("standard_version"))
        if version:
            return version
        return "历史重跑"
    if common.clean_text(grade_status):
        return "历史重跑"
    return "旧 v1"


def emotion_label(value: Any) -> str:
    """情绪三态：亢奋/低落/正常；未评估/旧标签统一按「正常」展示。"""
    text = str(value or "").strip()
    return text if text in ("亢奋", "低落", "正常") else "正常"


def clue_history_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """core.clues(+关联) 行 -> 历史记录线索判级 tab item。"""
    risk_dir = clues_api.normalize_risk_dir(row.get("risk_dir"))
    explain = clues_api.parse_explain(row.get("explain"))
    # 多风险（总计划 §1.1）：主方向固定第一位；旧线索无 explain.risk_dirs 时 = [risk_dir]。
    risk_dirs = clues_api.risk_dirs_from_explain(explain, risk_dir)
    grade_status = str(row.get("grade_status") or "").strip()
    status = review_status_fields(grade_status)
    semantic = explain.get("semantic") if isinstance(explain, dict) else None
    measures = explain.get("measures") if isinstance(explain, dict) else None
    reason = ""
    if isinstance(semantic, dict):
        reason = common.clean_text(semantic.get("reason")) or ""
    if not reason:
        reason = str(row.get("chair_summary") or "")
    suggested = ""
    if isinstance(measures, dict):
        suggested = common.clean_text(measures.get("text")) or ""
    if not suggested:
        suggested = common.clean_text(row.get("suggested_action")) or ""
    return {
        "clue_id": row.get("clue_id"),
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "risk_dir": risk_dir,
        "risk_label": clues_api.risk_label(risk_dir),
        "risk_dirs": risk_dirs,
        "risk_labels": clues_api.risk_labels_for(risk_dirs),
        "area_id": row.get("area_id"),
        "area_name": row.get("area_name"),
        "cell_id": row.get("cell_id"),
        "cell_name": row.get("cell_name"),
        "room": row.get("room_display") or row.get("room"),
        "inmate_id": row.get("inmate_id") or row.get("device_inmate_id"),
        "inmate_no": row.get("inmate_no"),
        "inmate_name": row.get("inmate_name"),
        "summary": str(row.get("chair_summary") or ""),
        "source_version": source_version(row.get("explain"), grade_status),
        "rule_version": "v3" if grade_status else "legacy",
        "grade_status": status["review_status_label"],
        "review_status": status["review_status"],
        "review_status_label": status["review_status_label"],
        "reason": reason,
        "suggested_action": suggested,
        # 修复 D/E（2026-12-15）：AI 判级 / 对话批注透传（旧线索为 None，前端逐块降级）。
        "reason_standard": (
            common.clean_text(explain.get("reason_standard"))
            if isinstance(explain, dict)
            else None
        ),
        "reason_model": (
            common.clean_text(explain.get("reason_model"))
            if isinstance(explain, dict)
            else None
        ),
        "semantic": semantic,
        "committee": explain.get("committee") if isinstance(explain, dict) else None,
        "ai_review": explain.get("ai_review") if isinstance(explain, dict) else None,
        "dialog_annotation": (
            explain.get("dialog_annotation") if isinstance(explain, dict) else None
        ),
        "confidence": explain.get("confidence") if isinstance(explain, dict) else None,
        "confidence_strength": (
            explain.get("confidence_strength") if isinstance(explain, dict) else None
        ),
        # 2026-12-20 §2.5 历史回听：clue audio_ref -> event_ids[0] -> merged_from[0] 事件 clip_ref
        "audio_available": bool(common.clean_text(row.get("audio_ref"))),
        "evidence": clues_api.build_evidence(row),
    }


def message_history_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """public.message(+关联) 行 -> 历史记录消息 tab item。"""
    level = common.int_or_none(row.get("link_level"))
    if level is None:
        level = common.int_or_none(row.get("level"))
    return {
        "message_id": common.int_or_none(row.get("message_id")),
        "ts": common.int_or_none(row.get("ts")) or 0,
        "source": row.get("source"),
        "text": str(row.get("text") or ""),
        "level": level,
        "clue_id": row.get("clue_id"),
        "area_id": row.get("area_id"),
        "area_name": row.get("area_name"),
        "cell_id": row.get("cell_id"),
        "cell_name": row.get("cell_name"),
        "room": row.get("cell_name") or row.get("room"),
        "inmate_id": row.get("inmate_id"),
        "inmate_no": row.get("inmate_no"),
        "inmate_name": row.get("inmate_name"),
        "device_sn": row.get("device_sn"),
        "emotion": row.get("emotion"),
        "emotion_score": row.get("emotion_score"),
        "emotion_label": emotion_label(row.get("emotion")),
        "acoustic_tags": common.acoustic_tags_list(row.get("acoustic_tags")),
        "is_read": bool(row.get("is_read")),
    }



# ---------- 规则命中聚合（explain JSONB -> 统计，不新增表） ----------


def extract_rule_hits(explain: Any) -> List[str]:
    """一条 explain -> 命中的规则 key 列表（按 RULE_ORDER；旧线索返回 []）。"""
    data = clues_api.parse_explain(explain)
    if not isinstance(data, dict):
        return []
    hits: set = set()
    factors = data.get("factors") if isinstance(data.get("factors"), dict) else {}
    hard_signal = factors.get("hard_signal")
    if isinstance(hard_signal, dict):
        # pipeline 无硬信号时也会写 {"rule_id": "", "matched": [], "risk_dir": ...}，
        # 只有真命中（rule_id 或 matched 非空）才算硬信号，避免统计虚高。
        if hard_signal.get("rule_id") or hard_signal.get("matched"):
            hits.add("hard_signal")
    elif hard_signal:
        hits.add("hard_signal")
    guards = data.get("guards") if isinstance(data.get("guards"), dict) else {}
    for field, key in GUARD_RULES:
        if guards.get(field) is True:
            hits.add(key)
    corrections = (
        data.get("corrections") if isinstance(data.get("corrections"), dict) else {}
    )
    capped_to = corrections.get("capped_to")
    if capped_to and str(capped_to).strip().upper() != "NONE":
        hits.add("cap")
    if corrections.get("floor_l2"):
        hits.add("floor_l2")
    if corrections.get("rule_fallback"):
        hits.add("rule_fallback")
    if corrections.get("merged") or corrections.get("merged_rule"):
        hits.add("merged")
    if factors.get("merged"):
        hits.add("merged")
    context = data.get("context") if isinstance(data.get("context"), dict) else {}
    if context.get("merged_from") or context.get("merged_into"):
        hits.add("merged")
    scene = data.get("scene") if isinstance(data.get("scene"), dict) else {}
    if str(scene.get("state") or "").strip().lower() in ("exception", "excluded"):
        hits.add("scene_gate")
    fast_path = data.get("fast_path") if isinstance(data.get("fast_path"), dict) else {}
    if (
        corrections.get("kws_review")
        or fast_path.get("evidence_source") == "kws_only"
        or data.get("kws_review")
    ):
        hits.add("kws_only")
    strength = str(data.get("confidence_strength") or "").strip().lower()
    confidence = data.get("confidence")
    low_confidence = strength in ("low", "unknown")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        low_confidence = low_confidence or confidence < 0.6
    if low_confidence:
        hits.add("low_confidence")
    return [key for key in RULE_ORDER if key in hits]


def summarize_clue_rows(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """筛选后全部线索行 -> 顶部汇总（总数 / L1·L2·L3 / 规则命中总数）。"""
    total = 0
    levels = {1: 0, 2: 0, 3: 0}
    rule_hits = 0
    for row in rows:
        total += 1
        level = common.int_or_none(row.get("level"))
        if level in levels:
            levels[level] += 1
        rule_hits += len(extract_rule_hits(row.get("explain")))
    return {
        "total": total,
        "l1": levels[1],
        "l2": levels[2],
        "l3": levels[3],
        "rule_hits": rule_hits,
    }


def trend_axis(end_ms: Any, days: int = TREND_DAYS) -> List[str]:
    """近 N 天日期轴（升序，YYYY-MM-DD，含 end_ms 当天）。"""
    end_value = common.int_or_none(end_ms) or common.now_ms()
    try:
        end_date = datetime.fromtimestamp(end_value / 1000.0).date()
    except (OverflowError, OSError, ValueError):
        end_date = datetime.now().date()
    count = max(1, int(days))
    return [
        (end_date - timedelta(days=offset)).isoformat()
        for offset in range(count - 1, -1, -1)
    ]


def aggregate_rules(
    rows: Sequence[Dict[str, Any]],
    *,
    now_ms: Any = None,
    rule_key: Optional[str] = None,
    days: int = TREND_DAYS,
    recent_limit: int = RECENT_PER_RULE,
) -> Dict[str, Any]:
    """把筛选后的线索 explain 聚合成规则清单/命中统计/最近样例/按天趋势。"""
    axis = trend_axis(now_ms, days)
    ordered = sorted(
        list(rows),
        key=lambda row: (
            common.int_or_none(row.get("ts")) or 0,
            str(row.get("clue_id") or ""),
        ),
        reverse=True,
    )
    stats: Dict[str, Dict[str, Any]] = {
        key: {"count": 0, "last_ts": None, "recent": [], "trend": {}}
        for key in RULE_ORDER
    }
    total = 0
    level_counts = {1: 0, 2: 0, 3: 0}
    overall_trend: Dict[str, int] = {day: 0 for day in axis}
    for row in ordered:
        total += 1
        level = common.int_or_none(row.get("level"))
        if level in level_counts:
            level_counts[level] += 1
        ts_value = common.int_or_none(row.get("ts"))
        day = day_of_ms(ts_value)
        for key in extract_rule_hits(row.get("explain")):
            entry = stats[key]
            entry["count"] += 1
            if ts_value is not None and (
                entry["last_ts"] is None or ts_value > entry["last_ts"]
            ):
                entry["last_ts"] = ts_value
            if day:
                entry["trend"][day] = int(entry["trend"].get(day, 0)) + 1
                if day in overall_trend:
                    overall_trend[day] += 1
            if len(entry["recent"]) < int(recent_limit):
                entry["recent"].append(
                    {
                        "clue_id": row.get("clue_id"),
                        "ts": ts_value or 0,
                        "level": level,
                        "inmate_name": row.get("inmate_name"),
                        "room": row.get("room_display") or row.get("room"),
                        "summary": str(row.get("chair_summary") or "")[:120],
                    }
                )
    items: List[Dict[str, Any]] = []
    for key in RULE_ORDER:
        if rule_key and key != rule_key:
            continue
        label, block = RULE_META[key]
        entry = stats[key]
        items.append(
            {
                "key": key,
                "label": label,
                "block": block,
                "count": entry["count"],
                "ratio": round(entry["count"] / total, 4) if total else 0.0,
                "last_ts": entry["last_ts"],
                "recent": entry["recent"],
                "trend": [
                    {"day": day, "count": int(entry["trend"].get(day, 0))}
                    for day in axis
                ],
            }
        )
    rule_hits = sum(int(stats[key]["count"]) for key in RULE_ORDER)
    return {
        "items": items,
        "summary": {
            "total": total,
            "l1": level_counts[1],
            "l2": level_counts[2],
            "l3": level_counts[3],
            "rule_hits": rule_hits,
        },
        "total_hits": rule_hits,
        "trend": [{"day": day, "count": overall_trend[day]} for day in axis],
        "trend_days": len(axis),
    }


# ---------- CSV 导出（UTF-8 BOM） ----------

CLUE_CSV_HEADERS = (
    "时间",
    "监区",
    "监室",
    "犯人",
    "等级",
    "风险方向",
    "风险方向列表",
    "摘要",
    "来源版本",
    "复核状态",
)
MESSAGE_CSV_HEADERS = (
    "时间",
    "监区",
    "监室",
    "犯人",
    "原文",
    "情绪",
    "声学标签",
    "关联线索",
)
RULE_CSV_HEADERS = ("规则", "分类", "命中次数", "占比", "最近命中时间")


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def build_csv(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """构造带 UTF-8 BOM 的 CSV 文本（CRLF，Excel 打开中文不乱码）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(list(headers))
    for row in rows:
        writer.writerow([_csv_cell(value) for value in row])
    return UTF8_BOM + buffer.getvalue()


def _join_cell_values(values: Any) -> str:
    """列表单元格 -> "/" 拼接（忽略空值）；非列表/空列表 -> ""。"""
    if not isinstance(values, (list, tuple)):
        return ""
    texts = [
        str(value).strip()
        for value in values
        if str(value if value is not None else "").strip()
    ]
    return "/".join(texts)


def clue_risk_labels_cell(item: Dict[str, Any]) -> str:
    """CSV「风险方向」：主/次中文标签 "/" 拼接；旧数据/脏行回退单值标签。"""
    joined = _join_cell_values(item.get("risk_labels"))
    return joined or str(item.get("risk_label") or "")


def clue_risk_dirs_cell(item: Dict[str, Any]) -> str:
    """CSV「风险方向列表」：英文方向 key "/" 拼接；旧数据/脏行回退单值方向。"""
    joined = _join_cell_values(item.get("risk_dirs"))
    return joined or str(item.get("risk_dir") or "")


def clue_csv_rows(items: Sequence[Dict[str, Any]]) -> List[List[Any]]:
    rows: List[List[Any]] = []
    for item in items:
        level = item.get("level")
        rows.append(
            [
                format_ts(item.get("ts")),
                item.get("area_name") or "",
                item.get("cell_name") or "",
                item.get("inmate_name") or "",
                ("L%s" % level) if level is not None else "",
                clue_risk_labels_cell(item),
                clue_risk_dirs_cell(item),
                item.get("summary") or "",
                item.get("source_version") or "",
                item.get("review_status_label") or "",
            ]
        )
    return rows


def message_csv_rows(items: Sequence[Dict[str, Any]]) -> List[List[Any]]:
    rows: List[List[Any]] = []
    for item in items:
        tags = item.get("acoustic_tags") or []
        rows.append(
            [
                format_ts(item.get("ts")),
                item.get("area_name") or "",
                item.get("cell_name") or "",
                item.get("inmate_name") or "",
                item.get("text") or "",
                item.get("emotion_label") or "",
                "、".join(str(tag) for tag in tags),
                item.get("clue_id") or "",
            ]
        )
    return rows


def rule_csv_rows(items: Sequence[Dict[str, Any]]) -> List[List[Any]]:
    rows: List[List[Any]] = []
    for item in items:
        ratio = item.get("ratio") or 0
        rows.append(
            [
                item.get("label") or item.get("key") or "",
                item.get("block") or "",
                item.get("count") or 0,
                "%.1f%%" % (float(ratio) * 100),
                format_ts(item.get("last_ts")),
            ]
        )
    return rows


# ---------- 查询辅助 ----------


def fetch_clue_summary_rows(
    db: Any, where: str, params: Sequence[Any]
) -> List[Dict[str, Any]]:
    """筛选后全部线索的 level/explain（用于顶部汇总与规则命中总数）。"""
    return db.fetch_all(
        "SELECT c.level, c.explain" + CLUE_FROM + where,
        list(params),
    )


def fetch_clue_page(
    db: Any,
    where: str,
    params: Sequence[Any],
    *,
    limit: int,
    offset: int = 0,
    with_evidence: bool = True,
) -> List[Dict[str, Any]]:
    """线索分页查询（ts DESC）；带监区/监室/犯人关联与证据。"""
    sql = CLUE_SELECT + where + " ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s"
    query_params = list(params) + [int(limit)]
    if offset:
        sql += " OFFSET %s"
        query_params.append(int(offset))
    rows = db.fetch_all(sql, query_params)
    if with_evidence and rows:
        evidence_map = clues_api.load_evidence_map(
            db, [str(row.get("clue_id")) for row in rows]
        )
        for row in rows:
            row["_evidence"] = evidence_map.get(str(row.get("clue_id")))
    return rows


def fetch_message_total(db: Any, where: str, params: Sequence[Any]) -> int:
    row = db.fetch_one(
        "SELECT COUNT(*) AS total" + MESSAGE_FROM + where,
        list(params),
    ) or {}
    return common.int_or_none(row.get("total")) or 0


def fetch_message_summary_rows(
    db: Any, where: str, params: Sequence[Any]
) -> List[Dict[str, Any]]:
    """筛选后消息所关联线索的 level/explain（顶部汇总与线索 tab 同口径）。"""
    # 未关联线索的消息会 join 出 (NULL,NULL,NULL)，DISTINCT 也保留；提前排除，避免
    # summary.total 比真实线索数多 1（L1/L2/L3 却不计该行，口径不一致）。
    summary_where = (
        where + " AND c.clue_id IS NOT NULL"
        if where
        else " WHERE c.clue_id IS NOT NULL"
    )
    return db.fetch_all(
        "SELECT DISTINCT c.clue_id, c.level, c.explain" + MESSAGE_FROM + summary_where,
        list(params),
    )


def fetch_message_page(
    db: Any,
    where: str,
    params: Sequence[Any],
    *,
    limit: int,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """消息分页查询（ts DESC, message_id DESC）。"""
    sql = MESSAGE_SELECT + where + " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    query_params = list(params) + [int(limit)]
    if offset:
        sql += " OFFSET %s"
        query_params.append(int(offset))
    return db.fetch_all(sql, query_params)


def fetch_rule_rows(db: Any, where: str, params: Sequence[Any]) -> List[Dict[str, Any]]:
    """规则聚合原始行（筛选后全部线索，按 ts DESC）。"""
    return db.fetch_all(
        RULE_ROW_SELECT + where + " ORDER BY c.ts DESC, c.clue_id DESC",
        list(params),
    )


def history_filters(
    *,
    from_ms: Any = None,
    to_ms: Any = None,
    area_id: Any = None,
    cell_id: Any = None,
    inmate_name: Any = None,
    levels: Any = None,
    level: Any = None,
    risk_dir: Any = None,
    risk_dirs: Any = None,
    status: Any = None,
    ts_column: str = "c.ts",
    level_column: str = "c.level",
    status_requires_clue: bool = False,
) -> Tuple[str, List[Any], Dict[str, Any]]:
    """归一全部筛选参数并构造 WHERE；返回 (where, params, echo)。"""
    from_value = normalize_ms(from_ms, "from_ms")
    to_value = normalize_ms(to_ms, "to_ms")
    validate_range(from_value, to_value)
    status_value = normalize_status_value(status)
    levels_value = normalize_levels_filter(levels, level)
    risk_value = normalize_risk_filter(risk_dir, risk_dirs)
    name_value = normalize_inmate_name(inmate_name)
    area_value = common.clean_text(area_id)
    cell_value = common.clean_text(cell_id)
    where, params = build_history_filters(
        from_ms=from_value,
        to_ms=to_value,
        area_id=area_value,
        cell_id=cell_value,
        inmate_name=name_value,
        levels=levels_value,
        risk_dirs=risk_value,
        status=status_value,
        ts_column=ts_column,
        level_column=level_column,
        status_requires_clue=status_requires_clue,
    )
    echo = {
        "from_ms": from_value,
        "to_ms": to_value,
        "area_id": area_value,
        "cell_id": cell_value,
        "inmate_name": name_value,
        "levels": levels_value,
        "risk_dirs": risk_value,
        "status": status_value,
    }
    return where, params, echo



# ---------- 路由 ----------


@router.get("/clues")
def history_clues(
    request: Request,
    from_ms: Optional[str] = Query(default=None, description="起始毫秒时间戳（含）"),
    to_ms: Optional[str] = Query(default=None, description="结束毫秒时间戳（含）"),
    area_id: Optional[str] = Query(default=None, description="监区 ID"),
    cell_id: Optional[str] = Query(default=None, description="监室 ID"),
    inmate_name: Optional[str] = Query(default=None, description="犯人姓名模糊匹配"),
    level: Optional[str] = Query(default=None, description="等级 1/2/3（兼容单值）"),
    levels: Optional[List[str]] = Query(
        default=None, description="等级多选，逗号分隔或重复参数"
    ),
    risk_dir: Optional[List[str]] = Query(default=None, description="风险方向多选"),
    risk_dirs: Optional[List[str]] = Query(
        default=None, description="风险方向多选（别名）"
    ),
    status: Optional[str] = Query(
        default=None, description="复核状态 all/pending/reviewed/closed"
    ),
    page: Optional[str] = Query(default=None, description="页码，默认 1"),
    page_size: Optional[str] = Query(
        default=None, description="每页条数，默认 50，上限 500"
    ),
) -> dict:
    """历史记录·线索判级 tab：筛选 + 分页 + 汇总（join device/inmate 取监区/监室/姓名）。"""
    db = common.get_db(request)
    where, params, echo = history_filters(
        from_ms=from_ms,
        to_ms=to_ms,
        area_id=area_id,
        cell_id=cell_id,
        inmate_name=inmate_name,
        levels=levels,
        level=level,
        risk_dir=risk_dir,
        risk_dirs=risk_dirs,
        status=status,
    )
    page_value = normalize_page(page)
    page_size_value = normalize_page_size(page_size)
    summary = summarize_clue_rows(fetch_clue_summary_rows(db, where, params))
    rows = fetch_clue_page(
        db,
        where,
        params,
        limit=page_size_value,
        offset=(page_value - 1) * page_size_value,
    )
    return {
        "items": [clue_history_item(row) for row in rows],
        "total": summary["total"],
        "page": page_value,
        "page_size": page_size_value,
        "summary": summary,
        "filters": echo,
    }


@router.get("/messages")
def history_messages(
    request: Request,
    from_ms: Optional[str] = Query(default=None),
    to_ms: Optional[str] = Query(default=None),
    area_id: Optional[str] = Query(default=None),
    cell_id: Optional[str] = Query(default=None),
    inmate_name: Optional[str] = Query(default=None),
    level: Optional[str] = Query(default=None),
    levels: Optional[List[str]] = Query(default=None),
    risk_dir: Optional[List[str]] = Query(default=None),
    risk_dirs: Optional[List[str]] = Query(default=None),
    status: Optional[str] = Query(default=None),
    page: Optional[str] = Query(default=None),
    page_size: Optional[str] = Query(default=None),
) -> dict:
    """历史记录·消息 tab：筛选 + 分页，显式排除 source='clue' 的系统判级摘要。"""
    db = common.get_db(request)
    where, params, echo = history_filters(
        from_ms=from_ms,
        to_ms=to_ms,
        area_id=area_id,
        cell_id=cell_id,
        inmate_name=inmate_name,
        levels=levels,
        level=level,
        risk_dir=risk_dir,
        risk_dirs=risk_dirs,
        status=status,
        ts_column="m.ts",
        level_column="COALESCE(c.level, m.level)",
        status_requires_clue=True,
    )
    message_where_value, message_params = message_where(where, params)
    page_value = normalize_page(page)
    page_size_value = normalize_page_size(page_size)
    total = fetch_message_total(db, message_where_value, message_params)
    summary = summarize_clue_rows(
        fetch_message_summary_rows(db, message_where_value, message_params)
    )
    summary["messages"] = total
    rows = fetch_message_page(
        db,
        message_where_value,
        message_params,
        limit=page_size_value,
        offset=(page_value - 1) * page_size_value,
    )
    return {
        "items": [message_history_item(row) for row in rows],
        "total": total,
        "page": page_value,
        "page_size": page_size_value,
        "summary": summary,
        "filters": echo,
    }


@router.get("/rules")
def history_rules(
    request: Request,
    from_ms: Optional[str] = Query(default=None),
    to_ms: Optional[str] = Query(default=None),
    area_id: Optional[str] = Query(default=None),
    cell_id: Optional[str] = Query(default=None),
    inmate_name: Optional[str] = Query(default=None),
    level: Optional[str] = Query(default=None),
    levels: Optional[List[str]] = Query(default=None),
    risk_dir: Optional[List[str]] = Query(default=None),
    risk_dirs: Optional[List[str]] = Query(default=None),
    status: Optional[str] = Query(default=None),
    rule: Optional[str] = Query(default=None, description="只看某条规则 key"),
) -> dict:
    """历史记录·规则命中 tab：explain 聚合（清单/统计/最近样例/近 30 天趋势）。"""
    db = common.get_db(request)
    where, params, echo = history_filters(
        from_ms=from_ms,
        to_ms=to_ms,
        area_id=area_id,
        cell_id=cell_id,
        inmate_name=inmate_name,
        levels=levels,
        level=level,
        risk_dir=risk_dir,
        risk_dirs=risk_dirs,
        status=status,
    )
    rule_key = common.clean_text(rule)
    if rule_key and rule_key not in RULE_META:
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "rule 只支持：%s" % ", ".join(RULE_ORDER),
            400,
        )
    rows = fetch_rule_rows(db, where, params)
    payload = aggregate_rules(
        rows,
        now_ms=echo.get("to_ms") or common.now_ms(),
        rule_key=rule_key,
    )
    payload["filters"] = echo
    return payload


def _csv_response(kind: str, content: str) -> Response:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = "history_%s_%s.csv" % (kind, stamp)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="%s"' % filename},
    )


@router.get("/export")
def history_export(
    request: Request,
    export_type: str = Query(default="clues", alias="type"),
    from_ms: Optional[str] = Query(default=None),
    to_ms: Optional[str] = Query(default=None),
    area_id: Optional[str] = Query(default=None),
    cell_id: Optional[str] = Query(default=None),
    inmate_name: Optional[str] = Query(default=None),
    level: Optional[str] = Query(default=None),
    levels: Optional[List[str]] = Query(default=None),
    risk_dir: Optional[List[str]] = Query(default=None),
    risk_dirs: Optional[List[str]] = Query(default=None),
    status: Optional[str] = Query(default=None),
    rule: Optional[str] = Query(default=None, description="规则 tab 只看某条规则 key"),
) -> Response:
    """导出当前 tab + 当前筛选的 CSV（UTF-8 BOM，≤5000 行）。"""
    kind = normalize_export_type(export_type)
    db = common.get_db(request)
    common_filters = {
        "from_ms": from_ms,
        "to_ms": to_ms,
        "area_id": area_id,
        "cell_id": cell_id,
        "inmate_name": inmate_name,
        "levels": levels,
        "level": level,
        "risk_dir": risk_dir,
        "risk_dirs": risk_dirs,
        "status": status,
    }
    if kind == "messages":
        # 消息导出与消息列表同口径：时间用 m.ts、等级用关联线索优先、排除 source='clue'
        where, params, _echo = history_filters(
            **common_filters,
            ts_column="m.ts",
            level_column="COALESCE(c.level, m.level)",
            status_requires_clue=True,
        )
        where, params = message_where(where, params)
        rows = fetch_message_page(db, where, params, limit=EXPORT_LIMIT + 1)
        if len(rows) > EXPORT_LIMIT:
            raise PortalError(
                "E_EXPORT_TOO_LARGE",
                "导出超过 %d 行，请缩小时间范围或增加筛选条件" % EXPORT_LIMIT,
                400,
            )
        items = [message_history_item(row) for row in rows]
        return _csv_response(
            "messages", build_csv(MESSAGE_CSV_HEADERS, message_csv_rows(items))
        )
    where, params, _echo = history_filters(**common_filters)
    if kind == "clues":
        rows = fetch_clue_page(
            db, where, params, limit=EXPORT_LIMIT + 1, with_evidence=False
        )
        if len(rows) > EXPORT_LIMIT:
            raise PortalError(
                "E_EXPORT_TOO_LARGE",
                "导出超过 %d 行，请缩小时间范围或增加筛选条件" % EXPORT_LIMIT,
                400,
            )
        items = [clue_history_item(row) for row in rows]
        return _csv_response(
            "clues", build_csv(CLUE_CSV_HEADERS, clue_csv_rows(items))
        )
    rule_key = common.clean_text(rule)
    if rule_key and rule_key not in RULE_META:
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "rule 只支持：%s" % ", ".join(RULE_ORDER),
            400,
        )
    rule_rows = fetch_rule_rows(db, where, params)
    payload = aggregate_rules(
        rule_rows,
        now_ms=common.int_or_none(to_ms) or common.now_ms(),
        rule_key=rule_key,
    )
    return _csv_response(
        "rules", build_csv(RULE_CSV_HEADERS, rule_csv_rows(payload["items"]))
    )
