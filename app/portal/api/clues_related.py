"""线索相关消息/解释接口（P6）：GET /api/clues/{clue_id}/related。

数据来源与口径（与 .deploy/REDESIGN_CONTRACT.md §D 一致）
--------------------------------------------------------
- clue：core.clues（node_id/ts/level/risk_dir/room/grade_status/demo/event_ids/context_refs）
  + public.device/inmate 关联；复用 api/clues.py 的 CLUE_SELECT / clue_item / build_evidence，
  不重复维护一份线索序列化口径；
- factors：core.evidence 的 etype/proposition/reliability（weight = reliability 0~1）；
  其中 etype=context_trace 的证据会解析「证据分 65/100（语义=实时风险40 + 硬信号25）」拆成
  逐项因子（weight 归一为 分值/100），便于大屏解释面板画占比条；无 evidence 时回退
  risk_dir/chair_summary 摘要（与线索列表的 evidence 字段同口径）；
- messages：只包含「导致该等级」的消息（不含上下文句）——
  * role=trigger：clue.event_ids -> core.events(event_id) -> (node_id, ts) -> public.message；
    以及 ingest 已回挂的 message.clue_id = clue_id；仍无时按 ingest 同口径（同 node、±120s、
    优先 clue.ts 之前最近一条）兜底一条；
  * role=evidence：core.evidence.audio_seg(clip_ref) -> core.events -> (node_id, ts) -> message，
    以及 evidence 中转写引文「…」命中的消息；
  * 候选窗口 = 同 node 且 clue.ts ±120s（与 ingest.MATCH_WINDOW_MS 一致），窗口内未命中的
    一律视为上下文/背景，只出现在 context_refs，不进入 messages；
- context_refs：core.clues.context_refs 归一为 [{role, ts, text}]（role=prev|current|next，
  current 即本句，已在 messages 中；这里原样保留以便前端完整展示上下文）；
- audio_url：统一 /api/clues/{clue_id}/audio（已有边缘代理，逐条播放先用同一片段）；
  audio_available 表示是否真的有音频（无音频时 clue/messages 标 false，url 仍统一给出）。

鉴权：与 GET /api/clues、GET /api/clues/{id} 一致——大屏 8502 免登录；仅内网使用。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from fastapi import APIRouter, Request

from ..errors import PortalError
from . import clues, common

router = APIRouter(prefix="/clues", tags=["clues"])

#: 线索音频播放地址（统一走已有代理，逐条播放先用同一片段）。
AUDIO_URL_TEMPLATE = "/api/clues/%s/audio"
#: 候选消息窗口：与 app/portal/ingest.py 的 MATCH_WINDOW_MS（120s）保持一致。
RELATED_WINDOW_MS = 120 * 1000
#: 候选消息查询上限（窗口内消息通常个位数，上限只防御异常数据）。
MAX_CANDIDATE_MESSAGES = 200
#: 返回给前端的触发/证据消息上限。
MAX_MESSAGES = 20
#: 返回因子上限（解释面板条形不宜过多）。
MAX_FACTORS = 8
#: context_refs 上限（前 2 后 2 即可，防御异常数据）。
MAX_CONTEXT_REFS = 12

ROLE_TRIGGER = "trigger"
ROLE_EVIDENCE = "evidence"

#: context_trace 证据里的因子标签 -> 稳定 factor 键（未知标签回退 context_trace）。
TRACE_LABEL_FACTORS: Dict[str, str] = {
    "硬信号": "hard_signal",
    "声学事件": "acoustic",
    "持续情绪": "sustained_emotion",
    "软风险词": "soft_word",
    "黑话": "slang",
}

#: 「证据分 65/100（语义=实时风险40 + 硬信号25）」整段解析。
_TRACE_RE = re.compile(r"证据分\s*(\d+)\s*/\s*100\s*[（(]([^）)]*)[）)]")
#: 证据描述里的转写引文「…」（pipeline 写 evidence 时用「整句转写：「xxx」」）。
_QUOTE_RE = re.compile(r"「([^」]{2,300})」")

#: core.clues.event_ids（字符串内是 JSON 数组）——CLUE_SELECT 未选取该列，单独查。
EVENT_IDS_SQL = "SELECT event_ids FROM core.clues WHERE clue_id = %s"
#: core.evidence 读取（因子 + 证据消息来源）。
EVIDENCE_SQL = (
    "SELECT etype, proposition, reliability, audio_seg FROM core.evidence "
    "WHERE clue_id = %s ORDER BY created_at, eid"
)
#: clue.event_ids -> core.events（trigger 消息定位）。
EVENTS_BY_ID_SQL = (
    "SELECT event_id, node_id, ts, clip_ref FROM core.events WHERE event_id = ANY(%s)"
)
#: evidence.audio_seg(clip_ref) -> core.events（evidence 消息定位）。
EVENTS_BY_CLIP_SQL = (
    "SELECT event_id, node_id, ts, clip_ref FROM core.events WHERE clip_ref = ANY(%s)"
)
#: 候选消息（只取关联所需字段，不重复 message_item 的犯人/设备 join）。
MESSAGE_SELECT = (
    "SELECT m.message_id, m.ts, m.text, m.node_id, m.clue_id, m.source FROM message m"
)


# ---------- 纯函数：解析 / 归类（离线单测直接覆盖） ----------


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


def parse_context_refs(value: Any) -> List[Dict[str, Any]]:
    """core.clues.context_refs -> [{role, ts, text}]（坏数据跳过，最多 MAX_CONTEXT_REFS 条）。"""
    items = clues.parse_context_refs(value)
    refs: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        ts = common.int_or_none(item.get("ts"))
        role = str(item.get("role") or "context").strip() or "context"
        if not text and ts is None:
            continue
        refs.append({"role": role, "ts": ts, "text": text})
        if len(refs) >= MAX_CONTEXT_REFS:
            break
    return refs


def trace_factor_key(label: Any) -> str:
    """context_trace 因子标签 -> factor 键（语义=… 统一记 semantic）。"""
    text = str(label or "").strip()
    if text.startswith("语义"):
        return "semantic"
    return TRACE_LABEL_FACTORS.get(text, "context_trace")


def trace_factors(proposition: Any) -> List[Dict[str, Any]]:
    """解析 context_trace 证据为逐项因子；解析不出时返回 []（调用方保留整条证据）。"""
    text = str(proposition or "")
    matched = _TRACE_RE.search(text)
    if not matched:
        return []
    items: List[Dict[str, Any]] = []
    for part in str(matched.group(2) or "").replace("，", " + ").split("+"):
        piece = part.strip()
        if not piece:
            continue
        digits = ""
        while piece and piece[-1].isdigit():
            digits = piece[-1] + digits
            piece = piece[:-1]
        label = piece.strip(" =：:，,")
        if not digits or not label:
            continue
        points = int(digits)
        items.append(
            {
                "factor": trace_factor_key(label),
                "label": label,
                "weight": round(points / 100.0, 2),
                "detail": text,
            }
        )
    return items


def _reliability(row: Dict[str, Any]) -> float:
    """evidence.reliability -> 0~1 的展示权重（非法值按 0.5）。"""
    try:
        value = float(row.get("reliability"))
    except (TypeError, ValueError):
        return 0.5
    if value != value:  # NaN
        return 0.5
    return max(0.0, min(1.0, value))


def build_factors(
    evidence_rows: Sequence[Dict[str, Any]], clue_row: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """core.evidence -> factors；context_trace 展开为逐项因子；无证据回退摘要因子。"""
    factors: List[Dict[str, Any]] = []
    for row in evidence_rows or []:
        if not isinstance(row, dict):
            continue
        etype = str(row.get("etype") or "evidence").strip() or "evidence"
        proposition = str(row.get("proposition") or "").strip()
        if etype == "context_trace":
            expanded = trace_factors(proposition)
            if expanded:
                factors.extend(expanded)
                continue
        factors.append(
            {
                "factor": etype,
                "label": proposition[:24] or etype,
                "weight": round(_reliability(row), 2),
                "detail": proposition,
            }
        )
    if not factors:
        # 与线索列表/详情的 evidence 字段完全同口径（risk_dir / chair_summary / level）。
        fallback = clues.build_evidence(
            {
                "level": clue_row.get("level"),
                "risk_dir": clue_row.get("risk_dir"),
                "chair_summary": clue_row.get("chair_summary"),
                "_evidence": [],
            }
        )
        factors = [dict(item) for item in fallback]
    return factors[:MAX_FACTORS]


def extract_quotes(evidence_rows: Sequence[Dict[str, Any]]) -> List[str]:
    """evidence 里的转写引文（「…」）-> 去重列表，用于把证据文本映射到消息。"""
    quotes: List[str] = []
    for row in evidence_rows or []:
        if not isinstance(row, dict):
            continue
        proposition = str(row.get("proposition") or "")
        if not proposition:
            continue
        for quote in _QUOTE_RE.findall(proposition):
            text = str(quote or "").strip()
            if len(text) >= 2 and text not in quotes:
                quotes.append(text)
    return quotes


def text_matches_quotes(text: Any, quotes: Sequence[str]) -> bool:
    """消息文本是否命中证据引文。

    规则：引文出现在消息里（消息更长）直接命中；消息是引文的截断前缀时要求消息
    至少 3 个字符，避免「别过」这类 2 字短句误挂到「别过来」证据上。
    """
    source = str(text or "").strip()
    if not source:
        return False
    for quote in quotes or []:
        target = str(quote or "").strip()
        if len(target) < 2:
            continue
        if target == source or target in source:
            return True
        if len(source) >= 3 and source in target:
            return True
    return False


def events_to_pairs(events: Sequence[Dict[str, Any]]) -> Set[Tuple[str, int]]:
    """core.events 行 -> {(node_id, ts)} 集合（缺字段的行跳过）。"""
    pairs: Set[Tuple[str, int]] = set()
    for row in events or []:
        if not isinstance(row, dict):
            continue
        node_id = str(row.get("node_id") or "").strip()
        ts = common.int_or_none(row.get("ts"))
        if node_id and ts is not None:
            pairs.add((node_id, ts))
    return pairs


def _message_key(item: Dict[str, Any]) -> Any:
    """消息去重键：message_id 优先，缺失时用 (node_id, ts, text)。"""
    message_id = item.get("message_id")
    if message_id is not None:
        return message_id
    return "%s|%s|%s" % (item.get("node_id"), item.get("ts"), item.get("text"))


def build_message_items(
    clue_row: Dict[str, Any],
    candidate_rows: Sequence[Dict[str, Any]],
    trigger_pairs: Set[Tuple[str, int]],
    evidence_pairs: Set[Tuple[str, int]],
    evidence_quotes: Sequence[str],
    clue_id: str,
    audio_url: Optional[str],
    audio_available: bool,
) -> List[Dict[str, Any]]:
    """候选消息 -> 触发/证据消息（不含上下文），按 ts 升序；无 trigger 时按 ingest 口径兜底。"""
    clue_node = str(clue_row.get("node_id") or "").strip()
    clue_ts = common.int_or_none(clue_row.get("ts"))
    trigger: List[Dict[str, Any]] = []
    evidence: List[Dict[str, Any]] = []
    candidates: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    seen: Set[Any] = set()
    for row in candidate_rows or []:
        if not isinstance(row, dict):
            continue
        item = {
            "message_id": common.int_or_none(row.get("message_id")),
            "ts": common.int_or_none(row.get("ts")) or 0,
            "text": str(row.get("text") or ""),
            "node_id": str(row.get("node_id") or ""),
            "role": ROLE_EVIDENCE,
            "audio_available": bool(audio_available),
            "audio_url": audio_url,
        }
        key = _message_key(item)
        if key in seen:
            continue
        seen.add(key)
        pair = (item["node_id"], item["ts"])
        same_as_clue = (
            bool(clue_node) and item["node_id"] == clue_node and clue_ts is not None
            and item["ts"] == clue_ts
        )
        if (
            pair in trigger_pairs
            or str(row.get("clue_id") or "") == str(clue_id)
            or same_as_clue
        ):
            item["role"] = ROLE_TRIGGER
            trigger.append(item)
        elif pair in evidence_pairs or text_matches_quotes(item["text"], evidence_quotes):
            evidence.append(item)
        candidates.append((row, item))

    # 兜底（与 app/portal/ingest.py 的 _find_clue_message 同序）：优先取同 node、窗口内、
    # clue.ts 之前最近的转写消息；之前没有才退化为之后最早的一条。已有 message.clue_id
    # 回挂时不会走到这里。
    chosen: Optional[Dict[str, Any]] = None
    if not trigger and candidates and clue_node and clue_ts is not None:
        best_before: Optional[Tuple[int, Dict[str, Any]]] = None
        best_after: Optional[Tuple[int, Dict[str, Any]]] = None
        for row, item in candidates:
            if item["node_id"] != clue_node:
                continue
            if str(row.get("source") or "transcript") != "transcript":
                continue
            ts = int(item["ts"])
            if abs(ts - clue_ts) > RELATED_WINDOW_MS:
                continue
            if ts <= clue_ts:
                if best_before is None or ts > best_before[0]:
                    best_before = (ts, item)
            elif best_after is None or ts < best_after[0]:
                best_after = (ts, item)
        if best_before is not None:
            chosen = best_before[1]
        elif best_after is not None:
            chosen = best_after[1]
        if chosen is not None:
            chosen["role"] = ROLE_TRIGGER
            trigger.append(chosen)

    ordered = trigger + evidence
    ordered.sort(
        key=lambda item: (
            int(item.get("ts") or 0),
            int(item.get("message_id") or 0),
        )
    )
    result: List[Dict[str, Any]] = []
    returned: Set[Any] = set()
    for item in ordered:
        key = _message_key(item)
        if key in returned:
            continue
        returned.add(key)
        result.append(item)
        if len(result) >= MAX_MESSAGES:
            break
    return result


# ---------- 查询 ----------


def load_clue_event_ids(db: Any, clue_id: str) -> List[str]:
    """core.clues.event_ids -> event_id 列表（线索不存在/坏值 -> []）。"""
    row = db.fetch_one(EVENT_IDS_SQL, (str(clue_id),))
    if not isinstance(row, dict):
        return []
    return parse_event_ids(row.get("event_ids"))


def load_evidence(db: Any, clue_id: str) -> List[Dict[str, Any]]:
    """core.evidence 行（因子与证据消息来源）。"""
    rows = db.fetch_all(EVIDENCE_SQL, (str(clue_id),))
    return [dict(row) for row in (rows or []) if isinstance(row, dict)]


def load_events_by_ids(db: Any, event_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """clue.event_ids -> core.events 行；无 event_id 时不查库。"""
    if not event_ids:
        return []
    rows = db.fetch_all(EVENTS_BY_ID_SQL, (list(event_ids),))
    return [dict(row) for row in (rows or []) if isinstance(row, dict)]


def load_events_by_clips(db: Any, clip_refs: Sequence[str]) -> List[Dict[str, Any]]:
    """evidence.audio_seg(clip_ref) -> core.events 行；无 clip_ref 时不查库。"""
    if not clip_refs:
        return []
    rows = db.fetch_all(EVENTS_BY_CLIP_SQL, (list(clip_refs),))
    return [dict(row) for row in (rows or []) if isinstance(row, dict)]


def load_candidate_messages(
    db: Any,
    clue_id: str,
    node_ids: Sequence[str],
    clue_ts: Optional[int],
) -> List[Dict[str, Any]]:
    """候选消息：message.clue_id 命中，或同 node 且 clue.ts ±120s；按 ts 升序。"""
    clauses = ["m.clue_id = %s"]
    params: List[Any] = [str(clue_id)]
    if node_ids and clue_ts is not None:
        clauses.append("(m.node_id = ANY(%s) AND m.ts BETWEEN %s AND %s)")
        params.extend(
            [
                list(node_ids),
                int(clue_ts) - RELATED_WINDOW_MS,
                int(clue_ts) + RELATED_WINDOW_MS,
            ]
        )
    sql = (
        MESSAGE_SELECT
        + " WHERE ("
        + " OR ".join(clauses)
        + ") ORDER BY m.ts ASC, m.message_id ASC LIMIT %s"
    )
    params.append(MAX_CANDIDATE_MESSAGES)
    rows = db.fetch_all(sql, params)
    return [dict(row) for row in (rows or []) if isinstance(row, dict)]


def _clue_from_base(base: Dict[str, Any]) -> Dict[str, Any]:
    """契约 §D 的 clue 子对象（字段取自 clues.clue_item，口径与列表/详情一致）。"""
    return {
        "clue_id": base.get("clue_id"),
        "level": base.get("level"),
        "risk_dir": base.get("risk_dir"),
        "risk_label": base.get("risk_label"),
        "room": base.get("room"),
        "inmate_id": base.get("inmate_id"),
        "inmate_name": base.get("inmate_name"),
        "ts": base.get("ts"),
        "grade_status": base.get("grade_status"),
        "demo": base.get("demo"),
        "audio_available": base.get("audio_available"),
    }



def build_related(db: Any, clue_id: str) -> Dict[str, Any]:
    """GET /api/clues/{clue_id}/related 的完整响应；线索不存在 404 E_NOT_FOUND。"""
    clue_id = str(clue_id)
    row = clues.get_clue_row(db, clue_id)
    if row is None:
        raise PortalError("E_NOT_FOUND", "线索不存在", 404)

    event_ids = load_clue_event_ids(db, clue_id)
    evidence_rows = load_evidence(db, clue_id)
    trigger_events = load_events_by_ids(db, event_ids)

    clip_refs: List[str] = []
    for item in evidence_rows:
        ref = common.clean_text(item.get("audio_seg"))
        if ref and ref not in clip_refs:
            clip_refs.append(ref)
    evidence_events = load_events_by_clips(db, clip_refs)

    node_ids: List[str] = []
    clue_node = common.clean_text(row.get("node_id"))
    if clue_node:
        node_ids.append(clue_node)
    for event in list(trigger_events) + list(evidence_events):
        node = common.clean_text(event.get("node_id"))
        if node and node not in node_ids:
            node_ids.append(node)
    clue_ts = common.int_or_none(row.get("ts"))
    candidates = load_candidate_messages(db, clue_id, node_ids, clue_ts)

    base = clues.clue_item(row)
    audio_available = bool(base.get("audio_available"))
    audio_url = AUDIO_URL_TEMPLATE % clue_id
    messages = build_message_items(
        row,
        candidates,
        events_to_pairs(trigger_events),
        events_to_pairs(evidence_events),
        extract_quotes(evidence_rows),
        clue_id,
        audio_url,
        audio_available,
    )
    return {
        "clue": _clue_from_base(base),
        "factors": build_factors(evidence_rows, row),
        "messages": messages,
        "context_refs": parse_context_refs(row.get("context_refs")),
        # F-002：统一解释对象原样透传（旧线索/老库无 explain 时为 None）
        "explain": clues.parse_explain(row.get("explain")),
        # P1-1：合并卡原始消息（按 explain.context.merged_from 查 public.message）
        "merged_messages": clues.load_merged_messages(db, row.get("explain")),
        "audio_url": audio_url,
    }


@router.get("/{clue_id}/related")
def clue_related(clue_id: str, request: Request) -> dict:
    """线索相关消息 + 解释因子（大屏免登录，与 GET /api/clues、GET /api/clues/{id} 一致）。"""
    return build_related(common.get_db(request), clue_id)
