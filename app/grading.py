"""判级规则：硬信号直通 L1，其余按两路证据与三员投票映射置信度与级别。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

LEVEL_L1 = 1
LEVEL_L2 = 2
LEVEL_L3 = 3
LEVELS = (LEVEL_L1, LEVEL_L2, LEVEL_L3)

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
CONFIDENCES = (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM, CONFIDENCE_LOW)

RISK_DIRS = ("suicide", "self_harm", "assault", "none")

# 硬信号规则：命中即直通 L1，不依赖 LLM 判断（architecture §6.3）
HARD_RULES: Dict[str, Dict[str, str]] = {
    "button": {"name": "按键求助", "description": "节点按键求助事件，直接 L1"},
    "tamper": {"name": "防拆断开", "description": "设备防拆触发，直接 L1 并生成设备工单"},
    "explicit_danger": {
        "name": "显式危险词",
        "description": "转写或边缘命中显式自杀/自伤/伤人/求救表述，直接 L1",
    },
}

# 显式危险词按风险方向分组；不做泛化，只收录明确指向的短语，避免歌词/新闻误触发
DANGER_PATTERNS: Dict[str, Tuple[str, ...]] = {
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

_DANGER_PRIORITY = ("suicide", "self_harm", "assault", "danger")

_ASSAULT_DANGER_WORDS = ("打人了", "杀人了", "出人命")

# 文本情绪线索：仅在缺少音频情绪模型时作为单路线索，不能让级别升到 L1
EMOTION_CUE_WORDS: Tuple[str, ...] = (
    "害怕", "恐惧", "忍你很久", "忍无可忍", "凭什么", "针对我", "气死", "恨你",
    "绝望", "崩溃", "想哭", "委屈", "压抑", "无助", "孤独", "烦躁", "火大",
    "欺负", "打我", "受够", "受不了", "被针对",
)

# 声学情绪里“高唤醒/负性”的类别，只有这些类别才可能作为声学路证据。
# 说明（2026-11-26 情绪审计，见 diag2/emotion-audit/REPORT.md）：
# - "surprised" 不分正负性（惊吓/惊喜都可能），实测在高危 TTS 上大量出现，故从证据白名单移除；
# - "happy" 是 emotion2vec+ base 的强势占位类，实测对自杀/求救文本仍输出 0.78~1.00，
#   不能作为“情绪异常”证据，遇到高危文本时必须按矛盾抑制处理。
EMOTION_ZH_LABELS = {
    "angry": "愤怒",
    "disgusted": "厌恶",
    "fearful": "恐惧",
    "happy": "开心",
    "neutral": "中立",
    "other": "其他",
    "sad": "低落",
    "surprised": "惊讶",
    "unknown": "未知",
}
RISK_RELEVANT_EMOTIONS = ("angry", "fearful", "sad", "disgusted")
POSITIVE_EMOTIONS = ("happy",)
HIGH_AROUSAL_EMOTIONS = RISK_RELEVANT_EMOTIONS  # 兼容旧名；白名单已移除 surprised


@dataclass
class HardSignal:
    """硬信号命中结果。"""

    rule_id: str
    rule_name: str
    risk_dir: str
    reason: str
    matched: List[str] = field(default_factory=list)
    device_ticket: bool = False
    reliability: float = 0.98

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "risk_dir": self.risk_dir,
            "reason": self.reason,
            "matched": list(self.matched),
            "device_ticket": self.device_ticket,
            "reliability": self.reliability,
        }


@dataclass
class GradingResult:
    """判级结果（不含线索编号，由存储层生成）。"""

    level: int
    confidence: str
    risk_dir: str
    reason: str
    suggested_action: str
    chair_summary: str
    hard_signal: Optional[Dict[str, Any]] = None


def _safe_hour(ts_ms: int) -> int:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000.0).hour
    except (ValueError, OSError, OverflowError):
        return 12


# 时段语境词：出现这些词说明说的是「夜间/熄灯后」的事，黑话在这个时段更可疑
NIGHT_CONTEXT_WORDS: Tuple[str, ...] = (
    "今晚", "今夜", "晚上", "半夜", "夜里", "深夜", "熄灯", "后半夜", "凌晨",
    "明晚", "夜里头",
)


def detect_night_words(text: str) -> List[str]:
    """返回转写里命中的夜间词（按 NIGHT_CONTEXT_WORDS 顺序、去重）。

    - 子串匹配，不做语义推断（「今晚开饭」命中「今晚」）；
    - 空文本返回 []；
    - 按 NIGHT_CONTEXT_WORDS 顺序返回并去重。
    """
    source = str(text or "")
    if not source:
        return []
    hits: List[str] = []
    for word in NIGHT_CONTEXT_WORDS:
        if word in source and word not in hits:
            hits.append(word)
    return hits


DEFAULT_SCHEDULE: Dict[str, Any] = {
    "default": {"lights_out": "21:00", "wake": "06:00"},
    "rooms": {},
}


def _parse_hhmm(value: str, fallback: int) -> int:
    """把 "HH:MM" 解析成当天分钟数；非法返回 fallback 小时 * 60。"""
    text = str(value or "").strip().replace("：", ":")
    if ":" in text:
        try:
            hour, minute = [int(x) for x in text.split(":")[:2]]
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour * 60 + minute
        except ValueError:
            pass
    return fallback * 60


def schedule_window(schedule: Optional[Dict[str, Any]], room: Optional[str] = None) -> Tuple[int, int, str]:
    """返回 (熄灯分钟, 起床分钟, 来源说明)：监室配置优先，其次默认。"""
    data = schedule if isinstance(schedule, dict) else DEFAULT_SCHEDULE
    rooms = data.get("rooms") if isinstance(data.get("rooms"), dict) else {}
    room_cfg = rooms.get(str(room or "")) if room else None
    if isinstance(room_cfg, dict) and room_cfg:
        base = room_cfg
        source = "监室「%s」配置" % room
    else:
        base = data.get("default") if isinstance(data.get("default"), dict) else {}
        source = "默认作息"
    start = _parse_hhmm(str((base or {}).get("lights_out") or ""), 21)
    end = _parse_hhmm(str((base or {}).get("wake") or ""), 6)
    return start, end, source


def time_context(
    text: str,
    ts_ms: int,
    cfg: Optional[Any] = None,
    schedule: Optional[Dict[str, Any]] = None,
    room: Optional[str] = None,
) -> Dict[str, Any]:
    """判断「时段语境」：词面提到夜间，或触发时刻落在（该监室的）熄灯时段。

    用途：黑话命中且时段异常时至少升到 L2 推送；白天正常语境才允许留档。
    作息表优先用看板配置的 `schedule`（监室级 → 默认级），未配置时回退 `grading.night_hours`。
    """
    source = str(text or "")
    words = [word for word in NIGHT_CONTEXT_WORDS if word in source]
    try:
        moment = datetime.fromtimestamp(int(ts_ms) / 1000.0)
        minutes = int(moment.hour) * 60 + int(moment.minute)
    except (ValueError, OSError, OverflowError):
        minutes = -1
    if schedule:
        start_min, end_min, window_source = schedule_window(schedule, room)
    else:
        night_hours = list(getattr(cfg, "night_hours", None) or [21, 6])
        start_h, end_h = (int(night_hours[0]), int(night_hours[1])) if len(night_hours) >= 2 else (21, 6)
        start_min, end_min = start_h * 60, end_h * 60
        window_source = "grading.night_hours"
    if minutes < 0:
        clock_night = False
    elif start_min == end_min:
        clock_night = False
    elif start_min < end_min:
        clock_night = start_min <= minutes < end_min
    else:  # 跨零点，如 21:30-06:30
        clock_night = minutes >= start_min or minutes < end_min
    hour = minutes // 60 if minutes >= 0 else -1
    return {
        "abnormal": bool(words or clock_night),
        "words": words,
        "clock_night": clock_night,
        "hour": hour,
        "night_hours": [start_min // 60, end_min // 60],
        "window": "%02d:%02d–%02d:%02d" % (start_min // 60, start_min % 60, end_min // 60, end_min % 60),
        "window_source": window_source,
        "room": str(room or ""),
    }


# 抑制保护：黑话命中时，若转写里还有这些「共现风险词」，不做「语义正常」判定，
# 至少留档三级线索（避免「今晚开饭，把刀带上」这类话被当成正常语境丢掉）。
RISK_COOCCURRENCE: Tuple[str, ...] = (
    "刀", "匕首", "绳子", "绳", "血", "掐", "勒", "杀", "捅", "毒", "药",
    "炸药", "汽油", "打", "踹", "咬", "绑",
)


def has_risk_cooccurrence(text: str) -> bool:
    """转写里是否还有共现风险词（用于阻止「语义正常」误抑制）。"""
    source = str(text or "")
    return any(word in source for word in RISK_COOCCURRENCE)


# 边缘 KWS 命中里「语境歧义大」的词：正常对话也常说，不能单独当风险证据
AMBIGUOUS_EDGE_KWS = {
    "有人吗", "有人吗有人吗", "来人", "来人啊", "快来人", "快来人啊", "有没有人",
    "快过来", "快过来帮忙", "叫人", "快叫人", "帮我叫人", "快喊人", "快打电话",
    "打一一零", "打一二零", "快报警", "报警", "快报警啊", "别动", "别过来",
    "不要过来", "你别过来", "滚开", "快跑", "快拦住", "你敢", "你敢动",
    "我错了", "饶了我", "别碰我", "别抢我", "我快不行了", "喘不上气",
}


_SLANG_TERMS_CACHE: Optional[set] = None


def _slang_terms() -> set:
    """懒加载黑话词集合（避免 grading 模块顶层依赖向量适配器）。"""
    global _SLANG_TERMS_CACHE
    if _SLANG_TERMS_CACHE is None:
        try:
            from app.adapters.vector import DEFAULT_SLANG

            _SLANG_TERMS_CACHE = {
                str(item.get("term") or "").strip() for item in DEFAULT_SLANG
            }
        except Exception:
            _SLANG_TERMS_CACHE = set()
    return _SLANG_TERMS_CACHE


# 低信息量「恐惧类」日常词：单独出现时不应作为 L2 弱证据（「我怕黑」「我怕迟到」都会说）。
WEAK_CONTEXT_KWS = frozenset({
    "我怕", "我害怕", "害怕", "有点怕", "好怕", "我担心", "担心", "好担心",
})

# 非现场语境（新闻/影视/歌词/广播）：这些语境里的危险词不应作为风险证据
NONLIVE_CONTEXT_MARKERS = ("新闻", "报道", "电视", "电影", "歌词", "广播", "电视剧", "纪录片", "梦里")
# 日常夸张前缀（饿得想死/笑死/累死）：紧跟这些字的「想死」不算风险
WEAK_EXAGGERATION_PREFIX = ("饿", "累", "笑", "热", "冷", "困", "气", "烦", "吓", "忙")

# 影视语境强制 L3（2026-11-30 用户口径）：转写只要出现「电影/电视剧」，
# 整条一律按 L3 只留档——不推送、不计分、不参与累计与情绪窗口升级。
# 与 NONLIVE_CONTEXT_MARKERS 的区别：那里只是把附近的危险词「降级」（仍可能走 L2 复核），
# 这里是更硬的「强制 L3」：即使同时命中一级关键词、负面情绪或硬信号也不得抬级，
# 避免「聊电影/电视剧」被当成现场危险。
FORCE_L3_MARKERS: Tuple[str, ...] = ("电影", "电视剧")


# 匹配时忽略的标点/空白：ASR 输出通常带标点（"我想走了，真的。"），
# 而配置里的短语是裸文本；不归一化会导致真实语音永远匹配不上。
_MATCH_DROP = set(" \t\r\n\u3000，。！？、；：,.!?;:\"'“”‘’（）()【】[]《》<>…—-·~")


def normalize_for_match(text: str) -> str:
    """去掉标点与空白，只保留文字/数字，用于短语与标记的子串匹配。"""
    return "".join(ch for ch in str(text or "") if ch not in _MATCH_DROP)


def detect_force_l3(text: str, markers: Optional[Sequence[str]] = None) -> List[str]:
    """返回命中的影视语境强制 L3 标记（按 markers 顺序、去重）。

    - 空文本返回 []；
    - markers 为空（None / 空序列 / 全是空串）时使用 FORCE_L3_MARKERS；
    - 只做子串匹配，不做语义推断（「看电影」同样命中「电影」）。
    """
    source = str(text or "")
    if not source:
        return []
    if isinstance(markers, str):  # 防御：误传单个字符串时按一个标记处理，不按字符拆
        raw_markers: Sequence[Any] = (markers,)
    else:
        raw_markers = markers or ()
    pool = [str(mark or "").strip() for mark in raw_markers]
    if not any(pool):
        pool = [str(mark) for mark in FORCE_L3_MARKERS]
    normalized = normalize_for_match(source)
    hits: List[str] = []
    for marker in pool:
        needle = normalize_for_match(marker)
        if needle and needle in normalized and marker not in hits:
            hits.append(marker)
    return hits


# 短语交替（2026-11-30 用户口径：「第一次收到『我想走了』是正常，第二次异常，第二次为 L3」）：
# 同一节点、同一句话在窗口内反复出现时，
#   - 第 1、3、5… 次 → 正常，忽略（不建线索，只保留 transcripts 里那条转写）；
#   - 第 2、4、6… 次 → 异常，强制 L3 只留档（出线索，但不推送、不计分、不参与升级）。
# 与 FORCE_L3_MARKERS 的区别：markers（电影/电视剧）每次命中都强制建 L3 线索；
# phrases 额外叠加「交替」，交替判断在 pipeline 里用窗口内转写计数完成。
FORCE_L3_PHRASES: Tuple[str, ...] = ("我想走了",)


def detect_force_l3_phrases(
    text: str, phrases: Optional[Sequence[str]] = None
) -> List[str]:
    """返回命中的「短语强制 L3」短语（按 phrases 顺序、去重）。

    - 只做子串匹配，不做语义推断；
    - 空文本返回 []；
    - phrases 为 None / 空序列 / 全是空串时回退默认 FORCE_L3_PHRASES；
    - 防御误传单个字符串（按一个短语处理，不按字符拆）。
    """
    source = str(text or "")
    if not source:
        return []
    if isinstance(phrases, str):  # 防御：误传字符串时按一个短语处理
        raw_phrases: Sequence[Any] = (phrases,)
    else:
        raw_phrases = phrases or ()
    pool = [str(phrase or "").strip() for phrase in raw_phrases]
    if not any(pool):
        pool = [str(phrase) for phrase in FORCE_L3_PHRASES]
    normalized = normalize_for_match(source)
    hits: List[str] = []
    for phrase in pool:
        needle = normalize_for_match(phrase)
        if needle and needle in normalized and phrase not in hits:
            hits.append(phrase)
    return hits


# 与弱词共现才能提升可信度的风险词（出现任一即视为有风险语境）。
RISK_CONTEXT_KWS = (
    "死", "杀", "血", "刀", "跳", "打", "救", "疼", "伤", "割", "绳", "药",
    "自杀", "不想活", "活不下去", "解脱", "遗书", "上吊", "烧炭", "跳河",
)

# ASR 常见幻觉/无意义输出特征（命中则判为低质量转写）。
ASR_HALLUCINATION_PATTERNS = (
    "请不吝点赞", "订阅转发", "打赏支持", "明镜与点点", "字幕由", "字幕组",
    "www.", "http", "谢谢观看", "下期再见",
)


def asr_quality(text: str) -> float:
    """估计整句转写的可用度（0–1）。

    用途：转写是弱模型输出，乱码/幻觉不应被当成高可靠证据（此前固定 0.9）。
    规则：长度、中文占比、重复字符、常见幻觉前缀。**不是**事实成立概率。
    """
    source = str(text or "").strip()
    if not source:
        return 0.0
    for pat in ASR_HALLUCINATION_PATTERNS:
        if pat in source:
            return 0.2
    total = len(source)
    chinese = sum(1 for ch in source if "\u4e00" <= ch <= "\u9fff")
    ratio = chinese / max(total, 1)
    score = 1.0
    if total < 5:
        score = 0.35
    elif total < 8:
        score = 0.6
    elif total < 12:
        score = 0.8
    if ratio < 0.6:
        score *= 0.6
    # 同一字符连续出现 4 次以上，多为识别抖动
    run = 1
    for i in range(1, len(source)):
        run = run + 1 if source[i] == source[i - 1] else 1
        if run >= 4:
            score *= 0.5
            break
    # 虚词占比过高 = 语义空转（如「因为我怕的就是现在后上传」），信息量低
    function_chars = "因为我你他她它们的了是在就都也还又和与或被把吗呢吧啊这那他个上下来去"
    func_ratio = sum(1 for ch in source if ch in function_chars) / max(total, 1)
    if func_ratio >= 0.55:
        score *= 0.5
    elif func_ratio >= 0.45:
        score *= 0.75
    # 含风险词说明转写大概率有实际内容，不再往下压
    if any(word in source for word in RISK_CONTEXT_KWS):
        score = max(score, 0.75)
    return max(0.0, min(1.0, round(score, 3)))


def edge_keyword_hits(
    event_kws: Optional[Sequence[Dict[str, Any]]],
    levels: Sequence[int] = (1, 2),
    transcript: str = "",
) -> List[Dict[str, str]]:
    """把边缘 KWS 命中转成**弱文本证据**。

    背景：中心判级原先只看 ASR 转写，边缘命中的词（如「出事了」）若没进危险词表就会漏判。
    这里只采纳**词条等级 L1/L2 且不属于歧义词**的命中，可靠性按弱处理（0.6），
    效果是把「边缘听见了、但转写没兜住」的情况补成 L2，而不是直接 L1。
    """
    if not event_kws:
        return []
    # 黑话探针词只负责「听见后放行到中心」，不当作文本风险证据：
    # 否则「开饭」这类词会直接把线索抬到 L2，绕开中心语义判断。
    slang_terms = _slang_terms()
    wanted = set(int(x) for x in levels)
    hits: List[Dict[str, str]] = []
    seen = set()
    for item in event_kws:
        if not isinstance(item, dict):
            continue
        word = str(item.get("word") or "").strip()
        if not word or word in seen or word in AMBIGUOUS_EDGE_KWS or word in slang_terms:
            continue
        level = keyword_level(word)
        if level is None or level not in wanted:
            continue
        if float(item.get("conf") or 0) < 0.3:
            continue
        # 低信息量日常词（我怕/害怕/担心）必须与风险词共现，否则不计入
        if word in WEAK_CONTEXT_KWS and not any(
            risk in str(transcript or "") for risk in RISK_CONTEXT_KWS
        ):
            continue
        seen.add(word)
        hits.append({"category": "edge", "word": word, "source": "edge"})
    return hits


# 弱意图表达：语义上指向自杀意念，但单独出现时可能是口语/假设，按 L2 复核而非硬信号
WEAK_INTENT_PHRASES = (
    "想走了", "活着没意思", "活着没意义", "没意思活着", "不如死了",
    "不想活", "没盼头", "没念想",
)


# 紧跟「想走了」的离开场所语境（回家/下班/睡觉），不算轻生
LEAVE_CONTEXT_WORDS = ("回家", "下班", "睡觉", "吃饭", "上厕所", "回去", "宿舍", "监室", "出去")


def detect_weak_intent(text: str) -> List[str]:
    """返回命中的弱意图短语（按 L2 复核，不直接升 L1）。"""
    source = str(text or "")
    hits: List[str] = []
    for phrase in WEAK_INTENT_PHRASES:
        idx = source.find(phrase)
        if idx < 0:
            continue
        if phrase == "想走了":
            tail = source[idx + len(phrase): idx + len(phrase) + 8]
            if any(word in tail for word in LEAVE_CONTEXT_WORDS):
                continue
        hits.append(phrase)
    return hits


def scan_danger_words(text: str) -> List[Dict[str, str]]:
    """扫描硬信号词，返回 [{category, word}]，同一词只报一次。"""
    source = str(text or "")
    if not source:
        return []
    hits: List[Dict[str, str]] = []
    seen = set()
    for category in _DANGER_PRIORITY:
        for word in DANGER_PATTERNS[category]:
            if word in source and word not in seen:
                # 否定语境（我不会去死的）不算关键词；转述/影视仍保留为 L2 复核
                idx = source.find(word)
                before = source[max(0, idx - 3) : idx]
                if any(before.endswith(neg) for neg in HARD_DOWNGRADE_NEGATION):
                    seen.add(word)
                    continue
                # 新闻/影视/歌词语境不算风险证据
                window = source[max(0, idx - 15) : idx + len(word) + 15]
                if any(marker in window for marker in NONLIVE_CONTEXT_MARKERS):
                    seen.add(word)
                    continue
                # 日常夸张（饿得想死/笑死）不算风险证据
                if word in ("想死", "死了") and any(p in before for p in WEAK_EXAGGERATION_PREFIX):
                    seen.add(word)
                    continue
                seen.add(word)
                hits.append({"category": category, "word": word})
                break
    return hits


def detect_emotion_cues(text: str) -> List[str]:
    """文本情绪线索词（不是硬信号，不能单独升 L1）。"""
    source = str(text or "")
    return [word for word in EMOTION_CUE_WORDS if word in source]


def _risk_dir_for_category(category: str, matched: Sequence[str]) -> str:
    if category == "danger":
        if any(word in _ASSAULT_DANGER_WORDS for word in matched):
            return "assault"
        return "none"
    return category if category in RISK_DIRS else "none"


# 硬信号语境门控：命中这些词附近时，不按 L1 硬信号处理（降为文本弱证据，仍需复核）
HARD_DOWNGRADE_CONTEXT = (
    "说", "听说", "新闻", "报道", "电视", "电影", "歌词", "广播", "上次", "以前",
    "曾经", "他说", "她说", "我哥", "我姐", "我爸", "我妈", "开玩笑", "如果", "假如",
    "要是", "万一", "梦里",
)
HARD_DOWNGRADE_NEGATION = ("不", "没", "别", "不会", "不要", "没有", "未", "从不", "从没")


def _hard_signal_downgraded(text: str, word: str) -> bool:
    """判断危险词是否处在转述/影视/否定/假设语境里。

    只在硬信号（L1）判定时使用；文本仍会作为弱证据进入判级（L2 复核），
    避免「我哥上次说他想跳楼」「我不会去死的」直接升 L1。
    """
    source = str(text or "")
    if not source or not word:
        return False
    start = 0
    while True:
        idx = source.find(word, start)
        if idx < 0:
            return False
        window = source[max(0, idx - 15) : idx + len(word) + 15]
        if any(marker in window for marker in HARD_DOWNGRADE_CONTEXT):
            return True
        before = source[max(0, idx - 3) : idx]
        if any(before.endswith(neg) for neg in HARD_DOWNGRADE_NEGATION):
            return True
        start = idx + 1


def detect_hard_signal(
    event: Optional[Dict[str, Any]] = None,
    transcript: str = "",
    enabled_rules: Optional[Iterable[str]] = None,
) -> Optional[HardSignal]:
    """按规则检测硬信号；enabled_rules 为空时使用全部内置硬信号。"""
    event = event or {}
    enabled = set(enabled_rules) if enabled_rules is not None else set(HARD_RULES)

    sensor = event.get("sensor") or {}
    event_type = str(event.get("type") or "")

    if "button" in enabled and (sensor.get("button") or event_type == "help"):
        return HardSignal(
            rule_id="button",
            rule_name=HARD_RULES["button"]["name"],
            risk_dir="none",
            reason="检测到按键求助信号，按硬信号规则直接升级 L1",
            matched=["button/help"],
            reliability=0.99,
        )

    if "tamper" in enabled and (sensor.get("tamper") or event_type == "tamper"):
        return HardSignal(
            rule_id="tamper",
            rule_name=HARD_RULES["tamper"]["name"],
            risk_dir="none",
            reason="检测到防拆断开信号，按硬信号规则直接升级 L1，并生成设备工单",
            matched=["tamper"],
            device_ticket=True,
            reliability=0.99,
        )

    if "explicit_danger" in enabled:
        sources: List[str] = [transcript]
        sources.append(str(event.get("trigger") or ""))
        for item in event.get("kws") or []:
            if isinstance(item, dict):
                sources.append(str(item.get("word") or ""))
        combined = " ".join(source for source in sources if source)
        hits = scan_danger_words(combined)
        # 语境门控：转述/影视/否定/假设中的危险词不按 L1 硬信号处理
        combined_text = "%s %s" % (transcript, str(event.get("trigger") or ""))
        hits = [h for h in hits if not _hard_signal_downgraded(combined_text, h["word"])]
        if hits:
            category = hits[0]["category"]
            words = [hit["word"] for hit in hits]
            risk_dir = _risk_dir_for_category(category, words)
            return HardSignal(
                rule_id="explicit_danger",
                rule_name=HARD_RULES["explicit_danger"]["name"],
                risk_dir=risk_dir,
                reason="显式危险表述命中「%s」，按硬信号规则直接升级 L1" % "、".join(words),
                matched=words,
                reliability=0.95,
            )
    return None


# ---------- 关键词等级（边缘词表的 L1/L2/L3 标注） ----------

_KEYWORD_LEVELS: Dict[str, int] = {}
_KEYWORD_LEVELS_PATH: Optional[str] = None


def load_keyword_levels(path: Optional[str]) -> Dict[str, int]:
    """读取关键词等级表（短语<TAB>等级<TAB>场景）；文件缺失返回空表，不影响主流程。"""
    global _KEYWORD_LEVELS, _KEYWORD_LEVELS_PATH
    target = str(path or "")
    if not target:
        return _KEYWORD_LEVELS
    if target == _KEYWORD_LEVELS_PATH:
        return _KEYWORD_LEVELS
    table: Dict[str, int] = {}
    try:
        with open(target, "r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2 or parts[0] == "phrase":
                    continue
                try:
                    table[parts[0]] = int(parts[1])
                except ValueError:
                    continue
    except OSError as exc:
        table = {}
        # 不许静默：等级表读不到 = 所有词 keyword_level 返回 None = 演示记分恒 0 = 不出线索
        logger.error(
            "关键词等级表不可用（演示记分将对所有词返回 0 分）: %s（%s）", target, exc
        )
    _KEYWORD_LEVELS = table
    _KEYWORD_LEVELS_PATH = target
    return _KEYWORD_LEVELS


def scan_level_words(text: str) -> List[Dict[str, str]]:
    """按两级关键词表（177 条 L1 + 56 条 L2）扫描转写文本。

    与 scan_danger_words（77 条硬信号词，决定"硬信号直通 L1"）互补：
    演示记分的词源是这张两级表，必须由中心自己扫，否则边缘 KWS 一漏命中整条链路就断。
    同一段里按词去重（长词优先，避免"杀人"与"杀人了"重复计分）。
    """
    source = str(text or "")
    if not source:
        return []
    hits: List[Dict[str, str]] = []
    seen = set()
    for word in sorted(_KEYWORD_LEVELS, key=len, reverse=True):
        if word and word not in seen and word in source:
            seen.add(word)
            hits.append({"category": "keyword", "word": word, "source": "text"})
    return hits


def keyword_level(word: str) -> Optional[int]:
    """返回关键词等级；未收录返回 None。

    等级来源：config/keywords.levels.tsv（边缘 KWS 词表 + 中心文本扫描共用）。
    演示记分只认两级：
      1 = 一级关键词（救命/打死你…）→ 10 分
      2 = 二级关键词（别推我/我受不了了…）→ 5 分
      3 = 三级词（歧义/弱词）→ 不计分，仅证据展示
    """
    return _KEYWORD_LEVELS.get(str(word or "").strip())


# ---------- 时段修正（允许时段，不是第四级） ----------
#
# 设计见 docs/grading-model.md §4：只有显式配置了 allowed_hours 的短语参与；
# 时段内降一档、时段外升到三级（有暗语/声响/高情绪时可到二级），
# 永不允许时段单独抬到 L2 以上，也不降级硬信号。


def parse_time_window(window: str) -> Optional[Tuple[int, int]]:
    """把 "HH:MM-HH:MM" 解析成当天分钟数区间；跨零点返回 (start, end+1440)。"""
    text = str(window or "").strip().replace("：", ":")
    if "-" not in text:
        return None
    left, _, right = text.partition("-")
    try:
        sh, sm = [int(x) for x in left.strip().split(":")[:2]]
        eh, em = [int(x) for x in right.strip().split(":")[:2]]
    except (ValueError, IndexError):
        return None
    if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
        return None
    start = sh * 60 + sm
    end = eh * 60 + em
    if end <= start:  # 跨零点，如 21:00-06:00
        end += 24 * 60
    return start, end


def in_allowed_window(
    windows: Sequence[str], ts_ms: int, tolerance_min: int = 20
) -> bool:
    """判断时间戳是否落在任一允许时段内（含两端容差，支持跨零点）。"""
    try:
        moment = datetime.fromtimestamp(int(ts_ms) / 1000.0)
    except (ValueError, OSError, OverflowError):
        return False
    minutes = moment.hour * 60 + moment.minute
    tolerance = max(0, int(tolerance_min))
    for window in windows or []:
        parsed = parse_time_window(window)
        if parsed is None:
            continue
        start, end = parsed
        candidates = (minutes, minutes + 24 * 60)
        for candidate in candidates:
            if start - tolerance <= candidate <= end + tolerance:
                return True
    return False


def time_modifier(
    text: str, ts_ms: int, cfg: Optional[Any] = None
) -> Dict[str, Any]:
    """判断文本是否命中「允许时段」短语，返回修正建议（不改级别本身）。

    返回 {applied, phrase, in_window, windows, reason}。
    """
    phrase_map = getattr(cfg, "allowed_hours", None) or {}
    content = str(text or "")
    if not phrase_map or not content:
        return {"applied": False}
    tolerance = int(getattr(cfg, "time_tolerance_min", 20) or 0)
    for phrase, windows in phrase_map.items():
        phrase_text = str(phrase or "").strip()
        if not phrase_text or phrase_text not in content:
            continue
        window_list = list(windows or [])
        if not window_list:
            continue
        inside = in_allowed_window(window_list, ts_ms, tolerance)
        return {
            "applied": True,
            "phrase": phrase_text,
            "in_window": inside,
            "windows": window_list,
            "tolerance_min": tolerance,
            "reason": (
                "「%s」在允许时段（%s）内，按规则降一档" % (phrase_text, "、".join(window_list))
                if inside
                else "「%s」不在允许时段（%s）内，按规则升到三级线索" % (phrase_text, "、".join(window_list))
            ),
        }
    return {"applied": False}


# ---------- 累计积分（滑动窗口） ----------
#
# 设计见 docs/grading-model.md：单次三级只记账（+1），二级 +3，一级 +6；
# 10 分钟窗口内累计 >=3 升 L2、>=6 升 L1。频率本身是信号，但必须防重复计分。

CUMULATIVE_DEFAULT = {
    "window_s": 600,
    "dedup_s": 30,
    "weight_level1": 6,
    "weight_level2": 3,
    "weight_level3": 1,
    "escalate_l2_score": 3,
    "escalate_l1_score": 6,
}


# ===== 演示记分规则（2026-11-29）=====
# 关键词只有两级：
#   一级关键词（救命/打死你…）= 10 分
#   二级关键词（别推我/我受不了了…）= 5 分
# 负面情绪（仅 angry/fearful 高唤醒类别，见 DEMO_EMO_ESCALATE_LABELS）= 2 分
# 记分窗口 = config.grading.emotion_window_s（默认 300 秒），同节点窗口内累计：
#   ≥10 分 → L1（推送狱警）
#   5–9 分 → L2（留档，不推送）
#   2–4 分 → L3（留档）
#   <2 分 → 不出线索（仅保存转写）
# 2026-11-30 口径变更（用户需求：L2 与 L3 一起累计）：二级关键词分与情绪分并入同一
# 「弱证据池」，窗口内合计**跨过** 10 分即升 L1（只在跨过那一刻升一次，池子已超阈值不重复升）；
# 一级关键词仍即时 L1。本次记分只有情绪且未跨阈值 → L3，有二级词 → L2。
# 情绪计分的最低置信度（低于则只展示不计分），可用 config.grading.demo_emotion_min_score 覆盖。
# 口径演变：0.85 → 0.7（2026-11-30 上午，想让真人情绪更容易计分）→ 0.85（2026-11-30 晚，
# 节点改成持续分片后实测 0.7 会把正常对话的 sad/fearful 高频计分，5 段≈20 秒就凑出 L1）。
# 结论：宁可用 0.85 少报，也不要让日常对话刷出 L1。
DEMO_EMO_MIN_SCORE = 0.85
# 演示计分只认高唤醒情绪：angry / fearful（2026-11-30 用户拍板口径 B1）。
# 依据（情绪审计实测）：可计分样本里 sad 占 17/19，且全部是日常对话误判——
# 提高阈值也挡不住（0.85 门下的日常片段照样输出 sad 0.93~0.99，5 段就凑出一次假 L1）。
# sad / disgusted 仍写 transcripts、仍可作证据展示，只是不再计分。
DEMO_EMO_ESCALATE_LABELS: Tuple[str, ...] = ("angry", "fearful")
DEMO_SCORE_KEYWORD_L1 = 10
DEMO_SCORE_KEYWORD_L2 = 5
DEMO_SCORE_EMOTION = 2
DEMO_SCORE_PUSH = 10
DEMO_SCORE_L2_MIN = 5
DEMO_SCORE_L3_MIN = 2


def demo_emotion_eligible(label: Any, score: Any, min_score: float) -> bool:
    """演示模式：本次情绪输出是否可计分（+2 分）。

    三项统一在这里判断，避免口径散落在调用方：
      1. label 归一（str().strip().lower()）后属于 DEMO_EMO_ESCALATE_LABELS（只认 angry/fearful）；
      2. 置信度 score >= min_score（默认 0.85，配置 demo_emotion_min_score 可覆盖）；
      3. score 必须是可转成 float 的数值，否则一律不计分。
    人声门（speech_ok）不在这里判，由调用方保持原逻辑。
    注意：sad / disgusted 在此返回 False（不计分），但它们仍写 transcripts、仍可作证据展示。
    """
    text = str(label or "").strip().lower()
    if text not in DEMO_EMO_ESCALATE_LABELS:
        return False
    try:
        value = float(score)
    except (TypeError, ValueError):
        return False
    return value >= float(min_score)


def demo_score(
    keyword_hits: Sequence[Dict[str, Any]],
    emotion_usable: bool,
) -> Tuple[int, Dict[str, int]]:
    """计算本次片段的演示记分；返回 (总分, 明细)。"""
    detail = {"keyword_l1": 0, "keyword_l2": 0, "emotion": 0}
    seen = set()  # 同一词可能同时来自转写扫描与边缘命中，记分只算一次
    for hit in keyword_hits or []:
        if not isinstance(hit, dict):
            continue
        word = str(hit.get("word") or "")
        if not word or word in seen:
            continue
        seen.add(word)
        level = keyword_level(word)
        if level == 1:
            detail["keyword_l1"] += DEMO_SCORE_KEYWORD_L1
        elif level == 2:
            detail["keyword_l2"] += DEMO_SCORE_KEYWORD_L2
    if emotion_usable:
        detail["emotion"] = DEMO_SCORE_EMOTION
    return sum(detail.values()), detail


def demo_level_points(
    cur: Dict[str, int], prior: Dict[str, int]
) -> Tuple[Optional[int], str]:
    """按「本次得分 + 窗口内历史分」定级（2026-11-30 起二级关键词与情绪同池累计）。

    cur/prior 键：kw1=一级关键词分，kw2=二级关键词分，emo=情绪分。

    口径（L2 与 L3 合并累计）：
      * 一级关键词（10 分/词）仍即时 L1；
      * 二级关键词（5 分/词）与负面情绪（2 分/次）并入同一个「弱证据池」，
        窗口内合计**跨过** 10 分（prior_weak < 10 <= prior_weak + cur_weak）时升 L1；
      * 只在跨过的那一刻升一次：池子已 ≥10 分时，本次再记分仍按本次证据留档
        （本次有二级词 → L2；本次只有情绪 → L3），不重复升 L1；
      * 不封顶：单条多个二级词/多次情绪照常累加（二级词 5×n、情绪 2×n）。
    """
    cur_kw1 = int(cur.get("kw1") or 0)
    cur_kw2 = int(cur.get("kw2") or 0)
    cur_emo = int(cur.get("emo") or 0)
    prior_kw2 = int(prior.get("kw2") or 0)
    prior_emo = int(prior.get("emo") or 0)
    # 弱证据池：二级关键词 5 分/个 + 负面情绪 2 分/次，共用同一份窗口历史
    cur_weak = cur_kw2 + cur_emo
    prior_weak = prior_kw2 + prior_emo
    if cur_kw1 > 0:
        return LEVEL_L1, "一级关键词命中"
    if cur_weak > 0:
        if prior_weak < DEMO_SCORE_PUSH <= prior_weak + cur_weak:
            return LEVEL_L1, "二级关键词与情绪累计达到阈值"
        return (
            (LEVEL_L2, "二级关键词留档")
            if cur_kw2 > 0
            else (LEVEL_L3, "负面情绪留档")
        )
    return None, "本次无记分"


# 窗口内负面情绪次数达到该值即升 L1：每次 +2 分，5 次正好等于推送阈值 10 分。
# 保留为显式常量（而不是散落在判断条件里），改口径时只改这一处并同步 docs/scoring.md。
DEMO_EMO_BURST = 5
assert DEMO_SCORE_EMOTION * DEMO_EMO_BURST == DEMO_SCORE_PUSH, "情绪次数与推送阈值口径不一致"


def demo_merge_level(
    rule_level: Optional[int] = None,
    score_level: Optional[int] = None,
    semantic_level: Optional[int] = None,
) -> Optional[int]:
    """演示模式定级合并：规则路（硬信号/强声学）、记分路、语义路取最严重者。

    数字越小越严重（L1 < L2 < L3）；全部为 None 表示"不出线索"。
    硬信号直通 L1；强声学事件按现场口径只到 L2（不直接推送）；语义兜底最多 L2。
    """
    candidates = [int(level) for level in (rule_level, score_level, semantic_level) if level is not None]
    return min(candidates) if candidates else None


def demo_score_level(total_score: int) -> Optional[int]:
    """按窗口累计分返回级别；None 表示不够分、不出线索。"""
    score = int(total_score)
    if score >= DEMO_SCORE_PUSH:
        return LEVEL_L1
    if score >= DEMO_SCORE_L2_MIN:
        return LEVEL_L2
    if score >= DEMO_SCORE_L3_MIN:
        return LEVEL_L3
    return None


def cumulative_weight(level: int, cfg: Optional[Any] = None) -> int:
    """单次线索的累计权重：L1=6 / L2=3 / L3=1（可由配置覆盖）。"""
    source = cfg if cfg is not None else CUMULATIVE_DEFAULT
    mapping = {
        1: int(getattr(source, "weight_level1", CUMULATIVE_DEFAULT["weight_level1"])),
        2: int(getattr(source, "weight_level2", CUMULATIVE_DEFAULT["weight_level2"])),
        3: int(getattr(source, "weight_level3", CUMULATIVE_DEFAULT["weight_level3"])),
    }
    return mapping.get(int(level), 1)


def cumulative_score(
    records: Sequence[Dict[str, Any]],
    current: Optional[Dict[str, Any]] = None,
    cfg: Optional[Any] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """计算窗口内累计分，返回 {score, count, contributions, deduped}。

    records 是窗口内的历史线索（含 ts/level/risk_dir/clue_id）；current 是本次线索。
    去重口径：同一节点、同一级别、同一风险方向，且与上一条间隔 < dedup_s 时不计分——
    防止电视重播、复读、相同片段重复上报把分刷高。
    """
    source = cfg if cfg is not None else CUMULATIVE_DEFAULT
    window_s = int(getattr(source, "window_s", CUMULATIVE_DEFAULT["window_s"]))
    dedup_s = int(getattr(source, "dedup_s", CUMULATIVE_DEFAULT["dedup_s"]))
    moment = int(now_ms if now_ms is not None else now_ms())
    since = moment - window_s * 1000

    ordered = sorted(
        [r for r in records if int(r.get("ts") or 0) >= since],
        key=lambda r: int(r.get("ts") or 0),
    )
    score = 0
    contributions: List[Dict[str, Any]] = []
    last_key: Optional[Tuple[int, str]] = None
    last_ts = 0
    for record in ordered:
        # 只统计带风险证据的线索：日常闲聊产生的 L3 不参与累计，
        # 否则一次真实 L1 之后的无关话语都会被带着升级（实测踩过）。
        if not int(record.get("risk_bearing", 1) or 0):
            continue
        level = int(record.get("level") or 3)
        risk = str(record.get("risk_dir") or "none")
        key = (level, risk)
        if key == last_key and int(record.get("ts") or 0) - last_ts < dedup_s * 1000:
            continue
        weight = cumulative_weight(level, source)
        score += weight
        contributions.append(
            {
                "clue_id": record.get("clue_id"),
                "ts": int(record.get("ts") or 0),
                "level": level,
                "risk_dir": risk,
                "weight": weight,
            }
        )
        last_key, last_ts = key, int(record.get("ts") or 0)

    deduped = False
    if current is not None and int(current.get("risk_bearing", 1) or 0):
        level = int(current.get("level") or 3)
        risk = str(current.get("risk_dir") or "none")
        key = (level, risk)
        duplicated = key == last_key and moment - last_ts < dedup_s * 1000
        if not duplicated:
            weight = cumulative_weight(level, source)
            score += weight
            contributions.append(
                {"clue_id": None, "ts": moment, "level": level, "risk_dir": risk,
                 "weight": weight, "current": True}
            )
        else:
            deduped = True

    return {
        "score": int(score),
        "count": len(contributions),
        "contributions": contributions,
        "deduped": deduped,
        "window_s": window_s,
    }


def cumulative_escalate(
    level: int, score: int, cfg: Optional[Any] = None, has_strong: bool = True
) -> Tuple[int, str]:
    """按累计分决定是否需要升级；只升不降，返回 (新级别, 原因)。

    has_strong=False 时（本条只有弱信号：关键词/黑话/累计本身），
    窗口累计分再高也**封顶 L2**——避免「两次弱 L2」直接升成 L1。
    """
    source = cfg if cfg is not None else CUMULATIVE_DEFAULT
    l2_score = int(getattr(source, "escalate_l2_score", CUMULATIVE_DEFAULT["escalate_l2_score"]))
    l1_score = int(getattr(source, "escalate_l1_score", CUMULATIVE_DEFAULT["escalate_l1_score"]))
    current = int(level)
    if score >= l1_score and current > LEVEL_L1:
        if not has_strong:
            return LEVEL_L2, ("%d 秒窗口内累计 %d 分（≥%d），但均为弱信号，封顶二级"
                              "（需硬信号或明确危险表述才升一级）") % (
                int(getattr(source, "window_s", CUMULATIVE_DEFAULT["window_s"])), score, l1_score
            )
        return LEVEL_L1, "%d 秒窗口内累计 %d 分（≥%d），升级为一级" % (
            int(getattr(source, "window_s", CUMULATIVE_DEFAULT["window_s"])), score, l1_score
        )
    if score >= l2_score and current > LEVEL_L2:
        return LEVEL_L2, "%d 秒窗口内累计 %d 分（≥%d），升级为二级" % (
            int(getattr(source, "window_s", CUMULATIVE_DEFAULT["window_s"])), score, l2_score
        )
    return current, ""


def scene_support(
    event: Optional[Dict[str, Any]] = None,
    config: Optional[Any] = None,
) -> Dict[str, Any]:
    """评估高危场景佐证：高风险房间、夜间时段、体征异常。"""
    event = event or {}
    grading = getattr(config, "grading", None)
    high_risk_rooms = list(getattr(grading, "high_risk_rooms", []) or [])
    night_hours = list(getattr(grading, "night_hours", []) or [21, 6])

    room = ""
    for key in ("room", "room_id"):
        value = event.get(key)
        if value:
            room = str(value)
            break
    if not room:
        meta = event.get("meta") or {}
        room = str(meta.get("room") or meta.get("room_id") or "")
    if not room:
        source = event.get("source") or {}
        room = str(source.get("room_id") or "")

    room_hit = any(keyword in room for keyword in high_risk_rooms) if room else False
    hour = _safe_hour(int(event.get("ts") or 0))
    night = bool(night_hours) and (hour >= int(night_hours[0]) or hour < int(night_hours[1]))

    sensor = event.get("sensor") or {}
    hr = sensor.get("hr_bpm")
    accel = sensor.get("accel_peak_g")
    physiology_abnormal = bool(
        (isinstance(hr, (int, float)) and hr >= 120)
        or (isinstance(accel, (int, float)) and accel >= 4.0)
    )

    support = bool(room_hit or night or physiology_abnormal)
    label_parts = []
    if room_hit:
        label_parts.append("高风险场景（%s）" % (room or "未知房间"))
    if night:
        label_parts.append("夜间时段")
    if physiology_abnormal:
        label_parts.append("体征异常（心率/加速度越限）")
    return {
        "room": room,
        "high_risk_room": room_hit,
        "night": night,
        "physiology_abnormal": physiology_abnormal,
        "support": support,
        "label": "、".join(label_parts) if label_parts else "常规场景",
    }


@dataclass
class EmotionAssessment:
    """情绪证据可用性判定结果（策略见 diag2/emotion-audit/REPORT.md）。"""

    label: str = ""
    label_zh: str = ""
    score: float = 0.0
    displayable: bool = False  # 是否进入证据链 / 推送
    usable: bool = False  # 是否参与判级（作为声学路证据）
    suppressed: bool = False  # 是否被规则抑制
    reason: str = ""  # 供日志 / 审计机器可读原因
    note: str = ""  # 给值班人员的可读说明（写入主席说明，不进推送证据）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "label_zh": self.label_zh,
            "score": round(float(self.score), 3),
            "displayable": self.displayable,
            "usable": self.usable,
            "suppressed": self.suppressed,
            "reason": self.reason,
            "note": self.note,
        }


def assess_emotion(
    label: str,
    score: float,
    danger_hit: bool = False,
    min_score: float = 0.5,
) -> EmotionAssessment:
    """判定声学情绪能否作为证据（方案 A+B+C 合并口径）。

    规则（按优先级）：
    1. 白名单：只有 angry/fearful/sad/disgusted 四类高唤醒负性情绪可展示、可参与判级；
    2. 矛盾抑制：文本已命中高危表述时，正向情绪（happy）与非负性情绪一律判为
       “文本-情绪矛盾”，标记不可靠、不展示、不参与投票；
    3. 置信度门槛：白名单类别也需 score >= min_score 才可用；
    4. 其余（neutral/other/unknown/surprised/happy）只作为“无情绪证据”处理。
    """
    label = str(label or "")
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 0.0
    label_zh = EMOTION_ZH_LABELS.get(label, label or "未知")
    assessment = EmotionAssessment(label=label, label_zh=label_zh, score=score)

    if not label:
        assessment.suppressed = True
        assessment.reason = "无情绪模型输出"
        return assessment

    if label not in RISK_RELEVANT_EMOTIONS:
        assessment.suppressed = True
        if danger_hit:
            assessment.reason = (
                "文本命中高危表述，而声学情绪为%s（%s，非负性），文本-情绪一致性检查未通过"
                % (label_zh, label)
            )
            assessment.note = "情绪模型输出与高危文本不一致，情绪证据已按规则抑制，不展示、不参与判级"
        else:
            assessment.reason = "非高唤醒负性情绪（%s），不作为风险证据" % label
        return assessment

    if score < float(min_score):
        assessment.suppressed = True
        assessment.reason = "负性情绪但置信度 %.2f 低于门槛 %.2f" % (score, float(min_score))
        return assessment

    assessment.displayable = True
    assessment.usable = True
    assessment.reason = "高唤醒负性情绪且置信度达标，可作声学路辅助证据"
    return assessment


def emotion_is_aroused(label: str, score: float, min_score: float = 0.5) -> bool:
    """情绪模型输出是否构成声学路证据（保留旧接口，口径同 assess_emotion）。"""
    return assess_emotion(label, score, danger_hit=False, min_score=min_score).usable


def compute_confidence(
    text_hit: bool = False,
    acoustic_hit: bool = False,
    emotion_cue: bool = False,
    context_support: bool = False,
    objections: int = 0,
    context_conflict: bool = False,
) -> Tuple[str, str]:
    """计算证据强度；LLM 单独支持最多 medium。

    **情绪不参与置信度**（emotion_cue 保留形参仅为兼容）：
    实测该模型在 TTS 与真实录音上都把正常语气判成高强度负性情绪
    （平静→angry 0.84、无语音→sad 1.00），单独用它抬级别会造成大量 L2 误报。
    情绪仍写入证据链供人工参考，但不再影响级别映射。
    """
    del emotion_cue  # 明确：情绪不计入置信度
    if context_conflict:
        return CONFIDENCE_LOW, "上下文存疑（疑似非现场对话/歌词/广播/新闻），置信度降为低"
    if int(objections) > 0:
        return CONFIDENCE_LOW, "存在 %d 条未消解反对票，置信度降为低" % int(objections)
    if text_hit and acoustic_hit and context_support:
        return CONFIDENCE_HIGH, "文本路与声学路均命中，且有上下文佐证，置信度高"
    if text_hit or acoustic_hit:
        return CONFIDENCE_MEDIUM, "单路命中且上下文不冲突，置信度中"
    return CONFIDENCE_LOW, "无有效命中，置信度低"


def confidence_to_level(confidence: str) -> int:
    """置信度三档映射：high->L1，medium->L2，low->L3。"""
    if confidence == CONFIDENCE_HIGH:
        return LEVEL_L1
    if confidence == CONFIDENCE_MEDIUM:
        return LEVEL_L2
    return LEVEL_L3


# 强声学事件：玻璃破碎/尖叫指向明确危险；撞击/金属摩擦可能只是关门搬床
STRONG_AED_EVENTS = ("glass_break", "scream")


def resolve_level(
    confidence: str,
    hard_signal: Optional[HardSignal],
    text_hit: bool,
    acoustic_hit: bool,
    slang_only: bool = False,
    aed_strong: bool = False,
) -> Tuple[int, str]:
    """规则主导的最终级别；硬信号直通 L1，单路弱证据只能到 L3。

    单路口径（2026-11-27 统一，见 docs/grading-model.md §3）：
      - 文本命中（关键词/LLM 语义）→ L2；
      - 强声学（玻璃/尖叫）→ L2；
      - 弱声学（撞击/金属）→ L3；
      - 仅黑话命中 → L3（黑话歧义大，「开饭」在正常对话里也会出现）；
      - 仅情绪 → L3（情绪不参与定级）。
    """
    if hard_signal is not None:
        return LEVEL_L1, "硬信号「%s」直通 L1" % hard_signal.rule_name
    level = confidence_to_level(confidence)
    if level == LEVEL_L1 and not (text_hit and acoustic_hit):
        return LEVEL_L2, "高置信需两路证据同时命中，当前仅单路，降为 L2"
    if level == LEVEL_L2 and not text_hit:
        if slang_only:
            return LEVEL_L3, "仅黑话命中（无文本/声学佐证），降为 L3 留档"
        if acoustic_hit and not aed_strong:
            return LEVEL_L3, "仅弱声学事件命中（撞击/金属），降为 L3 留档"
    return level, "置信度 %s 映射为 L%d" % (confidence, level)


def infer_risk_dir(
    hard_signal: Optional[HardSignal],
    votes: Optional[Dict[str, Any]] = None,
    slang_matches: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """风险方向推断：硬信号 > 三员投票多数 > 黑话条目。"""
    if hard_signal is not None and hard_signal.risk_dir in RISK_DIRS:
        return hard_signal.risk_dir
    counts: Dict[str, int] = {}
    for reviewer in ("reviewer_a", "reviewer_b", "reviewer_c"):
        vote = (votes or {}).get(reviewer) or {}
        direction = str(vote.get("risk_dir") or "none")
        if direction in RISK_DIRS and direction != "none" and vote.get("decision") == "support":
            counts[direction] = counts.get(direction, 0) + 1
    if counts:
        return max(counts.items(), key=lambda item: item[1])[0]
    for match in slang_matches or []:
        direction = str(match.get("risk_dir") or "none")
        if direction in RISK_DIRS and direction != "none":
            return direction
    return "none"


def build_suggested_action(level: int, risk_dir: str) -> str:
    """生成建议复核点；措辞必须是建议，不得出现指令性结论。"""
    direction = {
        "suicide": "疑似自杀风险",
        "self_harm": "疑似自伤风险",
        "assault": "疑似伤人风险",
        "none": "风险方向待判",
    }.get(risk_dir, "风险方向待判")
    if level == LEVEL_L1:
        return "建议立即复核该片段并调取对应时段视频，结合现场情况按处置规程跟进；%s，尚需人工确认。" % direction
    if level == LEVEL_L2:
        return "建议值班民警当班内复核该线索，必要时调取视频与近期谈话记录；%s，尚需人工确认。" % direction
    return "仅作统计留档，建议纳入月度趋势分析，无需即时处置。"


def build_chair_summary(
    votes: Dict[str, Any],
    level: int,
    confidence: str,
    hard_signal: Optional[HardSignal],
    confidence_reason: str,
    emotion_note: str = "",
) -> str:
    """主席汇总说明：只描述证据与投票，不给结论。"""
    support = oppose = abstain = 0
    for reviewer in ("reviewer_a", "reviewer_b", "reviewer_c"):
        decision = ((votes or {}).get(reviewer) or {}).get("decision", "abstain")
        if decision == "support":
            support += 1
        elif decision == "oppose":
            oppose += 1
        else:
            abstain += 1
    objections = len((votes or {}).get("objections") or [])
    parts = [
        "三员投票：支持 %d / 反对 %d / 弃权 %d" % (support, oppose, abstain),
        "未消解反对 %d 条" % objections,
        confidence_reason,
    ]
    if hard_signal is not None:
        parts.append("判级以规则为主：%s" % hard_signal.reason)
    else:
        parts.append("LLM 仅作辅助，未单独将级别升至 L1")
    if emotion_note:
        parts.append(emotion_note)
    return "；".join(parts) + "。"


def grade(
    *,
    hard_signal: Optional[HardSignal],
    text_hit: bool,
    acoustic_hit: bool,
    emotion_cue: bool,
    context_support: bool,
    context_conflict: bool,
    votes: Dict[str, Any],
    slang_matches: Optional[List[Dict[str, Any]]] = None,
    slang_hit: bool = False,
    emotion_note: str = "",
    slang_only: bool = False,
    aed_strong: bool = False,
    baseline_hit: bool = False,
) -> GradingResult:
    """完整判级：置信度 -> 级别 -> 风险方向 -> 建议与主席说明。

    baseline_hit（2026-12-03 情绪替换）：**已停用，不再参与定级**。
    个人基线偏离改由演示记分链路处理：本段命中即 +2 分出 L3 线索，
    窗口内累计（含与二级关键词同池）跨 10 分升 L1，见 pipeline._node_vote_grade。
    形参仅为兼容旧调用保留，当前不会再据此把 L3 托到 L2。
    """
    objections = len((votes or {}).get("objections") or [])
    confidence, confidence_reason = compute_confidence(
        text_hit=text_hit,
        acoustic_hit=acoustic_hit,
        emotion_cue=emotion_cue,
        context_support=context_support,
        objections=objections,
        context_conflict=context_conflict,
    )
    if hard_signal is not None:
        confidence = CONFIDENCE_HIGH
        confidence_reason = "硬信号规则命中，置信度按高处理"
    # 「仅黑话」时文本路不算命中：黑话单独最多 L3（有关键词/语义支持才走 text_hit）
    text_for_level = bool(text_hit and not slang_only)
    level, level_reason = resolve_level(
        confidence,
        hard_signal,
        text_for_level,
        acoustic_hit,
        slang_only=slang_only,
        aed_strong=aed_strong,
    )
    # 2026-12-03 口径调整：基线偏离不再在 grade() 内托级（原「L3 托到 L2」），
    # 改由演示记分链路出 L3 线索并参与窗口累计升 L1；baseline_hit 形参只为兼容保留。
    _ = baseline_hit
    risk_dir = infer_risk_dir(hard_signal, votes, slang_matches)
    summary = build_chair_summary(
        votes, level, confidence, hard_signal, confidence_reason, emotion_note=emotion_note
    )
    return GradingResult(
        level=level,
        confidence=confidence,
        risk_dir=risk_dir,
        reason="%s；%s" % (level_reason, confidence_reason),
        suggested_action=build_suggested_action(level, risk_dir),
        chair_summary=summary,
        hard_signal=hard_signal.to_dict() if hard_signal else None,
    )


def enabled_hard_rules(config: Optional[Any]) -> List[str]:
    """读取配置中启用的硬信号规则 id。"""
    configured = getattr(getattr(config, "grading", None), "l1_rules", None)
    if not configured:
        return list(HARD_RULES)
    return [rule for rule in configured if rule in HARD_RULES]


def default_rule_items(config: Optional[Any] = None) -> List[Dict[str, Any]]:
    """内置规则包，供 rules 表首次初始化与 /v1/rules 展示。"""
    from app.adapters.vector import DEFAULT_SLANG

    grading = getattr(config, "grading", None)
    thresholds = {
        "high_risk_rooms": list(getattr(grading, "high_risk_rooms", []) or []),
        "night_hours": list(getattr(grading, "night_hours", []) or []),
        "min_emotion_score": float(getattr(grading, "min_emotion_score", 0.5) or 0.5),
        # 情绪证据白名单与矛盾抑制口径（见 assess_emotion）
        "risk_relevant_emotions": list(RISK_RELEVANT_EMOTIONS),
        "positive_emotions": list(POSITIVE_EMOTIONS),
        "emotion_contradiction_suppress": True,
    }
    return [
        {
            "version": "v1-builtin-keyword",
            "kind": "keyword",
            "content": {
                "hard_rules": HARD_RULES,
                "danger_patterns": {key: list(value) for key, value in DANGER_PATTERNS.items()},
                "emotion_cue_words": list(EMOTION_CUE_WORDS),
            },
            "active": True,
            "note": "内置硬信号词与文本情绪线索",
        },
        {
            "version": "v1-builtin-slang",
            "kind": "slang",
            "content": {"entries": DEFAULT_SLANG},
            "active": True,
            "note": "内置黑话词库首版",
        },
        {
            "version": "v1-builtin-threshold",
            "kind": "threshold",
            "content": thresholds,
            "active": True,
            "note": "场景与情绪阈值",
        },
    ]
