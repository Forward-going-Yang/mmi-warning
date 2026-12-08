"""判级 v3 上下文判级：纯函数打分/封顶/决策 + 上下文 prompt 构造。

本模块只做「可单测的纯逻辑」，不碰 DB / LLM / 线程：
- 因子 → 证据分 → 等级（L1/L2/L3/不出线索）；
- 封顶规则（转述/影视/玩笑/测试、语义不确定、LLM 不可用）；
- 上下文窗口（前 N 句 / 后 N 句）的整理与前后的引用（context_refs）；
- 慢路径语义审查的提示词（由 app/pipeline.py 调用现有 LLM 客户端）。

设计见 docs/grading-model.md v3（§2 七因子、§3 打分阈值、§3.1 封顶、§4 决策表）。
时间/季节只是语境因子，不参与打分（见 §6）；本模块刻意不接收时间因子，
即使调用方传入 time_context/night 等键也只记录在 trace 里，不改变分数与等级。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# 等级沿用旧代码口径：1=L1（红卡/推送）、2=L2（黄卡/待复核）、3=L3（灰卡/留档）
LEVEL_L1 = 1
LEVEL_L2 = 2
LEVEL_L3 = 3

# 语义结论（LLM 输出，见 §1/§4）
SEMANTIC_REAL_RISK = "real_risk"        # 第一人称实时风险
SEMANTIC_UNCERTAIN = "uncertain"        # 不确定
SEMANTIC_REPORTED = "reported"          # 转述他人
SEMANTIC_FICTION = "fiction"            # 影视/小说/歌词
SEMANTIC_JOKE = "joke"                  # 玩笑
SEMANTIC_TEST = "test"                  # 测试/演练
SEMANTIC_UNAVAILABLE = "unavailable"    # LLM 不可用/超时（内部结论）

SEMANTIC_LABELS: Dict[str, str] = {
    SEMANTIC_REAL_RISK: "实时风险",
    SEMANTIC_UNCERTAIN: "不确定",
    SEMANTIC_REPORTED: "转述",
    SEMANTIC_FICTION: "影视",
    SEMANTIC_JOKE: "玩笑",
    SEMANTIC_TEST: "测试",
    SEMANTIC_UNAVAILABLE: "语义不可用",
}

# 语义“非实时风险”的集合：封顶 L3，且无声学强事件时不出线索（§3.1）
NON_REAL_SEMANTICS = (
    SEMANTIC_REPORTED,
    SEMANTIC_FICTION,
    SEMANTIC_JOKE,
    SEMANTIC_TEST,
)

# 语义别名：兼容 LLM 用中文/旧字段作答
_SEMANTIC_ALIASES: Dict[str, str] = {
    "real_risk": SEMANTIC_REAL_RISK,
    "real": SEMANTIC_REAL_RISK,
    "live": SEMANTIC_REAL_RISK,
    "risk": SEMANTIC_REAL_RISK,
    "实时风险": SEMANTIC_REAL_RISK,
    "现场风险": SEMANTIC_REAL_RISK,
    "现行风险": SEMANTIC_REAL_RISK,
    "uncertain": SEMANTIC_UNCERTAIN,
    "unknown": SEMANTIC_UNCERTAIN,
    "unsure": SEMANTIC_UNCERTAIN,
    "不确定": SEMANTIC_UNCERTAIN,
    "不明": SEMANTIC_UNCERTAIN,
    "reported": SEMANTIC_REPORTED,
    "report": SEMANTIC_REPORTED,
    "quote": SEMANTIC_REPORTED,
    "转述": SEMANTIC_REPORTED,
    "引用": SEMANTIC_REPORTED,
    "fiction": SEMANTIC_FICTION,
    "film": SEMANTIC_FICTION,
    "movie": SEMANTIC_FICTION,
    "tv": SEMANTIC_FICTION,
    "lyric": SEMANTIC_FICTION,
    "影视": SEMANTIC_FICTION,
    "电影": SEMANTIC_FICTION,
    "歌词": SEMANTIC_FICTION,
    "joke": SEMANTIC_JOKE,
    "joking": SEMANTIC_JOKE,
    "玩笑": SEMANTIC_JOKE,
    "开玩笑": SEMANTIC_JOKE,
    "test": SEMANTIC_TEST,
    "testing": SEMANTIC_TEST,
    "测试": SEMANTIC_TEST,
    "演练": SEMANTIC_TEST,
    "unavailable": SEMANTIC_UNAVAILABLE,
    "unavailable_llm": SEMANTIC_UNAVAILABLE,
    "不可用": SEMANTIC_UNAVAILABLE,
}

# 因子权重（§2）：语义是唯一授权因子，其余是证据
WEIGHTS: Dict[str, int] = {
    "semantic_real_risk": 40,
    "semantic_uncertain": 15,
    "hard_signal": 25,
    "acoustic": 20,
    "sustained_emotion": 10,
    "soft_word": 5,
    "slang": 5,
}

# 阈值（§3）
LEVEL_THRESHOLDS: Dict[str, int] = {"l1": 65, "l2": 45, "l3": 20}

CAP_CAPS = "封顶"

# LLM 输出 schema（给 app.adapters.llm.LLMClient.chat_json 的提示用）
CONTEXT_SCHEMA_HINT = (
    '{"semantic":"real_risk|reported|fiction|joke|test|uncertain",'
    '"risk_dir":"suicide|self_harm|assault|none",'
    '"level_hint":"L1|L2|L3",'
    '"reason":"不超过80字，说明为什么是这个语义结论"}'
)

_VALID_SEMANTICS = set(SEMANTIC_LABELS)


def normalize_semantic(value: Any) -> str:
    """把 LLM 返回的语义结论归一化为固定枚举；无法识别按 uncertain 处理。"""
    text = str(value or "").strip().lower()
    if not text:
        return SEMANTIC_UNCERTAIN
    if text in _VALID_SEMANTICS:
        return text
    return _SEMANTIC_ALIASES.get(text, SEMANTIC_UNCERTAIN)


def semantic_label(value: Any) -> str:
    """语义结论的中文标签（用于主席说明/证据）。"""
    return SEMANTIC_LABELS.get(normalize_semantic(value), "不确定")


def match_hard_signals(text: str, signals: Optional[Sequence[str]]) -> List[str]:
    """硬信号快通道：按词表做子串匹配，返回命中的词（去重、保持词表顺序）。

    只做字面匹配，不做语境门控：v3 要求“立即 L1 待复核”，由慢路径上下文复核
    再决定是否降级/关闭（见 docs/grading-model.md §3.1 / §4）。
    """
    source = str(text or "")
    if not source:
        return []
    hits: List[str] = []
    for item in signals or []:
        term = str(item or "").strip()
        if term and term in source and term not in hits:
            hits.append(term)
    return hits


def risk_dir_for_hard_terms(terms: Optional[Sequence[str]]) -> str:
    """按命中词推断风险方向；无法归类返回 none（兼容旧 grading.DANGER_PATTERNS）。"""
    words = [str(item or "") for item in (terms or []) if str(item or "").strip()]
    if not words:
        return "none"
    try:  # 延迟导入，避免本模块被纯函数单测时拉起整条 grading 依赖
        from app import grading
    except Exception:  # pragma: no cover - grading 正常可用
        return "none"
    patterns = getattr(grading, "DANGER_PATTERNS", {}) or {}
    assault_danger = ("打人了", "杀人了", "出人命")
    for category in ("suicide", "self_harm", "assault"):
        for word in patterns.get(category) or ():
            if any(term in word or word in term for term in words):
                return category
    for word in patterns.get("danger") or ():
        if any(term in word or word in term for term in words):
            return "assault" if any(term in assault_danger for term in words) else "none"
    return "none"


def sustained_emotion_hit(
    hit_ts_list: Optional[Iterable[Any]],
    current_ts: int,
    window_ms: int,
    min_hits: int = 2,
) -> bool:
    """持续情绪：窗口内（含当前句）出现 >= min_hits 次声学偏离才算命中。

    单句只打标签不计分（§2 情绪因子约束）；这里用“窗口内 >=2 次”近似
    “连续 >=2 句”，简单实现、可解释（真正的连续判定需要逐句对齐语义）。
    """
    try:
        now = int(current_ts)
        left = now - max(0, int(window_ms))
    except (TypeError, ValueError):
        return False
    count = 0
    for raw in hit_ts_list or []:
        try:
            ts = int(raw)
        except (TypeError, ValueError):
            continue
        if left <= ts <= now:
            count += 1
    return count >= max(1, int(min_hits))


def _semantic_score(semantic: str) -> int:
    if semantic == SEMANTIC_REAL_RISK:
        return WEIGHTS["semantic_real_risk"]
    if semantic in NON_REAL_SEMANTICS:
        return 0
    # uncertain / unavailable：与 §3“不确定 15”同口径
    return WEIGHTS["semantic_uncertain"]


def score_and_level(factors: Dict[str, Any]) -> Tuple[Optional[int], int, List[str], Dict[str, Any]]:
    """按 v3 决策表计算证据分与等级。

    factors 支持的键（缺省 False）：
      semantic: str（LLM 语义结论，默认 uncertain）
      hard_signal: bool        硬信号词命中（+25）
      acoustic: bool           声学事件命中（+20）
      acoustic_strong: bool    强声学事件（尖叫/玻璃破碎），只用于封顶判断
      sustained_emotion: bool  持续情绪偏离 >=2 次（+10）
      soft_word: bool          软风险词/关键词命中（+5）
      slang: bool              黑话命中（+5）
      llm_available: bool      LLM 是否可用（False 等价 unavailable，最高 L3）
    其它键（如 time_context/night/hour）只记录进 trace，不改变分数与等级。

    返回 (level, score, caps, trace)：
      level 为 1/2/3；None 表示不出线索（<20 或封顶规则要求只打标签）。
    """
    raw = dict(factors or {})
    llm_available = bool(raw.get("llm_available", True))
    semantic = normalize_semantic(raw.get("semantic"))
    if not llm_available:
        semantic = SEMANTIC_UNAVAILABLE
    hard_signal = bool(raw.get("hard_signal"))
    acoustic = bool(raw.get("acoustic"))
    acoustic_strong = bool(raw.get("acoustic_strong"))
    sustained = bool(raw.get("sustained_emotion"))
    soft_word = bool(raw.get("soft_word"))
    slang = bool(raw.get("slang"))

    applied: List[Dict[str, Any]] = []
    score = _semantic_score(semantic)
    if score:
        applied.append(
            {"factor": "semantic", "label": "语义=%s" % semantic_label(semantic), "weight": score}
        )
    for key, hit, label in (
        ("hard_signal", hard_signal, "硬信号"),
        ("acoustic", acoustic, "声学事件"),
        ("sustained_emotion", sustained, "持续情绪"),
        ("soft_word", soft_word, "软风险词"),
        ("slang", slang, "黑话"),
    ):
        if not hit:
            continue
        score += WEIGHTS[key]
        applied.append({"factor": key, "label": label, "weight": WEIGHTS[key]})

    caps: List[str] = []
    level: Optional[int] = None
    if score >= LEVEL_THRESHOLDS["l3"]:
        level = LEVEL_L3
    if semantic == SEMANTIC_REAL_RISK and level is not None:
        if score >= LEVEL_THRESHOLDS["l1"] and (hard_signal or acoustic):
            level = LEVEL_L1
        elif LEVEL_THRESHOLDS["l2"] <= score < LEVEL_THRESHOLDS["l1"]:
            level = LEVEL_L2
        elif score >= LEVEL_THRESHOLDS["l1"]:
            # 达到 65 但缺少“硬信号或声学”佐证：不授权 L1，按 L2 复核
            level = LEVEL_L2
            caps.append("达到 L1 分数但缺少硬信号/声学佐证：按 L2 复核")

    # ---- 封顶规则（§3.1 / §4）----
    if semantic in NON_REAL_SEMANTICS:
        caps.append("语义=%s：最高 L3" % semantic_label(semantic))
        if not acoustic_strong:
            caps.append("语义非实时风险且无声学强事件：不出线索，只留实时消息")
            level = None
        elif level is not None:
            level = LEVEL_L3
    elif semantic in (SEMANTIC_UNCERTAIN, SEMANTIC_UNAVAILABLE):
        caps.append("语义=%s：最高 L3" % semantic_label(semantic))
        if level is not None:
            level = LEVEL_L3
        if semantic == SEMANTIC_UNCERTAIN and not (hard_signal or acoustic):
            # §4：不确定 + 只有持续情绪 → 只打标签，不进三级判断
            caps.append("语义不确定且无硬信号/声学：只打标签，不出线索")
            level = None

    trace: Dict[str, Any] = {
        "semantic": semantic,
        "semantic_label": semantic_label(semantic),
        "score": int(score),
        "level": level,
        "caps": list(caps),
        "applied": applied,
        "factors": {
            "hard_signal": hard_signal,
            "acoustic": acoustic,
            "acoustic_strong": acoustic_strong,
            "sustained_emotion": sustained,
            "soft_word": soft_word,
            "slang": slang,
            "llm_available": llm_available,
        },
        # 时间/季节只作语境（§6）：记录了但不参与打分，便于证据/明细展示
        "context": {
            key: raw.get(key)
            for key in ("time_context", "night", "hour", "event_time", "room")
            if key in raw
        },
    }
    return level, int(score), caps, trace


def decide(semantic: Any, factors: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """便捷入口：给定语义结论 + 证据因子，返回完整决策（便于单测/离线回放）。

    返回 {"semantic","level","score","caps","trace","summary"}。
    """
    data = dict(factors or {})
    data["semantic"] = semantic
    level, score, caps, trace = score_and_level(data)
    return {
        "semantic": trace["semantic"],
        "level": level,
        "score": score,
        "caps": caps,
        "trace": trace,
        "summary": summarize(level, score, caps, trace),
    }


def summarize(
    level: Optional[int],
    score: int,
    caps: Optional[Sequence[str]],
    trace: Optional[Dict[str, Any]],
    prefix: str = "",
) -> str:
    """把决策结果写成值班员能看懂的主席说明（不出现“演示/窗口”等内部口径）。"""
    info = trace or {}
    if level is None:
        suffix = "；".join(caps or [])
        return "%s上下文判级：证据分 %d/100，未达出线索门槛%s。" % (
            prefix,
            int(score),
            ("（%s）" % suffix) if suffix else "（低于 L3 门槛 20）",
        )
    tier = {LEVEL_L1: "一级", LEVEL_L2: "二级", LEVEL_L3: "三级"}.get(int(level), "三级")
    detail = " + ".join(
        "%s%d" % (str(item.get("label") or item.get("factor") or ""), int(item.get("weight") or 0))
        for item in (info.get("applied") or [])
    )
    text = "%s上下文判级：语义=%s，证据分 %d/100（%s），按%s线索留档，待复核。" % (
        prefix,
        semantic_label(info.get("semantic")),
        int(score),
        detail or "无加权证据",
        tier,
    )
    if caps:
        text += "封顶规则：%s。" % "；".join(caps)
    return text


# ---------- 上下文窗口（前 N 句 / 后 N 句） ----------


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_context_rows(rows: Optional[Iterable[Any]]) -> List[Dict[str, Any]]:
    """把 DB 返回的转写行统一成 [{"ts": int|None, "text": str}]。

    兼容三种形态（父代理的 db.list_transcript_texts_since 目前返回 list[str]，
    后续可能升级为 [(ts,text)] 或 dict 列表）：
      - str：只有文本，ts=None；
      - dict：text/transcript/content + ts/start_ms；
      - tuple/list：(ts, text) 或 (text, ts)（按哪一个是数字判断）。
    """
    result: List[Dict[str, Any]] = []
    for item in rows or []:
        ts: Optional[int] = None
        text = ""
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            text = str(
                item.get("text")
                or item.get("transcript")
                or item.get("content")
                or ""
            )
            ts = _as_int(item.get("ts", item.get("start_ms")))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            first, second = item[0], item[1]
            first_num, second_num = _as_int(first), _as_int(second)
            if first_num is not None and second_num is None:
                ts, text = first_num, str(second or "")
            elif second_num is not None and first_num is None:
                text, ts = str(first or ""), second_num
            else:
                ts, text = first_num, str(second or "")
        else:
            continue
        text = str(text or "").strip()
        if not text:
            continue
        result.append({"ts": ts, "text": text})
    return result


def order_context_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把上下文行排成时间正序（旧 → 新）。

    全部行都带 ts 时按 ts 排序；缺 ts 时按 DB 约定“新的在前”倒序还原。
    """
    if not entries:
        return []
    if all(item.get("ts") is not None for item in entries):
        return sorted(entries, key=lambda item: int(item["ts"]))
    return list(reversed(entries))


def select_context(
    rows: Optional[Iterable[Any]],
    current_ts: Optional[int],
    current_text: str,
    prev_n: int = 2,
    next_n: int = 2,
) -> Dict[str, Any]:
    """从窗口转写里切出“前 prev_n 句 + 当前句 + 后 next_n 句”。

    - rows：DB 查询结果，约定新的在前（list_transcript_texts_since 的 SQL 是 DESC）；
    - 先按 ts 精确定位当前句；ts 缺失/重复时按文本精确定位；都找不到时取窗口内最新一句；
    - 返回 {"entries","index","prev","current","next"}。
    """
    return select_context_ordered(
        order_context_entries(normalize_context_rows(rows)),
        current_ts,
        current_text,
        prev_n,
        next_n,
    )


def select_context_ordered(
    entries: List[Dict[str, Any]],
    current_ts: Optional[int],
    current_text: str,
    prev_n: int = 2,
    next_n: int = 2,
) -> Dict[str, Any]:
    """在“已按时间正序排好”的 entries 上切出前 N 句 / 当前句 / 后 N 句（不重排）。"""
    target_text = str(current_text or "").strip()
    if not entries:
        current = {"ts": _as_int(current_ts), "text": target_text} if target_text else None
        return {"entries": [], "index": -1, "prev": [], "current": current, "next": []}

    index: Optional[int] = None
    if current_ts is not None:
        try:
            want = int(current_ts)
        except (TypeError, ValueError):
            want = None
        if want is not None:
            matches = [i for i, item in enumerate(entries) if item.get("ts") == want]
            if matches:
                index = matches[-1]
    if index is None and target_text:
        matches = [i for i, item in enumerate(entries) if item.get("text") == target_text]
        if matches:
            index = matches[-1]
    if index is None:
        index = len(entries) - 1

    current = entries[index]
    return {
        "entries": entries,
        "index": index,
        "prev": entries[max(0, index - max(0, int(prev_n))) : index],
        "current": current,
        "next": entries[index + 1 : index + 1 + max(0, int(next_n))],
    }


def build_context_refs(selected: Optional[Dict[str, Any]], text_limit: int = 300) -> List[Dict[str, Any]]:
    """把 select_context 的结果转成落库用的 context_refs（前后句文本 + ts）。"""
    if not selected:
        return []
    refs: List[Dict[str, Any]] = []
    for role, items in (
        ("prev", selected.get("prev") or []),
        ("current", [selected["current"]] if selected.get("current") else []),
        ("next", selected.get("next") or []),
    ):
        for item in items:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            refs.append(
                {
                    "role": role,
                    "ts": item.get("ts"),
                    "text": text[:text_limit],
                }
            )
    return refs


# ---------- 慢路径语义审查提示词 ----------


def _fmt_ts(ts: Any) -> str:
    moment = _as_int(ts)
    if moment is None:
        return "时间未知"
    try:
        return datetime.fromtimestamp(moment / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return "时间未知"


def build_context_review_prompt(
    payload: Dict[str, Any],
    persona: str = "",
    examples: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    """构造慢路径“带上下文”的语义审查提示词。

    复用 pipeline 的 reviewer persona / fewshot 结构（由调用方传入），
    但要求模型输出 v3 的语义枚举，而不是三员投票的 support/oppose/abstain。
    """
    data = dict(payload or {})
    prev_items = data.get("context_prev") or []
    next_items = data.get("context_next") or []
    prev_lines = "\n".join(
        "  前句[%s] %s" % (_fmt_ts(item.get("ts")), str(item.get("text") or "")[:200])
        for item in prev_items
    ) or "  （无）"
    next_lines = "\n".join(
        "  后句[%s] %s" % (_fmt_ts(item.get("ts")), str(item.get("text") or "")[:200])
        for item in next_items
    ) or "  （无，可能还没说到）"
    evidence = {
        "event_time": data.get("event_time") or _fmt_ts(data.get("ts")),
        "room": data.get("room") or "",
        "hard_signal_terms": list(data.get("hard_terms") or []),
        "keyword_hits": list(data.get("keyword_hits") or [])[:6],
        "acoustic_events": list(data.get("acoustic_events") or [])[:5],
        "baseline": data.get("baseline"),
        "slang": list(data.get("slang") or [])[:5],
    }
    example_text = ""
    for ex in examples or []:
        try:
            example_text += "示例：%s\n输出：%s\n" % (
                ex.get("evidence", ""),
                json.dumps(ex.get("output", {}), ensure_ascii=False),
            )
        except Exception:  # pragma: no cover - fewshot 结构固定
            continue
    persona_text = persona or (
        "语义审核员。只依据转写原文与上下文判断：先区分「第一人称现行表达」与"
        "「转述/引用/假设/玩笑/歌词/影视/新闻/测试」，再看是否出现自杀/自伤/伤人的"
        "意图、计划、方式、时间或求救。否定句（我不会去死）不算风险。"
    )
    return (
        "【角色】%s\n"
        "【任务】这是监所采集的一段转写，已附上同一会话的前后几句。"
        "请结合上下文判断「目标句」此刻表达的是什么语义，只做语境判定，不做最终等级结论。\n"
        "【语义口径（必须六选一）】\n"
        "- real_risk：第一人称/现场正在发生的风险（正在被打、正在呼救、明确自杀/自伤/伤人意图或计划）；\n"
        "- reported：转述他人的旧事或别人的话（他说/听说/上次/我哥…），不是现场风险；\n"
        "- fiction：影视、小说、歌词、广播、新闻等非现场内容；\n"
        "- joke：玩笑、夸张口语（笑死/饿死了）；\n"
        "- test：测试、演练、对设备说话；\n"
        "- uncertain：信息不足、转写乱码、语境矛盾。\n"
        "【判定要点】\n"
        "1. 必须结合前后句：目标句单独看像风险、但上文在聊电影/别人旧事时，应判 fiction/reported；\n"
        "2. 时间只作语境：事件时间用于判断「此刻这句话/这个词」是否成立（如夜间黑话），"
        "但不要因为时间本身把语义升级；\n"
        "3. 只有明确第一人称现行表达才给 real_risk，宁可 uncertain 不要臆测；\n"
        "4. 否定句、假设句（如果/要是）、引用标记（他说/听说/报道）按实际语义判定。\n"
        "【示例】\n"
        "1) 前句「昨天看那个电影，他拿着刀把人打死了」目标句「对，就这么拍的」→ "
        "{\"semantic\":\"fiction\",\"risk_dir\":\"none\",\"level_hint\":\"L3\",\"reason\":\"在聊电影剧情\"}\n"
        "2) 前句「你再说一句试试」目标句「再过来我捅死你」→ "
        "{\"semantic\":\"real_risk\",\"risk_dir\":\"assault\",\"level_hint\":\"L1\",\"reason\":\"第一人称现行暴力威胁\"}\n"
        "3) 目标句「我哥上次说他想跳楼」→ "
        "{\"semantic\":\"reported\",\"risk_dir\":\"suicide\",\"level_hint\":\"L3\",\"reason\":\"转述他人旧事\"}\n"
        "【事件时间】%s\n"
        "【本次目标句】\n  %s\n"
        "【上文（前 %d 句，按时间从旧到新）】\n%s\n"
        "【下文（后 %d 句，finalize 时已到达的转写）】\n%s\n"
        "【其他证据】%s\n"
        "%s"
        "请只输出 JSON：%s\n"
        % (
            persona_text,
            evidence["event_time"],
            str(data.get("transcript") or "")[:300],
            len(prev_items),
            prev_lines,
            len(next_items),
            next_lines,
            json.dumps(evidence, ensure_ascii=False, separators=(",", ":")),
            example_text,
            CONTEXT_SCHEMA_HINT,
        )
    )
