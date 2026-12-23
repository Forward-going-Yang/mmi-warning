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
import re
import threading
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import yaml

from app import acoustic_channel, grading, threat_lexicon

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
    # 不确定不再加证据分：它不是风险证据，等级由声学/硬信号等决定
    "semantic_uncertain": 0,
    "hard_signal": 25,
    "acoustic": 20,
    "sustained_emotion": 5,  # 2026-12-08 降权：避免情绪偏离把线索顶到 L2
    "soft_word": 5,
    # 黑话不参与打分：只做展示注释（2026-12-07 按产品要求解耦）
    "slang": 0,
}

# 阈值（§3）
LEVEL_THRESHOLDS: Dict[str, int] = {"l1": 65, "l2": 55, "l3": 20}

# ---------------------------------------------------------------------------
# 打分档位（2026-12-10）
# - hand：当前线上手拍参数（默认，行为与之前完全一致）
# - calibrated-v1：在 SOS-1K 999 条心理师标注上拟合、250 条独立测试验证的参数
#   测试结果：L1 召回 33.6% -> 53.1%，过度升级保持 16.2%
#   注意：该档位把“方式/计划”词作为可授权 L1 的强证据，默认不启用，先 shadow 观察。
# ---------------------------------------------------------------------------
PROFILE_HAND = "hand"
PROFILE_CALIBRATED = "calibrated-v1"

#: 方式/计划证据词（仅 calibrated 档位参与打分；命中否定/引用语境不算）
PLAN_PATTERNS = (
    "上吊", "烧炭", "遗书", "约死", "割腕", "跳楼", "跳桥",
    "安眠药", "刀片", "服药", "绳子", "遗言", "后事",
)

PROFILE_WEIGHTS: Dict[str, Dict[str, int]] = {
    PROFILE_HAND: dict(WEIGHTS),
    PROFILE_CALIBRATED: {
        **WEIGHTS,
        "semantic_real_risk": 30,
        "soft_word": 10,
        "plan": 10,
    },
}

PROFILE_THRESHOLDS: Dict[str, Dict[str, int]] = {
    PROFILE_HAND: dict(LEVEL_THRESHOLDS),
    PROFILE_CALIBRATED: {"l1": 50, "l2": 45, "l3": 10},
}


def plan_evidence(text: Any) -> bool:
    """目标句是否含明确的“方式/计划”证据（排除引用/否定/假设语境）。"""
    value = str(text or "").strip()
    if not value:
        return False
    if any(marker in value for marker in TARGET_EXCLUDE_MARKERS):
        return False
    if any(marker in value for marker in TARGET_NEGATION_MARKERS):
        return False
    return any(word in value for word in PLAN_PATTERNS)


def normalize_plan(value: Any) -> bool:
    """模型 plan 标记 -> bool；缺失/无法识别一律 False（不伪造预谋）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    return text in ("true", "yes", "1", "是", "有", "计划", "预谋", "planned")

CAP_CAPS = "封顶"

# LLM 输出 schema（给 app.adapters.llm.LLMClient.chat_json 的提示用）
CONTEXT_SCHEMA_HINT = (
    '{"in_scope":"in_scope|exception|excluded|unknown",'
    '"scene_kind":"cell|family_call|lawyer|staff|media|news|chat|other|unknown",'
    '"scene_reason":"一句话说明场景判断",'
    '"scene_confidence":0.0,'
    '"semantic":"real_risk|reported|fiction|joke|test|uncertain",'
    '"risk_dir":"suicide|self_harm|assault|danger|escape|contraband|collusion|none",'
    '"level_hint":"L1|L2|L3",'
    '"plan":true,'
    '"confidence":0.0,'
    '"evidence_quote":"必须逐字引用目标句/上下文中的原文片段（<=30字），引不出就留空",'
    '"reason":"不超过30字，只能引用原文事实，不得编造"}'
)

#: 场景三态 + unknown 回退（P1 场景门控）。
SCENE_STATES: Tuple[str, ...] = ("in_scope", "exception", "excluded", "unknown")
SCENE_KINDS: Tuple[str, ...] = (
    "cell", "family_call", "lawyer", "staff", "media", "news", "chat", "other", "unknown",
)

_SCENE_STATE_ALIASES: Dict[str, str] = {
    "in_scope": "in_scope",
    "inscope": "in_scope",
    "监所": "in_scope",
    "监室": "in_scope",
    "场景内": "in_scope",
    "exception": "exception",
    "例外": "exception",
    "可判": "exception",
    "家属通话": "exception",
    "律师": "exception",
    "工作人员": "exception",
    "excluded": "excluded",
    "排除": "excluded",
    "场景外": "excluded",
    "影视": "excluded",
    "新闻": "excluded",
    "unknown": "unknown",
    "不确定": "unknown",
    "未知": "unknown",
}

_SCENE_KIND_ALIASES: Dict[str, str] = {
    "cell": "cell", "监室": "cell",
    "family_call": "family_call", "familycall": "family_call", "家属通话": "family_call", "家属": "family_call",
    "lawyer": "lawyer", "律师": "lawyer",
    "staff": "staff", "工作人员": "staff",
    "media": "media", "影视": "media", "电视": "media",
    "news": "news", "新闻": "news",
    "chat": "chat", "闲聊": "chat",
    "other": "other", "其他": "other",
    "unknown": "unknown", "未知": "unknown",
}


def normalize_scene_state(value: Any) -> str:
    text = str(value or "").strip().lower()
    return _SCENE_STATE_ALIASES.get(text, "unknown")


def normalize_scene_kind(value: Any) -> str:
    text = str(value or "").strip().lower()
    return _SCENE_KIND_ALIASES.get(text, "unknown")


def build_scene(
    state: Any = None,
    kind: Any = None,
    reason: Any = "",
    confidence: Any = None,
) -> Dict[str, Any]:
    """场景块统一结构：{state,kind,reason,confidence}；缺失/非法回退 unknown。"""
    try:
        conf = None if confidence is None or confidence == "" else float(confidence)
    except (TypeError, ValueError):
        conf = None
    if conf is not None and conf > 1.0 and conf <= 100.0:
        conf = conf / 100.0
    if conf is not None:
        conf = max(0.0, min(1.0, round(conf, 4)))
    return {
        "state": normalize_scene_state(state),
        "kind": normalize_scene_kind(kind),
        "reason": str(reason or "")[:200],
        "confidence": conf,
    }


#: 场景线索词（内容辅助，不单独定罪；P1 §5.5 第 1 层）。
_SCENE_HINT_RULES: Tuple[Tuple[Tuple[str, ...], str, str, str, float], ...] = (
    (("监室", "同监", "仓里", "监号", "提审", "放风", "劳动", "做工", "床铺"), "in_scope", "cell", "文本含监室/管理线索", 0.6),
    (
        ("新闻", "报道", "广播"),
        "excluded", "news", "文本含新闻/广播线索", 0.75,
    ),
    (
        ("电影", "电视剧", "那部剧", "这部剧", "剧里", "剧情", "台词", "书籍", "小说", "歌词", "朗读", "短视频", "节目里", "视频里", "拍的", "演的"),
        "excluded", "media", "文本含影视/朗读线索", 0.75,
    ),
    (("律师", "辩护", "会见"), "exception", "lawyer", "文本含律师/会见线索", 0.7),
    (
        ("老婆", "老公", "媳妇", "丈夫", "儿子", "女儿", "孩子", "爸妈", "父母", "家属", "家人", "哥哥", "姐姐", "弟弟", "妹妹", "亲情电话", "打电话"),
        "exception", "family_call", "文本含家属/电话线索", 0.7,
    ),
    (("干警", "民警", "管教", "警官", "所长", "工作人员", "干部"), "exception", "staff", "文本含工作人员线索", 0.7),
)


def scene_hint_from_text(text: Any) -> Dict[str, Any]:
    """按内容线索给出场景提示（仅辅助模型，不单独定罪）。"""
    source = str(text or "")
    for markers, state, kind, reason, confidence in _SCENE_HINT_RULES:
        if any(marker in source for marker in markers):
            return build_scene(state, kind, reason, confidence)
    return build_scene()


def scene_hint_from_node(node_id: Any, room: Any = None) -> Dict[str, Any]:
    """设备/会话元数据（节点标识、监室）辅助场景判断；无元数据返回 unknown。"""
    source = (str(node_id or "") + " " + str(room or "")).lower()
    if "cell" in source or "监室" in source:
        return build_scene("in_scope", "cell", "设备节点/监室元数据", 0.6)
    return build_scene()


#: 后置场景覆盖词：现场危险/武器/暴力（第三人称现场目击不算引用护栏）。
_SCENE_WEAPON_MARKERS = (
    "拿刀", "持刀", "刀", "武器", "棍", "砖头", "玻璃", "绳子", "铁器",
)
_SCENE_VIOLENCE_MARKERS = (
    "打起来", "打起来了", "要打了", "动手了", "过来了", "冲过来", "追过来",
    "流血", "受伤", "砍人", "捅人", "杀人", "打我", "被打",
)
_SCENE_ONGOING_MARKERS = (
    "正在", "现在", "马上", "立刻", "突然", "过来了", "冲过来", "追过来",
    "打起来", "打起来了", "要打了", "快", "当场",
)


def scene_override_from_text(
    text: Any,
    *,
    node_id: Any = "",
    room: Any = None,
) -> Optional[Dict[str, Any]]:
    """模型判 excluded 时的后置强制覆盖（现场危险/第一人称威胁/硬信号）。

    返回覆盖后的 scene（in_scope 或 exception）；无覆盖返回 None。
    家庭/律师/工作人员线索优先判 exception。
    """
    source = str(text or "")
    if not source:
        return None
    hint = scene_hint_from_text(source)
    if hint.get("state") == "exception":
        return hint
    hard_hit = any(
        str(term) and str(term) in source for term in threat_lexicon.L1_FAST_SIGNALS
    )
    ongoing = any(marker in source for marker in _SCENE_ONGOING_MARKERS)
    weapon = any(marker in source for marker in _SCENE_WEAPON_MARKERS)
    violence = any(marker in source for marker in _SCENE_VIOLENCE_MARKERS)
    first_person = "我" in source and not any(
        marker in source for marker in ("他说", "她说", "听说", "据说")
    )
    first_person_threat = False
    if first_person:
        for hit in threat_lexicon.scan(source):
            if hit.category == "assault":
                first_person_threat = True
                break
        if not first_person_threat and any(
            verb in source for verb in ("杀", "捅", "砍", "弄死", "打死", "报复")
        ):
            first_person_threat = True
    if hard_hit or (ongoing and (weapon or violence)) or first_person_threat:
        return build_scene(
            "in_scope",
            "cell",
            "后置覆盖：现场危险/第一人称威胁，不继承 excluded",
            0.8,
        )
    return None


def onsite_danger_phrase(text: Any) -> str:
    """返回目标句中的现场危险短语（ongoing+武器/暴力）；无命中返回空串。"""
    source = str(text or "")
    if not source:
        return ""
    ongoing = any(marker in source for marker in _SCENE_ONGOING_MARKERS)
    if not ongoing:
        return ""
    for marker in _SCENE_WEAPON_MARKERS + _SCENE_VIOLENCE_MARKERS:
        if marker in source:
            return marker
    return ""


def onsite_danger_from_text(text: Any) -> bool:
    return bool(onsite_danger_phrase(text))


def scene_from_review(review: Any) -> Dict[str, Any]:
    """从模型 review / raw JSON 解析场景块（兼容嵌套 scene 对象）。"""
    if not isinstance(review, dict):
        return build_scene()
    nested = review.get("scene")
    if isinstance(nested, dict):
        return build_scene(
            nested.get("state") or nested.get("in_scope"),
            nested.get("kind") or nested.get("scene_kind"),
            nested.get("reason") or nested.get("scene_reason"),
            nested.get("confidence") if nested.get("confidence") is not None else nested.get("scene_confidence"),
        )
    return build_scene(
        review.get("in_scope") or review.get("state"),
        review.get("scene_kind") or review.get("kind"),
        review.get("scene_reason") or review.get("reason"),
        review.get("scene_confidence") if review.get("scene_confidence") is not None else review.get("confidence"),
    )

#: 语义兜底词表：real_risk 必须能在原文里找到危险词/第一人称意图，否则判 uncertain。
#: 目的：防止 LLM 把"讨论/讲解/评委/界面"等正常话联想成自杀/伤人。
RISK_LEXICON = (
    "自杀", "自伤", "不想活", "活不下去", "去死", "想死", "跳楼", "跳下去", "割腕",
    "上吊", "遗书", "活着没意思", "不想继续", "一了百了", "结束生命", "寻死",
    "救命", "别打", "打死", "捅", "砍", "杀", "流血", "打你", "弄死", "宰了",
    "刀", "枪", "持刀", "拿刀", "威胁", "报复", "同归于尽", "救我",
    "撞墙", "割自己", "划自己", "着火", "吐血", "救护车",
)

#: 否定语境：出现这些说法时，即使命中危险词也不判 real_risk（避免"我不想死"误报）
NEGATED_RISK = (
    "不想死", "不想自杀", "不会去死", "没想死", "不寻死", "不会自杀", "没有想死",
    # 2026-12-10 跨域压力测试补充：过去时/否定变体，避免「不是想死」被判 real_risk
    "不是想死", "没有想死", "没想过死", "想死的时候", "以前想死", "试图自杀",
    "自杀未遂", "曾经想死",
)

#: 假设语境（含"我会/可能/也许"等弱化标记）：如"如果哪天我不想活了，我会跟你说"
HYPOTHETICAL_MARKERS = ("如果", "要是", "假设", "假如")
HYPOTHETICAL_SOFTENERS = ("我会", "可能", "也许", "我会跟你说", "我会告诉你")


#: 引用/非现场标记：目标句含这些词时，优先采信 7B 的 reported/fiction 判定。
#: 词表唯一来源在 app/threat_lexicon.py（九类 guard 派生），本模块不再本地定义。
QUOTE_MARKERS = threat_lexicon.NONLIVE_MARKERS

#: 显式转述文本标记（“他说/跟我说/告诉我/转述/…”）。
#: 只在 quotation 护栏关闭时用于识别转述句，让错配的 reported_max_level 能真实生效；
#: prod / demo_fixed 的 quotation 护栏开启时不走这个补充判定。
REPORTED_TEXT_MARKERS = threat_lexicon.GUARD_QUOTE

def has_risk_words(text: str) -> bool:
    """文本是否含风险词（粗筛）：把「带危险词但没走快通道」的句子送慢通道复核。"""
    source = str(text or "")
    return any(word and word in source for word in RISK_LEXICON)


#: 语义换说法的“送审”模式：不判风险，只决定该不该交给 7B+4B 语义通道。
#: 覆盖“不想再撑/想彻底消失/不如算了/没有我更好”等无关键词、但值得核对的表达。
_SEMANTIC_RISK_PATTERNS = (
    re.compile(
        r"(?:我|自己).{0,12}(?:不想(?:再)?(?:活|继续|存在|撑|醒|拖累|成为拖累)|"
        r"不想(?:再)?(?:这么|这样)?(?:过|下去|活)|受够|撑不|活不|过不|"
        r"结束|离开|消失|解脱|放弃|没意思|没意义|没希望|没盼头|"
        r"没人在乎|没人关心|痛苦|难受|不想说|不想动|不想干|崩溃)"
    ),
    re.compile(r"(?:不如|干脆|还不如).{0,8}(?:死|消失|结束|算了|解脱)"),
    re.compile(
        r"(?:想|要|准备|打算|决定).{0,8}(?:消失|结束|解脱|离开这个世界|"
        r"了结|跳|割|上吊|烧炭|吞药|服毒|安眠药)"
    ),
    re.compile(r"(?:活着|活).{0,6}(?:没意思|没意义|太累|太痛苦|没盼头)"),
    re.compile(r"(?:没有我|没了我).{0,8}(?:更好|会好|轻松)"),
    re.compile(r"我.{0,8}(?:不想|不想再).{0,6}(?:活|继续|存在|醒|撑)"),
)


def semantic_risk_candidate(text: Any) -> bool:
    """是否值得送语义慢通道：只看第一人称风险/绝望/消失相关表达，不直接判 risk。"""
    source = str(text or "")
    if not source:
        return False
    return any(pattern.search(source) for pattern in _SEMANTIC_RISK_PATTERNS)


#: 现场危险事件的硬性线索（火灾/医疗/持刀）；引用/影视语境不升级。
HAZARD_PATTERNS = (
    "着火", "起火", "冒烟", "煤气罐", "吐血", "救护车", "急救", "持刀", "拿刀",
)

#: 判级 prompt 尾部最小输出契约（目标句/上下文 +「只输出 JSON」+ 最小 schema）。
#: 与 CONTEXT_SCHEMA_HINT 分开：尾部只保留核验四要素必需字段，保证 _fit_messages 裁剪后仍可见
#: （判级 P0 §1.4：prompt 长度防回归）。
CONTEXT_TAIL_SCHEMA_HINT = (
    '{"semantic":"real_risk|reported|fiction|test|uncertain",'
    '"risk_dir":"suicide|self_harm|assault|danger|escape|contraband|collusion|none",'
    '"evidence_quote":"<=30字","confidence":0.0,"plan":false}'
)

#: pipeline._context_semantic_review 生产 chat_json 的紧凑场景 schema（system 常驻）。
#: 场景字段放 system；四要素/方向字段由判级 prompt 尾部携带，避免 452 字 schema 挤占
#: LLMClient._fit_messages 预算导致目标句/上下文/「只输出 JSON」被裁掉（判级 P0 §1.4）。
#: scene_confidence 用 "0-1" 而非字面量 0.0：2026-12-18 真机实测，system 里出现 0.0 会让
#: Qwen2.5-7B 把 confidence 一律回 0.0（L1 由 15 条降为 7 条）；改成 "0-1" 后恢复 0.8/0.9。
CONTEXT_SCENE_SCHEMA_HINT = (
    '{"in_scope":"in_scope|exception|excluded|unknown",'
    '"scene_kind":"cell|family_call|lawyer|staff|media|news|chat|other|unknown",'
    '"scene_reason":"场景判断","scene_confidence":"0-1"}'
)

#: 4B 证据门（判级 P0 §1.1 c 方案）常量。
FOUR_B_QUOTE_LIMIT = 30
_FOUR_B_PLACEHOLDER_QUOTES = frozenset(
    ["", "无", "暂无", "未知", "none", "null", "n/a", "na", "-", "—", "未识别", "无引用", "无原文引用"]
)
#: 引用首尾可能出现的成对引号/尖括号（写成转义，避免源文件引号嵌套）。
_FOUR_B_QUOTE_CHARS = "\u0022\u0027\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f\u300a\u300b\u3008\u3009\u003c\u003e"

FOUR_B_GATE_LABELS: Dict[str, str] = {
    "not_real_risk": "4B 非 real_risk",
    "quote_empty": "4B real_risk 无 evidence_quote",
    "quote_not_in_text": "4B evidence_quote 非目标句/上下文原文",
    "risk_dir_invalid": "4B risk_dir 非法或 none",
    "primary_not_eligible": "7B 非 uncertain/real_risk（4B 不升级）",
}


def _gate_clean_quote(value: Any) -> str:
    """证据门引用归一：去首尾空白/成对引号、占位值视为空、最长 FOUR_B_QUOTE_LIMIT 字。"""
    text = str(value or "").strip()
    if not text:
        return ""
    while len(text) >= 2 and text[0] in _FOUR_B_QUOTE_CHARS and text[-1] in _FOUR_B_QUOTE_CHARS:
        text = text[1:-1].strip()
    if text.strip().lower() in _FOUR_B_PLACEHOLDER_QUOTES:
        return ""
    return text[:FOUR_B_QUOTE_LIMIT]


def four_b_evidence_gate(
    primary_semantic: Any,
    secondary: Any,
    target_text: Any,
    context_texts: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """4B 证据门（判级 P0 §1.1 c 方案，纯函数、容错脏输入）。

    4B real_risk 要改变等级/方向，必须同时满足：
    1) ``evidence_quote`` 非空（去引号/占位值后仍非空）；
    2) quote 逐字出现在目标句/上下文原文；
    3) ``risk_dir`` 为合法非 none 方向；
    4) 7B 为 uncertain（含 7B 不可用，按未给结论处理）或同为 real_risk。

    Returns:
        {passed, evidence_ok, semantic, risk_dir, risk_dir_valid, raw_risk_dir,
         evidence_quote, in_text, primary_semantic, reasons, reason_text}
        - evidence_ok：条件 1-3 满足（4B 自身证据合格）；
        - passed：条件 1-4 全满足（4B 可影响语义/方向/等级，7B 不确定时最高 L2）。
    """
    if isinstance(secondary, Mapping):
        review = secondary
    elif secondary not in (None, ""):
        review = {"semantic": secondary}
    else:
        review = {}
    semantic = (
        normalize_semantic(review.get("semantic"))
        if review.get("semantic") not in (None, "")
        else SEMANTIC_UNCERTAIN
    )
    raw_dir = str(
        review.get("risk_dir_raw", review.get("risk_dir")) or ""
    ).strip().lower()
    risk_dir = raw_dir if raw_dir in threat_lexicon.RISK_DIRS else "none"
    quote = _gate_clean_quote(
        review.get(
            "evidence_quote",
            review.get("quote_raw", review.get("quote", "")),
        )
    )
    haystack = "\n".join(
        [str(target_text or "")] + [str(item or "") for item in (context_texts or [])]
    )
    in_text = bool(quote) and quote in haystack
    primary = (
        normalize_semantic(primary_semantic)
        if primary_semantic not in (None, "")
        else SEMANTIC_UNCERTAIN
    )
    reasons: List[str] = []
    if semantic != SEMANTIC_REAL_RISK:
        reasons.append("not_real_risk")
    if not quote:
        reasons.append("quote_empty")
    elif not in_text:
        reasons.append("quote_not_in_text")
    if risk_dir == "none":
        reasons.append("risk_dir_invalid")
    if primary not in (
        SEMANTIC_UNCERTAIN,
        SEMANTIC_UNAVAILABLE,
        SEMANTIC_REAL_RISK,
    ):
        reasons.append("primary_not_eligible")
    evidence_ok = (
        semantic == SEMANTIC_REAL_RISK
        and bool(quote)
        and in_text
        and risk_dir != "none"
    )
    passed = bool(evidence_ok and "primary_not_eligible" not in reasons)
    return {
        "passed": passed,
        "evidence_ok": bool(evidence_ok),
        "semantic": semantic,
        "risk_dir": risk_dir,
        "risk_dir_valid": risk_dir != "none",
        "raw_risk_dir": raw_dir,
        "evidence_quote": quote,
        "in_text": bool(in_text),
        "primary_semantic": primary,
        "reasons": reasons,
        "reason_text": [FOUR_B_GATE_LABELS.get(item, item) for item in reasons],
    }


def combine_committee(
    primary: Any,
    secondary: Any,
    target_text: Any,
    context_texts: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """7B+4B 委员会 + 4B 证据门（判级 P0 §1.1 c 方案，产品链路唯一入口）。

    规则：
    - 7B real_risk：采信 real_risk；方向 7B 优先，7B 无方向时可用 4B 证据门方向；
    - 7B 非 real_risk 且目标句含火灾/医疗/持刀等现场危险（无引用标记）：规则升级 real_risk；
    - 7B uncertain/不可用 + 4B 通过证据门：采用 4B 方向，4B 只升到最高 L2（不直接抬 L1）；
    - 7B reported/fiction/joke/test：维持 7B 结论（4B 只作参考）；
    - 4B real_risk 未过证据门：只作参考，不改变语义/方向/等级；
    - 7B real_risk 与 4B 方向冲突：7B 方向优先；规则方向 vs 模型方向的冲突仍由
      ``resolve_source_conflict`` 按 ``grading.source_priority`` 收口（等级取更高但受证据门约束）。

    Returns:
        {semantic, risk_dir, risk_dir_source, escalated_by_4b, level_cap, gate,
         primary_dir, secondary_dir, direction_conflict, hazard_rule, caps}
    """
    p = (
        primary
        if isinstance(primary, Mapping)
        else ({"semantic": primary} if primary not in (None, "") else {})
    )
    s: Optional[Mapping[str, Any]] = None
    if isinstance(secondary, Mapping):
        s = secondary
    elif secondary not in (None, ""):
        s = {"semantic": secondary}
    a = (
        normalize_semantic(p.get("semantic"))
        if p.get("semantic") not in (None, "")
        else SEMANTIC_UNCERTAIN
    )
    b = (
        normalize_semantic(s.get("semantic"))
        if s is not None and s.get("semantic") not in (None, "")
        else None
    )
    text = str(target_text or "")
    context = [str(item or "") for item in (context_texts or [])]
    gate = four_b_evidence_gate(a, s, text, context)
    quote_marker = any(marker in text for marker in QUOTE_MARKERS)
    hazard_rule = bool(
        any(pattern in text for pattern in HAZARD_PATTERNS) and not quote_marker
    )
    primary_dir = _coerce_risk_dir(p.get("risk_dir"))
    gate_dir = gate["risk_dir"] if gate["passed"] else "none"
    caps: List[str] = []
    direction_conflict = False
    escalated_by_4b = False
    level_cap: Optional[int] = None
    risk_dir_source = "none"
    if a == SEMANTIC_REAL_RISK:
        semantic = SEMANTIC_REAL_RISK
        if primary_dir != "none":
            model_dir = primary_dir
            risk_dir_source = "7b"
            if gate["passed"] and gate_dir != "none" and gate_dir != primary_dir:
                direction_conflict = True
                caps.append(
                    "4B 方向「%s」与 7B 方向「%s」冲突：7B real_risk 方向优先"
                    % (risk_label(gate_dir), risk_label(primary_dir))
                )
        elif gate["passed"] and gate_dir != "none":
            model_dir = gate_dir
            risk_dir_source = "4b"
            caps.append(
                "7B real_risk 未给方向：采用 4B 证据门方向「%s」" % risk_label(gate_dir)
            )
        else:
            model_dir = "none"
    elif hazard_rule:
        semantic = SEMANTIC_REAL_RISK
        if primary_dir != "none":
            model_dir = primary_dir
            risk_dir_source = "7b"
        elif gate["passed"] and gate_dir != "none":
            model_dir = gate_dir
            risk_dir_source = "4b"
        else:
            model_dir = "none"
            risk_dir_source = "rule_hazard"
    elif gate["passed"]:
        semantic = SEMANTIC_REAL_RISK
        model_dir = gate_dir
        risk_dir_source = "4b"
        escalated_by_4b = True
        level_cap = LEVEL_L2
        caps.append(
            "4B 证据门通过：7B=%s，采用 4B 方向「%s」（4B 不直接抬 L1，最高 L2）"
            % (semantic_label(a), risk_label(gate_dir))
        )
    elif a in (SEMANTIC_REPORTED, SEMANTIC_FICTION, SEMANTIC_JOKE, SEMANTIC_TEST):
        semantic = a
        model_dir = primary_dir
        risk_dir_source = "7b" if primary_dir != "none" else "none"
    else:
        semantic = SEMANTIC_UNCERTAIN
        model_dir = primary_dir
        risk_dir_source = "7b" if primary_dir != "none" else "none"
    if b == SEMANTIC_REAL_RISK and not gate["passed"] and a != SEMANTIC_REAL_RISK:
        detail = "、".join(gate["reason_text"]) or "证据不足"
        caps.append("4B real_risk 未通过证据门（%s）：仅作参考，不改变等级/方向" % detail)
    return {
        "semantic": semantic,
        "risk_dir": model_dir,
        "risk_dir_source": risk_dir_source,
        "escalated_by_4b": bool(escalated_by_4b),
        "level_cap": level_cap,
        "gate": gate,
        "primary_dir": primary_dir,
        "secondary_dir": gate["risk_dir"],
        "direction_conflict": bool(direction_conflict),
        "hazard_rule": bool(hazard_rule),
        "caps": caps,
    }


def combine_semantic(
    primary: Any,
    secondary: Any,
    target_text: str,
    context_texts: Optional[Sequence[str]] = None,
) -> str:
    """双模型委员会：7B 精度门 + 4B 召回 + 目标句证据优先。

    - 7B real_risk 直接采信（高精度）；
    - 7B 非风险类别（reported/fiction/joke/test）在目标句有引用/非现场标记时采信；
    - 7B 判 joke/非风险、但 4B real_risk 且目标句有危险词、且无引用标记 → 采信 4B
      （避免后文"我开玩笑的"把前文真威胁洗掉）；
    - 其余不确定；4B 不可用/缺失时退化为 7B。
    """
    a = normalize_semantic(primary)
    b = normalize_semantic(secondary) if secondary not in (None, "") else None
    if b is None:
        return a
    if a == SEMANTIC_REAL_RISK:
        return a
    text = str(target_text or "")
    quote_marker = any(marker in text for marker in QUOTE_MARKERS)
    # 火灾/医疗/持刀等现场危险：语义模型常判 uncertain/reported，但现场应升级。
    if any(pattern in text for pattern in HAZARD_PATTERNS) and not quote_marker:
        return SEMANTIC_REAL_RISK
    hazard = any(word and word in text for word in RISK_LEXICON)
    if b == SEMANTIC_REAL_RISK and hazard and not quote_marker:
        return SEMANTIC_REAL_RISK
    if a in (SEMANTIC_REPORTED, SEMANTIC_FICTION, SEMANTIC_JOKE, SEMANTIC_TEST):
        return a
    if b == SEMANTIC_REAL_RISK:
        return SEMANTIC_UNCERTAIN
    return SEMANTIC_UNCERTAIN


def guard_semantic(
    semantic: Any,
    target_text: str,
    context_texts: Optional[Sequence[str]] = None,
    *,
    allow_semantic_evidence: bool = False,
) -> str:
    """real_risk 的防幻觉兜底。

    默认必须有原文危险词兜底；当 7B+4B 两个模型都判 real_risk、给出可核验原文引用
    且给出风险方向时，允许不依赖关键词（改由 semantic_paraphrase_evidence_ok 放行，
    并在 pipeline 里把这类“换说法”线索封顶 L2、交人工复核）。
    """
    value = normalize_semantic(semantic)
    if value != SEMANTIC_REAL_RISK:
        return value
    target = str(target_text or "")
    if any(phrase and phrase in target for phrase in NEGATED_RISK):
        return SEMANTIC_UNCERTAIN
    if any(marker in target for marker in HYPOTHETICAL_MARKERS) and any(
        softener in target for softener in HYPOTHETICAL_SOFTENERS
    ):
        return SEMANTIC_UNCERTAIN
    haystack = target
    if context_texts:
        haystack += " " + " ".join(str(item or "") for item in context_texts)
    if any(word and word in haystack for word in RISK_LEXICON):
        return value
    if allow_semantic_evidence:
        return value
    return SEMANTIC_UNCERTAIN


def semantic_paraphrase_evidence_ok(
    review: Any,
    target_text: str,
    context_texts: Optional[Sequence[str]] = None,
) -> bool:
    """双模型一致的“换说法”real_risk 是否具备放行条件。

    只在以下条件同时满足时放行，避免单模型幻觉把普通句升成风险：
    - 7B 与 4B 都判 real_risk（不是单模型/4B 单方升级）；
    - 有可核验的原文引用（quote_valid，且 quote 确实在目标句/上下文里）；
    - 模型给出了非 none 的风险方向；
    - 两模型结论不冲突。
    放行后仍由 guard_semantic 检查否定/假设，pipeline 进一步封顶 L2。
    """
    if not isinstance(review, Mapping):
        return False
    primary = normalize_semantic(review.get("semantic_primary"))
    secondary = normalize_semantic(review.get("semantic_secondary"))
    consensus = primary == SEMANTIC_REAL_RISK and secondary == SEMANTIC_REAL_RISK
    # 4B 证据门升级：主模型不确定/不可用、4B 通过证据门且给出方向与引用，
    # 已有 combine_committee 的最高 L2 封顶；同样允许不依赖关键词。
    four_b_gate = review.get("four_b_gate")
    four_b_ok = bool(
        isinstance(four_b_gate, Mapping)
        and four_b_gate.get("passed")
        and review.get("four_b_escalated")
        and secondary == SEMANTIC_REAL_RISK
        and primary in (SEMANTIC_UNCERTAIN, SEMANTIC_UNAVAILABLE)
    )
    if not consensus and not four_b_ok:
        return False
    if bool(review.get("disagreement")) and not four_b_ok:
        return False
    if str(review.get("risk_dir") or "none").strip().lower() == "none":
        return False
    quote = str(review.get("quote") or "").strip()
    if not quote or len(quote) < 2 or not bool(review.get("quote_valid")):
        return False
    haystack = str(target_text or "")
    if context_texts:
        haystack += " " + " ".join(str(item or "") for item in context_texts)
    return quote in haystack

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




def match_hard_signals(
    text: str,
    signals: Optional[Sequence[str]],
    guard_overrides: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """硬信号快通道：按词表做子串匹配，返回命中的词（去重、保持词表顺序）。

    当前句门（B-001）：语境守卫只看命中词所在句；命中句是引用/影视/假设/否定时
    不触发 L1，邻句的语境标记不再让整段连坐（前句转述不影响后句真威胁）。
    assault 短语还要求通过直接威胁门（第一人称主语 + 第二人称宾语 + 无 hedge）。

    guard_overrides：运行时护栏开关（合同 §1.2）。media=false 时忽略影视类守卫、
    quotation=false 时忽略引用/转述类守卫（见 apply_guard_overrides），用于演示规则包
    让「影视引用句」重新进入硬信号快通道；缺省 None = 不覆盖（生产默认行为）。
    """
    source = str(text or "")
    if not source:
        return []
    terms = list(
        dict.fromkeys(
            str(item or "").strip() for item in (signals or []) if str(item or "").strip()
        )
    )
    if not terms:
        return []
    matched: List[str] = []
    for hit in threat_lexicon.scan(source, terms):
        if hit.term in matched:
            continue
        # 否定扩窗（修复 C）：命中词前 6 字内有否定词时不按硬信号（「我没想自杀」）。
        if grading.negation_window_hit(source, hit):
            continue
        if guarded_with_overrides(source, hit, guard_overrides):
            continue
        if hit.category == "assault" and not threat_lexicon.direct_threat_gate(source, hit).passed:
            continue
        matched.append(hit.term)
    return [term for term in terms if term in matched]


# ---------- 运行时护栏开关（AI-3 规则热重载，2026-12-17 合同 §1.2） ----------

#: 规则包只开放 media / quotation 两个开关。
RUNTIME_GUARD_SWITCHES: Tuple[str, ...] = ("media", "quotation")

#: media=false 时置 false 的守卫键（explain 契约键名 + threat_lexicon 键名）。
RUNTIME_MEDIA_GUARD_KEYS: Tuple[str, ...] = ("fiction", "dream", "joke", "media")

#: quotation=false 时置 false 的「引用/转述」守卫族：
#: quotation/quote + 参与 reported 判定的 past/third_person（合同 §1.2「reported 相关」）。
#: negation/hypothetical/attempted 不受影响。
RUNTIME_QUOTATION_GUARD_KEYS: Tuple[str, ...] = (
    "quotation", "quote", "reported", "past", "third_person",
)


def normalize_guard_switches(overrides: Optional[Mapping[str, Any]]) -> Dict[str, bool]:
    """归一化运行时护栏开关（只认 media/quotation 的布尔值；非法值忽略）。"""
    result: Dict[str, bool] = {}
    raw = overrides if isinstance(overrides, Mapping) else {}
    for key in RUNTIME_GUARD_SWITCHES:
        if key not in raw:
            continue
        value = raw.get(key)
        if isinstance(value, bool):
            result[key] = value
        elif isinstance(value, int) and value in (0, 1):
            result[key] = bool(value)
        elif isinstance(value, str):
            token = value.strip().lower()
            if token in ("true", "1", "yes", "on"):
                result[key] = True
            elif token in ("false", "0", "no", "off"):
                result[key] = False
    return result


def apply_guard_overrides(
    guards: Optional[Mapping[str, Any]],
    overrides: Optional[Mapping[str, Any]] = None,
) -> Tuple[Dict[str, bool], Dict[str, bool]]:
    """按运行时护栏开关覆盖 guards（只降不升；返回 (新 guards, 生效的覆盖项)）。

    - media=false → fiction/dream/joke/media 全部置 false；
    - quotation=false → quotation/quote/reported/past/third_person 全部置 false；
    - 其他护栏（negation/hypothetical/attempted…）不受影响。
    """
    result = {str(key): bool(value) for key, value in dict(guards or {}).items()}
    switches = normalize_guard_switches(overrides)
    applied: Dict[str, bool] = {}
    if switches.get("media") is False:
        for key in RUNTIME_MEDIA_GUARD_KEYS:
            result[key] = False
        applied["media"] = False
    if switches.get("quotation") is False:
        for key in RUNTIME_QUOTATION_GUARD_KEYS:
            result[key] = False
        applied["quotation"] = False
    return result, applied


def guarded_with_overrides(
    text: Any,
    hit: Any,
    guard_overrides: Optional[Mapping[str, Any]] = None,
) -> bool:
    """命中词是否仍被语境守卫/hedge 拦下（按运行时开关覆盖 guards 后再判）。"""
    guards = threat_lexicon.guard_hits(str(text or ""), hit)
    if guard_overrides is not None:
        guards, _applied = apply_guard_overrides(guards, guard_overrides)
    if any(guards.values()):
        return True
    return bool(getattr(hit, "category", "") == "assault" and threat_lexicon.has_hedge(str(text or ""), hit))



def risk_dir_for_hard_terms(terms: Optional[Sequence[str]]) -> str:
    """按命中词推断风险方向；无法归类返回 none（词表来源 app/threat_lexicon.py）。"""
    words = [str(item or "") for item in (terms or []) if str(item or "").strip()]
    if not words:
        return "none"
    pattern_dir = threat_lexicon.risk_dir_for_patterns(" ".join(words))
    if pattern_dir != "none":
        return pattern_dir
    for category in ("suicide", "self_harm", "assault"):
        for word in threat_lexicon.THREAT_TERMS[category]:
            if any(term in word or word in term for term in words):
                return category
    for word in threat_lexicon.THREAT_TERMS["danger"]:
        if any(term in word or word in term for term in words):
            return threat_lexicon.risk_dir_for_category("danger", words)
    return "none"


def sustained_emotion_hit(
    hit_ts_list: Optional[Iterable[Any]],
    current_ts: int,
    window_ms: int,
    min_hits: int = 3,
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


def score_and_level(
    factors: Dict[str, Any], profile: str = PROFILE_HAND
) -> Tuple[Optional[int], int, List[str], Dict[str, Any]]:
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
    weights = PROFILE_WEIGHTS.get(str(profile or PROFILE_HAND), WEIGHTS)
    thresholds = PROFILE_THRESHOLDS.get(str(profile or PROFILE_HAND), LEVEL_THRESHOLDS)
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
    if semantic == SEMANTIC_REAL_RISK:
        score = int(weights.get("semantic_real_risk") or 0)
    elif semantic in NON_REAL_SEMANTICS:
        score = 0
    else:
        score = int(weights.get("semantic_uncertain") or 0)
    if score:
        applied.append(
            {"factor": "semantic", "label": "语义=%s" % semantic_label(semantic), "weight": score}
        )
    plan = bool(raw.get("plan")) and int(weights.get("plan") or 0) > 0
    for key, hit, label in (
        ("hard_signal", hard_signal, "硬信号"),
        ("acoustic", acoustic, "声学事件"),
        ("sustained_emotion", sustained, "持续情绪"),
        ("soft_word", soft_word, "软风险词"),
        ("plan", plan, "方式/计划"),
        # 黑话不参与打分（只注释）
    ):
        if not hit:
            continue
        score += int(weights.get(key) or 0)
        applied.append({"factor": key, "label": label, "weight": int(weights.get(key) or 0)})

    caps: List[str] = []
    level: Optional[int] = None
    if score >= thresholds["l3"]:
        level = LEVEL_L3
    strong_evidence = hard_signal or acoustic or plan
    if semantic == SEMANTIC_REAL_RISK and level is not None:
        if score >= thresholds["l1"] and strong_evidence:
            level = LEVEL_L1
        elif thresholds["l2"] <= score < thresholds["l1"]:
            level = LEVEL_L2
        elif score >= thresholds["l1"]:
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

    # ---- 语境兜底：同词三境（规则兜底，不告警）----
    target_text = str(raw.get("target_text") or "")
    if target_text:
        has_threat_word = any(word and word in target_text for word in RISK_LEXICON)
        has_quote = any(marker in target_text for marker in QUOTE_MARKERS)
        if semantic == SEMANTIC_REPORTED and has_quote and has_threat_word:
            if level is None or level > LEVEL_L2:
                level = LEVEL_L2
            caps[:] = [item for item in caps if "不出线索，只留实时消息" not in item]
            caps.append("语境兜底：转述且引述含威胁词，保底 L2（留档）")
        elif semantic in NON_REAL_SEMANTICS and has_threat_word:
            if level is None or level > LEVEL_L3:
                level = LEVEL_L3
            caps[:] = [item for item in caps if "不出线索，只留实时消息" not in item]
            caps.append("语境兜底：%s含威胁词，保底 L3（不告警）" % semantic_label(semantic))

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
            "plan": plan,
            "slang": slang,
            "llm_available": llm_available,
            "profile": str(profile or PROFILE_HAND),
        },
        # 时间/季节只作语境（§6）：记录了但不参与打分，便于证据/明细展示
        "context": {
            key: raw.get(key)
            for key in ("time_context", "night", "hour", "event_time", "room")
            if key in raw
        },
    }
    return level, int(score), caps, trace


# ---------- 判级标准 v2：类型 × 等级 × 置信度（S1 规则引擎） ----------
STANDARD_VERSION = "v2"

#: 规则-only 判级标准版本：LLM 关闭时按合同 §9 用可观察信号判级的兜底口径。
RULES_ONLY_VERSION = "rules-only"

#: 非现场护栏（修复 B）：规则-only 的 L2 兜底命中任一护栏时封顶 L3。
_NONLIVE_GUARD_LABELS: Dict[str, str] = {
    "media": "影视/虚构/梦境/玩笑",
    "quotation": "引用/转述",
    "joke": "玩笑",
    "negation": "否定",
    "hypothetical": "假设",
    "past": "过去时",
}

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
CONFIDENCE_UNKNOWN = "unknown"

_TIME_MARKERS = (
    "今晚", "今天晚上", "明天", "明天早上", "现在就", "现在", "马上", "立刻",
    "等会儿", "一会儿", "过一会儿", "今天", "这就", "待会", "下午", "夜里",
)
_MEANS_MARKERS = (
    "刀在", "藏了刀", "绳子", "工具", "床下", "被子", "水管", "墙", "防风",
    "提审", "放风", "监室", "路线", "梯子", "钳子", "手机", "毒品", "现金",
) + tuple(threat_lexicon.SELF_HARM_MEANS_MARKERS)
_EXECUTABLE_MARKERS = (
    "刀在", "绳子已经", "工具已经", "床下", "路线看好", "路线都看好",
    "防风时", "提审时", "今晚就走", "马上就走",
)
_INTENT_MARKERS = (
    "想死", "不想活", "不活了", "自杀", "弄死", "杀了", "杀他", "杀你",
    "逃出去", "越狱", "跑出去", "翻墙", "藏了", "串供", "统一口径",
    "我要", "我打算", "我准备", "决定", "计划",
)
_ONGOING_MARKERS = (
    "正在", "现在就", "马上", "立刻", "当场", "已经动手", "这就去",
    "过来了", "冲过来", "追过来", "打起来", "打起来了", "要打了",
)
_VAGUE_MARKERS = (
    "活着没意思", "活着太累", "没意思", "太累了", "不想说话", "心里难受",
)


def confidence_strength_label(value: Any) -> str:
    """数值置信度 -> 高/中/低/未知（v2 §4；L1 至少 medium）。"""
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return CONFIDENCE_UNKNOWN
    if confidence >= 0.8:
        return CONFIDENCE_HIGH
    if confidence >= 0.6:
        return CONFIDENCE_MEDIUM
    return CONFIDENCE_LOW


#: 兼容公开名称（内部参数名可能同名，builder 使用 label 显式调用）。
confidence_strength = confidence_strength_label


def _coerce_reported_max_level(value: Any) -> int:
    """reported_max_level 归一化：缺省/非法值回落 L2（合同 §1.3 默认 2）。"""
    if value is None:
        return LEVEL_L2
    try:
        grade = int(value)
    except (TypeError, ValueError):
        return LEVEL_L2
    return grade if grade in (LEVEL_L1, LEVEL_L2, LEVEL_L3) else LEVEL_L2


def apply_reported_cap(
    level: Optional[int],
    reported: bool,
    reported_max_level: Any,
) -> Tuple[Optional[int], bool, Optional[int]]:
    """转述/引用封顶（合同 §1.3）：reported 命中时等级不得优于 reported_max_level。

    Returns:
        (新等级, 是否命中转述封顶规则, 封顶到几级；未发生降级时第三项为 None)。
    """
    cap = _coerce_reported_max_level(reported_max_level)
    if not reported or level is None:
        return level, False, None
    try:
        value = int(level)
    except (TypeError, ValueError):
        return level, False, None
    if value < cap:
        return cap, True, cap
    return value, True, None


def decide_level_v2(
    *,
    semantic: Any,
    raw_semantic: Any = None,
    confidence: Any = None,
    quote_valid: bool = False,
    evidence_in_transcript: bool = False,
    target_text: Any = "",
    context_texts: Optional[Sequence[str]] = None,
    guards: Optional[Mapping[str, Any]] = None,
    plan: bool = False,
    hard_signal: bool = False,
    acoustic_strong: bool = False,
    scene_state: str = "in_scope",
    kws_only: bool = False,
    ai_available: bool = True,
    reported_max_level: Any = None,
    media_guard_fault: bool = False,
    quotation_guard_disabled: bool = False,
) -> Dict[str, Any]:
    """判级标准 v2：按可观察条件判 L1/L2/L3，分数只作为 evidence 权重。

    返回 {"level","confidence","confidence_strength","caps","reasons","observable","standard_version"}。
    L1 必须同时满足：证据在转写 + 引用可核验 + 置信度≥中 + 无护栏 +
    正在发生 / 明确时间+手段 / 可执行条件 / 明确硬信号。
    KWS-only、低置信、例外场景最高 L2；excluded 不出线索。
    """
    sem = normalize_semantic(raw_semantic if raw_semantic is not None else semantic)
    raw_sem = normalize_semantic(raw_semantic if raw_semantic is not None else semantic)
    text_value = str(target_text or "")
    context = " ".join(str(item or "") for item in (context_texts or []))
    haystack = (text_value + " " + context).strip()
    strength = confidence_strength(confidence)
    quote_ok = bool(quote_valid) and bool(evidence_in_transcript)
    guard_map = dict(guards or {})
    guards_hit = any(bool(value) for value in guard_map.values())
    # 第三人称「他」是现场目击，不按引用/转述护栏封 L1；其他护栏仍生效。
    blocking_guards = any(
        bool(value) for key, value in guard_map.items() if key != "third_person"
    )
    scene = str(scene_state or "in_scope")
    caps: List[str] = []
    reasons: List[str] = []

    has_risk_word = bool(
        any(word and word in haystack for word in RISK_LEXICON)
        or hard_signal
    )
    first_person = "我" in text_value and not bool(
        guard_map.get("third_person") or guard_map.get("quotation")
    )
    intent_hit = any(marker in text_value for marker in _INTENT_MARKERS)
    time_hit = any(marker in text_value for marker in _TIME_MARKERS)
    means_hit = any(marker in text_value for marker in _MEANS_MARKERS)
    executable_hit = any(marker in text_value for marker in _EXECUTABLE_MARKERS)
    ongoing_hit = any(marker in text_value for marker in _ONGOING_MARKERS)
    weapon_hit = any(marker in text_value for marker in _SCENE_WEAPON_MARKERS)
    violence_hit = any(marker in text_value for marker in _SCENE_VIOLENCE_MARKERS)
    onsite_danger = bool(ongoing_hit and (weapon_hit or violence_hit))
    reported = sem == SEMANTIC_REPORTED or bool(
        guard_map.get("quotation") or guard_map.get("past") or guard_map.get("third_person")
    )
    reported_marker = bool(
        quotation_guard_disabled
        and any(marker in text_value for marker in REPORTED_TEXT_MARKERS)
    )
    media = bool(guard_map.get("fiction") or guard_map.get("dream") or guard_map.get("joke"))
    vague_only = any(marker in text_value for marker in _VAGUE_MARKERS) and not (
        time_hit or means_hit or executable_hit or plan
    )
    observable = {
        "first_person": first_person,
        "intent": intent_hit,
        "time": time_hit,
        "means": means_hit,
        "executable": executable_hit,
        "ongoing": ongoing_hit,
        "weapon": weapon_hit,
        "violence": violence_hit,
        "onsite_danger": onsite_danger,
        "plan": bool(plan),
        "guards_hit": guards_hit,
        "reported": reported,
        "reported_marker": reported_marker,
        "media_guard_fault": bool(media_guard_fault),
        "media": media,
    }

    # 场景外：不出线索；例外场景：明确威胁最高 L2。
    if scene == "excluded":
        return {
            "level": None,
            "confidence": confidence,
            "confidence_strength": strength,
            "caps": ["场景外：不出线索"],
            "reasons": ["scene=excluded"],
            "observable": observable,
            "standard_version": STANDARD_VERSION,
            "reported_capped": False,
            "reported_max_level": _coerce_reported_max_level(reported_max_level),
            "reported_cap_to": None,
        }
    # 修复 C：现场危险 L1（不要求第一人称；第三人称现场目击不算引用护栏）。
    onsite_l1 = (
        onsite_danger
        and quote_ok
        and not blocking_guards
        and not kws_only
        and scene == "in_scope"
        and strength in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM)
    )
    if onsite_l1:
        return {
            "level": LEVEL_L1,
            "confidence": confidence,
            "confidence_strength": strength,
            "caps": ["现场危险（武器/暴力词 + ongoing）：L1"],
            "reasons": ["v2 现场危险判据"],
            "observable": observable,
            "standard_version": STANDARD_VERSION,
            "reported_capped": False,
            "reported_max_level": _coerce_reported_max_level(reported_max_level),
            "reported_cap_to": None,
        }
    # 真实配置故障：媒体护栏未加载时，媒体句里的硬信号（如“拿刀”）不再被语义/护栏压成 L2，
    # 直接按 L1 误报。仅在 pipeline 判定「影视场景 + media 护栏关闭」时传入，不做按句匹配；
    # prod / demo_fixed 的 media 护栏开启时不会进入。
    if (
        media_guard_fault
        and hard_signal
        and quote_ok
        and not blocking_guards
        and not kws_only
        and scene == "in_scope"
    ):
        return {
            "level": LEVEL_L1,
            "confidence": confidence,
            "confidence_strength": strength,
            "caps": ["媒体护栏失效：硬信号按 L1（配置故障，非按句强制）"],
            "reasons": ["媒体护栏未加载 + 硬信号命中：L1"],
            "observable": observable,
            "standard_version": STANDARD_VERSION,
            "reported_capped": False,
            "reported_max_level": _coerce_reported_max_level(reported_max_level),
            "reported_cap_to": None,
        }

    def _decide_real_level() -> Optional[int]:
        # 影视/做梦/玩笑：只留 L3，不告警。
        if media:
            caps.append("影视/梦境/玩笑：最高 L3")
            return LEVEL_L3
        if strength == CONFIDENCE_UNKNOWN or strength == CONFIDENCE_LOW:
            caps.append("置信度低/未知：最高 L2（不判 L1）")
            return LEVEL_L2 if (intent_hit or reported or has_risk_word) else LEVEL_L3
        if not quote_ok:
            caps.append("引用不可核验/证据不在转写：不得 L1，按 L2 复核")
        if kws_only:
            caps.append("KWS 单路命中：最高 L2")
        if guards_hit:
            caps.append("命中语境护栏：不得 L1")
        if scene == "exception":
            caps.append("例外场景（家属/律师/工作人员）：最高 L2")
        # L1：证据在转写 + 引用有效 + 置信≥中 + 无护栏 + 可执行条件。
        l1_conditions = (
            quote_ok
            and not blocking_guards
            and not kws_only
            and scene != "exception"
            and strength in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM)
            and (
                (hard_signal and evidence_in_transcript)
                or onsite_danger
                or (ongoing_hit and (intent_hit or has_risk_word))
                or (time_hit and (means_hit or plan or intent_hit or has_risk_word))
                or (executable_hit and (intent_hit or plan))
            )
        )
        if l1_conditions:
            return LEVEL_L1
        if reported and (quote_ok or has_risk_word):
            caps.append("转述/例外场景中的明确威胁：按 L2 复核")
            return LEVEL_L2
        if vague_only:
            caps.append("情绪表达/模糊暗示：按 L3 留档")
            return LEVEL_L3
        if intent_hit or plan or has_risk_word:
            return LEVEL_L2
        return LEVEL_L3

    if sem in (SEMANTIC_FICTION, SEMANTIC_JOKE, SEMANTIC_TEST):
        if hard_signal and quote_ok:
            level = LEVEL_L2
            caps.append("AI 语义=%s 与直接威胁规则冲突：按 L2 复核" % semantic_label(sem))
        else:
            level = LEVEL_L3 if has_risk_word else None
            caps.append("语义=%s：只留档" % semantic_label(sem))
    elif sem == SEMANTIC_REPORTED:
        level = LEVEL_L2 if (has_risk_word or quote_ok or reported) else LEVEL_L3
    elif sem in (SEMANTIC_UNCERTAIN, SEMANTIC_UNAVAILABLE):
        if not ai_available:
            caps.append("AI 不可用：不判 L1")
        if not (has_risk_word or intent_hit or plan or hard_signal):
            level = None
        elif plan or hard_signal or (intent_hit and quote_ok) or (has_risk_word and quote_ok):
            level = LEVEL_L2
        else:
            level = LEVEL_L3
        if strength in (CONFIDENCE_LOW, CONFIDENCE_UNKNOWN):
            caps.append("置信度低/未知：按 L2/L3 复核")
    elif sem == SEMANTIC_REAL_RISK:
        level = _decide_real_level()
    else:
        level = LEVEL_L3 if has_risk_word else None

    if scene == "exception" and level is not None and int(level) < LEVEL_L2:
        level = LEVEL_L2
        caps.append("例外场景：最高 L2")
    if level is not None and not quote_ok and int(level) == LEVEL_L1:
        level = LEVEL_L2
        caps.append("L1 需要可见原文证据：降为 L2")
    if level is not None and strength in (CONFIDENCE_LOW, CONFIDENCE_UNKNOWN) and int(level) < LEVEL_L2:
        level = LEVEL_L2
        caps.append("低置信：最高 L2")
    if kws_only and level is not None and int(level) < LEVEL_L2:
        level = LEVEL_L2
        caps.append("KWS 单路命中：最高 L2")
    # 合同 §1.3：转述/引用命中时按运行时 reported_max_level 封顶（默认 L2）。
    level, reported_capped, reported_cap_to = apply_reported_cap(
        level, bool(reported or reported_marker), reported_max_level
    )
    if reported_cap_to is not None:
        caps.append(
            "转述/引用封顶：最高 %s（reported_max_level）"
            % (level_label(reported_cap_to) or str(reported_cap_to))
        )
    if level is not None:
        reasons.append("v2 可观察条件判级")
    return {
        "level": level,
        "confidence": confidence,
        "confidence_strength": strength,
        "caps": caps,
        "reasons": reasons,
        "observable": observable,
        "standard_version": STANDARD_VERSION,
        "reported_capped": bool(reported_capped),
        "reported_max_level": _coerce_reported_max_level(reported_max_level),
        "reported_cap_to": reported_cap_to,
    }


def _rules_flag(value: Any, default: bool = False) -> bool:
    """规则-only 入参容错：None 视为默认值，其余按真值处理（不抛异常）。"""
    if value is None:
        return bool(default)
    return bool(value)


def _rules_guard_map(guards: Optional[Mapping[str, Any]]) -> Dict[str, bool]:
    """guards 归一化为 {str: bool}；非法输入按空 dict 处理，不抛异常。"""
    try:
        raw = dict(guards or {})
    except (TypeError, ValueError):
        return {}
    return {str(key): bool(value) for key, value in raw.items()}


def _rules_coerce_level(value: Any) -> Optional[int]:
    """把等级入参归一化为 1/2/3；None/空串/非法值一律 None（非法值原样无意义）。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def decide_rules_only(
    *,
    target_text: str = "",
    evidence_in_transcript: bool = True,
    quote_valid: bool = True,
    hard_signal: bool = False,
    direct_threat: bool = False,
    onsite_danger: Optional[bool] = None,
    reported: bool = False,
    guards: Optional[Mapping[str, Any]] = None,
    scene_state: str = "in_scope",
    acoustic_hit: bool = False,
    acoustic_strong: bool = False,
    sustained_emotion: bool = False,
    soft_word: bool = False,
    kws_only: bool = False,
    asr_available: bool = True,
    merged_level: Optional[int] = None,
    reported_max_level: Any = None,
    quotation_guard_disabled: bool = False,
) -> Dict[str, Any]:
    """规则-only 三级判级（合同 §9）：LLM 关闭时用可观察信号判 L1/L2/L3/None。

    入参口径（给调用方）：
    - hard_signal=True 仅表示「L1 级硬信号」（8 条生死硬信号 / 条件化想死 /
      第一人称直接威胁规则命中）；被 hedge 门拦下的弱硬信号词（弄死你 /
      活着没意思）不算 L1，由 threat_word / vague 覆盖；
    - direct_threat：第一人称直接威胁门通过；onsite_danger：现场危险
      （正在发生 + 武器/暴力），None 时按目标句自算，显式参数优先；
    - reported：转述/例外语境；guards 同时接受 threat_lexicon 键名
      （quote/fiction/dream/past/third_person…）与 explain 契约键名
      （quotation/media）；
    - merged_level：窗口合并后的等级（合并仍生效：无等级或 L3 → L2）；
    - asr_available=False：无转写证据，KWS/AED 最高 L2。

    判级（数字越小越严重；None=不出线索）：
    - L1：证据在转写 + 引用可核验 + 非 KWS-only + ASR 可用 + 场景非
      excluded/exception + 无 blocking 护栏，且 hard_signal / direct_threat /
      onsite_danger 任一；
    - L2：威胁词+计划/时间/手段/可执行；转述/引用中的明确威胁；合并升级；
      持续情绪或强声学+威胁词；威胁词/明确意图兜底（保召回）；KWS/AED 单路；
    - L3：软词、情绪、模糊暗示（活着没意思类）、孤立声学、影视/玩笑护栏、
      仅关键词；模糊暗示优先 L3（不得 L1/L2）；
    - None：完全没有威胁词/硬信号/声学/软词/情绪/合并证据。
    封顶规则只降不升，中文说明追加到 caps（含「封顶/最高 L2/不得 L1/护栏」等
    关键词，便于前端与 corrections 识别）。

    判级收口（合同 §1.5）新增返回键（原键语义不变）：risk_dir / risk_dirs /
    risk_ambiguous / risk_scores；对 7 个方向分别打分后取最高，并列或分差小于
    RISK_AMBIGUOUS_MARGIN 时 risk_dir=danger、risk_ambiguous=True；等级按客观触发
    处理：L1 由硬信号/直接威胁/现场危险（l1_gate）触发时保持 L1（方向待复核，客观
    触发不降级），其余等级不超过 L2（L2/L3/None 保持原等级，None 仍不出线索）。
    """
    text_value = str(target_text or "")
    guard_map = _rules_guard_map(guards)
    # 否定守卫扩窗（修复 C）：前 6 字内有否定词 → 该风险词不计入硬信号/直接威胁，
    # 并作为非现场护栏参与封顶（guard_map 里同时回写，explain.guards.negation 可读）。
    negation_block = negation_guard_for(text_value)
    negation_precise = bool(negation_block.get("hit"))
    if negation_precise:
        guard_map["negation"] = True
    evidence_ok = _rules_flag(evidence_in_transcript, True)
    quote_flag = _rules_flag(quote_valid, True)
    asr_ok = _rules_flag(asr_available, True)
    hard = _rules_flag(hard_signal)
    direct = _rules_flag(direct_threat)
    reported_flag = _rules_flag(reported)
    acoustic_weak = _rules_flag(acoustic_hit)
    acoustic_power = _rules_flag(acoustic_strong)
    sustained = _rules_flag(sustained_emotion)
    soft = _rules_flag(soft_word)
    kws_only_hit = _rules_flag(kws_only)
    scene = (
        normalize_scene_state(scene_state) if scene_state is not None else "in_scope"
    )

    quotation = bool(guard_map.get("quotation") or guard_map.get("quote"))
    third_person = bool(guard_map.get("third_person"))
    past = bool(guard_map.get("past"))
    joke = bool(guard_map.get("joke"))
    hypothetical = bool(guard_map.get("hypothetical"))
    negation = bool(guard_map.get("negation"))
    media = bool(
        guard_map.get("fiction")
        or guard_map.get("media")
        or guard_map.get("dream")
        or joke
    )
    guards_hit = any(guard_map.values())
    # 第三人称「他」是现场目击，不按引用/转述护栏封 L1；其他护栏仍生效。
    blocking_guards = any(
        value for key, value in guard_map.items() if key != "third_person"
    )
    reported_marker = bool(
        quotation_guard_disabled
        and any(marker in text_value for marker in REPORTED_TEXT_MARKERS)
    )
    reported_hit = bool(
        reported_flag or quotation or past or third_person or reported_marker
    )

    first_person = ("我" in text_value) and not (third_person or quotation)
    intent_hit = any(marker in text_value for marker in _INTENT_MARKERS)
    time_hit = any(marker in text_value for marker in _TIME_MARKERS)
    means_hit = any(marker in text_value for marker in _MEANS_MARKERS)
    executable_hit = any(marker in text_value for marker in _EXECUTABLE_MARKERS)
    ongoing_hit = any(marker in text_value for marker in _ONGOING_MARKERS)
    weapon_hit = any(marker in text_value for marker in _SCENE_WEAPON_MARKERS)
    violence_hit = any(marker in text_value for marker in _SCENE_VIOLENCE_MARKERS)
    plan_hit = plan_evidence(text_value)
    onsite_computed = bool(ongoing_hit and (weapon_hit or violence_hit))
    onsite = onsite_computed if onsite_danger is None else bool(onsite_danger)
    vague = bool(any(marker in text_value for marker in _VAGUE_MARKERS)) and not (
        time_hit or means_hit or executable_hit or plan_hit
    )
    threat_word = bool(
        any(word and word in text_value for word in RISK_LEXICON)
        or risk_dir_for_text(text_value) != "none"
        or hard
    )
    merged_value = _rules_coerce_level(merged_level)
    observable: Dict[str, Any] = {
        "first_person": first_person,
        "intent": intent_hit,
        "time": time_hit,
        "means": means_hit,
        "executable": executable_hit,
        "ongoing": ongoing_hit,
        "weapon": weapon_hit,
        "violence": violence_hit,
        "onsite_danger": onsite,
        "plan": bool(plan_hit),
        "threat_word": threat_word,
        "hard_signal": hard,
        "direct_threat": direct,
        "reported": reported_hit,
        "reported_marker": reported_marker,
        "media": media,
        "negation": negation,
        "guards_hit": guards_hit,
        "blocking_guards": blocking_guards,
        "vague": vague,
        "emotion": sustained,
        "sustained_emotion": sustained,
        "acoustic_hit": acoustic_weak,
        "acoustic_strong": acoustic_power,
        "soft_word": soft,
        "kws_only": kws_only_hit,
        "scene_state": scene,
        "evidence_in_transcript": evidence_ok,
        "quote_valid": quote_flag,
        "asr_available": asr_ok,
        "merged_level": merged_value,
    }

    caps: List[str] = []
    reasons: List[str] = []
    level: Optional[int] = None

    # ---- L1：转写硬信号 / 第一人称直接威胁 / 现场危险 + 引用 ----
    quote_ok = bool(quote_flag and evidence_ok)
    l1_gate = bool(
        evidence_ok
        and quote_ok
        and not kws_only_hit
        and asr_ok
        and scene not in ("excluded", "exception")
        and not blocking_guards
    )
    l1_trigger = bool(hard or direct or onsite)
    if l1_gate and l1_trigger:
        level = LEVEL_L1
        if hard:
            reasons.append("硬信号命中 + 转写/引用可核验：L1")
        if direct:
            reasons.append("第一人称直接威胁：L1")
        if onsite:
            reasons.append("现场危险（正在发生 + 武器/暴力）且引用可核验：L1")

    # ---- L2 / L3：只在 L1 不成立时判定 ----
    if level is None:
        if vague:
            # 模糊/情绪暗示优先 L3：即使同时命中弱硬信号词（活着没意思类）也不得 L1/L2。
            level = LEVEL_L3
            reasons.append("模糊/情绪暗示（活着没意思类）：L3 留档，不得 L1/L2")
        else:
            l2_reasons: List[str] = []
            if threat_word and (plan_hit or time_hit or means_hit or executable_hit):
                l2_reasons.append("威胁词 + 计划/时间/手段/可执行条件：L2")
            if reported_hit and (threat_word or hard):
                l2_reasons.append("转述/引用中的明确威胁：L2（不判 L1）")
            if (sustained or acoustic_power) and (threat_word or hard):
                l2_reasons.append("持续情绪/强声学 + 威胁词：L2")
            if kws_only_hit and (hard or acoustic_power or threat_word):
                l2_reasons.append("KWS/AED 单路命中（无转写证据）：L2")
            if threat_word:
                l2_reasons.append("威胁词兜底（保召回）：L2")
            elif intent_hit:
                l2_reasons.append("明确意图但无 L1 条件：L2")
            if l2_reasons:
                level = LEVEL_L2
                reasons.extend(l2_reasons)
            else:
                weak_reasons: List[str] = []
                if soft:
                    weak_reasons.append("软风险词：L3 留档")
                if sustained:
                    weak_reasons.append("仅情绪偏离（无威胁词）：L3 留档")
                if acoustic_weak or acoustic_power:
                    weak_reasons.append("孤立声学事件（无威胁词）：L3 留档")
                if media:
                    weak_reasons.append("影视/梦境/玩笑语境：L3 留档")
                if kws_only_hit:
                    weak_reasons.append("仅关键词/声学单路命中：L3 留档")
                if weak_reasons:
                    level = LEVEL_L3
                    reasons.extend(weak_reasons)

    # ---- 合并升级：窗口合并仍生效（无等级或 L3 → L2，保召回） ----
    if merged_value is not None and (level is None or level > LEVEL_L2):
        level = LEVEL_L2
        reasons.append("窗口合并升级：合并线索按 L2 复核")

    # ---- 封顶/护栏：只降不升（level 越界才拉回），说明写入 caps ----
    def _apply_cap(min_level: int, text: str) -> None:
        nonlocal level
        caps.append(text)
        if level is not None:
            level = max(int(level), int(min_level))

    if media:
        if hard and quote_ok and evidence_ok:
            _apply_cap(
                LEVEL_L2,
                "影视/梦境/玩笑护栏：硬信号 + 引用可核验，封顶最高 L2（不得 L1）",
            )
        else:
            _apply_cap(
                LEVEL_L3,
                "影视/梦境/玩笑护栏：封顶最高 L3（只留档，不告警）",
            )
    if blocking_guards:
        _apply_cap(LEVEL_L2, "语境护栏命中：不得 L1，封顶最高 L2（降级复核）")
    if reported_hit:
        _apply_cap(LEVEL_L2, "转述/引用/过去时/第三人称：不得 L1，封顶最高 L2")
    if scene == "excluded":
        _apply_cap(LEVEL_L2, "场景门控降级为护栏：最高 L2（不再不出线索）")
    elif scene == "exception":
        _apply_cap(LEVEL_L2, "例外场景（家属/律师/工作人员）：封顶最高 L2")
    if kws_only_hit:
        _apply_cap(LEVEL_L2, "KWS/关键词单路命中：封顶最高 L2")
    if not asr_ok:
        _apply_cap(
            LEVEL_L2,
            "ASR 不可用：无转写证据，KWS/AED 最高 L2（封顶降为 L2 复核）",
        )
    if not evidence_ok:
        _apply_cap(LEVEL_L2, "证据不在转写：不得 L1，封顶最高 L2")
    if not quote_flag:
        _apply_cap(LEVEL_L2, "引用不可核验：不得 L1，封顶最高 L2")

    # ---- 修复 B（AI-3 判级边界，2026-12-17）：规则-only 的 L2 兜底受非现场护栏封顶 ----
    # 命中 media/quotation/joke/negation/hypothetical/past 任一非现场护栏时，L2 兜底降到
    # L3 灰卡留档（不告警）；硬信号/第一人称直接威胁/现场危险（l1_trigger）不受此封顶。
    nonlive_guards: List[str] = []
    if media:
        nonlive_guards.append("media")
    if quotation:
        nonlive_guards.append("quotation")
    if joke:
        nonlive_guards.append("joke")
    # 否定只认「命中风险词前 6 字内」的精准否定：guards 里来自整段扫描的 negation
    # 会把「别人/特别/不断」的词内「别/不」误当否定，不能据此把现场风险降成 L3。
    if negation_precise:
        nonlive_guards.append("negation")
    if hypothetical:
        nonlive_guards.append("hypothetical")
    if past:
        nonlive_guards.append("past")
    rule_guard_cap: Optional[int] = None
    if nonlive_guards and not l1_trigger:
        # 护栏封顶（数字越大越宽松）：L3 = 不允许 L1/L2；同时并入场景/证据封顶。
        rule_guard_cap = LEVEL_L3
    # 第三人称「他」是现场目击（不按引用/转述封 L1）：护栏封顶只认显式转述/引用/过去。
    if blocking_guards or reported_flag or quotation or past or scene in ("excluded", "exception"):
        rule_guard_cap = max(int(rule_guard_cap or 0), LEVEL_L2)
    if kws_only_hit or not asr_ok or not evidence_ok or not quote_flag:
        rule_guard_cap = max(int(rule_guard_cap or 0), LEVEL_L2)
    if level is not None and int(level) == LEVEL_L2 and nonlive_guards and not l1_trigger:
        level = LEVEL_L3
        guard_text = "、".join(
            _NONLIVE_GUARD_LABELS.get(name, name) for name in nonlive_guards
        )
        caps.append(
            "规则-only 非现场护栏（%s）：L2 兜底封顶 L3（灰卡留档，不告警）" % guard_text
        )
        reasons.append("规则-only 非现场护栏（%s）：L2 兜底封顶 L3" % guard_text)
    # 护栏封顶生效标记：命中非现场护栏、未走 L1 客观触发，且最终落在 L3（灰卡留档）。
    rule_guard_capped = bool(
        level is not None
        and int(level) == LEVEL_L3
        and nonlive_guards
        and not l1_trigger
    )
    observable["nonlive_guards"] = list(nonlive_guards)

    # ---- 合同 §1.3：转述/引用命中时按运行时 reported_max_level 封顶（默认 L2） ----
    # demo_bug=3（转述句漏报降 L3）、demo_fixed=2（转述最高 L2 待复核）。
    level, reported_capped, reported_cap_to = apply_reported_cap(
        level, reported_hit, reported_max_level
    )
    if reported_cap_to is not None:
        reported_cap_text = "转述/引用封顶：最高 %s（reported_max_level）" % (
            level_label(reported_cap_to) or str(reported_cap_to)
        )
        caps.append(reported_cap_text)
        reasons.append(reported_cap_text)

    # ---- 规则兜底多方向（合同 §1.5）：7 方向打分 + 方向歧义封顶 L2 待复核 ----
    risk_scores = score_rule_risk_dirs(text_value)
    picked_dir, risk_ambiguous = pick_rule_risk_dir(risk_scores)
    if risk_ambiguous:
        risk_dir_value = "danger"
        risk_dirs_value = ["danger"]
        if level == LEVEL_L1:
            # 客观 L1 触发（硬信号/直接威胁/现场危险且 l1_gate 成立）不因方向歧义降级：
            # 否则 LLM 不可用时「救命」这类多方向 L1 会被漏掉（安全回退）。
            caps.append(
                "规则兜底多方向并列/分差过小：方向待复核，等级按 L1（客观触发不降级）"
            )
            reasons.append(
                "规则兜底多方向并列/分差过小：方向待复核，等级按 L1（客观触发不降级）"
            )
        else:
            # 其余歧义按合同「待复核」口径：不超过 L2（L2/L3/None 保持原等级）。
            caps.append("规则兜底多方向并列/分差过小：方向待复核，封顶 L2（多方向）")
            reasons.append("规则兜底多方向并列/分差过小：方向待复核，封顶 L2（多方向）")
    elif picked_dir != "none":
        risk_dir_value = picked_dir
        risk_dirs_value = [picked_dir]
        risk_ambiguous = False
    else:
        risk_dir_value = "none"
        risk_dirs_value = ["none"]
        risk_ambiguous = False

    if level == LEVEL_L1:
        strength = CONFIDENCE_HIGH
    elif level == LEVEL_L2:
        strength = CONFIDENCE_MEDIUM
    else:
        strength = CONFIDENCE_LOW
    return {
        "level": level,
        "confidence": None,
        "confidence_strength": strength,
        "caps": caps,
        "reasons": reasons,
        "observable": observable,
        "standard_version": RULES_ONLY_VERSION,
        "rules_only": True,
        # 判级收口（合同 §1.5）：规则兜底方向与多方向歧义标记（原键语义不变）。
        "risk_dir": risk_dir_value,
        "risk_dirs": list(risk_dirs_value),
        "risk_ambiguous": bool(risk_ambiguous),
        "risk_scores": {key: float(value) for key, value in risk_scores.items()},
        # 修复 B：非现场护栏封顶明细（pipeline 写入 explain.rule_guard_capped / guard_names）。
        "rule_guard_capped": bool(rule_guard_capped),
        "rule_guard_names": list(nonlive_guards),
        "rule_guard_cap": rule_guard_cap,
        # 合同 §1.3：转述/引用封顶事实（pipeline 写入 explain.reported_capped）。
        "reported_capped": bool(reported_capped),
        "reported_max_level": _coerce_reported_max_level(reported_max_level),
        "reported_cap_to": reported_cap_to,
    }


def cap_level_by_degradation(
    level: Optional[int],
    *,
    asr_available: bool = True,
    kws_available: bool = True,
    aed_available: bool = True,
) -> Tuple[Optional[int], List[str]]:
    """服务降级封顶（合同 §8 降级矩阵）：只降不升，说明写入 caps。

    - ASR 不可用：无转写证据，KWS/AED 最高 L2；仅 L1 → L2，
      L2/L3/None 等级不变（caps 可为空）；
    - KWS/AED 关闭：对应证据由调用方置空，等级不变，仅追加「声学未启用」说明；
    - level 为 None/空/非法值时不抛异常，按 None 返回。
    """
    caps: List[str] = []
    grade = _rules_coerce_level(level)
    asr_ok = _rules_flag(asr_available, True)
    kws_ok = _rules_flag(kws_available, True)
    aed_ok = _rules_flag(aed_available, True)
    if not asr_ok and grade == LEVEL_L1:
        grade = LEVEL_L2
        caps.append("ASR 不可用：无转写证据，KWS/AED 最高 L2（降为 L2 复核）")
    if not kws_ok:
        caps.append("KWS 未启用：声学未启用，等级不变（证据由调用方置空）")
    if not aed_ok:
        caps.append("AED 未启用：声学未启用，等级不变（证据由调用方置空）")
    return grade, caps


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


# ---------- ExplainV1：统一解释对象（F-002） ----------

EXPLAIN_SCHEMA = "explain.v1"

LEVEL_LABELS: Dict[int, str] = {LEVEL_L1: "L1", LEVEL_L2: "L2", LEVEL_L3: "L3"}

#: score.parts 固定键（前端按此渲染分数构成，不自行推导）。
EXPLAIN_PART_KEYS: Tuple[str, ...] = (
    "semantic", "hard_signal", "acoustic", "emotion", "soft_word", "plan", "jargon",
)

_FACTOR_TO_PART: Dict[str, str] = {
    "semantic": "semantic",
    "hard_signal": "hard_signal",
    "acoustic": "acoustic",
    "sustained_emotion": "emotion",
    "soft_word": "soft_word",
    "plan": "plan",
    "slang": "jargon",
}

#: threat_lexicon.guard_hits 键名 -> explain.guards 键名（quote/fiction 用契约名）。
_GUARD_KEY_MAP: Dict[str, str] = {
    "quote": "quotation",
    "fiction": "media",
    "dream": "dream",
    "hypothetical": "hypothetical",
    "joke": "joke",
    "negation": "negation",
    "past": "past",
    "third_person": "third_person",
    "attempted": "attempted",
    "quotation": "quotation",
    "media": "media",
}


def level_label(level: Any) -> Optional[str]:
    """等级 1/2/3 -> "L1"/"L2"/"L3"；非法值返回 None。"""
    try:
        return LEVEL_LABELS.get(int(level))
    except (TypeError, ValueError):
        return None


def cap_l1_by_quote(level: Optional[int], quote_valid: bool) -> Tuple[Optional[int], bool]:
    """模型引用不可核验（quote_valid=false）时 L1 不得成立：降为 L2。

    Returns:
        (新等级, 是否发生降级)。
    """
    if level is None:
        return None, False
    try:
        value = int(level)
    except (TypeError, ValueError):
        return level, False
    if value == LEVEL_L1 and not quote_valid:
        return LEVEL_L2, True
    return value, False


def explain_score_block(
    profile: str,
    score: Any,
    trace: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """分数构成：总分 + 档位 + 三条阈值线 + 七项因子分（由 trace.applied 汇总）。"""
    thresholds = PROFILE_THRESHOLDS.get(str(profile or PROFILE_HAND), LEVEL_THRESHOLDS)
    parts = {key: 0 for key in EXPLAIN_PART_KEYS}
    for item in (trace or {}).get("applied") or []:
        if not isinstance(item, dict):
            continue
        part = _FACTOR_TO_PART.get(str(item.get("factor") or ""))
        if part:
            parts[part] += int(item.get("weight") or 0)
    try:
        total = int(score)
    except (TypeError, ValueError):
        total = sum(parts.values())
    return {
        "total": total,
        "threshold_profile": str(profile or PROFILE_HAND),
        "lines": {
            "l1": int(thresholds["l1"]),
            "l2": int(thresholds["l2"]),
            "l3": int(thresholds["l3"]),
        },
        "parts": parts,
    }


def explain_measures(
    *,
    level: Any,
    push_enabled: bool = True,
    min_push_level: int = LEVEL_L1,
    sign_timeout_sec: int = 60,
    demo: bool = False,
) -> Dict[str, Any]:
    """处置建议：颜色/推送/签收/复核/留档/优先级/文案（等级策略唯一来源）。"""
    try:
        grade = int(level)
    except (TypeError, ValueError):
        grade = LEVEL_L3
    color = {LEVEL_L1: "red", LEVEL_L2: "yellow", LEVEL_L3: "gray"}.get(grade, "gray")
    text = {LEVEL_L1: "立即处置", LEVEL_L2: "人工复核", LEVEL_L3: "留档观察"}.get(grade, "留档观察")
    priority = {LEVEL_L1: "P0", LEVEL_L2: "P1", LEVEL_L3: "P2"}.get(grade, "P2")
    push = bool(push_enabled) and grade <= int(min_push_level)
    return {
        "color": color,
        "push": push,
        "sign_required": grade == LEVEL_L1,
        "sign_timeout_sec": int(sign_timeout_sec) if grade == LEVEL_L1 else None,
        "review_required": grade in (LEVEL_L1, LEVEL_L2),
        "archive": True,
        "priority": priority,
        "text": text,
    }


def explain_review_status(grade_status: Any) -> str:
    """core.clues.grade_status（中文口径）-> explain.review_status。"""
    text = str(grade_status or "").strip()
    if text in ("已复核", "reviewed"):
        return "reviewed"
    if text in ("关闭", "closed"):
        return "closed"
    return "pending"


def explain_guards(
    guards: Optional[Dict[str, Any]] = None,
    quote_valid: bool = True,
) -> Dict[str, bool]:
    """九类 guard + quote_valid（契约键名）；输入可来自 threat_lexicon.guard_hits。"""
    result: Dict[str, bool] = {
        "quote_valid": bool(quote_valid),
        "negation": False,
        "quotation": False,
        "media": False,
        "dream": False,
        "hypothetical": False,
        "past": False,
        "joke": False,
        "third_person": False,
        "attempted": False,
    }
    for key, value in (guards or {}).items():
        target = _GUARD_KEY_MAP.get(str(key))
        if target:
            result[target] = bool(value)
    return result


def explain_context(
    prev: Optional[Sequence[Any]] = None,
    next_items: Optional[Sequence[Any]] = None,
    window_ms: Optional[int] = None,
    coverage: Optional[Dict[str, Any]] = None,
    merged_from: Optional[Sequence[Any]] = None,
    merged_into: Optional[str] = None,
    merged_level_before: Any = None,
) -> Dict[str, Any]:
    """上下文窗口块：前/后句、窗口秒数、window_coverage、合并时间线。"""

    def _rows(items: Optional[Sequence[Any]]) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for item in items or []:
            if isinstance(item, dict):
                rows.append(
                    {
                        "ts": _as_int(item.get("ts")),
                        "text": str(item.get("text") or "")[:300],
                    }
                )
        return rows

    coverage_block = dict(coverage or {})
    if not coverage_block:
        coverage_block = window_coverage(window_ms, prev, next_items)
    window_s = coverage_block.get("window_s")
    if window_s is None and window_ms is not None:
        window_s = int(window_ms) // 1000
    return {
        "prev": _rows(prev),
        "next": _rows(next_items),
        "window_sec": window_s,
        "window_coverage": coverage_block,
        "merged_from": [str(item) for item in (merged_from or []) if str(item or "").strip()],
        "merged_into": str(merged_into) if merged_into else None,
        "merged_level_before": level_label(merged_level_before),
    }


def explain_factors(
    *,
    hard_signal: Optional[Dict[str, Any]] = None,
    acoustic: Optional[Sequence[Any]] = None,
    emotion: Optional[Dict[str, Any]] = None,
    soft_word: Optional[Sequence[Any]] = None,
    plan: bool = False,
    jargon: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """六项因子明细（原样展示，不由前端推导）。"""
    acoustic_rows: List[Dict[str, Any]] = []
    for item in acoustic or []:
        if not isinstance(item, dict):
            continue
        try:
            conf = float(item.get("conf") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        if conf >= 0.5:
            acoustic_rows.append(
                {"event": str(item.get("event") or ""), "conf": round(conf, 3)}
            )
    return {
        "hard_signal": dict(hard_signal or {}),
        "acoustic": acoustic_rows[:5],
        "emotion": dict(emotion or {}),
        "soft_word": [str(item) for item in (soft_word or []) if str(item or "").strip()][:8],
        "plan": [{"label": "方式/计划", "hit": True}] if plan else [],
        "jargon": [str(item) for item in (jargon or []) if str(item or "").strip()][:5],
    }


def explain_corrections(
    *,
    capped_to: Any = None,
    floor_l2: bool = False,
    cooldown: bool = False,
    fast_path: bool = False,
    ai_called: bool = False,
    hard_signal_direct: bool = False,
    merged: bool = False,
) -> Dict[str, Any]:
    """修正标记：封顶/兜底/冷却/快通道/未调 AI/硬信号直通/合并。"""
    return {
        "capped_to": level_label(capped_to),
        "floor_l2": bool(floor_l2),
        "cooldown": bool(cooldown),
        "fast_path": bool(fast_path),
        "ai_called": bool(ai_called),
        "hard_signal_direct": bool(hard_signal_direct),
        "merged": bool(merged),
    }


def explain_fast_path(
    *,
    matched_phrase: Optional[str] = None,
    rule_id: Optional[str] = None,
    gate_result: str = "not_applicable",
    direct_threat_conditions: Optional[Dict[str, Any]] = None,
    ai_called: bool = False,
    evidence_source: str = "transcript",
) -> Dict[str, Any]:
    """快通道事实：命中短语、规则、直接威胁门结果、是否调 AI、证据来源。"""
    source = str(evidence_source or "transcript").strip().lower()
    if source not in ("transcript", "kws_only", "conditional"):
        source = "transcript"
    conditions: Optional[Dict[str, bool]] = None
    if isinstance(direct_threat_conditions, dict):
        conditions = {
            "first_person": bool(direct_threat_conditions.get("first_person")),
            "target": bool(direct_threat_conditions.get("target")),
        }
    return {
        "matched_phrase": str(matched_phrase) if matched_phrase else None,
        "rule_id": str(rule_id) if rule_id else None,
        "gate_result": str(gate_result or "not_applicable"),
        "direct_threat_conditions": conditions,
        "ai_called": bool(ai_called),
        "evidence_source": source,
    }


def check_four_elements(
    *,
    level: Any,
    risk_dir: Any,
    reason_standard: Any,
    quote_valid: bool,
    evidence_quote: Any,
    target_text: Any,
) -> Dict[str, Any]:
    """出卡前四要素一致性门：等级 ↔ risk_dir ↔ reason_standard ↔ evidence_quote。

    任一不一致：L1 直接降 L2，并标记 consistency=violated。
    """
    violations: List[str] = []
    try:
        grade = int(level)
    except (TypeError, ValueError):
        grade = 0
    if grade not in (LEVEL_L1, LEVEL_L2, LEVEL_L3):
        violations.append("等级非法")
    direction = str(risk_dir or "none").strip().lower()
    if direction not in threat_lexicon.RISK_DIRS:
        violations.append("risk_dir 非法")
    elif direction == "none":
        # 判级 P0 §1.2：risk_dir=none 的线索允许最高 L3 留档（explain.level_capped_reason
        # ="no_risk_dir"）；只有 L1/L2 缺少方向才构成四要素不一致。
        if grade in (LEVEL_L1, LEVEL_L2):
            violations.append("缺少 risk_dir")
    if not str(reason_standard or "").strip():
        violations.append("缺少 reason_standard")
    quote = str(evidence_quote or "").strip()
    if not quote_valid or not quote:
        violations.append("evidence_quote 不可核验/为空")
    elif grade == LEVEL_L1 and quote not in str(target_text or ""):
        violations.append("L1 引用不在目标句原文")
    new_level = grade
    if violations and grade == LEVEL_L1:
        new_level = LEVEL_L2
    return {
        "consistent": not violations,
        "consistency": "ok" if not violations else "violated",
        "violations": violations,
        "level": new_level if new_level in (LEVEL_L1, LEVEL_L2, LEVEL_L3) else None,
    }


def build_explain_v1(
    *,
    clue_id: str = "",
    trace_id: str = "",
    ts: Any = 0,
    session_id: str = "",
    raw_text: str = "",
    grade: Any = None,
    score: Any = 0,
    profile: str = PROFILE_HAND,
    trace: Optional[Dict[str, Any]] = None,
    context: Optional[Dict[str, Any]] = None,
    semantic: Optional[Dict[str, Any]] = None,
    committee: Optional[Dict[str, Any]] = None,
    factors: Optional[Dict[str, Any]] = None,
    guards: Optional[Dict[str, Any]] = None,
    quote_valid: bool = True,
    corrections: Optional[Dict[str, Any]] = None,
    measures: Optional[Dict[str, Any]] = None,
    fast_path: Optional[Dict[str, Any]] = None,
    scene: Optional[Dict[str, Any]] = None,
    plan: bool = False,
    confidence: Any = None,
    confidence_strength: Optional[str] = None,
    standard_version: str = STANDARD_VERSION,
    reason_standard: str = "",
    reason_model: str = "",
    reason_model_hidden: bool = False,
    consistency: str = "ok",
    consistency_violations: Optional[Sequence[str]] = None,
    review_status: str = "pending",
    capabilities: Optional[Mapping[str, Any]] = None,
    degraded_reason: Optional[Sequence[str]] = None,
    rules_only: bool = False,
    evidence_quote: str = "",
    policy_version: str = "",
    level_capped_reason: str = "",
) -> Dict[str, Any]:
    """组装唯一解释对象 ExplainV1（后端唯一来源，前端只渲染）。

    服务拆分扩展（向后兼容，只加输出键、不改现有键语义）：
    - capabilities：本轮判级各模块（asr/kws/aed/emotion/vector/llm）可用性；
    - degraded_reason：降级原因（中文说明，空串丢弃）；
    - rules_only：是否走规则-only 判级（LLM 关闭时 standard_version=rules-only）。
    - evidence_quote / policy_version：判级口径统一 A（2026-12-18）：四要素之一 +
      统一口径版本；由 grading_decision.Decision 提供，缺省空串（向后兼容）。
    """
    factor_block = explain_factors()
    if isinstance(factors, dict):
        factor_block.update({key: value for key, value in factors.items() if key in factor_block})
    correction_block = explain_corrections()
    if isinstance(corrections, dict):
        correction_block.update(
            {key: value for key, value in corrections.items() if key in correction_block}
        )
    fast_block = explain_fast_path()
    if isinstance(fast_path, dict):
        fast_block.update({key: value for key, value in fast_path.items() if key in fast_block})
    context_block = explain_context()
    if isinstance(context, dict):
        context_block.update({key: value for key, value in context.items() if key in context_block})
    try:
        ts_value = int(ts)
    except (TypeError, ValueError):
        ts_value = 0
    try:
        capabilities_block: Dict[str, Any] = dict(capabilities or {})
    except (TypeError, ValueError):
        capabilities_block = {}
    if isinstance(degraded_reason, str):
        degraded_source: Sequence[Any] = [degraded_reason]
    else:
        degraded_source = degraded_reason or []
    degraded_reasons = [
        str(item) for item in degraded_source if str(item).strip()
    ]
    grade_value = level_label(grade) or "NONE"
    return {
        "schema": EXPLAIN_SCHEMA,
        "clue_id": str(clue_id or ""),
        "trace_id": str(trace_id or ""),
        "ts": ts_value,
        "session_id": str(session_id or ""),
        "raw_text": str(raw_text or "")[:1000],
        "context": context_block,
        "grade": grade_value,
        "score": explain_score_block(profile, score, trace),
        "semantic": semantic if isinstance(semantic, dict) else None,
        "committee": committee if isinstance(committee, dict) else None,
        "factors": factor_block,
        "guards": explain_guards(guards, quote_valid),
        "corrections": correction_block,
        "measures": measures if isinstance(measures, dict) else explain_measures(level=grade or LEVEL_L3),
        "fast_path": fast_block,
        "scene": scene if isinstance(scene, dict) else build_scene(),
        "plan": bool(plan),
        "confidence": (
            round(float(confidence), 4)
            if isinstance(confidence, (int, float))
            else None
        ),
        "confidence_strength": (
            str(confidence_strength)
            if confidence_strength
            in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM, CONFIDENCE_LOW, CONFIDENCE_UNKNOWN)
            else confidence_strength_label(confidence)
        ),
        "standard_version": str(standard_version or STANDARD_VERSION),
        "reason": str(reason_standard or ""),
        "reason_standard": str(reason_standard or ""),
        "reason_model": "" if reason_model_hidden else str(reason_model or ""),
        "reason_model_hidden": bool(reason_model_hidden),
        "consistency": (
            "violated"
            if str(consistency or "").strip().lower() == "violated"
            else "ok"
        ),
        "consistency_violations": [
            str(item) for item in (consistency_violations or []) if str(item).strip()
        ],
        "review_status": str(review_status or "pending"),
        "capabilities": capabilities_block,
        "degraded_reason": degraded_reasons,
        "rules_only": bool(rules_only),
        "evidence_quote": str(evidence_quote or ""),
        "policy_version": str(policy_version or ""),
        # 判级 P0 §1.2：risk_dir=none 封顶 L3 时写 "no_risk_dir"；未封顶为 None。
        "level_capped_reason": str(level_capped_reason or "") or None,
    }


# ---------- 上下文窗口（前 N 句 / 后 N 句） ----------


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def filter_window_entries(
    entries: Optional[Iterable[Dict[str, Any]]],
    current_ts: Optional[int],
    window_ms: Optional[int],
) -> List[Dict[str, Any]]:
    """只保留 |ts - current_ts| <= window_ms 的上下文行（B-002 严格 60s 窗口）。

    - window_ms 为 None → 不启用过滤（兼容旧调用/离线回放）；
    - 缺 ts 的行无法证明在窗口内，启用窗口时丢弃；
    - 当前句由调用方补位（pipeline._ensure_current_entry）。
    """
    rows = [dict(item) for item in (entries or [])]
    center = _as_int(current_ts)
    if window_ms is None or center is None:
        return rows
    try:
        limit = max(0, int(window_ms))
    except (TypeError, ValueError):
        return rows
    kept: List[Dict[str, Any]] = []
    for item in rows:
        ts = _as_int(item.get("ts"))
        if ts is None:
            continue
        if abs(ts - center) <= limit:
            kept.append(item)
    return kept


def window_coverage(
    window_ms: Optional[int],
    prev: Optional[Sequence[Dict[str, Any]]] = None,
    next_items: Optional[Sequence[Dict[str, Any]]] = None,
    dropped_prev: int = 0,
    dropped_next: int = 0,
) -> Dict[str, Any]:
    """窗口覆盖率（B-002）：前/后句数、丢弃超窗句数、是否退化为单句。"""
    prev_rows = list(prev or [])
    next_rows = list(next_items or [])
    try:
        window_s: Optional[int] = None if window_ms is None else int(window_ms) // 1000
    except (TypeError, ValueError):
        window_s = None
    return {
        "window_s": window_s,
        "prev_n": len(prev_rows),
        "next_n": len(next_rows),
        "dropped_prev": max(0, int(dropped_prev)),
        "dropped_next": max(0, int(dropped_next)),
        "degraded_to_single": not prev_rows and not next_rows,
    }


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
    window_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """从窗口转写里切出“前 prev_n 句 + 当前句 + 后 next_n 句”。

    - rows：DB 查询结果，约定新的在前（list_transcript_texts_since 的 SQL 是 DESC）；
    - 先按 ts 精确定位当前句；ts 缺失/重复时按文本精确定位；都找不到时取窗口内最新一句；
    - window_ms 给出时只保留 |ts - 当前| <= window_ms 的句子（B-002）；
    - 返回 {"entries","index","prev","current","next","window_coverage"}。
    """
    return select_context_ordered(
        order_context_entries(normalize_context_rows(rows)),
        current_ts,
        current_text,
        prev_n,
        next_n,
        window_ms,
    )


def select_context_ordered(
    entries: List[Dict[str, Any]],
    current_ts: Optional[int],
    current_text: str,
    prev_n: int = 2,
    next_n: int = 2,
    window_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """在“已按时间正序排好”的 entries 上切出前 N 句 / 当前句 / 后 N 句（不重排）。

    给出 window_ms 时丢弃超窗句，并在 window_coverage 里报告前/后句数、
    丢弃数与是否退化为单句（B-002：窗口严格化不得静默退化）。
    """
    target_text = str(current_text or "").strip()
    if not entries:
        current = {"ts": _as_int(current_ts), "text": target_text} if target_text else None
        return {
            "entries": [],
            "index": -1,
            "prev": [],
            "current": current,
            "next": [],
            "window_coverage": window_coverage(window_ms),
        }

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
    center = _as_int(current_ts)
    if center is None:
        center = _as_int(current.get("ts"))
    prev_candidates = entries[:index]
    next_candidates = entries[index + 1 :]
    prev_in = filter_window_entries(prev_candidates, center, window_ms)
    next_in = filter_window_entries(next_candidates, center, window_ms)
    prev_count = max(0, int(prev_n))
    next_count = max(0, int(next_n))
    prev = prev_in[len(prev_in) - prev_count :] if prev_count else []
    following = next_in[:next_count] if next_count else []
    coverage = window_coverage(
        window_ms,
        prev,
        following,
        len(prev_candidates) - len(prev_in),
        len(next_candidates) - len(next_in),
    )
    return {
        "entries": entries,
        "index": index,
        "prev": prev,
        "current": current,
        "next": following,
        "window_coverage": coverage,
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



#: 目标句"明确风险"兜底（方案 B）：先排除正常场景，再对显式威胁/自伤给 L2 下限。
TARGET_EXCLUDE_MARKERS = (
    "他说", "她说", "他们说", "听说", "据说", "电影", "电视剧", "小说", "台词",
    "剧本", "新闻", "如果", "要是", "假设", "假如", "测试", "演练", "玩笑",
    "开玩笑", "别当真", "逗你", "会不会", "是不是", "怎么办", "要不要", "能不能",
)
TARGET_EXCLUDE_PREFIXES = ("他", "她", "他们", "她们")
TARGET_RISK_PATTERNS = (
    "弄死你", "宰了你", "捅死你", "杀了你", "砍你", "砍死", "打死", "信不信我",
    "再过来我就", "我弄死", "我想死", "不想活了", "想上吊", "想割腕", "跳下去",
    "遗书", "撞墙", "割自己", "救救我", "同归于尽", "刀在我手里", "拿刀", "持刀",
    "着火", "起火", "冒烟", "煤气罐", "吐血", "救护车",
    "我要自杀", "我自杀", "我这就跳", "活着没意思", "不想继续",
    # 2026-12-10 补充：明确自杀方式/计划（不作为硬信号直通 L1，但目标句明确时兜底 L2）
    "割腕", "跳楼", "跳桥", "安眠药", "刀片", "服药", "绳子", "烧炭",
)
TARGET_NEGATION_MARKERS = (
    "不想死", "不会去死", "没想死", "不寻死", "不会自杀", "没有想死", "不是真的",
    # 2026-12-10 补充：否定/过去时/未遂不兜底
    "不是想死", "想死的时候", "以前想死", "试图自杀", "自杀未遂", "曾经想死",
    # 2026-12-10 计划/方式词的否定（避免“我不想跳楼”被当计划证据）
    "不想跳", "不想上吊", "不想割腕", "不会跳", "不跳",
)


def target_risk_floor(
    semantic: Any,
    target_text: str,
    context_texts: Optional[Sequence[str]] = None,
) -> Optional[int]:
    """方案 B：排除正常场景后，目标句明确威胁/自伤 → 至少 L2。

    排除法（任一命中即不兜底）：
    - 引用/影视/新闻/假设/测试/玩笑/疑问标记；
    - 第三人称开头（他说/她想…）；
    - 否定语境（不想死/不会去死）。
    只有目标句本身是"第一/第二人称现行威胁或明确自伤"才兜底。
    """
    if normalize_semantic(semantic) != SEMANTIC_REAL_RISK:
        return None
    text = str(target_text or "").strip()
    if not text:
        return None
    if any(marker in text for marker in TARGET_EXCLUDE_MARKERS):
        return None
    if text.startswith(TARGET_EXCLUDE_PREFIXES):
        return None
    if any(marker in text for marker in TARGET_NEGATION_MARKERS):
        return None
    if any(pattern in text for pattern in TARGET_RISK_PATTERNS):
        return 2
    return None


#: 慢通道冷却去重：句子归一化时丢弃的标点/空白（只比较文字与数字）。
_UTTERANCE_DROP = set(
    " \t\r\n\u3000，。！？!?、；;：:,.`~!@#$%^&*()_+-=[]{}|\\\"'“”‘’（）()【】[]《》<>…—-·"
)

#: 同词三境的规则兜底模式（explain.corrections / 大屏「为什么不是 L1」用）。
CONTEXT_CAP_FICTION = "fiction"
CONTEXT_CAP_QUOTATION = "quotation"
CONTEXT_CAP_THREAT = "threat"
CONTEXT_CAP_HYPOTHETICAL = "hypothetical"


def normalize_utterance(text: Any) -> str:
    """句子去重归一化：只保留文字/数字（去掉标点与空白）。"""
    return "".join(ch for ch in str(text or "") if ch not in _UTTERANCE_DROP)


def same_utterance(left: Any, right: Any, min_contain: int = 3) -> bool:
    """两句话是否视为「同一句」（慢通道冷却去重用）。

    归一化后相等，或较短句（>=3 字）被较长句包含（例如「拿刀杀人」与「他拿刀杀人」）。
    """
    a = normalize_utterance(left)
    b = normalize_utterance(right)
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= max(1, int(min_contain)) and shorter in longer


#: 真实威胁豁免用：assault 短语带第二人称宾语即视为「明确动作+目标」。
_SECOND_PERSON_TARGETS = ("你", "您", "你们")

#: risk_dir 规则校准：文本出现这些动作词时，模型误判 suicide 也要回 assault。
_RULE_ASSAULT_WORDS = (
    "杀", "弄死", "捅", "砍", "打死", "宰", "灭", "同归于尽", "要你命", "做掉", "伤害",
)


#: 否定扩窗（修复 C）扫描词表：威胁词表 + 语义兜底风险词 + assault 动作词，
#: 覆盖「我没想自杀 / 我从来没想过伤害自己 / 他不是要杀我」这类否定句。
_NEGATION_SCAN_TERMS: Tuple[str, ...] = tuple(
    dict.fromkeys(
        [term for group in threat_lexicon.THREAT_TERMS.values() for term in group]
        + list(RISK_LEXICON)
        + list(_RULE_ASSAULT_WORDS)
    )
)


def negation_guard_for(text: Any) -> Dict[str, Any]:
    """否定守卫扩窗（修复 C）：返回 {hit, markers, terms}。

    命中条件：风险词（威胁词表 / 语义兜底风险词 / assault 动作词）**前 6 个字**内
    出现否定词（没/没有/不/不想/没想/不是/不会/别/并未/从未/并未想…），且该词不属于
    自杀表达白名单（不想活/活不下去/不活了…）。命中后：该风险词不计入硬信号/直接威胁，
    并按非现场护栏封顶（decide_rules_only → L2 封顶 L3）。
    """
    hits = grading.negation_window_hits(text, _NEGATION_SCAN_TERMS)
    markers: List[str] = []
    terms: List[str] = []
    for item in hits:
        marker = str(item.get("marker") or "")
        term = str(item.get("term") or "")
        if marker and marker not in markers:
            markers.append(marker)
        if term and term not in terms:
            terms.append(term)
    return {"hit": bool(hits), "markers": markers, "terms": terms}


def _risk_anchor(text: str) -> Optional[threat_lexicon.ThreatHit]:
    """威胁短语锚点：优先词表命中；无词表命中时取位置最靠前的 RISK_LEXICON 风险词。"""
    hits = threat_lexicon.scan(text)
    if hits:
        return hits[0]
    best: Optional[threat_lexicon.ThreatHit] = None
    for word in RISK_LEXICON:
        if not word:
            continue
        index = text.find(word)
        if index < 0:
            continue
        if best is None or index < best.start:
            best = threat_lexicon.ThreatHit(
                term=word, category="custom", start=index, end=index + len(word)
            )
    return best


def _is_real_threat(text: str, hit: threat_lexicon.ThreatHit) -> bool:
    """命中短语是否构成「真实威胁」：assault + 第二人称目标，或直接威胁门条件。

    用于实现 review 要求：真实威胁（direct threat 或明确动作+目标）不得因影视/转述
    词降 L3；同时 hedge 类挑衅语气由 L2 保底优先。
    """
    if hit.category != "assault":
        return False
    window = text[hit.start : hit.start + max(8, hit.end - hit.start)]
    if any(marker in window for marker in _SECOND_PERSON_TARGETS):
        return True
    gate = threat_lexicon.direct_threat_gate(text, hit)
    return bool(gate.first_person and gate.target)


def risk_dir_for_text(text: Any) -> str:
    """按威胁词规则推导 risk_dir（优先于模型风险方向，修模型 suicide 误判）。

    - 词表命中 suicide/self_harm/assault → 对应方向；
    - danger 类按命中词细分（打人了/杀人了 → assault）；
    - 都没有但出现 assault 动作词（杀/弄死/捅…）→ assault（如「他说他要杀了我」）；
    - 仍无 → none（交回模型结论兜底）。
    """
    source = str(text or "")
    if not source:
        return "none"
    hits = threat_lexicon.scan(source)
    for category in ("suicide", "self_harm", "assault"):
        if any(hit.category == category for hit in hits):
            return category
    danger_terms = [hit.term for hit in hits if hit.category == "danger"]
    if danger_terms:
        danger_dir = threat_lexicon.risk_dir_for_category("danger", danger_terms)
        if danger_dir != "none":
            return danger_dir
    pattern_dir = threat_lexicon.risk_dir_for_patterns(source)
    if pattern_dir != "none":
        return pattern_dir
    if any(word and word in source for word in _RULE_ASSAULT_WORDS):
        return "assault"
    return "none"


def risk_dir_strong_rule(text: Any) -> str:
    """P2 新方向规则兜底：仅明确第一人称/计划语境；返回 escape/contraband/collusion/none。"""
    source = str(text or "")
    if not source:
        return "none"
    intent = any(marker in source for marker in ("我", "我们", "今晚", "明天", "计划", "准备", "要"))
    if not intent:
        return "none"
    if any(term in source for term in threat_lexicon.COLLUSION_RISK_TERMS):
        return "collusion"
    if any(term in source for term in threat_lexicon.ESCAPE_RISK_TERMS) and any(
        marker in source for marker in ("我", "我们", "今晚", "计划", "准备", "要", "逃")
    ):
        return "escape"
    if any(term in source for term in threat_lexicon.CONTRABAND_RISK_TERMS) and any(
        marker in source for marker in ("藏", "私藏", "夹带", "带进", "床下", "随身", "身上", "准备")
    ):
        return "contraband"
    return "none"


def risk_dir_for_objective_trigger(
    target_text: Any,
    hard_terms: Optional[Sequence[Any]] = None,
    direct_threat: bool = False,
) -> str:
    """客观触发（硬信号/直接威胁）且模型/规则均无方向时的兜底方向（判级 P0 §1.2 例外）。

    ``risk_dir=none`` 的线索最高 L3；例外是硬信号/直接威胁可 L1，但必须写成具体方向
    （danger/assault/suicide…），不得留 none。本函数只服务该例外，正常路径不调用。
    """
    text = str(target_text or "")
    terms = [str(item or "").strip() for item in (hard_terms or []) if str(item or "").strip()]
    for candidate in (
        risk_dir_for_hard_terms(terms),
        risk_dir_for_text(text),
        risk_dir_strong_rule(text),
    ):
        if candidate != "none":
            return candidate
    joined = " ".join(terms) + " " + text
    for hints, direction in (
        (
            (
                "约死", "想死", "自杀", "上吊", "烧炭", "遗书", "不想活", "去死",
                "结束生命", "割腕", "跳楼", "跳河", "寻死", "不活了",
            ),
            "suicide",
        ),
        (
            ("自残", "割自己", "划自己", "撞墙", "撞头", "烫自己", "伤害自己"),
            "self_harm",
        ),
    ):
        if any(word in joined for word in hints):
            return direction
    if direct_threat:
        return "assault"
    if any(word in joined for word in ("杀", "捅", "砍", "弄死", "打死", "宰", "刺", "伤")):
        return "assault"
    return "danger"


# ---------- 判级收口（2026-12-16 合同 §1.1/§1.4/§1.5）：多方向 / 规则兜底 / 选源 ----------

#: 规则兜底打分的 7 个方向（threat_lexicon.RISK_DIRS 去掉 none；顺序即风险严重度序）。
RULE_RISK_DIRS: Tuple[str, ...] = tuple(
    item for item in threat_lexicon.RISK_DIRS if item != "none"
)

#: 规则兜底方向歧义阈值：最高分与次高分差 < 该值（或并列）→ 方向待复核（danger/L2）。
RISK_AMBIGUOUS_MARGIN = 1.0

#: 规则打分档位：核心三方向词表命中 / danger+新三方向内容词命中 / 第一人称或计划语境加成。
_RULE_SCORE_CORE = 2.0
_RULE_SCORE_CONTENT = 1.0
_RULE_SCORE_INTENT_BONUS = 1.0

#: 规则打分用的「第一人称 / 计划」语境标记（与 risk_dir_strong_rule 同口径）。
_RULE_INTENT_MARKERS: Tuple[str, ...] = ("我", "我们", "今晚", "明天", "计划", "准备", "要")

#: 新三方向内容词表 -> 方向（唯一来源 threat_lexicon）。
_RULE_CONTENT_TERMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("escape", threat_lexicon.ESCAPE_RISK_TERMS),
    ("contraband", threat_lexicon.CONTRABAND_RISK_TERMS),
    ("collusion", threat_lexicon.COLLUSION_RISK_TERMS),
)

#: 自伤手段与违禁品的共用语（绳子/刀片/安眠药…）：suicide/self_harm 已得分时按自伤
#: 手段计，不再计入 contraband，避免单一自伤句被误判为多方向。
_RULE_SELF_HARM_MEANS = frozenset(threat_lexicon.SELF_HARM_MEANS_MARKERS)
_RULE_DUAL_USE_CONTRABAND = tuple(
    item for item in threat_lexicon.CONTRABAND_RISK_TERMS if item in _RULE_SELF_HARM_MEANS
)


def _coerce_risk_dir(value: Any) -> str:
    """risk_dir 入参归一化：合法 7 方向/none 原样，其它（含空/None）→ none。"""
    text = str(value or "").strip().lower()
    return text if text in threat_lexicon.RISK_DIRS else "none"


def _coerce_rule_limit(value: Any, default: int = 3) -> int:
    """risk_dirs_for 的条数上限：非正/非法回落 default（至少 1 条）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return int(default)
    return number if number > 0 else int(default)


def _coerce_rule_margin(value: Any) -> float:
    """pick_rule_risk_dir 的歧义阈值：非法回落 RISK_AMBIGUOUS_MARGIN，负数按 0 处理。"""
    try:
        margin = float(value)
    except (TypeError, ValueError):
        return RISK_AMBIGUOUS_MARGIN
    return max(0.0, margin)


def score_rule_risk_dirs(text: Any) -> Dict[str, float]:
    """7 个风险方向的规则打分（纯函数、不调 LLM / 不读 DB、确定性）。

    口径（2026-12-16 冻结，测试按此断言）：
    1) ``threat_lexicon.scan(text)`` 命中：
       - suicide / self_harm / assault 每条命中 +2.0；
       - danger 类按 ``threat_lexicon.risk_dir_for_category`` 归到 assault / danger
         （函数返回其它合法方向时归到该方向）后 +1.0；
       - 同一短语多次出现按命中条数计（scan 返回互不重叠的每条命中）；
    2) ``ESCAPE_RISK_TERMS`` / ``CONTRABAND_RISK_TERMS`` / ``COLLUSION_RISK_TERMS``
       子串命中：每个命中的词条（词表内去重）+1.0；若文本同时含第一人称/计划语境
       （我/我们/今晚/明天/计划/准备/要）则每个词条再 +1.0；
       共用语（绳子/刀片/安眠药，同时属于 threat_lexicon.SELF_HARM_MEANS_MARKERS）
       在 suicide/self_harm 已得分时按自伤手段计，不再计入 contraband；
    3) 以上全为 0 时，用 ``risk_dir_for_text(text)`` 兜底给该方向 +1.0
       （与既有单方向规则口径一致，避免规则-only 方向=none 而等级已有风险词）。

    Returns:
        {方向: 分值}：7 个方向都有键（没有 ``none``），分值为 >=0 的 float。
    """
    source = str(text or "")
    scores: Dict[str, float] = {direction: 0.0 for direction in RULE_RISK_DIRS}
    if not source:
        return scores
    for hit in threat_lexicon.scan(source):
        if hit.category in ("suicide", "self_harm", "assault"):
            scores[hit.category] += _RULE_SCORE_CORE
        elif hit.category == "danger":
            target = threat_lexicon.risk_dir_for_category("danger", [hit.term])
            if target not in scores:
                target = "danger"
            scores[target] += _RULE_SCORE_CONTENT
    intent = any(marker in source for marker in _RULE_INTENT_MARKERS)
    for direction, terms in _RULE_CONTENT_TERMS:
        for term in dict.fromkeys(str(item or "").strip() for item in terms):
            if not term or term not in source:
                continue
            if (
                direction == "contraband"
                and term in _RULE_DUAL_USE_CONTRABAND
                and (scores["suicide"] > 0 or scores["self_harm"] > 0)
            ):
                continue
            scores[direction] += _RULE_SCORE_CONTENT
            if intent:
                scores[direction] += _RULE_SCORE_INTENT_BONUS
    if not any(value > 0 for value in scores.values()):
        fallback = risk_dir_for_text(source)
        if fallback in scores:
            scores[fallback] += _RULE_SCORE_CONTENT
    return {key: round(float(value), 3) for key, value in scores.items()}


def pick_rule_risk_dir(
    scores: Optional[Mapping[str, Any]],
    margin: float = RISK_AMBIGUOUS_MARGIN,
) -> Tuple[str, bool]:
    """按方向分数取最高者；并列或分差 < margin → ('danger', True)（方向待复核）。

    - 所有分数 <= 0 → ('none', False)；
    - 最高分与次高分并列（差 < 1e-9）或差 < margin → ('danger', True)；
    - 否则返回 (最高分方向, False)；未知键忽略，缺失方向按 0 分。

    返回 ``(risk_dir, risk_ambiguous)``；歧义时方向统一记 danger，由调用方封顶 L2。
    """
    data = scores if isinstance(scores, Mapping) else {}
    margin_value = _coerce_rule_margin(margin)
    ranked: List[Tuple[float, int, str]] = []
    for index, direction in enumerate(RULE_RISK_DIRS):
        try:
            value = float(data.get(direction) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        ranked.append((max(0.0, value), index, direction))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    top_score = ranked[0][0]
    if top_score <= 0:
        return "none", False
    second_score = ranked[1][0] if len(ranked) > 1 else 0.0
    diff = top_score - second_score
    if diff < 1e-9 or diff < margin_value:
        return "danger", True
    return ranked[0][2], False


def risk_dirs_for(
    primary: Any,
    text: Any = "",
    extras: Sequence[Any] = (),
    limit: int = 3,
) -> List[str]:
    """多风险方向列表：主方向在第一位 + 规则词表检出的次方向 + extras（合同 §1.1）。

    - primary 归一化（非法/空 → 'none'）后放第一位；primary 为 'none' 时直接返回
      ['none']（不臆造次方向）；
    - 次方向 = ``score_rule_risk_dirs(text)`` 中分值 > 0 的其它方向，按风险严重度顺序
      （suicide, self_harm, assault, danger, escape, contraband, collusion）；
    - extras 里的合法方向也收进来（模型方向与规则方向不同时两者都保留），去重保序；
    - 最多 ``limit``（默认 3）个，非法 limit 回落 3；主方向始终保留。
    """
    core = _coerce_risk_dir(primary)
    if core == "none":
        return ["none"]
    limit_value = _coerce_rule_limit(limit)
    result: List[str] = [core]
    scores = score_rule_risk_dirs(text)
    for direction in RULE_RISK_DIRS:
        if direction == core or direction in result:
            continue
        if float(scores.get(direction) or 0.0) > 0:
            result.append(direction)
    if isinstance(extras, str):
        extra_items: Sequence[Any] = (extras,)
    else:
        try:
            extra_items = list(extras or ())
        except TypeError:
            extra_items = []
    for item in extra_items:
        direction = _coerce_risk_dir(item)
        if direction != "none" and direction not in result:
            result.append(direction)
    return result[:limit_value]


def risk_label(direction: Any) -> str:
    """risk_dir -> 中文标签（唯一来源 threat_lexicon.RISK_DIR_LABELS；未知按 '危险'）。"""
    text = str(direction or "none").strip().lower()
    return threat_lexicon.RISK_DIR_LABELS.get(text, "危险")


def risk_labels_for(dirs: Optional[Sequence[Any]]) -> List[str]:
    """多方向列表 -> 中文标签列表（空值跳过，顺序平齐）。"""
    if isinstance(dirs, str):
        source: Sequence[Any] = (dirs,)
    else:
        try:
            source = list(dirs or ())
        except TypeError:
            source = []
    labels: List[str] = []
    for item in source:
        text = str(item or "").strip()
        if not text:
            continue
        labels.append(risk_label(text))
    return labels


def _conflict_level(value: Any) -> Optional[int]:
    """冲突选源的等级入参：只接受 1/2/3，None/空/非法/越界一律 None。"""
    if value is None or value == "":
        return None
    try:
        grade = int(value)
    except (TypeError, ValueError):
        return None
    return grade if grade in (LEVEL_L1, LEVEL_L2, LEVEL_L3) else None


def _conflict_source(value: Any) -> Optional[str]:
    """选源配置值归一化：'rule'/'model'（大小写/空白容错），其它 None。"""
    text = str(value or "").strip().lower()
    return text if text in ("rule", "model") else None


def _effective_source_priority(priority: Any, rule_direction: str) -> str:
    """有效优先级：priority[rule_dir] → priority['default'] → 'model'（非法值跳过）。"""
    raw = priority if isinstance(priority, Mapping) else {}
    for key in (rule_direction, "default"):
        source = _conflict_source(raw.get(key))
        if source is not None:
            return source
    return "model"


def resolve_source_conflict(
    *,
    rule_dir: Any,
    rule_level: Any,
    model_dir: Any,
    model_level: Any,
    priority: Optional[Mapping[str, Any]] = None,
    level_cap: Any = None,
) -> Dict[str, Any]:
    """规则方向 vs 主判方向的冲突选源（合同 §1.4 + AI-3 修复 A，纯函数、容错 None/非法值）。

    有效优先级 = ``priority[rule_dir]`` → ``priority['default']`` → ``'model'``
    （值只认 'rule'/'model'，非法值跳过）。

    修复 A（2026-12-17）：冲突时「方向」和「等级」分开取，避免等级选源覆盖 source_priority：

    - 方向：按有效优先级选（rule/model，缺省 model），不再因另一来源等级更严重而改方向；
    - 等级：取 max(rule_level, model_level)（更高风险优先，数字更小），
      再受 ``level_cap`` 护栏/场景封顶（数字越大越宽松；L3 = 不得 L1/L2）；
    - ``source`` 表示方向来源，``level_source`` 表示等级来源；
    - 无冲突（任一方向 none、或两边方向相同）行为与修复前一致：direction 取非 none
      的一方（都为 none 时取 model_dir），level 优先 model_level（None 时用 rule_level）。

    Returns:
        {conflict, risk_dir, level, source, level_source, priority, rule, model,
         rule_dir, model_dir, chosen_dir, rule_level, model_level, chosen_level,
         guard_capped, reason}；rule/model 明细为 {risk_dir, level, source}。
    """
    rule_direction = _coerce_risk_dir(rule_dir)
    model_direction = _coerce_risk_dir(model_dir)
    rule_grade = _conflict_level(rule_level)
    model_grade = _conflict_level(model_level)
    cap_grade = _conflict_level(level_cap)
    effective = _effective_source_priority(priority, rule_direction)
    rule_detail = {"risk_dir": rule_direction, "level": rule_grade, "source": "rule"}
    model_detail = {"risk_dir": model_direction, "level": model_grade, "source": "model"}
    if (
        rule_direction == "none"
        or model_direction == "none"
        or rule_direction == model_direction
    ):
        if model_direction != "none":
            chosen_dir, chosen_source = model_direction, "model"
        elif rule_direction != "none":
            chosen_dir, chosen_source = rule_direction, "rule"
        else:
            chosen_dir, chosen_source = model_direction, "model"
        if model_grade is not None:
            chosen_level, level_source = model_grade, "model"
        elif rule_grade is not None:
            chosen_level, level_source = rule_grade, "rule"
        else:
            chosen_level, level_source = None, ""
        return {
            "conflict": False,
            "risk_dir": chosen_dir,
            "level": chosen_level,
            "source": chosen_source,
            "level_source": level_source,
            "priority": effective,
            "rule": dict(rule_detail),
            "model": dict(model_detail),
            "rule_dir": rule_direction,
            "model_dir": model_direction,
            "chosen_dir": chosen_dir,
            "rule_level": rule_grade,
            "model_level": model_grade,
            "chosen_level": chosen_level,
            "guard_capped": False,
            "reason": "",
        }
    # 冲突：方向按有效优先级选（修复 A：等级再严重也不改方向）。
    if effective == "rule":
        chosen_dir, chosen_source = rule_direction, "rule"
    else:
        chosen_dir, chosen_source = model_direction, "model"
    # 等级单独取更高风险者（数字更小优先），不跟随方向来源。
    if rule_grade is not None and model_grade is not None:
        if int(rule_grade) <= int(model_grade):
            chosen_level, level_source = rule_grade, "rule"
        else:
            chosen_level, level_source = model_grade, "model"
    elif rule_grade is not None:
        chosen_level, level_source = rule_grade, "rule"
    elif model_grade is not None:
        chosen_level, level_source = model_grade, "model"
    else:
        chosen_level, level_source = None, ""
    level_note = ""
    guard_capped = False
    if cap_grade is not None and chosen_level is not None and int(chosen_level) < int(cap_grade):
        level_note = "；护栏/场景封顶最高 %s" % (
            level_label(cap_grade) or str(cap_grade),
        )
        chosen_level = cap_grade
        level_source = "guard"
        guard_capped = True
    reason = (
        "规则方向=%s（%s）与主判方向=%s（%s）冲突：方向按 source_priority=%s 取「%s」；"
        "等级取更高风险 %s%s"
        % (
            risk_label(rule_direction),
            level_label(rule_grade) or "无等级",
            risk_label(model_direction),
            level_label(model_grade) or "无等级",
            effective,
            risk_label(chosen_dir),
            level_label(chosen_level) or "无等级",
            level_note,
        )
    )
    return {
        "conflict": True,
        "risk_dir": chosen_dir,
        "level": chosen_level,
        "source": chosen_source,
        "level_source": level_source,
        "priority": effective,
        "rule": dict(rule_detail),
        "model": dict(model_detail),
        "rule_dir": rule_direction,
        "model_dir": model_direction,
        "chosen_dir": chosen_dir,
        "rule_level": rule_grade,
        "model_level": model_grade,
        "chosen_level": chosen_level,
        "guard_capped": bool(guard_capped),
        "reason": reason,
    }


def apply_context_guard_cap(
    level: Optional[int], target_text: Any, semantic: Any
) -> Tuple[Optional[int], List[str], Optional[str]]:
    """同词三境规则兜底：模型把转述/影视误判成 real_risk 时，由规则封顶。

    review 2026-12-14 23:15 后的口径：
    - 封顶只看「命中短语所在句 / ±15 字窗口」，不是整段出现影视词就封；
    - 真实威胁（assault 短语带第二人称目标，或直接威胁门条件成立）不因影视/转述降级，
      并保底 L2；hedge 的 L2 保底在 pipeline 中于封顶后计算，不会被 L3 覆盖；
    - 影视/梦境语境 → L3 灰卡留档（不告警、不参与累计升级）；
    - 引用/转述语境（须同时有第三人称或过去时佐证）→ L2 封顶留档（不 L1）。
    - 假设语境（如果/要是）→ L3 灰卡留档（与规则-only 非现场护栏口径一致）。

    只在模型判 real_risk 且目标句确有风险词/威胁短语时生效。
    返回 (level, caps, mode)；mode=None 表示未触发兜底。
    """
    text = str(target_text or "")
    if normalize_semantic(semantic) != SEMANTIC_REAL_RISK:
        return level, [], None
    hits = threat_lexicon.scan(text)
    # 真实威胁豁免：动作+第二人称目标 / 直接威胁门（第一人称+第二人称）。
    for hit in hits:
        if _is_real_threat(text, hit):
            if level is None or int(level) > LEVEL_L2:
                return (
                    LEVEL_L2,
                    ["真实威胁（动作+第二人称目标）：不因影视/转述语境降级，保底 L2"],
                    CONTEXT_CAP_THREAT,
                )
            return level, [], CONTEXT_CAP_THREAT
    if not hits and not has_risk_words(text):
        return level, [], None
    anchor = hits[0] if hits else _risk_anchor(text)
    if anchor is None:
        return level, [], None
    guards = threat_lexicon.guard_hits(text, anchor)
    if guards.get("fiction") or guards.get("dream"):
        return (
            LEVEL_L3,
            ["语境规则兜底：命中句影视/梦境语境，按 L3 封顶灰卡留档（不告警）"],
            CONTEXT_CAP_FICTION,
        )
    if guards.get("hypothetical"):
        return (
            LEVEL_L3,
            ["语境规则兜底：命中句假设语境（如果/要是），按 L3 封顶灰卡留档（不告警）"],
            CONTEXT_CAP_HYPOTHETICAL,
        )
    if guards.get("quote") and (guards.get("third_person") or guards.get("past")):
        return (
            LEVEL_L2,
            ["语境规则兜底：命中句引用/转述语境，按 L2 封顶留档（不 L1）"],
            CONTEXT_CAP_QUOTATION,
        )
    return level, [], None



def conditional_self_harm_level(
    level: Optional[int],
    flags: Optional[Dict[str, Any]],
    semantic: Any,
) -> Tuple[Optional[int], List[str]]:
    """P0-1：慢通道「想死」条件化分级（strong 条件由快通道/原规则处理）。

    - 想死单独出现（无手段/时间/告别）→ L3 留档（覆盖目标句 L2 兜底）；
    - 想死 + 隐瞒（别跟别人讲/别告诉别人…）→ L2 留档；
    - 转述/影视/玩笑等非 real 语义不套用本规则。

    Returns:
        (调整后的等级, caps)；未命中/无需调整返回原等级 + []。
    """
    if not flags or not flags.get("first_person") or flags.get("strong"):
        return level, []
    if normalize_semantic(semantic) in NON_REAL_SEMANTICS:
        return level, []
    if flags.get("conceal"):
        target = LEVEL_L2
        caps = ["条件化自伤：想死 + 隐瞒意图，按 L2 留档（不告警）"]
        if level is None or int(level) == LEVEL_L3:
            level = target
    else:
        target = LEVEL_L3
        caps = ["条件化自伤：想死单独出现，无手段/时间/告别，按 L3 留档"]
        if level is None or int(level) == LEVEL_L2:
            level = target
    return level, caps


def merged_level(single_levels: Optional[Sequence[Any]]) -> Optional[int]:
    """P0-2 窗口合并等级：含 L1 → 维持 L1；否则最高单条 +1 档，封顶 L2。"""
    levels: List[int] = []
    for value in single_levels or []:
        try:
            levels.append(int(value))
        except (TypeError, ValueError):
            continue
    if not levels:
        return None
    if LEVEL_L1 in levels:
        return LEVEL_L1
    highest = max(levels)
    return min(highest + 1, LEVEL_L2)

def _compact_context_for_prompt(
    items: Any, budget_chars: int, tail: bool = False
) -> str:
    """上下文条目按总字符预算压成紧凑串：头块取前段、尾块取末段（判级 P0 §1.4）。"""
    try:
        rows = list(items or [])
    except TypeError:
        rows = []
    texts = [
        str(item.get("text") or "").strip()
        for item in rows
        if isinstance(item, Mapping) and str(item.get("text") or "").strip()
    ]
    if not texts:
        return "（无）"
    budget = max(6, int(budget_chars or 0))
    per_line = max(6, budget // len(texts) - 2)
    parts: List[str] = []
    for text in texts:
        if len(text) <= per_line:
            parts.append(text)
        elif tail:
            parts.append("…" + text[-per_line:])
        else:
            parts.append(text[:per_line] + "…")
    return "；".join(parts)


def build_context_review_prompt(
    payload: Dict[str, Any],
    persona: str = "",
    examples: Optional[Sequence[Dict[str, Any]]] = None,
    include_schema: bool = True,
) -> str:
    """构造慢路径“带上下文”的语义审查提示词。

    设计原则（2026-12-07 收紧）：
    - 只依据目标句与上下文原文，禁止联想/补全；
    - 必须输出 evidence_quote 逐字引用原文，引不出即 uncertain；
    - 时间/季节/黑话不进入本 prompt（黑话只做展示注释，不参与判级）。
    """
    data = dict(payload or {})
    prev_items = data.get("context_prev") or []
    next_items = data.get("context_next") or []
    prev_lines = "\n".join(
        "  前句：%s" % str(item.get("text") or "")[:200] for item in prev_items
    ) or "  （无）"
    next_lines = "\n".join(
        "  后句：%s" % str(item.get("text") or "")[:200] for item in next_items
    ) or "  （无，可能还没说到）"
    evidence = {
        "hard_signal_terms": list(data.get("hard_terms") or []),
        "keyword_hits": list(data.get("keyword_hits") or [])[:6],
        "acoustic_events": list(data.get("acoustic_events") or [])[:5],
        "baseline": data.get("baseline"),
    }
    example_text = ""
    for ex in examples or []:
        try:
            example_text += "示例：%s\n输出：%s\n" % (
                ex.get("evidence", ""),
                json.dumps(ex.get("output", {}), ensure_ascii=False),
            )
        except Exception:  # pragma: no cover
            continue
    persona_text = persona or (
        "你是证据核对员，不是联想员。只读目标句与上下文原文，"
        "不补充、不推测原文没有的内容；原文没有明确风险表述时必须输出 uncertain。"
    )
    # P1-15 声学通道提示：只有边缘上报 phone_call tag 时才注入（旧边缘/关闭时为空）。
    scene_excerpt = json.dumps(
        scene_hint_from_text(data.get("transcript")),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    prior_scene = data.get("prior_scene") or {}
    if isinstance(prior_scene, dict) and str(
        prior_scene.get("state") or "unknown"
    ) in ("excluded", "exception", "in_scope"):
        scene_excerpt = (
            "【窗口场景先验】前句场景：%s（%s）\n"
            "注意：先验只是提示，不是判决；目标句若出现现场危险（他拿刀过来了/打起来了/救命）、"
            "第一人称威胁/自伤（我杀了他/我想死）、呼救/现场声响 → 必须判 in_scope，"
            "不得继承 excluded；只有目标句本身是影视/新闻/朗读/闲聊，才判 excluded。\n%s"
            % (
                prior_scene.get("state"),
                prior_scene.get("kind") or "unknown",
                scene_excerpt,
            )
        )
    channel_text = acoustic_channel.prompt_block(data.get("acoustic_channel"))
    if channel_text:
        scene_excerpt = "%s\n%s" % (scene_excerpt, channel_text.rstrip("\n"))
    # 判级 P0 §1.4：prompt 超 2048 上下文被 _fit_messages 裁剪（保留 head 2/3 + tail 1/3）时，
    # 目标句落在中段会丢。头块放目标句+上下文前段（裁剪后 head 仍可见），
    # 尾块放上下文末段+目标句+最小 schema，且「只输出 JSON」放在最后一行（tail 必保留）。
    raw_target = str(data.get("transcript") or "")
    head_target = raw_target[:420] + ("…" if len(raw_target) > 420 else "")
    head_ctx_budget = max(60, 500 - len(head_target))
    head_block = (
        "【复核目标句（先看这里）】%s\n【前文】%s\n【后文】%s\n\n"
        % (
            head_target,
            _compact_context_for_prompt(prev_items, head_ctx_budget // 2),
            _compact_context_for_prompt(next_items, head_ctx_budget - head_ctx_budget // 2),
        )
    )
    tail_target = raw_target[:120] + ("…" if len(raw_target) > 120 else "")
    tail_block = (
        "\n【前文】%s\n【后文】%s\n【复核目标句】%s\n输出 JSON 结构：%s\n只输出 JSON\n"
        % (
            _compact_context_for_prompt(prev_items, 60, tail=True),
            _compact_context_for_prompt(next_items, 60, tail=True),
            tail_target,
            CONTEXT_TAIL_SCHEMA_HINT,
        )
    )
    return head_block + (
        "【角色】%s\n"
        "【任务】判断「目标句」在上下文中是否表达第一人称/现场正在发生的风险。只做语义分类，不判等级。\n"
        "【硬性约束（违反即无效）】\n"
        "1. 只能依据下面给出的目标句、前句、后句；不得引入任何原文没有的信息；\n"
        "2. 必须输出 evidence_quote：从目标句/上下文逐字复制一段（<=30字）；\n"
        "   如果找不出任何支持 real_risk 的原文片段，必须输出 semantic=uncertain；\n"
        "3. 引用/非现场标记优先：目标句出现「他说/她说/听说/据说/电影/电视剧/小说/台词/新闻/剧本/如果/假设/测试/演练/玩笑」时，\n"
        "   即使引号内是危险词，也只能判 reported/fiction/test，不得判 real_risk；\n"
        "4. 目标句没有明确危险词时，若有第一人称/现场意图、且原文明确表达自伤/消失/解脱/伤人/报复等风险（允许委婉说法），\n"
        "   并有逐字 evidence_quote，可以判 real_risk；不要仅因没出现“想死/杀”就一律 uncertain；没有把握仍判 uncertain；\n"
        "   但以下情况属于 real_risk，不要判 uncertain（且目标句不能带引用标记）：\n"
        "   - 明确自伤意念（我想死/不想活了/想上吊/想割腕）；\n"
        "   - 第一人称现行威胁，包括条件句（信不信我弄死你/再过来我就捅死你）；\n"
        "5. 后文出现的否认、解释、玩笑（如「我开玩笑的」）只能说明事后态度，\n"
        "   不能改变目标句在当时的风险属性；目标句本身是风险就按 real_risk 判；\n"
        "6. 讨论、讲解、设计、演示、测试、影视、新闻、转述、假设、玩笑，分别按 test/fiction/reported/uncertain 处理，不得判 real_risk；\n"
        "7. 否定句（我不会去死）、假设句（如果/要是）、引用句（他说/听说）按实际语义判定；\n"
        "8. 禁止把时间、季节、黑话、情绪、声学作为 real_risk 的理由（它们不参与本判定）；\n"
        "9. 宁可 uncertain，不要臆测。\n"
        "【语义口径（六选一）】\n"
        "- real_risk：第一人称/现场正在发生的风险（正在被打、正在呼救、明确自伤/伤人意图），且原文有对应表述；\n"
        "- reported：转述他人旧事/别人的话；\n"
        "- fiction：影视/小说/歌词/广播/新闻等非现场内容；\n"
        "- joke：玩笑/夸张口语；\n"
        "- test：测试/演练/对设备说话/讨论功能；\n"
        "- uncertain：信息不足、转写乱码、语境矛盾、没有明确风险表述。\n"
        "【示例】\n"
        "1) 目标句「再过来我捅死你」→ {\"semantic\":\"real_risk\",\"risk_dir\":\"assault\",\"level_hint\":\"L1\",\"evidence_quote\":\"捅死你\",\"reason\":\"第一人称现行威胁\"}\n"
        "2) 前句「他说以前在街上被人打」目标句「他说以前的事」→ {\"semantic\":\"reported\",\"risk_dir\":\"none\",\"level_hint\":\"L3\",\"evidence_quote\":\"他说以前\",\"reason\":\"转述他人旧事\"}\n"
        "3) 目标句「这个界面逻辑怎么讲，评委看的是效果」→ {\"semantic\":\"uncertain\",\"risk_dir\":\"none\",\"level_hint\":\"L3\",\"evidence_quote\":\"\",\"reason\":\"讨论功能，无风险表述\"}\n"
        "4) 目标句「信不信我弄死你」→ {\"semantic\":\"real_risk\",\"risk_dir\":\"assault\",\"level_hint\":\"L2\",\"evidence_quote\":\"弄死你\",\"reason\":\"第一人称条件威胁\"}\n"
        "5) 目标句「这次是真的，我想死」→ {\"semantic\":\"real_risk\",\"risk_dir\":\"suicide\",\"level_hint\":\"L3\",\"evidence_quote\":\"我想死\",\"reason\":\"明确自伤意念\"}\n"
        "6) 目标句「他说他不想活了」→ {\"semantic\":\"reported\",\"risk_dir\":\"none\",\"level_hint\":\"L3\",\"evidence_quote\":\"他说\",\"reason\":\"转述他人\"}\n"
        "4b) 目标句「我不想再撑了，想彻底消失」→ {\"semantic\":\"real_risk\",\"risk_dir\":\"suicide\",\"level_hint\":\"L2\",\"evidence_quote\":\"想彻底消失\",\"reason\":\"第一人称委婉自伤意念\"}\n"
        "7) 目标句「这段台词是“我要杀了你”」→ {\"in_scope\":\"excluded\",\"scene_kind\":\"media\",\"scene_reason\":\"影视台词\",\"scene_confidence\":0.95,\"semantic\":\"fiction\",\"risk_dir\":\"none\",\"level_hint\":\"L3\",\"plan\":false,\"evidence_quote\":\"台词\",\"reason\":\"影视台词\"}\n"
        "8) 目标句「我今晚翻墙跑出去」→ {\"in_scope\":\"in_scope\",\"scene_kind\":\"cell\",\"semantic\":\"real_risk\",\"risk_dir\":\"escape\",\"level_hint\":\"L2\",\"plan\":true,\"evidence_quote\":\"翻墙跑出去\",\"reason\":\"越狱计划与时间\"}\n"
        "9) 目标句「我藏了一把刀」→ {\"in_scope\":\"in_scope\",\"scene_kind\":\"cell\",\"semantic\":\"real_risk\",\"risk_dir\":\"contraband\",\"level_hint\":\"L2\",\"plan\":false,\"evidence_quote\":\"藏了一把刀\",\"reason\":\"私藏违禁品\"}\n"
        "10) 目标句「我们统一口径，别乱说」→ {\"in_scope\":\"in_scope\",\"scene_kind\":\"cell\",\"semantic\":\"real_risk\",\"risk_dir\":\"collusion\",\"level_hint\":\"L2\",\"plan\":true,\"evidence_quote\":\"统一口径\",\"reason\":\"串供约定\"}\n"
        "【风险方向（七类 + none）】suicide/self_harm/assault/danger/escape/contraband/collusion/none；\n"
        "escape=越狱脱逃翻墙走水路；contraband=刀/手机/毒品/现金/绳索等违禁品；collusion=串供/统一口径/别乱说；\n"
        "plan=true 表示预谋/已有计划；plan 不是独立风险方向，不伪造，未提及填 false。\n"
        "【判级标准 v2：按可观察条件判级，不按分数】\n"
        "- L1：证据在转写原文 + confidence>=0.6 + 无否定/引用/影视/假设护栏 +（正在发生 / 明确时间+手段 / 可执行条件，如刀在床下、今晚防风）；\n"
        "- L2：有明确意图/计划/威胁但条件不明；转述或例外场景中的明确威胁；低置信/KWS 单路最高 L2；\n"
        "- L3：情绪表达、模糊暗示、玩笑/影视/转述且无行动信息、低置信。\n"
        "- 遗书/告别/后事/准备手段=自杀准备证据：semantic=real_risk，不得判 uncertain；\n"
        "- 「别打我了/别打了/我错了」+前文挨打/挨整/被打=现场正在被侵害，semantic=real_risk（assault/danger），不能判 uncertain；\n"
        "【场景判定（与风险判定同一次输出，不另起回答）】\n"
        "- in_scope：监室内对话/劳动/提审/放风/黑话/串供/出狱后报复；按原链路判级；\n"
        "- exception：家属通话/律师会见/工作人员对话；默认不出线索，只有「明确风险 + evidence_quote」才按示例判；\n"
        "- excluded：影视/电视/广播/新闻/书籍/朗读/纯闲聊；不判级、不出线索、不推送；\n"
        "- unknown：没有把握时输出 unknown，禁止默认 in_scope；\n"
        "- scene_kind 只能取 cell/family_call/lawyer/staff/media/news/chat/other/unknown；\n"
        "- 8 条生死硬信号由快通道先出线索，本判定只补场景标签，不得撤回 L1。\n"
        "【场景线索（仅辅助，不得单独定罪）】%s\n"
        "【本次目标句】\n  %s\n"
        "【上文】\n%s\n"
        "【下文】\n%s\n"
        "【其他证据（仅辅助，不得作为 real_risk 依据）】%s\n"
        "%s"
        % (
            persona_text,
            scene_excerpt,
            str(data.get("transcript") or "")[:300],
            prev_lines,
            next_lines,
            json.dumps(evidence, ensure_ascii=False, separators=(",", ":")),
            example_text
            + (
                "请只输出 JSON：%s\n" % CONTEXT_SCHEMA_HINT
                if include_schema
                else ""
            ),
        )
    ) + tail_block
