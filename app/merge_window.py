"""会话窗口合并的纯函数。

本模块不依赖数据库、LLM 或任何外部 IO：输入是内存中的消息字典列表，
输出为布尔值 / 字符串 / 等级整数，因此可以在流水线任意阶段复用，
也便于用单元测试直接覆盖。

术语约定：
- 会话：由 session_id 标识；缺失、None 或空串统一视为同一「缺省会话」。
- 窗口：window_ms 毫秒；相邻两条消息的时间差不超过该值即视为窗口内。
- 消息：至少包含 ts（int，毫秒时间戳）、text（str），可选 session_id（str）。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional, Sequence

__all__ = [
    "DEFAULT_WINDOW_MS",
    "DEFAULT_MAX_CHARS",
    "MAX_LEVEL",
    "MERGED_SEPARATOR",
    "should_merge",
    "build_merged_text",
    "merge_level",
    "is_merge_worthy",
]

DEFAULT_WINDOW_MS: int = 60_000
"""默认合并窗口：60 秒（毫秒）。"""

DEFAULT_MAX_CHARS: int = 400
"""合并文本的默认最大字符数。"""

MAX_LEVEL: int = 3
"""等级（level）上限；合并后的等级不得超过该值。"""

MERGED_SEPARATOR: str = "；"
"""合并文本内部各条消息的分隔符。"""

MIN_WORTHY_CHARS: int = 8
"""is_merge_worthy 要求的最小文本长度。"""

MIN_WORTHY_CLAUSES: int = 2
"""is_merge_worthy 要求的最少不同分句数。"""

_CLAUSE_PATTERN = re.compile(r"[；;，,。.]")
"""分句分隔符：全角分号/逗号/句号为主，兼容半角写法。"""

_DEFAULT_SESSION: str = ""
"""缺省会话的归一化标记。"""

MessageLike = Mapping[str, Any]
"""单条消息的只读映射形态，至少含 ts、text，可选 session_id。"""


def _iter_messages(messages: Optional[Iterable[MessageLike]]) -> list[MessageLike]:
    """把入参规整为消息映射列表，忽略 None 与非映射项。

    Args:
        messages: 任意可迭代的消息集合，允许为 None。

    Returns:
        仅包含 Mapping 项的新列表（保持原顺序）。
    """
    if messages is None:
        return []
    try:
        raw_items = list(messages)
    except TypeError:
        return []
    return [item for item in raw_items if isinstance(item, Mapping)]


def _coerce_ts(value: Any) -> Optional[int]:
    """把时间戳规整为整数毫秒。

    支持 int、float、数字字符串，避免 bool（int 子类）被误判为时间戳。

    Args:
        value: 原始时间戳值。

    Returns:
        整数毫秒时间戳；无法转换时返回 None。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return None
    return None


def _session_key(message: MessageLike) -> str:
    """提取并归一化消息的会话标识。

    Args:
        message: 单条消息。

    Returns:
        归一化后的会话键；缺失、None 或空白值返回缺省会话标记（空串）。
    """
    raw = message.get("session_id")
    if raw is None:
        return _DEFAULT_SESSION
    key = str(raw).strip()
    return key or _DEFAULT_SESSION


def _message_text(message: MessageLike) -> str:
    """提取消息正文并去除首尾空白。

    Args:
        message: 单条消息。

    Returns:
        去除首尾空白后的正文；text 缺失或非字符串时返回空串。
    """
    raw = message.get("text")
    return raw.strip() if isinstance(raw, str) else ""


def _ordered_messages(messages: Iterable[MessageLike]) -> list[MessageLike]:
    """按时间升序排序消息；缺少可用时间戳的消息稳定地排在最后。

    Args:
        messages: 消息映射列表。

    Returns:
        新列表，按 ts 升序；无有效 ts 的消息保持输入相对顺序置于末尾。
    """
    items = list(messages)

    def sort_key(message: MessageLike) -> tuple[int, int]:
        ts = _coerce_ts(message.get("ts"))
        return (1, 0) if ts is None else (0, ts)

    return sorted(items, key=sort_key)


def should_merge(
    messages: Optional[Sequence[MessageLike]],
    window_ms: int = DEFAULT_WINDOW_MS,
) -> bool:
    """判断一组消息是否满足合并条件。

    合并条件（全部满足才返回 True）：
    1. 至少 2 条消息；
    2. 所有消息属于同一会话（session_id 缺省视为同一会话）；
    3. 按 ts 升序排序后，任意相邻两条的时间差均小于等于 window_ms，
       且首尾（最早 → 最晚）时间差也小于等于 window_ms。

    缺少可用整数 ts 的消息不参与窗口判定与计数；若可用时间戳不足 2 条，
    则无法确认窗口关系，返回 False。

    Args:
        messages: 消息字典列表，每项至少含 ts、text，可选 session_id。
            允许为 None 或空列表。
        window_ms: 合并窗口（毫秒），必须为非负整数；默认 60000。

    Returns:
        是否应把该批消息合并为一条。
    """
    try:
        window = int(window_ms)
    except (TypeError, ValueError):
        return False
    if window < 0:
        return False

    items = _iter_messages(messages)
    if len(items) < 2:
        return False

    if len({_session_key(item) for item in items}) != 1:
        return False

    timestamps = [
        ts for ts in (_coerce_ts(item.get("ts")) for item in items) if ts is not None
    ]
    if len(timestamps) < 2:
        return False

    timestamps.sort()
    if timestamps[-1] - timestamps[0] > window:
        return False
    return all(
        later - earlier <= window
        for earlier, later in zip(timestamps, timestamps[1:], strict=False)
    )


def build_merged_text(
    messages: Optional[Sequence[MessageLike]],
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """按时间顺序拼接消息正文，生成用于判定的合并文本。

    处理规则：
    1. 按 ts 升序排序（时间戳缺失或不可用的消息稳定地排在最后）；
    2. 只保留非空正文，去除首尾空白并丢弃空串；
    3. 用全角分号「；」连接；
    4. 结果长度不超过 max_chars，超出部分直接截断（不追加省略号）。

    Args:
        messages: 消息字典列表，允许为 None 或空列表。
        max_chars: 最大字符数；小于等于 0 时返回空串。

    Returns:
        合并后的文本；无可用正文时返回空串。
    """
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_CHARS
    if limit <= 0:
        return ""

    ordered = _ordered_messages(_iter_messages(messages))
    parts = [text for text in (_message_text(item) for item in ordered) if text]
    return MERGED_SEPARATOR.join(parts)[:limit]


def merge_level(
    single_levels: Optional[Sequence[Optional[int]]],
    judged_level: Optional[int],
) -> Optional[int]:
    """计算合并后消息的等级，保证「合并不得降低等级」。

    规则：
    1. judged_level 为 None（语义为空）时返回 None；
    2. 否则结果取 max(judged_level, max(单条等级或 0))；
    3. 结果上限为 MAX_LEVEL（3）；
    4. 由于取最大值，合并后的等级不低于任一单条等级。

    Args:
        single_levels: 各单条消息的等级列表，元素可为 None（视为 0）。
        judged_level: 合并文本经 LLM 判定得到的等级，可为 None。

    Returns:
        合并后的等级（0 到 MAX_LEVEL），或 None。
    """
    if judged_level is None:
        return None
    try:
        judged = int(judged_level)
    except (TypeError, ValueError):
        return None

    highest_single = 0
    for level in single_levels or ():
        if level is None:
            continue
        try:
            value = int(level)
        except (TypeError, ValueError):
            continue
        if value > highest_single:
            highest_single = value

    return min(max(judged, highest_single), MAX_LEVEL)


def is_merge_worthy(merged_text: str) -> bool:
    """轻量启发式：判断合并文本是否值得占用一次合并判定。

    仅当文本去掉首尾空白后长度大于等于 8，且按「；，。」（兼容半角）切分后
    至少存在 2 个不同的非空分句时返回 True，用于避免对单句、重复短句
    或空文本反复发起合并。

    Args:
        merged_text: 待判断的合并文本。

    Returns:
        是否值得合并。
    """
    if not isinstance(merged_text, str):
        return False
    text = merged_text.strip()
    if len(text) < MIN_WORTHY_CHARS:
        return False
    clauses = {
        clause.strip()
        for clause in _CLAUSE_PATTERN.split(text)
        if clause.strip()
    }
    return len(clauses) >= MIN_WORTHY_CLAUSES
