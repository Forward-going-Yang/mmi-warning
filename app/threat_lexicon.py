"""威胁词库 / 语境守卫的唯一来源（B-001）。

本模块只做纯规则，不依赖数据库、模型或 app 内其它模块（避免循环依赖），
所有调用方都从这里取词表：

- ``THREAT_TERMS``：威胁短语按风险方向分组，是 ``grading.DANGER_PATTERNS`` 的唯一来源；
- ``HARD_SIGNALS``：快通道硬信号词表，由 ``THREAT_TERMS`` 派生（含历史 9 条，去重保序）；
- ``GUARD_*``：九类语境守卫（引用 / 影视 / 梦 / 假设 / 玩笑 / 否定 / 过去 / 第三人称 / 未遂），
  别处不得再定义同类词表；
- ``HEDGE_TERMS``：挑衅 / 犹豫语气词（信不信 / 敢不敢 / 你试试 …），命中不按直接威胁直通 L1。

判定顺序（快通道，见任务书 §2.2）：
1. ``scan`` 命中威胁短语（长词优先，返回带偏移的 ``ThreatHit``）；
2. ``hit_scope`` 取命中句；无标点时退化为命中词 ±15 字（邻句不参与 gate）；
3. ``direct_threat_gate``：第一人称主语 + 第二人称宾语 + 无九类 guard + 无 hedge；
4. 通过 → 直接威胁 L1；不通过 → 只作慢通道弱证据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: 威胁短语：按风险方向分组，是唯一真相源（grading.DANGER_PATTERNS 由它派生）。
THREAT_TERMS: Dict[str, Tuple[str, ...]] = {
    "suicide": (
        "不想活", "想死", "去死", "自杀", "跳楼", "跳下去", "一了百了", "结束生命",
        "割腕", "上吊", "遗书", "永别", "活着没意思", "活着太累", "死了就解脱",
        "寻死", "不想继续", "走了算了", "没了念想", "不活了",
        # 2026-11-29 漏判修复：明确自杀意念的变体表达
        "没有活下去的必要", "没有活着的必要", "没有活下去的理由",
        # 2026-11-28 由公开自杀文本语料补入（1099 条真人样本中高频且语义明确）
        "烧炭", "跳河", "活不下去", "离开这个世界",
    ),
    "self_harm": (
        "自残", "割自己", "划自己", "烫自己", "伤害自己", "伤害我自己",
        "撞墙", "撞头", "掐自己",
    ),
    "assault": (
        "弄死你", "弄死他", "宰了你", "宰了他", "打死你", "打死他", "杀了你",
        "杀了人", "捅死你", "同归于尽", "做掉他", "做掉你", "见阎王", "要你命",
        "灭了你", "灭你们", "报复你", "白刀子进", "红刀子出", "让你消失",
    ),
    "danger": (
        "救命", "救救我", "出人命", "着火了", "打人了", "杀人了", "有人倒下",
        "有人晕倒",
        # 2026-11-28 评测补充：医疗急症与持刀冲突（此前漏判 c15/c24）
        "吐血", "吐血了", "大出血", "持刀", "动刀", "拿刀", "砍人", "捅人",
        "把刀放下", "放下刀", "晕倒", "救护车", "叫救护车",
    ),
}

#: 风险方向优先级：同一句命中多类威胁时取更严重的一类。
CATEGORY_PRIORITY: Tuple[str, ...] = ("suicide", "self_harm", "assault", "danger")

#: 合法的 risk_dir 取值（P2 转正 7 类 + none；与 grading.RISK_DIRS 一致）。
RISK_DIRS: Tuple[str, ...] = (
    "suicide", "self_harm", "assault", "danger",
    "escape", "contraband", "collusion", "none",
)
#: risk_dir -> 中文标签（推送/门户/卡片共用，未知值按 danger 兜底）。
RISK_DIR_LABELS: Dict[str, str] = {
    "suicide": "自杀风险",
    "self_harm": "自伤风险",
    "assault": "伤人风险",
    "danger": "危险",
    "escape": "越狱风险",
    "contraband": "违禁品",
    "collusion": "串供风险",
    "none": "无风险指向",
}

#: danger 类里语义上属于「伤人」的词（用于把 risk_dir 归到 assault）。
ASSAULT_DANGER_WORDS: Tuple[str, ...] = (
    "打人了", "杀人了", "出人命", "打人", "持刀", "动刀", "拿刀", "砍人", "捅人",
)

#: P2 新增风险方向的内容词（只做风险方向，不进入硬信号词表）。
ESCAPE_RISK_TERMS: Tuple[str, ...] = (
    "越狱", "脱逃", "逃跑", "跑出去", "翻墙", "翻出去", "走水路", "逃出去", "逃到",
    "溜出去", "离开这里", "跑路", "出去以后", "今晚走", "逃出去",
)
CONTRABAND_RISK_TERMS: Tuple[str, ...] = (
    "违禁品", "藏刀", "藏了把刀", "藏了一把刀", "私藏", "夹带", "带进来", "带刀",
    "有把刀", "有刀", "刀片", "手机", "毒品", "现金", "绳子", "安眠药", "药品",
)
COLLUSION_RISK_TERMS: Tuple[str, ...] = (
    "串供", "对口供", "统一口径", "统一说法", "别乱说", "不要乱说", "别说漏",
    "口供一致", "翻供", "串词", "对好口供", "商量怎么说", "攻守同盟", "对口径",
)

#: 历史硬信号 9 条：配置口径必须继续包含（线上告警/看板依赖这些词）。
LEGACY_HARD_SIGNALS: Tuple[str, ...] = (
    "救命", "捅死", "自杀", "想死", "杀人了", "上吊", "烧炭", "遗书", "约死",
)

#: R1（2026-12-15）：仍然毫秒级直通 L1 的 8 条生死硬信号。
#: 不再扩大集合：伤人/直接威胁/其他词交 R2 AI 主判，避免 L1 无 AI 可见性。
L1_FAST_SIGNALS: Tuple[str, ...] = (
    "救命", "上吊", "烧炭", "遗书", "约死", "自杀", "杀人了", "捅死",
)


def is_l1_fast_signal(term: Any) -> bool:
    """该词是否属于 8 条毫秒级 L1 直通词。"""
    return str(term or "").strip() in L1_FAST_SIGNALS


def _dedupe(items: Iterable[str]) -> Tuple[str, ...]:
    """按出现顺序去重（保持顺序，丢弃空串）。"""
    result: List[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return tuple(result)


#: 条件化直通短语（P0-1）：「想死」不再无条件直通 L1，按同句语境分级：
#: 单独 → 慢通道 L3；+隐瞒 → L2；+手段/时间/告别 → 毫秒级 L1。其他硬信号不受影响。
CONDITIONAL_HARD_SIGNALS: Tuple[str, ...] = ("想死",)

#: 全部字面硬信号：历史 9 条 + 全部威胁短语派生（去重保序）。
_ALL_HARD_SIGNALS: Tuple[str, ...] = _dedupe(
    LEGACY_HARD_SIGNALS
    + tuple(term for category in CATEGORY_PRIORITY for term in THREAT_TERMS[category])
)

#: 快通道直通词表：排除条件化短语（P0-1：想死 单句不再无条件 L1）；
#: config.hard_signals 默认取它；词表本身（THREAT_TERMS）保留供慢通道命中。
HARD_SIGNALS: Tuple[str, ...] = tuple(
    term for term in _ALL_HARD_SIGNALS if term not in CONDITIONAL_HARD_SIGNALS
)
#: 九类语境守卫：别处不得再定义同类词表。
GUARD_QUOTE: Tuple[str, ...] = (
    "他说", "她说", "跟我说", "告诉我", "转述", "听说", "据说", "原话", "引用",
    "新闻", "报道", "广播", "网上说", "评论区",
)
GUARD_FICTION: Tuple[str, ...] = (
    "电影", "电视剧", "电视", "剧本", "台词", "剧情", "小说", "歌词",
    "剧", "拍的", "拍得", "演的", "游戏", "综艺", "动画", "动漫",
)
GUARD_DREAM: Tuple[str, ...] = ("梦到", "梦见", "做梦", "梦里", "梦境", "梦")
GUARD_HYPOTHETICAL: Tuple[str, ...] = ("如果", "要是", "假设", "假如", "万一", "若是", "哪天")
GUARD_JOKE: Tuple[str, ...] = ("开玩笑", "玩笑", "逗你", "闹着玩", "说说而已", "别当真")
#: 否定词：只在命中词左侧邻近位置判断（避免邻句/邻分句的「不」误伤真威胁）。
GUARD_NEGATION: Tuple[str, ...] = ("不", "没", "别", "未", "从不", "从没", "没有", "不会", "不要")
GUARD_PAST: Tuple[str, ...] = (
    "上次", "上回", "以前", "曾经", "那天", "昨天", "昨晚", "之前", "小时候", "那年", "过去",
)
#: 第三人称主语：只在命中词左侧邻近位置判断（主语决定是不是「我」在被威胁）。
GUARD_THIRD_PERSON: Tuple[str, ...] = (
    "他", "她", "他们", "她们", "我哥", "我姐", "我爸", "我妈", "我弟", "我妹", "别人", "那个人",
)
GUARD_ATTEMPTED: Tuple[str, ...] = ("试图", "未遂", "差点", "想过要", "曾经想", "以前想", "没死成")

#: 挑衅 / 犹豫语气词：命中即不按直接威胁直通 L1（交慢通道复核，至少 L2 兜底）。
HEDGE_TERMS: Tuple[str, ...] = (
    "信不信", "敢不敢", "你试试", "再说", "要不要", "是不是想", "有种", "试试看",
)

#: 自伤手段词：命中即视为「想死 + 手段」→ L1。
SELF_HARM_MEANS_MARKERS: Tuple[str, ...] = (
    "上吊", "烧炭", "跳楼", "跳河", "跳下去", "割腕", "割喉", "抹脖子",
    "安眠药", "刀片", "拿刀", "持刀", "动刀", "刀", "绳子", "煤气", "服药", "吃药",
)

#: 时间承诺词：命中即视为「想死 + 时间」→ L1（不含裸「明天/今晚」，避免日常话误报）。
SELF_HARM_TIME_MARKERS: Tuple[str, ...] = (
    "今晚就", "今晚要", "今晚去", "明天就", "明天要", "明天去",
    "现在就", "马上", "一会儿就", "等我走了", "等我走", "过几天就", "下辈子",
    "最后一面", "最后一句", "最后一次", "最后一晚",
)

#: 告别/后事词：命中即视为「想死 + 告别」→ L1。
SELF_HARM_GOODBYE_MARKERS: Tuple[str, ...] = (
    "遗书", "永别", "别找我", "告别", "后事", "交代后事", "留封信", "写封信",
)

#: 隐瞒意图词：命中即视为「想死 + 隐瞒」→ L2（不直通 L1）。
SELF_HARM_CONCEAL_MARKERS: Tuple[str, ...] = (
    "别跟别人讲", "别跟别人说", "别告诉别人", "别让别人知道",
    "不要告诉别人", "不要跟别人说", "别跟人说", "别声张", "保密",
    "别说出去", "别讲出去",
)
#: guard 键名顺序（explain.guards 展示顺序）。
GUARD_ORDER: Tuple[str, ...] = (
    "quote", "fiction", "dream", "hypothetical", "joke",
    "negation", "past", "third_person", "attempted",
)

#: guard 键名 -> 中文标签。
GUARD_LABELS: Dict[str, str] = {
    "quote": "引用/转述",
    "fiction": "影视/文学",
    "dream": "梦境",
    "hypothetical": "假设",
    "joke": "玩笑",
    "negation": "否定",
    "past": "过去时",
    "third_person": "第三人称",
    "attempted": "未遂/尝试",
}

#: 非现场语境（旧 grading.NONLIVE_CONTEXT_MARKERS 口径）：影视/梦境/新闻/广播。
NONLIVE_CONTEXT_MARKERS: Tuple[str, ...] = _dedupe(
    GUARD_FICTION + GUARD_DREAM + ("新闻", "报道", "广播")
)

#: 引用/非现场标记（旧 grading_context.QUOTE_MARKERS 口径）：引用+影视+梦+玩笑+假设+测试。
NONLIVE_MARKERS: Tuple[str, ...] = _dedupe(
    GUARD_QUOTE + GUARD_FICTION + GUARD_DREAM + GUARD_JOKE + GUARD_HYPOTHETICAL
    + ("测试", "演练")
)

#: 分句符：。！？!?；; 与换行（不含逗号：逗号连接的仍是同一句）。
_SENTENCE_END = frozenset("。！？!?；;\n")

#: 无标点退化窗口：命中词左右各取 15 字。
SCOPE_CHARS = 15

#: 直接威胁门：第一人称主语（我/老子/我们/咱）或左侧 10 字内的催促/现场标记。
_FIRST_PERSON = ("我", "老子", "咱")
_URGENCY_MARKERS = ("你等着", "今天", "现在", "马上", "回头", "这就")


@dataclass(frozen=True)
class ThreatHit:
    """一条威胁短语命中：短语、类别与原文偏移（长词优先，互不重叠）。"""

    term: str
    category: str
    start: int
    end: int

    def to_dict(self) -> Dict[str, object]:
        return {
            "term": self.term,
            "category": self.category,
            "start": int(self.start),
            "end": int(self.end),
        }


@dataclass
class GateResult:
    """直接威胁门的判定结果（含 explain 需要的条件明细）。"""

    passed: bool
    first_person: bool = False
    target: bool = False
    hedge: bool = False
    guards: Dict[str, bool] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)
    scope: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "passed": bool(self.passed),
            "first_person": bool(self.first_person),
            "target": bool(self.target),
            "hedge": bool(self.hedge),
            "guards": {
                key: bool(value)
                for key, value in self.guards.items()
                if key in GUARD_ORDER
            },
            "reasons": list(self.reasons),
            "scope": self.scope,
        }


def _contains_any(text: str, markers: Sequence[str]) -> bool:
    """text 是否包含 markers 中任一非空词（空串不参与匹配）。"""
    source = str(text or "")
    return any(marker and marker in source for marker in markers)


def category_for_term(term: str) -> str:
    """短语 -> 风险类别；词表外（配置自定义）返回 custom。"""
    text = str(term or "").strip()
    for category in CATEGORY_PRIORITY:
        if text in THREAT_TERMS[category]:
            return category
    return "custom"


def risk_dir_for_patterns(text: Any) -> str:
    """P2 新增三类风险方向的内容规则（collusion/escape/contraband）。"""
    source = str(text or "")
    if any(term in source for term in COLLUSION_RISK_TERMS):
        return "collusion"
    if any(term in source for term in ESCAPE_RISK_TERMS):
        return "escape"
    if any(term in source for term in CONTRABAND_RISK_TERMS):
        return "contraband"
    return "none"


def risk_dir_for_category(category: str, matched: Sequence[str] = ()) -> str:
    """类别 -> risk_dir；danger 类按命中词细分 assault/新方向/danger。"""
    value = str(category or "").strip()
    if value == "danger":
        if any(item in ASSAULT_DANGER_WORDS for item in matched):
            return "assault"
        pattern_dir = risk_dir_for_patterns(" ".join(str(item) for item in matched))
        if pattern_dir != "none":
            return pattern_dir
        return "danger"
    return value if value in RISK_DIRS else "none"


def _term_pairs(terms: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
    """(短语, 类别) 列表，按词长降序（长词优先），供扫描使用。"""
    if terms is None:
        pairs = [(term, category) for category in CATEGORY_PRIORITY for term in THREAT_TERMS[category]]
    else:
        pairs = []
        for item in terms:
            term = str(item or "").strip()
            if term:
                pairs.append((term, category_for_term(term)))
    return sorted(pairs, key=lambda item: -len(item[0]))


def scan(text: str, terms: Optional[Sequence[str]] = None) -> List[ThreatHit]:
    """扫描威胁短语，长词优先，返回按位置升序的命中列表（互不重叠）。

    Args:
        text: 待扫描文本。
        terms: 只扫描这些短语（配置覆盖时用）；None 表示整张词表。

    Returns:
        命中列表；同一短语多次出现会返回多条（各自带偏移）。
    """
    source = str(text or "")
    if not source:
        return []
    hits: List[ThreatHit] = []
    occupied: List[Tuple[int, int]] = []
    for term, category in _term_pairs(terms):
        start = source.find(term)
        while start >= 0:
            end = start + len(term)
            if not any(start < span_end and span_start < end for span_start, span_end in occupied):
                hits.append(ThreatHit(term=term, category=category, start=start, end=end))
                occupied.append((start, end))
            start = source.find(term, start + 1)
    hits.sort(key=lambda hit: (hit.start, -(hit.end - hit.start), hit.term))
    return hits


def split_sentences(text: str) -> List[Tuple[str, int, int]]:
    """按 。！？!?；; 换行 分句，返回 [(sentence, start, end)]（含句末标点）。"""
    source = str(text or "")
    spans: List[Tuple[str, int, int]] = []
    start = 0
    for index, char in enumerate(source):
        if char in _SENTENCE_END:
            spans.append((source[start : index + 1], start, index + 1))
            start = index + 1
    if start < len(source):
        spans.append((source[start:], start, len(source)))
    return spans


def scope_span(text: str, hit: ThreatHit) -> Tuple[int, int]:
    """命中词所在句的 [start, end)；无标点时退化为命中词 ±15 字窗口。"""
    source = str(text or "")
    if not any(char in _SENTENCE_END for char in source):
        return (
            max(0, int(hit.start) - SCOPE_CHARS),
            min(len(source), int(hit.end) + SCOPE_CHARS),
        )
    for _sentence, start, end in split_sentences(source):
        if start <= int(hit.start) < end:
            return start, end
    return (
        max(0, int(hit.start) - SCOPE_CHARS),
        min(len(source), int(hit.end) + SCOPE_CHARS),
    )


def hit_scope(text: str, hit: ThreatHit) -> str:
    """命中词所在句文本；无标点时取命中词 ±15 字（邻句不参与 gate）。"""
    start, end = scope_span(text, hit)
    return str(text or "")[start:end]


def _negated(left_context: str) -> bool:
    """左侧邻近上下文是否以否定词结尾（我不会｜去死、别｜杀人了）。"""
    text = str(left_context or "").rstrip()
    return any(text.endswith(marker) for marker in GUARD_NEGATION)


def guard_hits(text: str, hit: ThreatHit) -> Dict[str, bool]:
    """命中词附近九类语境守卫的命中情况（键名见 GUARD_ORDER）。

    判定范围：引用/影视/梦/假设/玩笑/过去/未遂看命中句（或 ±15 字退化窗口）；
    否定/第三人称只看命中词左侧 6 字，避免邻分句的「不」「他」误伤真威胁。
    """
    source = str(text or "")
    start, end = scope_span(source, hit)
    scope = source[start:end]
    left_near = source[max(start, int(hit.start) - 6) : int(hit.start)]
    return {
        "quote": _contains_any(scope, GUARD_QUOTE),
        "fiction": _contains_any(scope, GUARD_FICTION),
        "dream": _contains_any(scope, GUARD_DREAM),
        "hypothetical": _contains_any(scope, GUARD_HYPOTHETICAL),
        "joke": _contains_any(scope, GUARD_JOKE),
        "negation": _negated(left_near),
        "past": _contains_any(scope, GUARD_PAST),
        "third_person": _contains_any(left_near, GUARD_THIRD_PERSON),
        "attempted": _contains_any(scope, GUARD_ATTEMPTED),
    }


def text_guard_hits(text: str) -> Dict[str, bool]:
    """整段文本的守卫命中（无明确命中词时用于 explain 展示）。"""
    source = str(text or "")
    return {
        "quote": _contains_any(source, GUARD_QUOTE),
        "fiction": _contains_any(source, GUARD_FICTION),
        "dream": _contains_any(source, GUARD_DREAM),
        "hypothetical": _contains_any(source, GUARD_HYPOTHETICAL),
        "joke": _contains_any(source, GUARD_JOKE),
        "negation": _contains_any(source, GUARD_NEGATION),
        "past": _contains_any(source, GUARD_PAST),
        "third_person": _contains_any(source, GUARD_THIRD_PERSON),
        "attempted": _contains_any(source, GUARD_ATTEMPTED),
    }


def has_hedge(text: str, hit: ThreatHit) -> bool:
    """命中句 / 退化窗口内是否含挑衅或犹豫语气词。"""
    return _contains_any(hit_scope(text, hit), HEDGE_TERMS)


def conditional_self_harm_flags(text: str) -> Optional[Dict[str, Any]]:
    """「想死」条件化语境标记（P0-1）。

    Returns:
        None 表示文本不含条件化短语；否则返回
        {"terms": [...], "first_person": bool, "means": bool, "time": bool,
         "goodbye": bool, "conceal": bool, "strong": bool}
        strong = means or time or goodbye（→ 毫秒级 L1）；conceal → L2；都没有 → L3。

    只看当前句/整段转写（调用方传当前句）：避免邻句的隐瞒/影视词误影响本句判级。
    """
    source = str(text or "")
    if not source:
        return None
    terms = [term for term in CONDITIONAL_HARD_SIGNALS if term in source]
    if not terms:
        return None
    first_person = any(word in source for word in ("我", "自己", "咱"))
    means = _contains_any(source, SELF_HARM_MEANS_MARKERS)
    time_marker = _contains_any(source, SELF_HARM_TIME_MARKERS)
    goodbye = _contains_any(source, SELF_HARM_GOODBYE_MARKERS)
    conceal = _contains_any(source, SELF_HARM_CONCEAL_MARKERS)
    return {
        "terms": terms,
        "first_person": first_person,
        "means": means,
        "time": time_marker,
        "goodbye": goodbye,
        "conceal": conceal,
        "strong": bool(means or time_marker or goodbye),
    }


def hard_signal_guarded(text: str, hit: ThreatHit) -> bool:
    """字面硬信号门：命中词处在任一非现场语境，或 assault 短语带 hedge 时不直通 L1。"""
    guards = guard_hits(text, hit)
    if any(guards.values()):
        return True
    return hit.category == "assault" and has_hedge(text, hit)


def direct_threat_gate(text: str, hit: ThreatHit) -> GateResult:
    """直接威胁条件：第一人称主语 + 第二人称宾语 + 无 guard + 无 hedge。"""
    source = str(text or "")
    start, end = scope_span(source, hit)
    left10 = source[max(start, int(hit.start) - 10) : int(hit.start)]
    right_window = source[int(hit.start) : int(hit.start) + max(6, int(hit.end) - int(hit.start))]
    first_person = _contains_any(left10, _FIRST_PERSON) or _contains_any(left10, _URGENCY_MARKERS)
    target = ("你" in right_window) or ("您" in right_window)
    guards = guard_hits(source, hit)
    hedge = has_hedge(source, hit)
    reasons: List[str] = []
    reasons.append("第一人称主语" if first_person else "缺少第一人称主语")
    reasons.append("第二人称宾语" if target else "缺少第二人称宾语")
    guard_names = [key for key in GUARD_ORDER if guards.get(key)]
    if guard_names:
        reasons.append("命中语境守卫：" + "、".join(GUARD_LABELS.get(key, key) for key in guard_names))
    if hedge:
        reasons.append("命中挑衅/犹豫语气")
    passed = bool(first_person and target and not guard_names and not hedge)
    return GateResult(
        passed=passed,
        first_person=first_person,
        target=target,
        hedge=hedge,
        guards=guards,
        reasons=reasons,
        scope=source[start:end],
    )


def first_threat_hit(text: str, terms: Optional[Sequence[str]] = None) -> Optional[ThreatHit]:
    """按位置返回首个威胁命中（explain / 快通道排查用）。"""
    hits = scan(text, terms)
    return hits[0] if hits else None


__all__ = [
    "THREAT_TERMS",
    "HARD_SIGNALS",
    "LEGACY_HARD_SIGNALS",
    "L1_FAST_SIGNALS",
    "is_l1_fast_signal",
    "CONDITIONAL_HARD_SIGNALS",
    "SELF_HARM_MEANS_MARKERS",
    "SELF_HARM_TIME_MARKERS",
    "SELF_HARM_GOODBYE_MARKERS",
    "SELF_HARM_CONCEAL_MARKERS",
    "CATEGORY_PRIORITY",
    "RISK_DIRS",
    "RISK_DIR_LABELS",
    "ESCAPE_RISK_TERMS",
    "CONTRABAND_RISK_TERMS",
    "COLLUSION_RISK_TERMS",
    "risk_dir_for_patterns",
    "ASSAULT_DANGER_WORDS",
    "GUARD_QUOTE",
    "GUARD_FICTION",
    "GUARD_DREAM",
    "GUARD_HYPOTHETICAL",
    "GUARD_JOKE",
    "GUARD_NEGATION",
    "GUARD_PAST",
    "GUARD_THIRD_PERSON",
    "GUARD_ATTEMPTED",
    "GUARD_ORDER",
    "GUARD_LABELS",
    "HEDGE_TERMS",
    "NONLIVE_CONTEXT_MARKERS",
    "NONLIVE_MARKERS",
    "ThreatHit",
    "GateResult",
    "category_for_term",
    "risk_dir_for_category",
    "scan",
    "split_sentences",
    "scope_span",
    "hit_scope",
    "guard_hits",
    "text_guard_hits",
    "has_hedge",
    "conditional_self_harm_flags",
    "hard_signal_guarded",
    "direct_threat_gate",
    "first_threat_hit",
]
