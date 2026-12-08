"""黑话匹配器（P2）：语料加载 + ASR 归一化 + 季节/时段/场域/上下文条件激活。

设计依据：``docs/grading-model.md`` §6（时间与季节只作语境、不参与打分）与 §7（黑话语料）。
本模块只回答“这句话此刻是否命中某条黑话”，**不定级、不改权重**：``severity`` 与
``weight`` 原样透出，由慢路径判级使用。

对外接口
--------
``load_corpus(path="config/slang_terms.json") -> SlangCorpus``
    容错加载：文件缺失 / 空文件 / 空数组 / JSON 损坏 / 坏条目都返回可用语料并累计
    ``warnings``，不抛异常。

``match_slang(text, ctx, corpus) -> List[Dict[str, Any]]``
    返回每条命中：``{id, term, matched_text, category, risk_dir, severity, weight,
    note, conditions_applied}``；按语料顺序返回，同一条目只出一条（取最早位置、同位置取
    最长短语）。

``ctx`` 约定::

    {"ts": 事件毫秒时间戳,             # 事件自带时间（docs §6.3），不用服务器当前时间
     "room": "07监室" | None,          # 监室/场域名，用于 rooms 条件
     "recent_texts": ["前一句", ...],   # 会话近文，用于 required_context / exclude_context
     "now_ms": 演示覆盖（可选）}         # 存在时覆盖 ts；仅回放/测试用，生产不要传

语料格式（JSON）
----------------
根节点可以是条目数组（与文档 §7 一致），也可以是带可选 ``festivals`` 覆盖的对象::

    [...条目...]
    {"festivals": {"spring_festival": ["2026-02-17"]}, "terms": [...条目...]}

外层对象也接受 ``entries`` / ``items`` / ``slang`` 作为条目数组键名。
内置节日日历仅 2025-2028（春节当天 / 中秋 / 国庆）；``festivals`` 按节日名逐项覆盖，
未出现在覆盖里的节日仍用内置日期（避免只改一个节日时把其它节日清空）。

条目字段
--------
id / term / aliases / asr_variants / category / risk_dir / severity / weight /
match{mode: substring|exact, case_sensitive} /
conditions{months, festivals[{name, offset_days:[a, b]}], time_windows, rooms,
           required_context, exclude_context} /
season_note / examples / source / updated_at / enabled

条件语义
--------
- ``months`` / ``festivals`` / ``time_windows`` / ``rooms``：任一显式条件不满足 → 不命中；
- ``festivals`` 命中窗口 = 节日当天 + offset_days 天（闭区间；``[-10, 20]`` 表示节前
  10 天到节后 20 天）；同一节日名覆盖日历里的所有年份，任一日期落入窗口即满足；
- ``required_context``：近文 + 当前句至少出现 1 个；``exclude_context``：出现任一 → 不命中；
  近文与当前句**逐句**归一化后匹配，不会跨句拼接出假词；
- ``time_windows``：``"21:00-06:00"`` 支持跨午夜，两端闭区间；一律按 Asia/Shanghai
  （zoneinfo）判断，事件毫秒时间戳先换算到本地时间；
- ``conditions_applied``：True 表示该条件在语料里**存在并已满足**（因此命中），False 表示
  语料未配置该条件、未参与判定。

ASR 归一化
----------
逐字符 NFKC（全角转半角）→ 默认小写 → 只保留 Unicode 字母/数字/组合记号（去掉标点与
空白）。``term`` / ``aliases`` / ``asr_variants``、待匹配文本、上下文短语、房间名使用
同一规则；``exact`` 模式按标点/空白切段后整段相等。

坏条目处理
----------
非对象、缺 term、conditions 不是对象、条件类型错误或全部值非法 → 跳过该条目并写
``warnings``；单条件内的个别非法值只丢弃该值。``enabled=false`` 静默停用。
"""
from __future__ import annotations

import json
import logging
import math
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

__all__ = [
    "DEFAULT_CORPUS_PATH",
    "MATCH_MODES",
    "SEVERITIES",
    "SHANGHAI_TZ",
    "TIMEZONE_NAME",
    "SlangCorpus",
    "SlangTerm",
    "builtin_festival_calendar",
    "in_time_windows",
    "load_corpus",
    "local_datetime",
    "match_slang",
    "normalize_text",
    "parse_time_window",
]

LOG = logging.getLogger(__name__)

DEFAULT_CORPUS_PATH = "config/slang_terms.json"
TIMEZONE_NAME = "Asia/Shanghai"
SHANGHAI_TZ = ZoneInfo(TIMEZONE_NAME)

SEVERITIES = ("high", "medium", "low")
MATCH_MODES = ("substring", "exact")

_CONDITION_KEYS = (
    "months",
    "festivals",
    "time_windows",
    "rooms",
    "required_context",
    "exclude_context",
)

# 内置节日日历：2025-2028（春节当天 / 中秋 / 国庆）。
# 顶层 {"festivals": {...}} 可按节日名逐项覆盖；未覆盖的名称沿用这里的日期。
BUILTIN_FESTIVAL_DATES: Dict[str, Tuple[str, ...]] = {
    "spring_festival": ("2025-01-29", "2026-02-17", "2027-02-06", "2028-01-26"),
    "mid_autumn": ("2025-10-06", "2026-09-25", "2027-09-15", "2028-10-03"),
    "national_day": ("2025-10-01", "2026-10-01", "2027-10-01", "2028-10-01"),
}


class _BadEntry(Exception):
    """条目结构不可用：向上抛给解析器，由它记 warning 并跳过整条。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """当前 Asia/Shanghai 时间（秒级 ISO 字符串），仅用于语料加载时间戳。"""
    return datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")


def _as_int(value: Any) -> Optional[int]:
    """宽松转 int：排除 bool / None / NaN / Infinity；失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_date(value: Any) -> Optional[date]:
    """解析节日日期：date/datetime、YYYY-MM-DD、YYYY/MM/DD、YYYYMMDD。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def _split_legacy_list(text: str) -> List[str]:
    """把“旧版逗号分隔”的字符串拆成列表（兼容 core.rules 迁移数据）。"""
    normalized = str(text or "")
    for mark in ("，", "、", ";", "；", "|"):
        normalized = normalized.replace(mark, ",")
    return [part.strip() for part in normalized.split(",")]


# ---------------------------------------------------------------------------
# ASR 归一化
# ---------------------------------------------------------------------------


def _keep_char(char: str) -> bool:
    """只保留字母/数字/组合记号：标点、空白、符号、控制字符全部丢弃。"""
    return unicodedata.category(char)[0] in ("L", "N", "M")


def _normalize_char(raw: str, case_sensitive: bool) -> str:
    """单个原始字符的归一化结果（逐字符 NFKC，避免整串合成改变长度）。"""
    value = unicodedata.normalize("NFKC", raw)
    if not case_sensitive:
        value = value.lower()
    return "".join(char for char in value if _keep_char(char))


def _normalize_with_map(text: Any, case_sensitive: bool = False) -> Tuple[str, List[int]]:
    """归一化并记录“归一化字符 → 原串下标”，用于回填 matched_text。"""
    source = "" if text is None else str(text)
    chars: List[str] = []
    mapping: List[int] = []
    for index, raw in enumerate(source):
        for char in _normalize_char(raw, case_sensitive):
            chars.append(char)
            mapping.append(index)
    return "".join(chars), mapping


def normalize_text(text: Any, case_sensitive: bool = False) -> str:
    """ASR / 检索共用归一化：全角转半角、去标点与空白、默认小写（中文不受影响）。"""
    return _normalize_with_map(text, case_sensitive)[0]


def _exact_segments(text: str, case_sensitive: bool) -> List[Tuple[str, int, int]]:
    """按标点/空白切段，返回 [(归一化段, 原串起, 原串止)]，exact 模式用。"""
    source = "" if text is None else str(text)
    segments: List[Tuple[str, int, int]] = []
    start: Optional[int] = None
    last = 0
    for index, raw in enumerate(source):
        if _normalize_char(raw, case_sensitive):
            if start is None:
                start = index
            last = index
        elif start is not None:
            segments.append((normalize_text(source[start : last + 1], case_sensitive), start, last + 1))
            start = None
    if start is not None:
        segments.append((normalize_text(source[start : last + 1], case_sensitive), start, last + 1))
    return segments


# ---------------------------------------------------------------------------
# 时间 / 节日
# ---------------------------------------------------------------------------


def builtin_festival_calendar() -> Dict[str, List[date]]:
    """内置节日日历（2025-2028）：{节日名: [日期, ...]}。"""
    calendar: Dict[str, List[date]] = {}
    for name, values in BUILTIN_FESTIVAL_DATES.items():
        days = [_parse_date(value) for value in values]
        calendar[name] = sorted({day for day in days if day is not None})
    return calendar


def local_datetime(ts_ms: Any) -> Optional[datetime]:
    """毫秒时间戳 → Asia/Shanghai 本地时间；非法/越界返回 None。"""
    moment = _as_int(ts_ms)
    if moment is None:
        return None
    try:
        return datetime.fromtimestamp(moment / 1000.0, tz=SHANGHAI_TZ)
    except (ValueError, OSError, OverflowError):
        return None


def _hhmm_to_minutes(part: str) -> Optional[int]:
    """'21:00' → 1260；非法返回 None。"""
    pieces = str(part or "").strip().split(":")
    if len(pieces) != 2:
        return None
    try:
        hour = int(pieces[0])
        minute = int(pieces[1])
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def parse_time_window(window: Any) -> Optional[Tuple[int, int]]:
    """把 "HH:MM-HH:MM" 解析成当天分钟区间；跨午夜返回 (start, end + 1440)。

    全角冒号/连字符与 "21:00~06:00" 之类写法会被先规整；非法返回 None。
    """
    text = str(window or "").strip()
    for mark in ("：",):
        text = text.replace(mark, ":")
    for mark in ("—", "–", "－", "~", "至"):
        text = text.replace(mark, "-")
    if "-" not in text:
        return None
    left, _, right = text.partition("-")
    start = _hhmm_to_minutes(left)
    end = _hhmm_to_minutes(right)
    if start is None or end is None:
        return None
    if end <= start:  # 跨午夜，如 21:00-06:00
        end += 24 * 60
    return start, end


def in_time_windows(windows: Sequence[Any], ts_ms: Any) -> bool:
    """事件时间是否落入任一允许时段（含两端，支持跨午夜，Asia/Shanghai）。"""
    moment = local_datetime(ts_ms)
    if moment is None:
        return False
    minutes = moment.hour * 60 + moment.minute
    for item in windows or []:
        parsed: Optional[Tuple[int, int]]
        if (
            isinstance(item, (list, tuple))
            and len(item) == 2
            and all(isinstance(value, int) and not isinstance(value, bool) for value in item)
        ):
            parsed = (int(item[0]), int(item[1]))
        else:
            parsed = parse_time_window(item)
        if parsed is None:
            continue
        start, end = parsed
        if start <= minutes <= end or start <= minutes + 24 * 60 <= end:
            return True
    return False


def _event_ms(ctx: Dict[str, Any]) -> Optional[int]:
    """取事件时间：now_ms（演示覆盖）优先，其次 ts；非法返回 None。"""
    override = _as_int(ctx.get("now_ms"))
    if override is not None:
        return override
    return _as_int(ctx.get("ts"))


def _festival_hit(
    items: Sequence[Dict[str, Any]], calendar: Dict[str, List[date]], local_day: date
) -> bool:
    """节日条件命中：任一条目、任一日期（节日当天 + offset 窗口）落入即可。"""
    for item in items:
        days = calendar.get(item.get("name") or "") or ()
        start_offset, end_offset = item.get("offset_days") or (0, 0)
        for festival_day in days:
            window_start = festival_day + timedelta(days=start_offset)
            window_end = festival_day + timedelta(days=end_offset)
            if window_start <= local_day <= window_end:
                return True
    return False


# ---------------------------------------------------------------------------
# 语料解析
# ---------------------------------------------------------------------------


@dataclass
class SlangTerm:
    """一条已校验的黑话语料。"""

    index: int
    id: str
    term: str
    phrases: Tuple[Tuple[str, str, int], ...]  # (原始短语, 归一化短语, 优先级 0=term/1=alias/2=asr)
    category: str
    risk_dir: str
    severity: str
    weight: Any
    note: str
    match_mode: str
    case_sensitive: bool
    conditions: Dict[str, Any]
    source: str
    updated_at: str


@dataclass
class SlangCorpus:
    """已校验的黑话语料；warnings 记录坏条目/文件问题，便于看板或日志展示。"""

    terms: List[SlangTerm] = field(default_factory=list)
    festivals: Dict[str, List[date]] = field(default_factory=builtin_festival_calendar)
    warnings: List[str] = field(default_factory=list)
    source_path: str = ""
    loaded_at: str = ""
    total_entries: int = 0
    # 原始条目 dict（含停用/坏条目，便于调用方按“语料数组”透传；校验后的对象在 terms）
    entries: List[Dict[str, Any]] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.terms)

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        """迭代原始条目 dict。

        兼容按“语料数组”处理的调用方（如 app/pipeline.py 的 slang 证据包装：它会把
        load_corpus 结果过滤成 List[dict] 再回传给 match_slang）；校验后的 SlangTerm
        对象请用 .terms 或 .match()。这里保留的是原始条目（含停用/坏条目），重复校验
        结果与 load_corpus 时一致。
        """
        return iter(self.entries)

    @property
    def skipped_entries(self) -> int:
        """解析时跳过的条目数（含 enabled=false 与坏条目）。"""
        return max(0, int(self.total_entries) - len(self.terms))

    @property
    def warning_count(self) -> int:
        return len(self.warnings)

    def match(self, text: str, ctx: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """等价于 match_slang(text, ctx, self)。"""
        return match_slang(text, ctx, self)

    @classmethod
    def from_data(cls, data: Any, source_path: str = "") -> "SlangCorpus":
        """从已解析的 JSON 数据构建语料（数组或带 festivals 的对象），不抛异常。"""
        if isinstance(data, cls):
            return data
        warnings: List[str] = []
        raw_entries: List[Any] = []
        raw_festivals: Any = None
        if data is None:
            warnings.append("语料为空（None），按 0 条处理")
        elif isinstance(data, list):
            raw_entries = data
        elif isinstance(data, dict):
            raw_festivals = data.get("festivals")
            found = False
            for key in ("terms", "entries", "items", "slang"):
                if key not in data:
                    continue
                value = data[key]
                if isinstance(value, list):
                    raw_entries = value
                    found = True
                    break
                warnings.append("顶层字段 %s 不是数组，已忽略" % key)
            if not found and not any(key in data for key in ("terms", "entries", "items", "slang")):
                warnings.append("顶层对象缺少 terms/entries 数组，按 0 条处理")
        else:
            warnings.append("语料顶层必须是数组或对象，按 0 条处理")

        calendar = _build_calendar(raw_festivals, warnings)
        terms: List[SlangTerm] = []
        for index, raw in enumerate(raw_entries):
            parsed = _parse_entry(index, raw, calendar, warnings)
            if parsed is not None:
                terms.append(parsed)
        return cls(
            terms=terms,
            festivals=calendar,
            warnings=warnings,
            source_path=str(source_path or ""),
            loaded_at=_now_iso(),
            total_entries=len(raw_entries),
            entries=[item for item in raw_entries if isinstance(item, dict)],
        )


def _build_calendar(overrides: Any, warnings: List[str]) -> Dict[str, List[date]]:
    """内置日历 + 顶层 festivals 覆盖（按节日名逐项替换）。"""
    calendar = builtin_festival_calendar()
    if overrides is None:
        return calendar
    if not isinstance(overrides, dict):
        warnings.append("顶层 festivals 不是对象，已忽略覆盖，使用内置节日日历")
        return calendar
    for raw_name, raw_dates in overrides.items():
        name = str(raw_name or "").strip()
        if not name:
            warnings.append("顶层 festivals 含空节日名，已忽略")
            continue
        values = raw_dates
        if isinstance(values, (str, date)):
            values = [values]
        if not isinstance(values, (list, tuple)):
            warnings.append("顶层 festivals.%s 不是数组，已忽略覆盖" % name)
            continue
        days: List[date] = []
        for value in values:
            day = _parse_date(value)
            if day is None:
                warnings.append("顶层 festivals.%s 含非法日期 %r，已忽略" % (name, value))
            else:
                days.append(day)
        if not days:
            warnings.append("顶层 festivals.%s 无有效日期，保留内置日历" % name)
            continue
        calendar[name] = sorted(set(days))
    return calendar


def _parse_phrase_list(value: Any, label: str, no: int, warnings: List[str]) -> List[str]:
    """解析 aliases / asr_variants：数组，兼容旧版逗号分隔字符串。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = _split_legacy_list(value)
        warnings.append("第 %d 条 %s 是字符串，已按分隔符拆分为 %d 项" % (no, label, len(items)))
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        warnings.append("第 %d 条 %s 不是数组，已忽略" % (no, label))
        return []
    phrases: List[str] = []
    for item in items:
        if not isinstance(item, str):
            warnings.append("第 %d 条 %s 中的值 %r 不是字符串，已忽略" % (no, label, item))
            continue
        phrase = item.strip()
        if not phrase:
            warnings.append("第 %d 条 %s 含空字符串，已忽略" % (no, label))
            continue
        phrases.append(phrase)
    return phrases


def _parse_match(value: Any, no: int, warnings: List[str]) -> Tuple[str, bool]:
    """解析 match 配置，非法值回退 substring / 忽略大小写。"""
    mode = "substring"
    case_sensitive = False
    if value is None:
        return mode, case_sensitive
    if not isinstance(value, dict):
        warnings.append("第 %d 条 match 不是对象，按 substring/忽略大小写处理" % no)
        return mode, case_sensitive
    raw_mode = value.get("mode")
    if raw_mode is not None:
        text = str(raw_mode).strip().lower()
        if text in MATCH_MODES:
            mode = text
        else:
            warnings.append("第 %d 条 match.mode %r 非法，按 substring 处理" % (no, raw_mode))
    raw_case = value.get("case_sensitive")
    if raw_case is not None:
        if isinstance(raw_case, bool):
            case_sensitive = raw_case
        else:
            warnings.append("第 %d 条 match.case_sensitive 不是布尔值，按 False 处理" % no)
    return mode, case_sensitive


def _parse_severity(value: Any, no: int, warnings: List[str]) -> str:
    """severity 原样保留（仅小写化）；非法值只告警，不擅自定级。"""
    if value is None:
        return ""
    text = str(value).strip().lower()
    if text not in SEVERITIES:
        warnings.append("第 %d 条 severity %r 不在 high|medium|low，原样保留" % (no, text))
    return text


def _parse_weight(value: Any, no: int, warnings: List[str]) -> Any:
    """weight 原样保留数值（int/float）；字符串数字转数值，非法值告警并记 0。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        warnings.append("第 %d 条 weight 是布尔值，按 0 处理" % no)
        return 0
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            warnings.append("第 %d 条 weight %r 不是数值，按 0 处理" % (no, value))
            return 0


def _parse_months(value: Any, no: int, warnings: List[str]) -> Optional[Tuple[int, ...]]:
    """months → 排序去重的月份元组；None 表示未配置。"""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _BadEntry("months 不是数组")
    if not value:
        warnings.append("第 %d 条条件 months 为空数组，按未配置处理" % no)
        return None
    months: List[int] = []
    for item in value:
        month = _as_int(item)
        if month is None or not 1 <= month <= 12:
            warnings.append("第 %d 条 months 中的值 %r 非法（应为 1-12），已忽略" % (no, item))
        else:
            months.append(month)
    if not months:
        raise _BadEntry("months 无有效值")
    return tuple(sorted(set(months)))


def _offset_pair(value: Any) -> Tuple[Optional[Tuple[int, int]], Optional[str]]:
    """解析 offset_days=[a, b]；返回 ((a, b), 提示) 或 (None, 错误原因)。"""
    if value is None:
        return (0, 0), None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None, "offset_days 必须是 [起始天数, 结束天数]"
    start = _as_int(value[0])
    end = _as_int(value[1])
    if start is None or end is None:
        return None, "offset_days 必须包含两个整数"
    if start > end:
        return (end, start), "offset_days 起止颠倒，已交换"
    return (start, end), None


def _parse_festival_condition(
    item: Any, calendar: Dict[str, List[date]], no: int, warnings: List[str]
) -> Optional[Dict[str, Any]]:
    """解析单条节日条件 {name, offset_days}；非法返回 None。"""
    if isinstance(item, str):
        name = item.strip()
        offset: Optional[Tuple[int, int]] = (0, 0)
    elif isinstance(item, dict):
        name = str(item.get("name") or "").strip()
        offset, note = _offset_pair(item.get("offset_days"))
        if offset is None:
            warnings.append("第 %d 条 festival 条件 %s，已忽略该条件" % (no, note))
            return None
        if note:
            warnings.append("第 %d 条 festival 条件（%s）%s" % (no, name or "?", note))
    else:
        warnings.append("第 %d 条 festival 条件 %r 不是对象或字符串，已忽略" % (no, item))
        return None
    if not name:
        warnings.append("第 %d 条 festival 条件缺少 name，已忽略" % no)
        return None
    if name not in calendar:
        warnings.append(
            "第 %d 条引用未知节日 %r（既无内置日期也无顶层覆盖，该条件永不满足）" % (no, name)
        )
    return {"name": name, "offset_days": offset}


def _parse_festivals(
    value: Any, calendar: Dict[str, List[date]], no: int, warnings: List[str]
) -> Optional[Tuple[Dict[str, Any], ...]]:
    """festivals 条件数组；None 表示未配置。"""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _BadEntry("festivals 不是数组")
    if not value:
        warnings.append("第 %d 条条件 festivals 为空数组，按未配置处理" % no)
        return None
    items: List[Dict[str, Any]] = []
    for item in value:
        parsed = _parse_festival_condition(item, calendar, no, warnings)
        if parsed is not None:
            items.append(parsed)
    if not items:
        raise _BadEntry("festivals 无有效值")
    return tuple(items)


def _parse_windows(value: Any, no: int, warnings: List[str]) -> Optional[Tuple[Tuple[int, int], ...]]:
    """time_windows 条件数组；None 表示未配置。"""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _BadEntry("time_windows 不是数组")
    if not value:
        warnings.append("第 %d 条条件 time_windows 为空数组，按未配置处理" % no)
        return None
    windows: List[Tuple[int, int]] = []
    for item in value:
        parsed = parse_time_window(item)
        if parsed is None:
            warnings.append(
                "第 %d 条 time_windows 中的值 %r 非法（应为 HH:MM-HH:MM），已忽略" % (no, item)
            )
        else:
            windows.append(parsed)
    if not windows:
        raise _BadEntry("time_windows 无有效值")
    return tuple(windows)


def _parse_terms(
    value: Any, label: str, no: int, warnings: List[str], case_sensitive: bool
) -> Optional[Tuple[str, ...]]:
    """rooms / required_context / exclude_context：归一化后的短语元组；None 表示未配置。"""
    if value is None:
        return None
    if isinstance(value, str):
        items = _split_legacy_list(value)
        warnings.append("第 %d 条 %s 是字符串，已按分隔符拆分为 %d 项" % (no, label, len(items)))
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise _BadEntry("%s 不是数组" % label)
    if not items:
        warnings.append("第 %d 条条件 %s 为空数组，按未配置处理" % (no, label))
        return None
    parsed: List[str] = []
    for item in items:
        if not isinstance(item, str):
            warnings.append("第 %d 条 %s 中的值 %r 不是字符串，已忽略" % (no, label, item))
            continue
        normalized = normalize_text(item, case_sensitive)
        if not normalized:
            warnings.append("第 %d 条 %s 中的值 %r 归一化后为空，已忽略" % (no, label, item))
            continue
        parsed.append(normalized)
    if not parsed:
        raise _BadEntry("%s 无有效值" % label)
    return tuple(dict.fromkeys(parsed))


def _empty_conditions() -> Dict[str, Any]:
    return {key: None for key in _CONDITION_KEYS}


def _parse_conditions(
    raw: Any,
    calendar: Dict[str, List[date]],
    no: int,
    warnings: List[str],
    case_sensitive: bool,
) -> Dict[str, Any]:
    """解析 conditions；结构错误抛 _BadEntry（整条跳过）。"""
    if raw is None:
        return _empty_conditions()
    if not isinstance(raw, dict):
        raise _BadEntry("conditions 不是对象")
    conditions = _empty_conditions()
    conditions["months"] = _parse_months(raw.get("months"), no, warnings)
    conditions["festivals"] = _parse_festivals(raw.get("festivals"), calendar, no, warnings)
    conditions["time_windows"] = _parse_windows(raw.get("time_windows"), no, warnings)
    for key in ("rooms", "required_context", "exclude_context"):
        conditions[key] = _parse_terms(raw.get(key), key, no, warnings, case_sensitive)
    return conditions


def _parse_entry(
    index: int,
    raw: Any,
    calendar: Dict[str, List[date]],
    warnings: List[str],
) -> Optional[SlangTerm]:
    """校验并构建单条语料；不可用返回 None（warning 已记录）。"""
    no = index + 1
    if not isinstance(raw, dict):
        warnings.append("第 %d 条不是 JSON 对象，已跳过" % no)
        return None

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        warnings.append("第 %d 条 enabled 不是布尔值，按 %s 处理" % (no, bool(enabled)))
        enabled = bool(enabled)
    if not enabled:
        return None

    raw_term = raw.get("term")
    if not isinstance(raw_term, str) or not raw_term.strip():
        warnings.append("第 %d 条缺少有效 term，已跳过" % no)
        return None
    term = raw_term.strip()

    raw_id = raw.get("id")
    if raw_id is None or not str(raw_id).strip():
        entry_id = "slang-auto-%04d" % no
        warnings.append("第 %d 条缺少 id，已生成 %s" % (no, entry_id))
    else:
        entry_id = str(raw_id).strip()

    aliases = _parse_phrase_list(raw.get("aliases"), "aliases", no, warnings)
    variants = _parse_phrase_list(raw.get("asr_variants"), "asr_variants", no, warnings)
    match_mode, case_sensitive = _parse_match(raw.get("match"), no, warnings)
    severity = _parse_severity(raw.get("severity"), no, warnings)
    weight = _parse_weight(raw.get("weight"), no, warnings)

    try:
        conditions = _parse_conditions(raw.get("conditions"), calendar, no, warnings, case_sensitive)
    except _BadEntry as exc:
        warnings.append("第 %d 条 conditions 非法（%s），已跳过" % (no, exc))
        return None

    phrases: List[Tuple[str, str, int]] = []
    seen = set()
    candidates = [(term, 0)]
    candidates.extend((alias, 1) for alias in aliases)
    candidates.extend((variant, 2) for variant in variants)
    for phrase, priority in candidates:
        normalized = normalize_text(phrase, case_sensitive)
        if not normalized:
            warnings.append("第 %d 条短语 %r 归一化后为空，已忽略" % (no, phrase))
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        phrases.append((phrase, normalized, priority))
    if not phrases:
        warnings.append("第 %d 条无可用匹配短语，已跳过" % no)
        return None

    return SlangTerm(
        index=no,
        id=entry_id,
        term=term,
        phrases=tuple(phrases),
        category=str(raw.get("category") or "").strip(),
        risk_dir=str(raw.get("risk_dir") or "").strip(),
        severity=severity,
        weight=weight,
        note=str(raw.get("season_note") or "").strip(),
        match_mode=match_mode,
        case_sensitive=case_sensitive,
        conditions=conditions,
        source=str(raw.get("source") or "").strip(),
        updated_at=str(raw.get("updated_at") or "").strip(),
    )


# ---------------------------------------------------------------------------
# 加载
# ---------------------------------------------------------------------------


def _resolve_path(path: Any) -> Path:
    """相对路径先按当前目录、再按仓库根目录解析（脚本/服务启动目录不同也能找到）。"""
    raw = str(path or DEFAULT_CORPUS_PATH).strip() or DEFAULT_CORPUS_PATH
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate
    for base in (Path.cwd(), Path(__file__).resolve().parent.parent):
        resolved = base / candidate
        if resolved.is_file():
            return resolved
    return Path.cwd() / candidate


def _load_corpus(path: Any) -> SlangCorpus:
    resolved = _resolve_path(path)
    if not resolved.is_file():
        return SlangCorpus(
            warnings=["语料文件不存在：%s（按空语料运行）" % resolved],
            source_path=str(resolved),
            loaded_at=_now_iso(),
        )
    try:
        text = resolved.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return SlangCorpus(
            warnings=["语料文件读取失败：%s（%s）" % (resolved, exc)],
            source_path=str(resolved),
            loaded_at=_now_iso(),
        )
    if not text.strip():
        return SlangCorpus(
            warnings=["语料文件为空：%s（按空语料运行）" % resolved],
            source_path=str(resolved),
            loaded_at=_now_iso(),
        )
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return SlangCorpus(
            warnings=["语料 JSON 解析失败：%s（%s）" % (resolved, exc)],
            source_path=str(resolved),
            loaded_at=_now_iso(),
        )
    corpus = SlangCorpus.from_data(data, source_path=str(resolved))
    if corpus.warnings:
        LOG.info(
            "黑话语料 %s：%d 条可用，%d 条告警", resolved, len(corpus.terms), len(corpus.warnings)
        )
    else:
        LOG.debug("黑话语料 %s：%d 条可用", resolved, len(corpus.terms))
    return corpus


def load_corpus(path: Any = DEFAULT_CORPUS_PATH) -> SlangCorpus:
    """容错加载黑话语料；任何异常都降级为空语料并写 warnings，绝不抛给调用方。"""
    try:
        return _load_corpus(path)
    except Exception as exc:  # noqa: BLE001 - 语料加载是旁路能力，必须容错
        LOG.warning("黑话语料加载异常，按空语料运行：%s", exc)
        return SlangCorpus(
            warnings=["语料加载异常：%s（按空语料运行）" % exc],
            loaded_at=_now_iso(),
        )


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------


def _coerce_corpus(corpus: Any) -> Optional[SlangCorpus]:
    """match_slang 的语料参数兼容：SlangCorpus / 路径 / 原始 list/dict。"""
    if corpus is None:
        return None
    if isinstance(corpus, SlangCorpus):
        return corpus
    if isinstance(corpus, (str, Path)):
        return load_corpus(corpus)
    if isinstance(corpus, (list, dict)):
        return SlangCorpus.from_data(corpus)
    LOG.warning("match_slang 收到不支持的语料类型 %s，按空语料处理", type(corpus).__name__)
    return None


def _recent_texts(ctx: Dict[str, Any]) -> List[str]:
    """ctx.recent_texts 容错读取：list/tuple/单个字符串都接受。"""
    value = ctx.get("recent_texts")
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None and str(item).strip()]
    return []


def _match_text(text: str, term: SlangTerm) -> Optional[str]:
    """在 text 中找该条目的命中短语，返回 matched_text；未命中返回 None。"""
    if not text or not text.strip():
        return None
    normalized_text, mapping = _normalize_with_map(text, term.case_sensitive)
    if not normalized_text:
        return None

    best: Optional[Tuple[int, int, int, int]] = None  # (原串起, -短语长度, 优先级, 原串止)
    if term.match_mode == "exact":
        segments = _exact_segments(text, term.case_sensitive)
        for _phrase, normalized_phrase, priority in term.phrases:
            for segment_text, segment_start, segment_end in segments:
                if segment_text != normalized_phrase:
                    continue
                candidate = (segment_start, -len(normalized_phrase), priority, segment_end)
                if best is None or candidate < best:
                    best = candidate
                break
    else:
        for _phrase, normalized_phrase, priority in term.phrases:
            position = normalized_text.find(normalized_phrase)
            if position < 0:
                continue
            start = mapping[position]
            end = mapping[position + len(normalized_phrase) - 1] + 1
            candidate = (start, -len(normalized_phrase), priority, end)
            if best is None or candidate < best:
                best = candidate
    if best is None:
        return None
    return text[best[0] : best[3]]


def _conditions_pass(
    term: SlangTerm,
    local: Optional[datetime],
    room_text: str,
    recent_texts: List[str],
    text: str,
    calendar: Dict[str, List[date]],
) -> bool:
    """所有显式条件都满足才返回 True；任一条不满足即不命中。"""
    conditions = term.conditions

    if conditions["months"] is not None:
        if local is None or local.month not in conditions["months"]:
            return False

    if conditions["festivals"] is not None:
        if local is None or not _festival_hit(conditions["festivals"], calendar, local.date()):
            return False

    if conditions["time_windows"] is not None:
        if local is None:
            return False
        minutes = local.hour * 60 + local.minute
        matched_window = False
        for start, end in conditions["time_windows"]:
            if start <= minutes <= end or start <= minutes + 24 * 60 <= end:
                matched_window = True
                break
        if not matched_window:
            return False

    if conditions["rooms"] is not None:
        normalized_room = normalize_text(room_text, term.case_sensitive)
        if not normalized_room:
            return False
        if not any(word in normalized_room for word in conditions["rooms"]):
            return False

    if conditions["required_context"] is not None or conditions["exclude_context"] is not None:
        pieces = [normalize_text(recent, term.case_sensitive) for recent in recent_texts]
        pieces.append(normalize_text(text, term.case_sensitive))
        pieces = [piece for piece in pieces if piece]
        if conditions["required_context"] is not None:
            required = conditions["required_context"]
            if not any(word in piece for word in required for piece in pieces):
                return False
        if conditions["exclude_context"] is not None:
            excluded = conditions["exclude_context"]
            if any(word in piece for word in excluded for piece in pieces):
                return False

    return True


def _hit_payload(term: SlangTerm, matched_text: str) -> Dict[str, Any]:
    """命中的对外结构；conditions_applied 表示条件存在且已满足。"""
    conditions = term.conditions
    return {
        "id": term.id,
        "term": term.term,
        "matched_text": matched_text,
        "category": term.category,
        "risk_dir": term.risk_dir,
        "severity": term.severity,
        "weight": term.weight,
        "note": term.note,
        "conditions_applied": {
            "months": conditions["months"] is not None,
            "festival": conditions["festivals"] is not None,
            "time_window": conditions["time_windows"] is not None,
            "room": conditions["rooms"] is not None,
            "required": conditions["required_context"] is not None,
            "exclude": conditions["exclude_context"] is not None,
        },
    }


def match_slang(
    text: str, ctx: Optional[Dict[str, Any]] = None, corpus: Any = None
) -> List[Dict[str, Any]]:
    """匹配黑话，返回命中列表（按语料顺序）。

    text: 当前句转写；ctx 见模块文档（ts/room/recent_texts/now_ms）；
    corpus: SlangCorpus / 语料路径 / 原始 list|dict；None 或空语料返回 []。
    """
    resolved = _coerce_corpus(corpus)
    if resolved is None or not resolved.terms:
        return []
    source = "" if text is None else str(text)
    if not source.strip():
        return []
    context = ctx if isinstance(ctx, dict) else {}
    local = local_datetime(_event_ms(context))
    room = context.get("room")
    room_text = "" if room is None else str(room)
    recent_texts = _recent_texts(context)

    hits: List[Dict[str, Any]] = []
    for term in resolved.terms:
        try:
            matched_text = _match_text(source, term)
            if matched_text is None:
                continue
            if not _conditions_pass(
                term, local, room_text, recent_texts, source, resolved.festivals
            ):
                continue
            hits.append(_hit_payload(term, matched_text))
        except (AttributeError, TypeError, ValueError):
            LOG.warning("黑话条目 %s 匹配异常，已跳过", getattr(term, "id", "?"), exc_info=True)
    return hits
