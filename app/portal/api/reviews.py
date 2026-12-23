"""复核页接口（2026-12-21 8502 复核页合同 §1-§4）。

对象口径（§1）
--------------
- kind=clue：core.clues 且 status <> 'suppressed' 且 level IN (1,2)（L3 留档不进列表）；
- kind=emotion：public.message 且 emotion IN ('亢奋','低落')，并且无关联 clue（m.clue_id 为空
  或关联 clue 缺失）或关联 clue 非 suppressed 且 level = 3；关联 clue suppressed 的合并卡
  成员消息明确排除（由合并卡线索项覆盖）；
- 列表 id：clue 用 clue_id；emotion 用 str(message_id)。

状态口径（§2.1）
---------------
- 有 review_record -> 其 decision；
- 线索：grade_status 为待复核/NULL -> pending；关闭/已关闭/closed -> false_positive；其余 -> confirmed；
- 情绪：无 review_record 时看关联 L3 线索 grade_status：已复核 -> confirmed、关闭 -> false_positive，
  否则 pending。

接口
----
- GET  /api/reviews                    列表（筛选/排序/分页；screen 免登录、admin 需 JWT）
- GET  /api/reviews/{kind}/{id}        详情（clue 非 suppressed 可查；emotion 需符合 §1.2）
- POST /api/reviews/{kind}/{id}/review 复核动作；返回 {"ok": true, "item": <详情>}
- 动作副作用严格按 §2.2：写 review_record + audit_log(review.clue / review.emotion)。
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from ..errors import PortalError
from . import clues, common, screen

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/reviews", tags=["reviews"])

# ---------- 常量 / 枚举 ----------

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
DEFAULT_STATUS = "pending"
VALID_STATUSES = ("pending", "confirmed", "false_positive", "recheck", "all")
VALID_KINDS = ("all", "clue", "emotion")
ITEM_KINDS = ("clue", "emotion")
VALID_TAGS = ("l1", "l2", "亢奋", "低落")
DECISIONS = ("confirmed", "false_positive", "recheck")
MAX_NOTE_LEN = 500

#: 有效状态 -> 中文标签（§2.1）。
STATUS_LABELS: Dict[str, str] = {
    "pending": "待复核",
    "confirmed": "已确认",
    "false_positive": "误报",
    "recheck": "待复查",
}

#: 决策 -> 写入 core.clues.grade_status 的中文取值（与旧 /api/clues/{id}/review 口径一致）。
DECISION_GRADE: Dict[str, str] = {
    "confirmed": clues.GRADE_REVIEWED,
    "false_positive": clues.GRADE_CLOSED,
    "recheck": clues.GRADE_PENDING,
}

#: 决策 -> review_result 缺省值（note 优先）。
DECISION_REVIEW_RESULT: Dict[str, str] = {
    "confirmed": "确认",
    "false_positive": "误报",
    "recheck": "待复查",
}

#: 审计 action（§2.2）。
AUDIT_ACTION: Dict[str, str] = {"clue": "review.clue", "emotion": "review.emotion"}

#: core.pushes.status -> 复核页展示状态（§4.1/§4.2 枚举 pending|acked|withdrawn|null）。
#: escalated（已升级未签收）按待签收 pending 展示；未知状态 -> null（不伪造）。
PUSH_STATUS_VIEW: Dict[str, str] = {
    "pending": "pending",
    "acked": "acked",
    "withdrawn": "withdrawn",
    "escalated": "pending",
}

#: 情绪偏离标签（§1.2）。
EMOTION_LABELS = ("亢奋", "低落")
#: 情绪偏离阈值：与 app/emotion_baseline.py 的 DEFAULT_WARN/ALARM_THRESHOLD 一致
#: （门户不引入 numpy / emotion_baseline 依赖，这里显式对齐合同 §4.2 的 5.0 / 7.0）。
EMOTION_WARN_THRESHOLD = 5.0
EMOTION_ALARM_THRESHOLD = 7.0

#: 语义标签中文映射（合同 §4.2 冻结：real_risk 实时风险 / reported 转述 /
#: fiction 影视虚构 / test 测试 / uncertain 不确定 / unavailable 不可用）。
SEMANTIC_LABEL_ZH: Dict[str, str] = {
    "real_risk": "实时风险",
    "reported": "转述",
    "fiction": "影视虚构",
    "test": "测试",
    "uncertain": "不确定",
    "unavailable": "不可用",
    "joke": "玩笑",
}

#: clue 详情的相关消息上限（与 /api/screen/messages?clue_id= 的上限 200 对齐）。
CLUE_RELATED_LIMIT = 200


# ---------- 纯函数：参数校验 / 归一 ----------


def _text(value: Any) -> Optional[str]:
    """去空白文本；空/None -> None。"""
    return common.clean_text(value)


def _float_or_none(value: Any) -> Optional[float]:
    """数字 -> float；None/布尔/NaN/Inf/脏值 -> None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _parse_json_dict(value: Any) -> Dict[str, Any]:
    """JSONB / JSON 字符串 -> dict；非对象/脏值 -> {}。"""
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return {}
    return data if isinstance(data, dict) else {}


def _str_list(value: Any) -> List[str]:
    """list / JSON 数组字符串 -> 去空字符串列表（忽略布尔/None）。"""
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                data = json.loads(text)
            except (TypeError, ValueError):
                data = [text]
        else:
            data = [text]
    if not isinstance(data, (list, tuple)):
        return []
    result: List[str] = []
    for item in data:
        if item is None or isinstance(item, bool):
            continue
        text = _text(item)
        if text:
            result.append(text)
    return result


def normalize_status_filter(value: Any) -> str:
    """status 查询参数 -> pending|confirmed|false_positive|recheck|all；非法 400。"""
    text = str(value if value is not None else "").strip().lower() or DEFAULT_STATUS
    if text not in VALID_STATUSES:
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "status 只支持 pending/confirmed/false_positive/recheck/all",
            400,
        )
    return text


def normalize_kind_filter(value: Any) -> str:
    """kind 查询参数 -> all|clue|emotion；非法 400。"""
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return "all"
    if text not in VALID_KINDS:
        raise PortalError("E_INVALID_PAYLOAD", "kind 只支持 all/clue/emotion", 400)
    return text


def normalize_item_kind(value: Any) -> str:
    """路径 kind -> clue|emotion；非法 400 E_INVALID_PAYLOAD。"""
    text = str(value or "").strip().lower()
    if text not in ITEM_KINDS:
        raise PortalError("E_INVALID_PAYLOAD", "kind 只支持 clue/emotion", 400)
    return text


def normalize_tag_filter(value: Any) -> Optional[str]:
    """tag 查询参数 -> None（不过滤）| l1|l2|亢奋|低落；非法 400。"""
    raw = str(value if value is not None else "").strip()
    if not raw:
        return None
    low = raw.lower()
    if low == "all":
        return None
    tag = low if low in ("l1", "l2") else raw
    if tag not in VALID_TAGS:
        raise PortalError(
            "E_INVALID_PAYLOAD", "tag 只支持 all/l1/l2/亢奋/低落", 400
        )
    return tag


def normalize_limit(value: Any) -> int:
    """limit：默认 50，上限 200（超过截断）；非正整数 400。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_LIMIT
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PortalError("E_INVALID_PAYLOAD", "limit 需为正整数", 400) from exc
    if number < 1:
        raise PortalError("E_INVALID_PAYLOAD", "limit 需为正整数", 400)
    return min(number, MAX_LIMIT)


def normalize_offset(value: Any) -> int:
    """offset：默认 0；负整数/非整数 400。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PortalError("E_INVALID_PAYLOAD", "offset 需为非负整数", 400) from exc
    if number < 0:
        raise PortalError("E_INVALID_PAYLOAD", "offset 需为非负整数", 400)
    return number


def normalize_ms(value: Any, label: str = "时间") -> Optional[int]:
    """from_ms / to_ms：可选毫秒时间戳；空 -> None；非整数 400。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError) as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "%s 需为毫秒时间戳" % label, 400
        ) from exc


def normalize_decision(value: Any) -> str:
    """复核决策 -> confirmed|false_positive|recheck；非法 400 E_INVALID_PAYLOAD。"""
    text = str(value or "").strip().lower()
    if text not in DECISIONS:
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "decision 只支持 confirmed/false_positive/recheck",
            400,
        )
    return text


def normalize_note(value: Any) -> Optional[str]:
    """复核备注：可选、<=500 字；超长/非字符串 400；空串 -> None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise PortalError("E_INVALID_PAYLOAD", "note 需为字符串", 400)
    text = value.strip()
    if len(text) > MAX_NOTE_LEN:
        raise PortalError("E_INVALID_PAYLOAD", "note 最多 500 字", 400)
    return text or None


def _message_id_from_text(value: Any) -> Optional[int]:
    """emotion 的 id（str(message_id)）-> int；非数字/负数 -> None（由调用方 404）。"""
    text = str(value if value is not None else "").strip()
    if not text or not text.isdigit():
        return None
    try:
        number = int(text)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def review_actor(user: Any) -> str:
    """复核人/审计 actor：screen 模式 fixed "screen"；admin 模式 police_id（次选 name）。"""
    payload = user if isinstance(user, dict) else {}
    for key in ("police_id", "sub", "name"):
        text = _text(payload.get(key))
        if text:
            return text
    return clues.SCREEN_ACTOR


# ---------- 纯函数：状态口径（§2.1） ----------


def _pending_grade(text: str) -> bool:
    return (not text) or text.lower() in clues.PENDING_GRADE_VALUES


def _closed_grade(text: str) -> bool:
    return bool(text) and text.lower() in clues.CLOSED_GRADE_VALUES


def clue_effective_status(grade_status: Any, decision: Any = None) -> str:
    """线索有效状态：review_record 优先；否则按 grade_status 归一（§2.1）。"""
    decision_text = _text(decision)
    if decision_text in DECISIONS:
        return decision_text
    text = str(grade_status or "").strip()
    if _pending_grade(text):
        return "pending"
    if _closed_grade(text):
        return "false_positive"
    return "confirmed"


def emotion_effective_status(row: Dict[str, Any]) -> str:
    """情绪有效状态：review_record 优先；否则看关联 L3 线索 grade_status（§2.1）。"""
    decision_text = _text(row.get("rr_decision"))
    if decision_text in DECISIONS:
        return decision_text
    linked_id = _text(row.get("linked_clue_id"))
    if linked_id:
        linked_level = common.int_or_none(row.get("linked_clue_level"))
        linked_status = _text(row.get("linked_clue_status"))
        if (linked_status or "") != "suppressed" and linked_level == 3:
            grade = str(row.get("linked_clue_grade_status") or "").strip()
            if _closed_grade(grade):
                return "false_positive"
            if grade and not _pending_grade(grade):
                return "confirmed"
    return "pending"


def grade_status_label(value: Any) -> str:
    """grade_status 展示值：NULL/空/pending/待复核 -> 待复核；close 系 -> 关闭；其余原样。"""
    text = str(value or "").strip()
    if _pending_grade(text):
        return clues.GRADE_PENDING
    if _closed_grade(text):
        return clues.GRADE_CLOSED
    return text


# ---------- 纯函数：状态 / 标题映射 ----------


def status_label(status: Any) -> str:
    return STATUS_LABELS.get(str(status or ""), str(status or ""))


def push_status_view(value: Any) -> Optional[str]:
    """推送状态 -> pending|acked|withdrawn|null（escalated 归 pending；未知 -> null）。"""
    text = (_text(value) or "").lower()
    return PUSH_STATUS_VIEW.get(text)


def semantic_label_zh(label: Any) -> Optional[str]:
    """语义标签 -> 中文；未知标签原样返回，空 -> None。"""
    text = _text(label)
    if not text:
        return None
    return SEMANTIC_LABEL_ZH.get(text.lower(), text)


def emotion_level(deviation: Optional[float]) -> Optional[str]:
    """偏离分 -> warn/alarm（无偏离分 -> None；低于 warn 记 normal）。"""
    if deviation is None:
        return None
    if deviation >= EMOTION_ALARM_THRESHOLD:
        return "alarm"
    if deviation >= EMOTION_WARN_THRESHOLD:
        return "warn"
    return "normal"


# ---------- 纯函数：消息 / 情绪 / 线索块映射 ----------


def message_audio_url(message_id: Any) -> Optional[str]:
    """消息音频地址；message_id 缺失 -> None。"""
    number = common.int_or_none(message_id)
    return "/api/screen/messages/%d/audio" % number if number is not None else None


def clue_audio_url(clue_id: Any) -> str:
    return "/api/clues/%s/audio" % str(clue_id or "")


def _message_audio_available(row: Dict[str, Any]) -> bool:
    """消息音频可播：按事件 clip_ref（与 /api/screen/messages 的 audio_available 同口径）。"""
    if "audio_clip_ref" in row:
        return bool(_text(row.get("audio_clip_ref")))
    return bool(row.get("audio_available"))


def related_message_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """消息行 -> 复核详情 messages[] 项（字段严格按合同 §4.2）。"""
    message_id = common.int_or_none(row.get("message_id"))
    return {
        "message_id": message_id,
        "ts": common.int_or_none(row.get("ts")) or 0,
        "text": str(row.get("text") or ""),
        "level": common.int_or_none(row.get("level")),
        "emotion": _text(row.get("emotion")),
        "emotion_score": _float_or_none(row.get("emotion_score")),
        "audio_available": _message_audio_available(row),
        "audio_url": message_audio_url(message_id),
    }


def deviation_of(row: Dict[str, Any]) -> Optional[float]:
    """消息偏离分：优先 emotion_score（落库两位小数），回退 emotion_detail.deviation。"""
    score = _float_or_none(row.get("emotion_score"))
    if score is not None:
        return score
    detail = _parse_json_dict(row.get("emotion_detail"))
    return _float_or_none(detail.get("deviation"))


def pick_emotion_row(rows: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """关联消息中偏离最高的一条（仅 亢奋/低落）；无 -> None。"""
    candidates = [
        row
        for row in (rows or [])
        if isinstance(row, dict) and _text(row.get("emotion")) in EMOTION_LABELS
    ]
    if not candidates:
        return None

    def _key(row: Dict[str, Any]) -> Tuple[float, int, int]:
        deviation = deviation_of(row)
        return (
            deviation if deviation is not None else float("-inf"),
            common.int_or_none(row.get("ts")) or 0,
            common.int_or_none(row.get("message_id")) or 0,
        )

    return max(candidates, key=_key)


def build_emotion_block(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """消息行 -> 详情 emotion 证据块；无情绪偏离证据 -> None。"""
    if not isinstance(row, dict):
        return None
    label = _text(row.get("emotion"))
    if label not in EMOTION_LABELS:
        return None
    detail = _parse_json_dict(row.get("emotion_detail"))
    deviation = deviation_of(row)
    level = _text(detail.get("level"))
    if level not in ("warn", "alarm"):
        level = emotion_level(deviation)
    dims = detail.get("dims") if isinstance(detail.get("dims"), dict) else {}
    confidence = _float_or_none(detail.get("confidence"))
    if confidence is None:
        ranking = detail.get("ranking")
        if isinstance(ranking, list) and ranking and isinstance(ranking[0], dict):
            confidence = _float_or_none(ranking[0].get("confidence"))
    return {
        "message_id": common.int_or_none(row.get("message_id")),
        "label": label,
        "deviation": deviation,
        "level": level,
        "primary": _text(detail.get("primary")),
        "evidence": _str_list(detail.get("evidence")),
        "dims": dims,
        "confidence": confidence,
        "thresholds": {
            "warn": EMOTION_WARN_THRESHOLD,
            "alarm": EMOTION_ALARM_THRESHOLD,
        },
    }


def clue_text(
    row: Dict[str, Any],
    explain: Optional[Dict[str, Any]],
    related_rows: Sequence[Dict[str, Any]],
) -> str:
    """线索文本：explain.raw_text -> chair_summary -> 关联消息文本（最新一条）。"""
    raw = _text(explain.get("raw_text")) if isinstance(explain, dict) else None
    if raw:
        return raw
    chair = _text(row.get("chair_summary"))
    if chair:
        return chair
    for item in related_rows or []:
        text = _text(item.get("text")) if isinstance(item, dict) else None
        if text:
            return text
    return ""


def build_clue_block(fields: Dict[str, Any], status: str) -> Dict[str, Any]:
    """线索字段（自身或 emotion 关联的 L3 线索）-> 详情/列表 clue 块。"""
    explain = clues.parse_explain(fields.get("explain"))
    risk_dir = clues.normalize_risk_dir(fields.get("risk_dir"))
    risk_dirs = clues.risk_dirs_from_explain(explain, risk_dir)
    reason_standard = ""
    evidence_quote = ""
    if isinstance(explain, dict):
        reason_standard = _text(explain.get("reason_standard")) or ""
        evidence_quote = _text(explain.get("evidence_quote")) or ""
        if not evidence_quote:
            semantic = explain.get("semantic")
            if isinstance(semantic, dict):
                quotes = _str_list(semantic.get("evidence_quotes"))
                evidence_quote = quotes[0] if quotes else ""
    return {
        "clue_id": fields.get("clue_id"),
        "level": common.int_or_none(fields.get("level")),
        "risk_dir": risk_dir,
        "risk_label": clues.risk_label(risk_dir),
        "risk_dirs": risk_dirs,
        "risk_labels": clues.risk_labels_for(risk_dirs),
        "reason_standard": reason_standard,
        "evidence_quote": evidence_quote,
        "chair_summary": str(fields.get("chair_summary") or ""),
        "grade_status": grade_status_label(fields.get("grade_status")),
        "review_status": status,
        "review_status_label": status_label(status),
        "push_status": push_status_view(fields.get("push_status")),
    }


# ---------- 纯函数：AI 映射（§4.2） ----------


def _semantic_meaningful(semantic: Any) -> bool:
    if not isinstance(semantic, dict) or not semantic:
        return False
    return bool(
        _text(semantic.get("label"))
        or _text(semantic.get("semantic"))
        or _text(semantic.get("model"))
        or _text(semantic.get("reason"))
        or _str_list(semantic.get("evidence_quotes"))
        or _float_or_none(semantic.get("confidence")) is not None
    )


def _committee_meaningful(committee: Any) -> bool:
    if not isinstance(committee, dict) or not committee:
        return False
    return bool(
        _text(committee.get("label"))
        or _text(committee.get("semantic"))
        or _text(committee.get("model_4b"))
        or _text(committee.get("model"))
        or _text(committee.get("reason"))
        or _text(committee.get("risk_dir"))
        or committee.get("disagreement") is True
    )


def _annotation_meaningful(annotation: Any) -> bool:
    return isinstance(annotation, dict) and bool(annotation)


def map_semantic_block(semantic: Dict[str, Any]) -> Dict[str, Any]:
    """explain.semantic -> ai.semantic（label/label_zh/model/reason/confidence/evidence_quotes）。"""
    label = _text(semantic.get("label")) or _text(semantic.get("semantic"))
    return {
        "label": label,
        "label_zh": semantic_label_zh(label),
        "model": _text(semantic.get("model")) or "",
        "reason": _text(semantic.get("reason")) or "",
        "confidence": _float_or_none(semantic.get("confidence")),
        "evidence_quotes": _str_list(semantic.get("evidence_quotes")),
    }


def map_committee_block(committee: Dict[str, Any]) -> Dict[str, Any]:
    """explain.committee -> ai.committee（label/label_zh/model_4b/reason/disagreement/risk_dir）。"""
    label = _text(committee.get("label")) or _text(committee.get("semantic"))
    return {
        "label": label,
        "label_zh": semantic_label_zh(label),
        "model": _text(committee.get("model_4b")) or _text(committee.get("model")) or "",
        "reason": _text(committee.get("reason")) or "",
        "disagreement": committee.get("disagreement") is True,
        "risk_dir": _text(committee.get("risk_dir")),
    }


def map_annotation_block(annotation: Dict[str, Any]) -> Dict[str, Any]:
    """explain.dialog_annotation -> ai.annotation（summary 展开为 reason/plan/measures/level_hint）。"""
    valid = annotation.get("valid") is True
    status_raw = (_text(annotation.get("status")) or "").lower()
    if status_raw in ("pending", "ready", "failed"):
        status = status_raw
    else:
        status = "ready" if valid else "failed"
    summary = annotation.get("summary") if isinstance(annotation.get("summary"), dict) else {}
    model_raw = annotation.get("model")
    if isinstance(model_raw, dict):
        model = _text(model_raw.get("name")) or ""
    else:
        model = _text(model_raw) or ""
    level_hint = _text(summary.get("level_hint"))
    return {
        "status": status,
        "valid": valid,
        "model": model,
        "reason": _text(summary.get("reason")) or "",
        "plan": _text(summary.get("plan")) or "",
        "measures": _str_list(summary.get("measures")),
        "level_hint": level_hint.upper() if level_hint else None,
    }


def ai_available(
    explain: Dict[str, Any],
    semantic: Optional[Dict[str, Any]],
    committee: Optional[Dict[str, Any]],
    annotation: Optional[Dict[str, Any]],
) -> bool:
    """是否有可用 AI 结论：semantic 可用 / 4B 有结论 / 批注 valid 或 ready；AI 明确不可用 -> False。"""
    if explain.get("ai_unavailable") is True:
        return False
    semantic_ok = (
        isinstance(semantic, dict)
        and semantic.get("available") is not False
        and (_text(semantic.get("label")) or _text(semantic.get("semantic")) or "").lower()
        not in ("", "unavailable")
    )
    committee_label = (
        (_text(committee.get("label")) or _text(committee.get("semantic")) or "")
        .lower()
        if isinstance(committee, dict)
        else ""
    )
    committee_ok = _committee_meaningful(committee) and committee_label not in (
        "",
        "unavailable",
    )
    annotation_ok = isinstance(annotation, dict) and (
        annotation.get("valid") is True
        or (_text(annotation.get("status")) or "").lower() == "ready"
    )
    return bool(semantic_ok or committee_ok or annotation_ok)


def build_ai_block(explain: Any) -> Optional[Dict[str, Any]]:
    """explain -> ai 块；semantic/committee/dialog_annotation 皆无有效内容 -> None（不伪造）。"""
    data = clues.parse_explain(explain)
    if not isinstance(data, dict):
        return None
    semantic_raw = data.get("semantic") if isinstance(data.get("semantic"), dict) else None
    committee_raw = data.get("committee") if isinstance(data.get("committee"), dict) else None
    annotation_value = data.get("dialog_annotation")
    annotation_raw = annotation_value if isinstance(annotation_value, dict) else None
    semantic = (
        map_semantic_block(semantic_raw)
        if _semantic_meaningful(semantic_raw)
        else None
    )
    committee = (
        map_committee_block(committee_raw)
        if _committee_meaningful(committee_raw)
        else None
    )
    annotation = (
        map_annotation_block(annotation_raw)
        if _annotation_meaningful(annotation_raw)
        else None
    )
    if semantic is None and committee is None and annotation is None:
        return None
    return {
        "available": ai_available(data, semantic_raw, committee_raw, annotation_raw),
        "semantic": semantic,
        "committee": committee,
        "annotation": annotation,
    }


# ---------- 纯函数：列表候选 / 筛选 / 排序 ----------


def clue_candidate(row: Dict[str, Any]) -> Dict[str, Any]:
    level = common.int_or_none(row.get("level"))
    clue_id = _text(row.get("clue_id")) or ""
    status = clue_effective_status(row.get("grade_status"), row.get("rr_decision"))
    return {
        "kind": "clue",
        "id": clue_id,
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": level,
        "emotion": None,
        "status": status,
        "tag": ("l%d" % level) if level in (1, 2) else None,
        "area_id": _text(row.get("area_id")),
        "cell_id": _text(row.get("cell_id")),
        "inmate_id": _text(row.get("inmate_id")) or _text(row.get("device_inmate_id")),
        "row": row,
    }


def emotion_candidate(row: Dict[str, Any]) -> Dict[str, Any]:
    message_id = common.int_or_none(row.get("message_id"))
    label = _text(row.get("emotion"))
    return {
        "kind": "emotion",
        "id": str(message_id) if message_id is not None else "",
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "emotion": label,
        "status": emotion_effective_status(row),
        "tag": label if label in EMOTION_LABELS else None,
        "area_id": _text(row.get("area_id")),
        "cell_id": _text(row.get("cell_id")),
        "inmate_id": _text(row.get("inmate_id")),
        "row": row,
    }


def filter_candidates(
    candidates: Sequence[Dict[str, Any]],
    *,
    kind: str = "all",
    status: str = DEFAULT_STATUS,
    tag: Optional[str] = None,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
    from_ms: Optional[int] = None,
    to_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """按合同 §4.1 过滤候选（全部条件 AND；from_ms/to_ms 含端点）。"""
    area_text = _text(area_id)
    cell_text = _text(cell_id)
    inmate_text = _text(inmate_id)
    result: List[Dict[str, Any]] = []
    for item in candidates or []:
        if kind != "all" and item.get("kind") != kind:
            continue
        if status != "all" and item.get("status") != status:
            continue
        if tag:
            if item.get("kind") == "clue":
                if tag not in ("l1", "l2") or item.get("level") != int(tag[1]):
                    continue
            elif item.get("emotion") != tag:
                continue
        if area_text and item.get("area_id") != area_text:
            continue
        if cell_text and item.get("cell_id") != cell_text:
            continue
        if inmate_text and item.get("inmate_id") != inmate_text:
            continue
        ts = common.int_or_none(item.get("ts")) or 0
        if from_ms is not None and ts < int(from_ms):
            continue
        if to_ms is not None and ts > int(to_ms):
            continue
        result.append(item)
    return result


def sort_candidates(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """排序（§4.1）：ts DESC；ts 相同 clue 在前；再按 id DESC。"""
    ordered = list(items or [])
    ordered.sort(key=lambda item: str(item.get("id") or ""), reverse=True)
    ordered.sort(key=lambda item: 0 if item.get("kind") == "clue" else 1)
    ordered.sort(
        key=lambda item: common.int_or_none(item.get("ts")) or 0, reverse=True
    )
    return ordered


# ---------- SQL：候选 / 详情 ----------

#: 线索候选/详情共用（device -> inmate 口径与 /api/clues 一致；data/push 各取一条不放大行）。
REVIEW_CLUE_FROM = (
    "FROM core.clues c "
    "LEFT JOIN public.device d ON d.node_id = c.node_id AND d.deleted_at IS NULL "
    "LEFT JOIN public.inmate i ON i.inmate_id = d.inmate_id "
    "LEFT JOIN public.review_record r ON r.item_type = 'clue' AND r.item_id = c.clue_id "
    "LEFT JOIN LATERAL (SELECT p.status AS status FROM core.pushes p "
    "WHERE p.clue_id = c.clue_id ORDER BY p.created_at DESC, p.push_id DESC LIMIT 1) p ON TRUE"
)
REVIEW_CLUE_SELECT = (
    "SELECT c.clue_id, c.ts, c.level, c.risk_dir, c.room, c.node_id, c.chair_summary, "
    "c.grade_status, c.status AS clue_status, c.event_ids, "
    + clues.AUDIO_REF_SQL
    + " AS audio_ref, c.explain, "
    "c.review_result, c.reviewed_by, c.reviewed_at, "
    "COALESCE(c.room, i.room) AS room_display, "
    "d.inmate_id AS device_inmate_id, i.inmate_id AS inmate_id, i.name AS inmate_name, "
    "i.area_id AS area_id, i.cell_id AS cell_id, "
    "r.decision AS rr_decision, r.note AS rr_note, r.reviewer AS rr_reviewer, "
    "r.reviewed_at AS rr_reviewed_at, r.prev_level AS rr_prev_level, "
    "p.status AS push_status "
    + REVIEW_CLUE_FROM
)
#: 线索候选范围（§1.1）：非 suppressed 且 L1/L2。
CLUE_CANDIDATE_WHERE = " WHERE c.status <> 'suppressed' AND c.level IN (1, 2)"

#: 情绪候选/详情共用（消息自身 + 关联线索 + 复核记录 + 事件音频 + L3 线索推送）。
REVIEW_EMOTION_FROM = (
    "FROM public.message m "
    "LEFT JOIN public.inmate i ON i.inmate_id = m.inmate_id "
    "LEFT JOIN core.clues c ON c.clue_id = m.clue_id "
    "LEFT JOIN public.review_record r ON r.item_type = 'emotion' "
    "AND r.item_id = m.message_id::text "
    "LEFT JOIN public.review_record cr ON cr.item_type = 'clue' AND cr.item_id = c.clue_id "
    "LEFT JOIN LATERAL (SELECT NULLIF(btrim(e.clip_ref), '') AS clip_ref, e.duration_ms "
    "FROM core.events e WHERE e.node_id = m.node_id AND e.ts = m.ts "
    "ORDER BY (NULLIF(btrim(e.clip_ref), '') IS NOT NULL) DESC, "
    "e.created_at DESC NULLS LAST, e.event_id DESC LIMIT 1) ev ON TRUE "
    "LEFT JOIN LATERAL (SELECT p.status AS status FROM core.pushes p "
    "WHERE p.clue_id = c.clue_id ORDER BY p.created_at DESC, p.push_id DESC LIMIT 1) p ON TRUE"
)
REVIEW_EMOTION_SELECT = (
    "SELECT m.message_id, m.ts, m.text, m.level, m.emotion, m.emotion_score, "
    "m.emotion_detail, m.clue_id, m.node_id, "
    "m.inmate_id, i.name AS inmate_name, i.room AS room, "
    "i.area_id AS area_id, i.cell_id AS cell_id, "
    "c.clue_id AS linked_clue_id, c.level AS linked_clue_level, "
    "c.risk_dir AS linked_clue_risk_dir, c.chair_summary AS linked_clue_chair_summary, "
    "c.grade_status AS linked_clue_grade_status, c.status AS linked_clue_status, "
    "c.explain AS linked_clue_explain, "
    "cr.decision AS linked_clue_rr_decision, "
    "ev.clip_ref AS audio_clip_ref, ev.duration_ms AS audio_duration_ms, "
    "r.decision AS rr_decision, r.note AS rr_note, r.reviewer AS rr_reviewer, "
    "r.reviewed_at AS rr_reviewed_at, r.prev_level AS rr_prev_level, "
    "p.status AS push_status "
    + REVIEW_EMOTION_FROM
)
#: 情绪候选范围（§1.2）：亢奋/低落 且（无 clue 或 关联 L3 非 suppressed）；排除 suppressed 成员。
EMOTION_CANDIDATE_WHERE = (
    " WHERE m.emotion IN ('亢奋', '低落') AND ("
    "m.clue_id IS NULL OR c.clue_id IS NULL "
    "OR (c.status <> 'suppressed' AND c.level = 3))"
)


def list_clue_candidates(db: Any) -> List[Dict[str, Any]]:
    """全部 L1/L2 非 suppressed 线索（含关联线索状态/复核记录/推送/音频可用性）。"""
    return (
        db.fetch_all(
            REVIEW_CLUE_SELECT
            + CLUE_CANDIDATE_WHERE
            + " ORDER BY c.ts DESC, c.clue_id DESC",
        )
        or []
    )


def list_emotion_candidates(db: Any) -> List[Dict[str, Any]]:
    """全部情绪偏离候选消息（§1.2）。"""
    return (
        db.fetch_all(
            REVIEW_EMOTION_SELECT
            + EMOTION_CANDIDATE_WHERE
            + " ORDER BY m.ts DESC, m.message_id DESC",
        )
        or []
    )


def get_clue_row(db: Any, clue_id: Any) -> Optional[Dict[str, Any]]:
    """按 clue_id 取复核线索行（不限制 level，非 suppressed 即可用于详情/复核）。"""
    rows = (
        db.fetch_all(REVIEW_CLUE_SELECT + " WHERE c.clue_id = %s", (str(clue_id),)) or []
    )
    return rows[0] if rows else None


def get_emotion_row(db: Any, message_id: int) -> Optional[Dict[str, Any]]:
    """按 message_id 取复核情绪消息行。"""
    rows = (
        db.fetch_all(
            REVIEW_EMOTION_SELECT + " WHERE m.message_id = %s", (int(message_id),)
        )
        or []
    )
    return rows[0] if rows else None


def is_clue_reviewable(row: Optional[Dict[str, Any]]) -> bool:
    """clue 复核对象：存在且 status <> suppressed（L3 也允许详情/重复复核）。"""
    if not isinstance(row, dict) or not _text(row.get("clue_id")):
        return False
    return str(row.get("clue_status") or "").strip() != "suppressed"


def is_emotion_reviewable(row: Optional[Dict[str, Any]]) -> bool:
    """emotion 复核对象：存在、emotion 为亢奋/低落、且符合 §1.2 关联线索条件。"""
    if not isinstance(row, dict) or row.get("message_id") is None:
        return False
    if _text(row.get("emotion")) not in EMOTION_LABELS:
        return False
    linked_id = _text(row.get("linked_clue_id"))
    if not linked_id:
        # 无关联 clue（m.clue_id 为空或关联线索缺失）
        return True
    linked_status = _text(row.get("linked_clue_status"))
    linked_level = common.int_or_none(row.get("linked_clue_level"))
    return (linked_status or "") != "suppressed" and linked_level == 3


def load_clue_related_rows(
    db: Any,
    clue_row: Dict[str, Any],
    limit: int = CLUE_RELATED_LIMIT,
) -> List[Dict[str, Any]]:
    """线索相关消息（与 /api/screen/messages?clue_id= 完全同口径：复用 _clue_related_where）。

    合并卡 = merged_from 成员；普通线索 = m.clue_id + event_ids 事件匹配；始终排除
    source='clue' 系统摘要。按 ts DESC, message_id DESC 去重排序，最多 limit 条。
    """
    clue_id = _text(clue_row.get("clue_id")) or ""
    clauses, params = screen._clue_related_where(
        clue_id, clue_row.get("event_ids"), clue_row.get("explain")
    )
    sql = screen.SCREEN_MESSAGE_SELECT + " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    rows = db.fetch_all(sql, list(params) + [int(limit)]) or []
    items: List[Dict[str, Any]] = []
    seen: set = set()
    for row in rows:
        message_id = common.int_or_none(row.get("message_id"))
        if message_id in seen:
            continue
        seen.add(message_id)
        items.append(row)
    return items


# ---------- 列表项 / 详情组装 ----------


def _review_fields(row: Dict[str, Any], status: str) -> Dict[str, Any]:
    """列表/详情共用的复核结论字段。

    - 有 review_record（rr_decision 合法）-> 全部取记录；
    - 无 review_record：线索可回退旧 `/api/clues/{id}/review` 写入的
      reviewed_by / reviewed_at / review_result（历史已复核线索；decision 仍为 null）；
      情绪项无旧字段 -> 均为 null。
    """
    decision = _text(row.get("rr_decision"))
    if decision in DECISIONS:
        return {
            "status": status,
            "status_label": status_label(status),
            "note": _text(row.get("rr_note")),
            "reviewer": _text(row.get("rr_reviewer")),
            "reviewed_at": common.int_or_none(row.get("rr_reviewed_at")),
            "decision": decision,
        }
    note: Optional[str] = None
    reviewer: Optional[str] = None
    reviewed_at: Optional[int] = None
    if "reviewed_by" in row or "review_result" in row:
        reviewer = _text(row.get("reviewed_by"))
        reviewed_at = common.int_or_none(row.get("reviewed_at"))
        legacy_result = _text(row.get("review_result"))
        skip = (
            clues.GRADE_REVIEWED,
            clues.GRADE_CLOSED,
            clues.GRADE_PENDING,
            "pending",
            "closed",
        )
        if legacy_result and legacy_result.lower() not in {
            item.lower() for item in skip
        }:
            note = legacy_result
    return {
        "status": status,
        "status_label": status_label(status),
        "note": note,
        "reviewer": reviewer,
        "reviewed_at": reviewed_at,
        "decision": None,
    }


def build_clue_list_item(
    row: Dict[str, Any], related_rows: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """线索行 + 相关消息 -> 列表项（字段严格按 §4.1）。"""
    clue_id = _text(row.get("clue_id")) or ""
    status = clue_effective_status(row.get("grade_status"), row.get("rr_decision"))
    explain = clues.parse_explain(row.get("explain"))
    emotion_row = pick_emotion_row(related_rows)
    risk_dir = clues.normalize_risk_dir(row.get("risk_dir"))
    review = _review_fields(row, status)
    return {
        "kind": "clue",
        "id": clue_id,
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "emotion": _text(emotion_row.get("emotion")) if emotion_row else None,
        "emotion_score": deviation_of(emotion_row) if emotion_row else None,
        "risk_dir": risk_dir,
        "risk_label": clues.risk_label(risk_dir),
        "status": status,
        "status_label": review["status_label"],
        "note": review["note"],
        "reviewer": review["reviewer"],
        "reviewed_at": review["reviewed_at"],
        "room": row.get("room_display") or row.get("room"),
        "inmate_id": _text(row.get("inmate_id")) or _text(row.get("device_inmate_id")),
        "inmate_name": row.get("inmate_name"),
        "node_id": row.get("node_id"),
        "text": clue_text(row, explain, related_rows),
        "audio_available": bool(_text(row.get("audio_ref"))),
        "audio_url": clue_audio_url(clue_id),
        "clue_id": clue_id,
        "message_id": None,
    }


def build_emotion_list_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """情绪消息行 -> 列表项（字段严格按 §4.1）。"""
    message_id = common.int_or_none(row.get("message_id"))
    status = emotion_effective_status(row)
    review = _review_fields(row, status)
    linked_id = _text(row.get("linked_clue_id"))
    risk_dir: Optional[str] = None
    risk_label: Optional[str] = None
    if linked_id:
        raw_dir = _text(row.get("linked_clue_risk_dir"))
        if raw_dir is not None:
            risk_dir = clues.normalize_risk_dir(raw_dir)
            risk_label = clues.risk_label(risk_dir)
    return {
        "kind": "emotion",
        "id": str(message_id) if message_id is not None else "",
        "ts": common.int_or_none(row.get("ts")) or 0,
        "level": common.int_or_none(row.get("level")),
        "emotion": _text(row.get("emotion")),
        "emotion_score": deviation_of(row),
        "risk_dir": risk_dir,
        "risk_label": risk_label,
        "status": status,
        "status_label": review["status_label"],
        "note": review["note"],
        "reviewer": review["reviewer"],
        "reviewed_at": review["reviewed_at"],
        "room": row.get("room"),
        "inmate_id": _text(row.get("inmate_id")),
        "inmate_name": row.get("inmate_name"),
        "node_id": row.get("node_id"),
        "text": str(row.get("text") or ""),
        "audio_available": _message_audio_available(row),
        "audio_url": message_audio_url(message_id),
        "clue_id": linked_id,
        "message_id": message_id,
    }


def build_clue_detail(db: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """clue 详情（§4.2）：相关消息 / 转写 / 音频 / 情绪证据 / 关联线索 / AI / 复核 / 推送。"""
    clue_id = _text(row.get("clue_id")) or ""
    status = clue_effective_status(row.get("grade_status"), row.get("rr_decision"))
    related_rows = load_clue_related_rows(db, row)
    explain = clues.parse_explain(row.get("explain"))
    emotion_row = pick_emotion_row(related_rows)
    push_status = push_status_view(row.get("push_status"))
    review = _review_fields(row, status)
    return {
        "kind": "clue",
        "id": clue_id,
        "ts": common.int_or_none(row.get("ts")) or 0,
        "room": row.get("room_display") or row.get("room"),
        "inmate_id": _text(row.get("inmate_id")) or _text(row.get("device_inmate_id")),
        "inmate_name": row.get("inmate_name"),
        "node_id": row.get("node_id"),
        "transcript": clue_text(row, explain, related_rows),
        "messages": [related_message_item(item) for item in related_rows],
        "audio": {
            "available": bool(_text(row.get("audio_ref"))),
            "url": clue_audio_url(clue_id),
            "duration_ms": None,
        },
        "emotion": build_emotion_block(emotion_row) if emotion_row else None,
        "clue": build_clue_block(
            {
                "clue_id": row.get("clue_id"),
                "level": row.get("level"),
                "risk_dir": row.get("risk_dir"),
                "chair_summary": row.get("chair_summary"),
                "grade_status": row.get("grade_status"),
                "explain": row.get("explain"),
                "push_status": row.get("push_status"),
            },
            status,
        ),
        "ai": build_ai_block(explain),
        "review": {
            "status": review["status"],
            "status_label": review["status_label"],
            "decision": review["decision"],
            "note": review["note"],
            "reviewer": review["reviewer"],
            "reviewed_at": review["reviewed_at"],
        },
        "push": {"status": push_status} if push_status else None,
    }


def build_emotion_detail(row: Dict[str, Any]) -> Dict[str, Any]:
    """emotion 详情（§4.2）：自身消息 / 情绪证据 / 关联 L3 线索 / AI（取关联线索 explain）/ 复核。"""
    message_id = common.int_or_none(row.get("message_id"))
    status = emotion_effective_status(row)
    review = _review_fields(row, status)
    linked_id = _text(row.get("linked_clue_id"))
    push_status = push_status_view(row.get("push_status"))
    clue_block: Optional[Dict[str, Any]] = None
    ai_block: Optional[Dict[str, Any]] = None
    if linked_id:
        linked_status = clue_effective_status(
            row.get("linked_clue_grade_status"), row.get("linked_clue_rr_decision")
        )
        clue_block = build_clue_block(
            {
                "clue_id": linked_id,
                "level": row.get("linked_clue_level"),
                "risk_dir": row.get("linked_clue_risk_dir"),
                "chair_summary": row.get("linked_clue_chair_summary"),
                "grade_status": row.get("linked_clue_grade_status"),
                "explain": row.get("linked_clue_explain"),
                "push_status": push_status,
            },
            linked_status,
        )
        ai_block = build_ai_block(row.get("linked_clue_explain"))
    return {
        "kind": "emotion",
        "id": str(message_id) if message_id is not None else "",
        "ts": common.int_or_none(row.get("ts")) or 0,
        "room": row.get("room"),
        "inmate_id": _text(row.get("inmate_id")),
        "inmate_name": row.get("inmate_name"),
        "node_id": row.get("node_id"),
        "transcript": str(row.get("text") or ""),
        "messages": [related_message_item(row)],
        "audio": {
            "available": _message_audio_available(row),
            "url": message_audio_url(message_id),
            "duration_ms": None,
        },
        "emotion": build_emotion_block(row),
        "clue": clue_block,
        "ai": ai_block,
        "review": {
            "status": review["status"],
            "status_label": review["status_label"],
            "decision": review["decision"],
            "note": review["note"],
            "reviewer": review["reviewer"],
            "reviewed_at": review["reviewed_at"],
        },
        # 合同 §4.2：emotion 项 push 恒为 null。
        "push": None,
    }


# ---------- 查询：列表 ----------


def list_reviews(
    db: Any,
    *,
    status: str = DEFAULT_STATUS,
    kind: str = "all",
    tag: Optional[str] = None,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
    from_ms: Optional[int] = None,
    to_ms: Optional[int] = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> Dict[str, Any]:
    """复核列表（§4.1）：候选查询 -> 过滤 -> 排序 -> 分页 -> 组装列表项。"""
    clue_rows = list_clue_candidates(db) if kind in ("all", "clue") else []
    emotion_rows = list_emotion_candidates(db) if kind in ("all", "emotion") else []
    candidates = [clue_candidate(row) for row in clue_rows] + [
        emotion_candidate(row) for row in emotion_rows
    ]
    filtered = filter_candidates(
        candidates,
        kind=kind,
        status=status,
        tag=tag,
        area_id=area_id,
        cell_id=cell_id,
        inmate_id=inmate_id,
        from_ms=from_ms,
        to_ms=to_ms,
    )
    ordered = sort_candidates(filtered)
    total = len(ordered)
    page = ordered[offset : offset + limit] if offset < total else []
    items: List[Dict[str, Any]] = []
    for item in page:
        row = item.get("row") or {}
        if item.get("kind") == "clue":
            related_rows = load_clue_related_rows(db, row)
            items.append(build_clue_list_item(row, related_rows))
        else:
            items.append(build_emotion_list_item(row))
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# ---------- 写入：复核动作（§2.2） ----------


def upsert_review_record(
    db: Any,
    item_type: str,
    item_id: str,
    decision: str,
    note: Optional[str],
    reviewer: str,
    reviewed_at: int,
    prev_level: Optional[int],
) -> None:
    """写 public.review_record（同对象覆盖；created_at 保留首次值）。"""
    db.execute(
        "INSERT INTO public.review_record "
        "(item_type, item_id, decision, note, reviewer, reviewed_at, created_at, prev_level) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (item_type, item_id) DO UPDATE SET "
        "decision = EXCLUDED.decision, note = EXCLUDED.note, "
        "reviewer = EXCLUDED.reviewer, reviewed_at = EXCLUDED.reviewed_at, "
        "prev_level = EXCLUDED.prev_level",
        (
            str(item_type),
            str(item_id),
            str(decision),
            note,
            str(reviewer or ""),
            int(reviewed_at),
            int(reviewed_at),
            prev_level,
        ),
    )


def related_message_ids_for_clue(db: Any, clue_row: Dict[str, Any]) -> List[int]:
    """线索误报时要降为 L3 的相关消息 id（可见相关消息 ∪ 全部 m.clue_id = clue_id）。

    - 可见相关消息：复用 screen._clue_related_where（合并卡=merged_from 成员；普通线索=
      m.clue_id + event_ids 事件匹配；排除 source='clue' 系统摘要）；
    - 追加全部 m.clue_id = clue_id 的消息（含合并卡触发句/非成员直接消息与 source='clue'
      摘要）：QA 验收修正（2026-12-21）——合并卡触发句虽不在 merged_from，但其文本属于
      线索证据且计入 KPI，误报时若不降级会残留 L1/L2（如 C-000704 的 6474）；
      普通线索该集合 = clue_id 全部消息。
    """
    clue_id = _text(clue_row.get("clue_id")) or ""
    clauses, params = screen._clue_related_where(
        clue_id, clue_row.get("event_ids"), clue_row.get("explain")
    )
    sql = (
        "SELECT m.message_id FROM public.message m WHERE ("
        + " AND ".join(clauses)
        + ") OR ("
        + "m.clue_id = %s"
        + ")"
    )
    ids: List[int] = []
    for row in db.fetch_all(sql, list(params) + [clue_id]) or []:
        message_id = common.int_or_none(row.get("message_id"))
        if message_id is not None and message_id not in ids:
            ids.append(message_id)
    return ids


def withdraw_clue_pushes(db: Any, clue_id: Any) -> int:
    """误报：该线索未签收推送 pending/escalated -> withdrawn；返回受影响行数。"""
    affected = db.execute(
        "UPDATE core.pushes SET status = 'withdrawn' "
        "WHERE clue_id = %s AND status IN ('pending', 'escalated')",
        (str(clue_id),),
    )
    return int(affected or 0)


def downgrade_messages(db: Any, message_ids: Sequence[int], level: int = 3) -> int:
    """把相关消息等级置为 level；返回目标消息数（空集合不查库）。"""
    ids = [int(item) for item in message_ids if common.int_or_none(item) is not None]
    if not ids:
        return 0
    db.execute(
        "UPDATE public.message SET level = %s WHERE message_id = ANY(%s::bigint[])",
        (int(level), ids),
    )
    return len(ids)


def apply_clue_review(
    db: Any,
    clue_id: Any,
    decision: str,
    note: Optional[str],
    actor: str,
) -> Dict[str, Any]:
    """执行 kind=clue 复核（§2.2），返回更新后的详情（§4.2）。"""
    target = str(clue_id or "").strip()
    row = get_clue_row(db, target)
    if not is_clue_reviewable(row):
        raise PortalError("E_NOT_FOUND", "复核对象不存在", 404)
    assert row is not None
    prev_level = common.int_or_none(row.get("level"))
    grade_status = DECISION_GRADE[decision]
    review_result = note or DECISION_REVIEW_RESULT[decision]
    moment = common.now_ms()
    pushes_withdrawn = 0
    related_messages = 0
    if decision == "false_positive":
        new_level: Optional[int] = 3
        db.execute(
            "UPDATE core.clues SET grade_status = %s, review_result = %s, "
            "reviewed_by = %s, reviewed_at = %s, level = %s WHERE clue_id = %s",
            (grade_status, review_result, actor, moment, new_level, target),
        )
        message_ids = related_message_ids_for_clue(db, row)
        related_messages = downgrade_messages(db, message_ids, level=3)
        pushes_withdrawn = withdraw_clue_pushes(db, target)
    else:
        new_level = prev_level
        db.execute(
            "UPDATE core.clues SET grade_status = %s, review_result = %s, "
            "reviewed_by = %s, reviewed_at = %s WHERE clue_id = %s",
            (grade_status, review_result, actor, moment, target),
        )
        if decision == "confirmed":
            # 确认（维持）：签收 pending/escalated 推送；等级不变（§2.2）。
            clues.ack_clue_pushes(db, target, actor, note)
    upsert_review_record(
        db, "clue", target, decision, note, actor, moment, prev_level
    )
    common.audit(
        db,
        actor,
        AUDIT_ACTION["clue"],
        target,
        {
            "decision": decision,
            "note": note,
            "prev_level": prev_level,
            "new_level": new_level,
            "pushes_withdrawn": pushes_withdrawn,
            "related_messages": related_messages,
        },
    )
    updated = get_clue_row(db, target) or row
    return build_clue_detail(db, updated)


def apply_emotion_review(
    db: Any,
    item_id: Any,
    decision: str,
    note: Optional[str],
    actor: str,
) -> Dict[str, Any]:
    """执行 kind=emotion 复核（§2.2），返回更新后的详情（§4.2）。"""
    message_id = _message_id_from_text(item_id)
    if message_id is None:
        raise PortalError("E_NOT_FOUND", "复核对象不存在", 404)
    row = get_emotion_row(db, message_id)
    if not is_emotion_reviewable(row):
        raise PortalError("E_NOT_FOUND", "复核对象不存在", 404)
    assert row is not None
    target = str(message_id)
    prev_level = common.int_or_none(row.get("level"))
    grade_status = DECISION_GRADE[decision]
    review_result = note or DECISION_REVIEW_RESULT[decision]
    moment = common.now_ms()
    related_messages = 0
    linked_clue_id = _text(row.get("linked_clue_id"))
    if decision == "false_positive":
        new_level: Optional[int] = None
        db.execute(
            "UPDATE public.message SET level = NULL WHERE message_id = %s",
            (int(message_id),),
        )
        related_messages = 1
    else:
        # 确认 / 待复查：消息等级不变（§2.2）。
        new_level = prev_level
    if linked_clue_id:
        # 关联 L3 线索同步状态；不改线索等级、不动推送。
        db.execute(
            "UPDATE core.clues SET grade_status = %s, review_result = %s, "
            "reviewed_by = %s, reviewed_at = %s WHERE clue_id = %s",
            (grade_status, review_result, actor, moment, linked_clue_id),
        )
    upsert_review_record(
        db, "emotion", target, decision, note, actor, moment, prev_level
    )
    common.audit(
        db,
        actor,
        AUDIT_ACTION["emotion"],
        target,
        {
            "decision": decision,
            "note": note,
            "prev_level": prev_level,
            "new_level": new_level,
            "pushes_withdrawn": 0,
            "related_messages": related_messages,
        },
    )
    updated = get_emotion_row(db, message_id) or row
    return build_emotion_detail(updated)


# ---------- 路由 ----------


class ReviewIn(BaseModel):
    """POST /api/reviews/{kind}/{id}/review 请求体（§4.3）。"""

    decision: str
    note: Optional[str] = None


@router.get("")
def reviews_list(
    request: Request,
    status: str = Query(default=DEFAULT_STATUS, description="pending|confirmed|false_positive|recheck|all"),
    kind: str = Query(default="all", description="all|clue|emotion"),
    tag: Optional[str] = Query(default=None, description="all|l1|l2|亢奋|低落"),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
    cell_id: Optional[str] = Query(default=None, description="按监室过滤"),
    inmate_id: Optional[str] = Query(default=None, description="按犯人过滤"),
    from_ms: Optional[str] = Query(default=None, description="起始时间（毫秒，含端点）"),
    to_ms: Optional[str] = Query(default=None, description="结束时间（毫秒，含端点）"),
    limit: Optional[str] = Query(default=None, description="条数上限，默认 50，最大 200"),
    offset: Optional[str] = Query(default=None, description="偏移量，默认 0"),
    user: Dict[str, Any] = Depends(clues.review_user),  # noqa: B008 - FastAPI 依赖注入惯例
) -> dict:
    """复核列表（§4.1）：默认 status=pending、kind=all；排序 ts DESC -> clue 优先 -> id DESC。"""
    del user  # 仅用于 screen/admin 鉴权口径（clues.review_user）
    return list_reviews(
        common.get_db(request),
        status=normalize_status_filter(status),
        kind=normalize_kind_filter(kind),
        tag=normalize_tag_filter(tag),
        area_id=_text(area_id),
        cell_id=_text(cell_id),
        inmate_id=_text(inmate_id),
        from_ms=normalize_ms(from_ms, "from_ms"),
        to_ms=normalize_ms(to_ms, "to_ms"),
        limit=normalize_limit(limit),
        offset=normalize_offset(offset),
    )


@router.get("/{kind}/{item_id}")
def review_detail(
    kind: str,
    item_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(clues.review_user),  # noqa: B008 - FastAPI 依赖注入惯例
) -> dict:
    """复核详情（§4.2）：clue 非 suppressed 均可查；emotion 需符合 §1.2。"""
    del user
    item_kind = normalize_item_kind(kind)
    db = common.get_db(request)
    if item_kind == "clue":
        row = get_clue_row(db, item_id)
        if not is_clue_reviewable(row):
            raise PortalError("E_NOT_FOUND", "复核对象不存在", 404)
        assert row is not None
        return build_clue_detail(db, row)
    message_id = _message_id_from_text(item_id)
    if message_id is None:
        raise PortalError("E_NOT_FOUND", "复核对象不存在", 404)
    row = get_emotion_row(db, message_id)
    if not is_emotion_reviewable(row):
        raise PortalError("E_NOT_FOUND", "复核对象不存在", 404)
    assert row is not None
    return build_emotion_detail(row)


@router.post("/{kind}/{item_id}/review")
def review_item(
    kind: str,
    item_id: str,
    body: ReviewIn,
    request: Request,
    user: Dict[str, Any] = Depends(clues.review_user),  # noqa: B008 - FastAPI 依赖注入惯例
) -> dict:
    """提交复核（§4.3）：校验 -> 按 §2.2 生效 -> 返回 {ok, item(详情同结构)}。"""
    item_kind = normalize_item_kind(kind)
    decision = normalize_decision(body.decision)
    note = normalize_note(body.note)
    db = common.get_db(request)
    actor = review_actor(user)
    if item_kind == "clue":
        item = apply_clue_review(db, item_id, decision, note, actor)
    else:
        item = apply_emotion_review(db, item_id, decision, note, actor)
    return {"ok": True, "item": item}
