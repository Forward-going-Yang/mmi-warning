"""边缘直写实时消息（core.transcripts + public.message）。

职责边界
--------
- **默认关闭**（``edge.yaml -> message_write.enabled: false``）：关闭时本模块不建连接、
  不导入 psycopg，边缘行为与旧版完全一致；只有显式开启才写库。
- 开启后，在"整句识别完成、NodeEvent 已构造"之后，把这一句直接写进中心 PG：
  ``core.transcripts``（转写 + 情绪三字段）和 ``public.message``（大屏实时消息，
  含黑话注释与声学标签）。中心只负责判级。
- 事件没有 text（边缘 ASR 关闭）时不写：空转写没有展示价值，中心仍可按旧路径
  兜底转写；因此启用本特性时应同时开启边缘 ASR（asr.enabled=true）。
- 不硬编码 DSN：环境变量 ``WSCF_EDGE_DSN`` 优先，其次 ``message_write.dsn``。
- psycopg **延迟导入**：未安装时只告警并自动停用，绝不影响识别与上报。
- 所有写库异常只记日志（限频），不向上抛出；调用点（edge/main.py）再兜一层。

幂等
----
``public.message`` 有唯一约束 ``(source, source_id)``，用
``ON CONFLICT (source, source_id) DO NOTHING``；同一事务内用 ``RETURNING message_id``
判断是否首次写入，只有首次才写 ``core.transcripts``（该表无唯一键），因此节点重试/
边缘重报不会产生重复消息或重复转写。source='edge'、source_id=event_id。

黑话注释
--------
优先读 ``public.slang_terms``（enabled=TRUE），查询失败/表不可用/空表时回退
``config/slang_terms.json``。按 term + aliases 做 NFKC/小写/去标点的包含匹配（中文、
大小写、空值都安全），输出 ``[{id, term, meaning}]`` 写入 ``message.slang``。
只做注释，不参与判级，也不写中心线索。

声学标签
--------
``event.aed[]`` 的四类（scream/impact/glass_break/metal_scrape）映射为中文标签
（尖叫/撞击/玻璃破碎/金属摩擦），保留 ``event`` 与 ``conf`` 写入
``message.acoustic_tags``。
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

try:  # 与 edge/aed.py 的 CATEGORY_LABELS_ZH 保持单一真相源；导入失败时用内置副本兜底
    from .aed import CATEGORY_LABELS_ZH as ACOUSTIC_LABELS_ZH
except Exception:  # pragma: no cover - 只在 aed 依赖缺失的极简环境触发
    ACOUSTIC_LABELS_ZH = {
        "scream": "尖叫",
        "impact": "撞击",
        "glass_break": "玻璃破碎",
        "metal_scrape": "金属摩擦",
    }

logger = logging.getLogger(__name__)

#: 边缘事件来源标识（public.message.source）
MESSAGE_SOURCE = "edge"
#: 目标库 DSN 环境变量（优先于 edge.yaml 的 message_write.dsn）
ENV_DSN = "WSCF_EDGE_DSN"
#: 黑话 JSON 回退路径（相对启动进程工作目录；config.py 会展开成绝对路径）
DEFAULT_SLANG_PATH = "config/slang_terms.json"
#: 连接失败后的冷却时间：避免数据库宕机时每条消息都重连拖慢识别
RECONNECT_INTERVAL_S = 10.0
#: 同类错误日志限频（秒），避免刷爆 journald
ERROR_LOG_INTERVAL_S = 30.0
#: 情绪三态里算"声学偏离"的标签（与中心 app/pipeline.py 口径一致）
DEVIATION_LABELS = ("亢奋", "低落")

#: 设备归属映射：边缘写消息时按 node_id 反查 public.device（未软删），补 device_id/inmate_id，
#: 大屏才能显示「犯人姓名」而不是「未知犯人」；结果缓存 OWNER_CACHE_TTL_S 秒。
DEVICE_OWNER_SQL = (
    "SELECT device_id, inmate_id FROM public.device"
    " WHERE node_id = %s AND deleted_at IS NULL"
    " ORDER BY (inmate_id IS NOT NULL) DESC, created_at DESC LIMIT 1"
)
OWNER_CACHE_TTL_S = 60.0

#: 黑话语料：PG 是单一真相源（后台 CRUD 与此处注释共用），JSON 只做回退导出。
SLANG_SELECT_SQL = (
    "SELECT slang_id, term, meaning, aliases, conditions"
    " FROM public.slang_terms WHERE enabled = TRUE ORDER BY slang_id"
)

#: 显式列清单（不 SELECT *，也不依赖列顺序）；level/category/clue_id 留空等中心判级回填。
MESSAGE_INSERT_SQL = (
    "INSERT INTO public.message ("
    " source, source_id, node_id, device_id, inmate_id, ts, text,"
    " level, category, category_zh, emotion, emotion_score, emotion_detail,"
    " slang, acoustic_tags, clue_id, is_read, created_at"
    ") VALUES ("
    " '" + MESSAGE_SOURCE + "', %s, %s, %s, %s, %s, %s,"
    " NULL, NULL, NULL, %s, %s, %s::jsonb,"
    " %s::jsonb, %s::jsonb, NULL, FALSE, %s"
    ") ON CONFLICT (source, source_id) DO NOTHING"
    " RETURNING message_id"
)

#: core.transcripts 没有唯一键：只有 message 首次插入成功（同事务）才写，保证重试不重复。
TRANSCRIPT_INSERT_SQL = (
    "INSERT INTO core.transcripts ("
    " node_id, ts, text, emotion_label, emotion_score, emotion_detail, created_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s)"
)

#: write_event 返回状态
STATUS_WRITTEN = "written"
STATUS_DUPLICATE = "duplicate"
STATUS_SKIPPED = "skipped"
STATUS_DISABLED = "disabled"
STATUS_ERROR = "error"


# ---------------------------------------------------------------------------
# 小工具：类型 / 文本 / DSN
# ---------------------------------------------------------------------------


def _safe_float(value: Any, default: Optional[float] = 0.0) -> Optional[float]:
    """任意值 -> float；None/非法值返回 default（bool 不算数字）。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _text(value: Any) -> str:
    """任意值 -> 去首尾空白字符串（None -> 空串）。"""
    if value is None:
        return ""
    return str(value).strip()


def _json_dumps(value: Any) -> str:
    """紧凑 JSON（中文不转义），用于 ::jsonb 参数。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def normalize_text(value: Any) -> str:
    """ASR / 黑话共用归一化：逐字符 NFKC、默认小写，只保留 Unicode 字母/数字/组合记号。

    与 app/slang_matcher.normalize_text 的口径一致（去标点/空白，全角转半角），
    但这里刻意不依赖 app 包：边缘可独立部署，且本模块要能在纯标准库环境导入。
    """
    source = "" if value is None else str(value)
    chars: List[str] = []
    for raw in source:
        folded = unicodedata.normalize("NFKC", raw).lower()
        chars.extend(ch for ch in folded if unicodedata.category(ch)[0] in ("L", "N", "M"))
    return "".join(chars)


def resolve_dsn(config: Any, env: Optional[Mapping[str, str]] = None) -> str:
    """解析目标库 DSN：环境变量 WSCF_EDGE_DSN 优先，其次 message_write.dsn。"""
    data = os.environ if env is None else env
    env_value = _text(data.get(ENV_DSN))
    if env_value:
        return env_value
    return _text(getattr(config, "dsn", ""))


def mask_dsn(dsn: Any) -> str:
    """日志用 DSN 脱敏：隐藏 URL 口令与 key=value 形式的 password。"""
    text = _text(dsn)
    text = re.sub(r"(?i)(password\s*=\s*)([^\s;]+)", r"\1***", text)
    text = re.sub(r"(://[^:/@\s]+:)([^@/\s]+)(@)", r"\1***\3", text)
    return text


# ---------------------------------------------------------------------------
# 情绪三字段（与中心 app/pipeline.py 的 _ctx_transcript_emotion 同口径）
# ---------------------------------------------------------------------------


def emotion_fields(emotion: Any) -> Tuple[str, float, Optional[Dict[str, Any]]]:
    """边缘 event.emotion -> (label, score, emotion_detail dict)。

    口径（2026-12-03 基线偏离）：
    - usable 且标签为「亢奋/低落」：写标签与偏离分（证据口径）；
    - usable 且标签为「正常」：只给大屏写「正常」标签、分 0.0（不构成证据）；
      不可用/方向不明仍写空标签；
    - emotion_detail 只在含 primary 时保留（与中心一致），其余为 None；
    - 任何脏数据都不抛异常，按"无情绪"处理。
    """
    if not isinstance(emotion, Mapping):
        return "未评估", 0.0, None
    detail = emotion.get("emotion_detail")
    detail_dict = detail if isinstance(detail, dict) and detail.get("primary") else None
    label = _text(emotion.get("label"))
    deviation = _safe_float(emotion.get("deviation"), None)
    if not bool(emotion.get("usable")) or deviation is None:
        # 四态之一：无基线/音频太短/噪声大/计算失败 → 写「未评估」，保证大屏稳定显示
        return "未评估", 0.0, detail_dict
    if label == "正常":
        return "正常", 0.0, detail_dict
    if label not in DEVIATION_LABELS:
        return (label if label in ("正常", "未评估") else "未评估"), 0.0, detail_dict
    return label, round(float(deviation), 2), detail_dict


# ---------------------------------------------------------------------------
# 声学标签
# ---------------------------------------------------------------------------


def acoustic_tags(aed: Any) -> List[Dict[str, Any]]:
    """event.aed[] -> [{event, label, conf}]（中文标签，保留原始 event/conf）。

    - 未知 event 直接跳过（不猜测）；
    - 同一 event 只保留 conf 最大的一条，顺序按首次出现；
    - conf 缺失时省略该键，不写 None。
    """
    if not isinstance(aed, (list, tuple)):
        return []
    merged: Dict[str, Dict[str, Any]] = {}
    for item in aed:
        if not isinstance(item, Mapping):
            continue
        event = _text(item.get("event"))
        label = ACOUSTIC_LABELS_ZH.get(event)
        if not event or not label:
            continue
        conf = _safe_float(item.get("conf"), None)
        conf = None if conf is None else round(max(0.0, min(1.0, conf)), 3)
        current = merged.get(event)
        if current is None:
            entry: Dict[str, Any] = {"event": event, "label": label}
            if conf is not None:
                entry["conf"] = conf
            merged[event] = entry
        elif conf is not None and conf > float(current.get("conf", -1.0)):
            current["conf"] = conf
    return list(merged.values())


# ---------------------------------------------------------------------------
# 黑话语料：JSON 回退 / PG 行归一 / 编译与匹配
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlangTerm:
    """一条黑话的不可变匹配视图（phrases 已归一化）。"""

    slang_id: str
    term: str
    meaning: str
    phrases: Tuple[str, ...]
    #: 命中所需上下文（任一出现即可）；空 = 不限制
    required_context: Tuple[str, ...] = ()
    #: 出现即不命中（正常语境）
    exclude_context: Tuple[str, ...] = ()


def _string_list(value: Any) -> List[str]:
    """字符串 / JSON 字符串 / 数组 -> 去重后的非空字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                return _string_list(json.loads(text))
            except (TypeError, ValueError):
                return [text] if text else []
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        items: List[str] = []
        for item in value:
            text = _text(item)
            if text and text not in items:
                items.append(text)
        return items
    if isinstance(value, Mapping):
        return []  # 坏语料（aliases 写成对象）直接忽略，不把 dict 字符串当别名
    text = _text(value)
    return [text] if text else []


def _entry_from_mapping(entry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """把 JSON 条目 / PG 行统一成 {id, term, meaning, aliases}；无效返回 None。"""
    term = _text(entry.get("term"))
    if not term:
        return None
    if entry.get("enabled") is False:
        return None
    slang_id = _text(entry.get("id") or entry.get("slang_id")) or term
    conditions = entry.get("conditions")
    if isinstance(conditions, str):
        try:
            conditions = json.loads(conditions)
        except (TypeError, ValueError):
            conditions = {}
    if not isinstance(conditions, Mapping):
        conditions = {}
    return {
        "id": slang_id,
        "term": term,
        "meaning": _text(entry.get("meaning")),
        "aliases": _string_list(entry.get("aliases")),
        "required_context": _string_list(
            conditions.get("required_context") or entry.get("required_context")
        ),
        "exclude_context": _string_list(
            conditions.get("exclude_context") or entry.get("exclude_context")
        ),
    }


def load_slang_json(path: Any = DEFAULT_SLANG_PATH) -> List[Dict[str, Any]]:
    """容错读取 config/slang_terms.json；文件缺失/损坏/空返回 []（不抛异常）。

    根节点既支持条目数组，也支持 {"festivals": ..., "terms": [...]} 的对象形式；
    外层对象也接受 entries / items / slang 作为条目数组键名（与 app/slang_matcher 兼容）。
    """
    target = Path(str(path or DEFAULT_SLANG_PATH)).expanduser()
    try:
        if not target.is_file():
            return []
        with target.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("读取黑话语料失败 %s: %s（回退为空语料）", target, exc)
        return []
    raw_entries: Any = data
    if isinstance(data, Mapping):
        for key in ("terms", "entries", "items", "slang"):
            if isinstance(data.get(key), list):
                raw_entries = data[key]
                break
        else:
            raw_entries = []
    if not isinstance(raw_entries, list):
        return []
    entries: List[Dict[str, Any]] = []
    for raw in raw_entries:
        if not isinstance(raw, Mapping):
            continue
        entry = _entry_from_mapping(raw)
        if entry is not None:
            entries.append(entry)
    return entries


def _row_value(row: Any, index: int, key: str) -> Any:
    """兼容 psycopg 元组行 / Row / dict 行 / FakeDB 行的取值。"""
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        try:
            return row[key]
        except Exception:
            return None


def terms_from_db_rows(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    """public.slang_terms 查询行 -> [{id, term, meaning, aliases}]。

    显式 SQL 只取 slang_id/term/meaning/aliases 四列；这里仍兼容 dict 行与
    已被驱动解析成 list 的 aliases（JSONB），坏行整条跳过。
    """
    entries: List[Dict[str, Any]] = []
    for row in rows or []:
        if isinstance(row, Mapping):
            raw: Mapping[str, Any] = row
        else:
            raw = {
                "slang_id": _row_value(row, 0, "slang_id"),
                "term": _row_value(row, 1, "term"),
                "meaning": _row_value(row, 2, "meaning"),
                "aliases": _row_value(row, 3, "aliases"),
                "conditions": _row_value(row, 4, "conditions"),
            }
        entry = _entry_from_mapping(raw)
        if entry is not None:
            entries.append(entry)
    return entries


def compile_terms(entries: Iterable[Any]) -> List[SlangTerm]:
    """条目（dict 或 SlangTerm）-> 归一化后的匹配视图，保持语料顺序。"""
    compiled: List[SlangTerm] = []
    seen_ids = set()
    for entry in entries or []:
        if isinstance(entry, SlangTerm):
            if entry.slang_id not in seen_ids and entry.phrases:
                compiled.append(entry)
                seen_ids.add(entry.slang_id)
            continue
        if not isinstance(entry, Mapping):
            continue
        normalized = _entry_from_mapping(entry)
        if normalized is None or normalized["id"] in seen_ids:
            continue
        phrases: List[str] = []
        for phrase in [normalized["term"]] + list(normalized["aliases"]):
            key = normalize_text(phrase)
            if key and key not in phrases:
                phrases.append(key)
        if not phrases:
            continue
        compiled.append(
            SlangTerm(
                slang_id=normalized["id"],
                term=normalized["term"],
                meaning=normalized["meaning"],
                phrases=tuple(phrases),
                required_context=tuple(
                    normalize_text(item)
                    for item in normalized.get("required_context") or []
                    if normalize_text(item)
                ),
                exclude_context=tuple(
                    normalize_text(item)
                    for item in normalized.get("exclude_context") or []
                    if normalize_text(item)
                ),
            )
        )
        seen_ids.add(normalized["id"])
    return compiled


def match_slang(text: Any, terms: Iterable[Any]) -> List[Dict[str, str]]:
    """在 text 中匹配黑话，返回 [{id, term, meaning}]（按出现位置，再按短语长度倒序）。

    - term 与 aliases 用同一归一化规则（中文/大小写/全角/标点都安全）；
    - term 或 aliases 为空串的条目自动跳过；
    - 同一条目（id）只输出一次，输出的是语料里的规范 term，不是命中的别名。
    """
    normalized_text = normalize_text(text)
    if not normalized_text:
        return []
    compiled = compile_terms(terms)
    hits: List[Tuple[int, int, int, Dict[str, str]]] = []
    for order, term in enumerate(compiled):
        best_pos: Optional[int] = None
        best_len = 0
        for phrase in term.phrases:
            position = normalized_text.find(phrase)
            if position < 0:
                continue
            if best_pos is None or position < best_pos or (
                position == best_pos and len(phrase) > best_len
            ):
                best_pos = position
                best_len = len(phrase)
        if best_pos is None:
            continue
        # 语境条件：出现排除词 = 正常用法；要求语境但一个都没出现 = 不命中
        if term.exclude_context and any(word in normalized_text for word in term.exclude_context):
            continue
        if term.required_context and not any(
            word in normalized_text for word in term.required_context
        ):
            continue
        hits.append(
            (
                best_pos,
                -best_len,
                order,
                {
                    "id": term.slang_id,
                    "term": term.term,
                    "meaning": term.meaning,
                    "match_type": "exact",
                },
            )
        )
    hits.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in hits]


# ---------------------------------------------------------------------------
# 消息记录（纯数据）与 SQL 参数
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MessageRecord:
    """一次整句识别结果对应的两表写入数据。"""

    event_id: str
    node_id: str
    ts: int
    text: str
    emotion: str
    emotion_score: float
    emotion_detail: Optional[Dict[str, Any]]
    slang: List[Dict[str, str]]
    acoustic_tags: List[Dict[str, Any]]
    created_at: int
    #: 设备/犯人归属（按 node_id 反查 public.device；查不到为 None）
    device_id: Optional[str] = None
    inmate_id: Optional[str] = None
    #: transcripts 用的情绪标签：只保留「亢奋/低落」，「正常」不写证据
    transcript_emotion: str = ""


def build_record(
    event: Mapping[str, Any],
    terms: Iterable[Any],
    now_ms: Optional[int] = None,
    device_id: Optional[str] = None,
    inmate_id: Optional[str] = None,
) -> MessageRecord:
    """由 NodeEvent（dict）构造写入记录；event 缺 event_id/ts 时抛 ValueError。"""
    if not isinstance(event, Mapping):
        raise ValueError("事件必须是 JSON 对象")
    event_id = _text(event.get("event_id"))
    if not event_id:
        raise ValueError("事件缺少 event_id")
    raw_ts = event.get("ts")
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts < 0:
        raise ValueError("事件 ts 必须为非负整数（Unix 毫秒）")
    text = _text(event.get("text"))
    node_id = _text(event.get("node_id"))
    emotion, emotion_score, detail = emotion_fields(event.get("emotion"))
    created = int(now_ms if now_ms is not None else time.time() * 1000)
    return MessageRecord(
        event_id=event_id,
        node_id=node_id,
        ts=int(raw_ts),
        text=text,
        emotion=emotion,
        emotion_score=float(emotion_score),
        emotion_detail=detail,
        slang=match_slang(text, terms),
        acoustic_tags=acoustic_tags(event.get("aed")),
        device_id=device_id,
        inmate_id=inmate_id,
        transcript_emotion=emotion if emotion in DEVIATION_LABELS else "",
        created_at=created,
    )


def message_params(record: MessageRecord) -> Tuple[Any, ...]:
    """public.message INSERT 参数（source 为 SQL 常量 'edge'）。"""
    detail = _json_dumps(record.emotion_detail) if record.emotion_detail else None
    return (
        record.event_id,
        record.node_id or None,
        record.device_id or None,
        record.inmate_id or None,
        record.ts,
        record.text,
        record.emotion or None,
        record.emotion_score,
        detail,
        _json_dumps(record.slang),
        _json_dumps(record.acoustic_tags),
        record.created_at,
    )


def transcript_params(record: MessageRecord) -> Tuple[Any, ...]:
    """core.transcripts INSERT 参数（emotion_detail 是 TEXT，存 JSON 字符串）。"""
    detail = _json_dumps(record.emotion_detail) if record.emotion_detail else None
    return (
        record.node_id or "",
        record.ts,
        record.text,
        record.transcript_emotion,
        record.emotion_score,
        detail,
        record.created_at,
    )


# ---------------------------------------------------------------------------
# 连接与写入
# ---------------------------------------------------------------------------


def _psycopg_available() -> bool:
    """psycopg 是否可导入（只探测、不真正导入，避免启用时也吃启动开销）。"""
    try:
        return importlib.util.find_spec("psycopg") is not None
    except (ImportError, ValueError):  # pragma: no cover - 异常解释器状态
        return False


def _connect_psycopg(dsn: str, timeout_s: float) -> Any:
    """延迟导入 psycopg 并建立连接（连接超时取整秒，psycopg 只接受整数）。"""
    import psycopg  # 延迟导入：默认关闭时边缘机无需安装

    return psycopg.connect(dsn, connect_timeout=max(1, int(round(float(timeout_s)))))


class MessageWriter:
    """把整句识别结果写入中心 PG；线程安全、永不向上抛异常。"""

    def __init__(
        self,
        config: Any = None,
        *,
        dsn: Optional[str] = None,
        connect: Optional[Any] = None,
        env: Optional[Mapping[str, str]] = None,
        clock: Any = None,
        now_ms: Any = None,
        logger_: Any = None,
    ) -> None:
        """按 message_write 配置构造；关闭/缺 DSN/缺 psycopg 时自动降级为 no-op。"""
        self.config = config
        self.logger = logger_ or logger
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._connect = connect
        self._conn: Any = None
        self._next_connect_at = 0.0
        self._connect_error_logged = False
        self._last_warn_at = -ERROR_LOG_INTERVAL_S
        #: node_id -> (缓存时间, device_id, inmate_id)；TTL 见 OWNER_CACHE_TTL_S
        self._owner_cache: Dict[str, Tuple[float, Optional[str], Optional[str]]] = {}
        self._terms_cache: Optional[List[SlangTerm]] = None
        self._terms_at = -1e18
        self._terms_source = "none"
        self._slang_warned = False
        self.last_error: Optional[str] = None
        self.disabled_reason: Optional[str] = None
        self.stats: Dict[str, Any] = {
            "written": 0,
            "duplicate": 0,
            "skipped": 0,
            "errors": 0,
            "connect_errors": 0,
            "slang_source": "none",
        }

        self.enabled = bool(getattr(config, "enabled", False))
        self.dsn = _text(dsn) if dsn is not None else resolve_dsn(config, env)
        self.slang_path = _text(getattr(config, "slang_path", "")) or DEFAULT_SLANG_PATH
        self.slang_refresh_s = max(0.0, float(_safe_float(
            getattr(config, "slang_refresh_s", 60.0), 60.0
        ) or 0.0))
        self.connect_timeout_s = max(0.5, float(_safe_float(
            getattr(config, "connect_timeout_s", 3.0), 3.0
        ) or 3.0))

        if not self.enabled:
            return
        if not self.dsn:
            self.enabled = False
            self.disabled_reason = "no_dsn"
            self.logger.warning(
                "message_write.enabled=true 但未配置目标库 DSN（环境变量 %s 或 "
                "message_write.dsn）；边缘直写消息已停用，不影响识别/上报",
                ENV_DSN,
            )
            return
        if self._connect is None and not _psycopg_available():
            self.enabled = False
            self.disabled_reason = "no_psycopg"
            self.logger.warning(
                "message_write.enabled=true 但 psycopg 未安装；边缘直写消息已停用"
                "（pip install 'psycopg[binary]>=3.1' 后重启），不影响识别/上报"
            )

    # ---------- 对外状态 ----------

    def health(self) -> Dict[str, Any]:
        """健康快照（不含 DSN/口令）：开关、降级原因、计数与黑话来源。"""
        with self._lock:
            data: Dict[str, Any] = {
                "enabled": bool(self.enabled),
                "dsn_configured": bool(self.dsn),
                "last_error": self.last_error,
            }
            if self.disabled_reason:
                data["disabled_reason"] = self.disabled_reason
            data.update(self.stats)
            return data

    def close(self) -> None:
        """关闭数据库连接（幂等）；进程退出/服务 stop 时调用。"""
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:  # pragma: no cover - 关闭失败不影响退出
                self.logger.debug("关闭消息直写连接失败（忽略）: %s", exc)

    # ---------- 写事件 ----------

    def _owner_locked(
        self, conn: Any, node_id: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """按 node_id 反查 device_id/inmate_id（60s 缓存）；失败返回 (None, None)。"""
        key = _text(node_id)
        if not key:
            return None, None
        now_value = float(self._clock())
        cached = self._owner_cache.get(key)
        if cached is not None and now_value - cached[0] < OWNER_CACHE_TTL_S:
            return cached[1], cached[2]
        try:
            cur = conn.cursor()
            try:
                cur.execute(DEVICE_OWNER_SQL, (key,))
                row = cur.fetchone()
            finally:
                try:
                    cur.close()
                except Exception:  # pragma: no cover
                    pass
            device_id = _text(row[0]) if row and row[0] is not None else None
            inmate_id = _text(row[1]) if row and row[1] is not None else None
        except Exception as exc:  # noqa: BLE001 - 归属映射失败不影响写消息
            self.logger.debug("边缘直写消息：设备归属查询失败 node=%s err=%s", key, exc)
            device_id, inmate_id = None, None
        self._owner_cache[key] = (now_value, device_id, inmate_id)
        if len(self._owner_cache) > 512:
            self._owner_cache.clear()
        return device_id, inmate_id

    def write_event(self, event: Mapping[str, Any]) -> str:
        """写入一条整句事件；返回 written/duplicate/skipped/disabled/error，永不抛异常。"""
        if not self.enabled:
            with self._lock:
                self.stats["skipped"] += 1
            return STATUS_DISABLED
        try:
            if not isinstance(event, Mapping):
                return self._skip("事件不是对象")
            if not _text(event.get("text")):
                return self._skip("事件无转写文本")
            with self._lock:
                if not self.enabled:
                    self.stats["skipped"] += 1
                    return STATUS_DISABLED
                conn = self._connection_locked()
                if conn is None:
                    self.stats["errors"] += 1
                    return STATUS_ERROR
                terms = self._terms_locked(conn)
                device_id, inmate_id = self._owner_locked(
                    conn, _text(event.get("node_id"))
                )
                try:
                    record = build_record(
                        event,
                        terms,
                        now_ms=int(self._now_ms()),
                        device_id=device_id,
                        inmate_id=inmate_id,
                    )
                except (TypeError, ValueError) as exc:
                    # 事件字段非法属于上游数据问题：只跳过这条，不丢弃数据库连接/不冷却。
                    self.stats["errors"] += 1
                    self.last_error = "%s: %s" % (type(exc).__name__, exc)
                    self.logger.warning("边缘直写消息：事件字段非法，已跳过: %s", exc)
                    return STATUS_ERROR
                return self._insert_locked(conn, record)
        except Exception as exc:  # noqa: BLE001 - 写消息失败绝不能影响识别/上报
            self._record_error(exc)
            return STATUS_ERROR

    def _skip(self, reason: str) -> str:
        """跳过原因只写 DEBUG（正常链路里很常见：未开 ASR 的事件没有 text）。"""
        with self._lock:
            self.stats["skipped"] += 1
            self.logger.debug("边缘直写消息跳过：%s", reason)
        return STATUS_SKIPPED

    # ---------- 连接 / 语料 / 落库（均在 self._lock 内） ----------

    def _connection_locked(self) -> Any:
        if self._conn is not None:
            return self._conn
        now = self._clock()
        if now < self._next_connect_at:
            return None
        try:
            connector = self._connect or _connect_psycopg
            conn = connector(self.dsn, self.connect_timeout_s)
        except Exception as exc:
            self.stats["connect_errors"] += 1
            self._next_connect_at = now + RECONNECT_INTERVAL_S
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            if not self._connect_error_logged:
                self.logger.warning(
                    "边缘直写消息：连接目标库失败（%.0fs 内不再重试，不影响识别/上报）: %s",
                    RECONNECT_INTERVAL_S,
                    exc,
                )
                self._connect_error_logged = True
            else:
                self.logger.debug("边缘直写消息：连接仍不可用: %s", exc)
            return None
        self._conn = conn
        self._connect_error_logged = False
        self.logger.info(
            "边缘直写消息已连接目标库：%s（source=%s，写 core.transcripts + public.message）",
            mask_dsn(self.dsn),
            MESSAGE_SOURCE,
        )
        return conn

    def _select_slang_rows(self, conn: Any) -> List[Any]:
        """读取 public.slang_terms（enabled 行）；失败由调用方回滚并回退 JSON。"""
        cur = conn.cursor()
        try:
            cur.execute(SLANG_SELECT_SQL)
            rows = cur.fetchall()
            return list(rows or [])
        finally:
            try:
                cur.close()
            except Exception:  # pragma: no cover
                pass

    def _terms_locked(self, conn: Any) -> List[SlangTerm]:
        """按 TTL 缓存黑话语料：PG 优先，失败/空表回退 config/slang_terms.json。"""
        now = self._clock()
        if self._terms_cache is not None and (now - self._terms_at) < self.slang_refresh_s:
            return self._terms_cache

        entries: List[Dict[str, Any]] = []
        source = "none"
        if conn is not None:
            try:
                entries = terms_from_db_rows(self._select_slang_rows(conn))
                if entries:
                    source = "pg"
            except Exception as exc:
                # 查询失败会让连接处于 aborted 事务：先回滚，后续 INSERT 才能继续。
                try:
                    conn.rollback()
                except Exception:  # pragma: no cover
                    pass
                self.logger.warning(
                    "读取 public.slang_terms 失败，回退 %s: %s", self.slang_path, exc
                )
        if not entries:
            entries = load_slang_json(self.slang_path)
            source = "json" if entries else "none"
            if source == "json" and not self._slang_warned:
                self.logger.info(
                    "黑话语料回退 JSON（%s，%d 条）：public.slang_terms 不可用或为空",
                    self.slang_path,
                    len(entries),
                )
                self._slang_warned = True
            elif source == "none" and not self._slang_warned:
                self.logger.warning(
                    "黑话语料不可用：public.slang_terms 读取失败且 %s 不存在/为空；"
                    "message.slang 写空数组",
                    self.slang_path,
                )
                self._slang_warned = True

        self._terms_cache = compile_terms(entries)
        self._terms_at = now
        self._terms_source = source
        self.stats["slang_source"] = source
        return self._terms_cache

    def _insert_locked(self, conn: Any, record: MessageRecord) -> str:
        """单事务写 message（幂等）+ transcripts（仅首次）；失败回滚后抛出。"""
        cur = conn.cursor()
        inserted = False
        try:
            cur.execute(MESSAGE_INSERT_SQL, message_params(record))
            inserted = cur.fetchone() is not None
            if inserted:
                cur.execute(TRANSCRIPT_INSERT_SQL, transcript_params(record))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:  # pragma: no cover
                pass
            raise
        finally:
            try:
                cur.close()
            except Exception:  # pragma: no cover
                pass
        if inserted:
            self.stats["written"] += 1
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "边缘直写消息：event_id=%s node=%s ts=%s chars=%d slang=%d aed=%d",
                    record.event_id,
                    record.node_id,
                    record.ts,
                    len(record.text),
                    len(record.slang),
                    len(record.acoustic_tags),
                )
            return STATUS_WRITTEN
        self.stats["duplicate"] += 1
        return STATUS_DUPLICATE

    def _record_error(self, exc: Exception) -> None:
        """写库异常：计数 + 限频日志 + 丢弃连接（下次按冷却重连）。"""
        self.stats["errors"] += 1
        self.last_error = "%s: %s" % (type(exc).__name__, exc)
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # pragma: no cover
                pass
        now = self._clock()
        self._next_connect_at = now + RECONNECT_INTERVAL_S
        if now - self._last_warn_at >= ERROR_LOG_INTERVAL_S:
            self.logger.warning(
                "边缘直写消息失败（不影响识别/上报；%.0fs 内不重连）: %s",
                RECONNECT_INTERVAL_S,
                exc,
            )
            self._last_warn_at = now
        else:
            self.logger.debug("边缘直写消息连续失败: %s", exc)


def build_message_writer(cfg: Any, **kwargs: Any) -> MessageWriter:
    """按 EdgeConfig.message_write 构造 MessageWriter（未配置该节时为 disabled）。"""
    config = getattr(cfg, "message_write", None)
    try:
        return MessageWriter(config, **kwargs)
    except Exception as exc:  # pragma: no cover - 配置异常绝不能影响边缘启动
        logger.warning("边缘直写消息初始化失败，已停用: %s", exc)
        return MessageWriter(None)
