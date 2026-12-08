"""黑话规则只读接口（P5）：后台「黑话规则」页的数据源。

语料来源与口径
--------------
- 文件：config/slang_terms.json（相对 portal 进程 cwd；可用环境变量 WSCF_SLANG_PATH 覆盖）；
- 顶层形状兼容两种：{"festivals": {...}, "terms": [...]} 或直接 [...]（数组）；
- 字段口径见 docs/grading-model.md §7；
- 纯只读：不写文件、不写数据库、不提供编辑接口。

契约
----
- GET /api/rules/slang
  * 后台接口，鉴权与其它 admin 接口一致：需 JWT（CurrentUser），否则 401 E_AUTH_REQUIRED；
  * 返回 {path, updated_at, festivals, terms:[{id, term, aliases, category, severity,
    weight, conditions, season_note, source, enabled}], warnings}；
  * 文件缺失 / JSON 损坏 / 字段类型不对：HTTP 200 + terms:[]（或尽量解析出的条目）
    + warnings:[中文说明]，绝不 500；updated_at 为文件 mtime 的 ISO 时间（文件不存在时 null）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request

from ..auth import CurrentUser

router = APIRouter(prefix="/rules", tags=["rules"])

#: 语料路径覆盖环境变量（部署时 portal cwd=/home/wscf/wscf）。
SLANG_PATH_ENV = "WSCF_SLANG_PATH"
#: 默认语料相对路径（相对 portal 进程 cwd）。
DEFAULT_SLANG_RELATIVE = os.path.join("config", "slang_terms.json")

#: conditions 中「字符串列表」语义的键。
CONDITION_LIST_KEYS: Tuple[str, ...] = (
    "time_windows",
    "rooms",
    "required_context",
    "exclude_context",
)
#: conditions 中已知的所有键（其余键原样透传，便于前端/语料扩展）。
CONDITION_KNOWN_KEYS: Tuple[str, ...] = ("months", "festivals") + CONDITION_LIST_KEYS


# ---------- 纯函数：路径 / 时间 / 归一（离线单测直接覆盖） ----------


def resolve_slang_path() -> str:
    """语料路径：WSCF_SLANG_PATH（去空白）> 相对 cwd 的 config/slang_terms.json。"""
    raw = str(os.environ.get(SLANG_PATH_ENV) or "").strip()
    return os.path.abspath(os.path.expanduser(raw or DEFAULT_SLANG_RELATIVE))


def file_updated_at(path: str) -> Optional[str]:
    """文件 mtime -> 本地时区 ISO 字符串（带偏移）；文件不可 stat 时返回 None。"""
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


def _text(value: Any) -> str:
    """任意值 -> 去首尾空白的字符串（None -> 空串）。"""
    if value is None:
        return ""
    return str(value).strip()


def _text_list(value: Any) -> List[str]:
    """字符串 / 数组 -> 去重后的字符串列表；其它类型返回 []。"""
    if isinstance(value, str):
        raw_items: List[Any] = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        return []
    items: List[str] = []
    for item in raw_items:
        text = _text(item)
        if text and text not in items:
            items.append(text)
    return items


def _as_bool(value: Any, default: bool = True) -> bool:
    """宽松布尔归一：bool / 0-1 / true-false / 是-否 / 启用-停用；无法识别时用默认值。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = _text(value).lower()
    if not text:
        return default
    if text in ("1", "true", "yes", "on", "y", "是", "启用"):
        return True
    if text in ("0", "false", "no", "off", "n", "否", "停用"):
        return False
    return default


def _as_weight(value: Any) -> Optional[float]:
    """权重 -> int（整数值时）或 float；布尔/非法值返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return int(number) if number.is_integer() else round(number, 4)


def _normalize_festival_conditions(value: Any) -> List[Any]:
    """conditions.festivals -> [{"name","offset_days"}] 或纯字符串条目列表。"""
    if isinstance(value, (str, dict)):
        raw_items: List[Any] = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        return []
    items: List[Any] = []
    for item in raw_items:
        if isinstance(item, str):
            text = _text(item)
            if text:
                items.append(text)
            continue
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if not name:
            continue
        entry: Dict[str, Any] = {"name": name}
        offsets = item.get("offset_days")
        if isinstance(offsets, (list, tuple)):
            days = []
            for day in offsets:
                try:
                    days.append(int(day))
                except (TypeError, ValueError):
                    continue
            entry["offset_days"] = days
        for key, extra in item.items():
            if key not in ("name", "offset_days"):
                entry[str(key)] = extra
        items.append(entry)
    return items


def _normalize_months(value: Any) -> List[int]:
    """conditions.months -> 去重月份整数列表。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raw_items: List[Any] = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        return []
    months: List[int] = []
    for item in raw_items:
        try:
            month = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= month <= 12 and month not in months:
            months.append(month)
    return months


def normalize_conditions(value: Any) -> Dict[str, Any]:
    """conditions 防御性归一：已知键转成前端易展示的形状，未知键原样透传。"""
    if not isinstance(value, dict):
        return {}
    conditions: Dict[str, Any] = {}
    if "months" in value:
        conditions["months"] = _normalize_months(value.get("months"))
    if "festivals" in value:
        conditions["festivals"] = _normalize_festival_conditions(
            value.get("festivals")
        )
    for key in CONDITION_LIST_KEYS:
        if key in value:
            conditions[key] = _text_list(value.get(key))
    for key, extra in value.items():
        if key not in CONDITION_KNOWN_KEYS:
            conditions[str(key)] = extra
    return conditions


def normalize_term(raw: Any, index: int, warnings: List[str]) -> Optional[Dict[str, Any]]:
    """单条术语归一；缺 term / 非对象返回 None 并追加 warning。"""
    if not isinstance(raw, dict):
        warnings.append("terms[%d] 不是对象，已忽略" % index)
        return None
    term = _text(raw.get("term"))
    if not term:
        warnings.append("terms[%d] 缺少 term，已忽略" % index)
        return None
    term_id = _text(raw.get("id"))
    if not term_id:
        term_id = "slang-%04d" % (index + 1)
        warnings.append("terms[%d] 缺少 id，已按序号生成 %s" % (index, term_id))
    return {
        "id": term_id,
        "term": term,
        "aliases": _text_list(raw.get("aliases")),
        "category": _text(raw.get("category")),
        "severity": _text(raw.get("severity")),
        "weight": _as_weight(raw.get("weight")),
        "conditions": normalize_conditions(raw.get("conditions")),
        "season_note": _text(raw.get("season_note")),
        "source": _text(raw.get("source")),
        "enabled": _as_bool(raw.get("enabled"), default=True),
    }


def normalize_festivals(raw: Any, warnings: List[str]) -> Dict[str, List[str]]:
    """顶层 festivals -> {节日名: [日期字符串]}（类型不对时告警并返回 {}）。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        warnings.append("festivals 字段不是对象，已忽略")
        return {}
    festivals: Dict[str, List[str]] = {}
    for name, dates in raw.items():
        key = _text(name)
        if not key:
            continue
        if isinstance(dates, str):
            festivals[key] = [dates.strip()] if dates.strip() else []
        elif isinstance(dates, (list, tuple)):
            festivals[key] = _text_list(dates)
        elif isinstance(dates, dict):
            raw_dates = dates.get("dates", dates.get("days", []))
            festivals[key] = _text_list(raw_dates)
        else:
            festivals[key] = []
    return festivals


def load_slang(path: Optional[str] = None) -> Dict[str, Any]:
    """读取并归一化黑话语料；任何读取/解析错误都降级为 terms:[] + warnings，不抛异常。"""
    target = (
        os.path.abspath(os.path.expanduser(str(path)))
        if path is not None
        else resolve_slang_path()
    )
    warnings: List[str] = []
    result: Dict[str, Any] = {
        "path": target,
        "updated_at": None,
        "festivals": {},
        "terms": [],
        "warnings": warnings,
    }
    if not os.path.isfile(target):
        warnings.append("语料文件不存在：%s" % target)
        return result
    result["updated_at"] = file_updated_at(target)
    try:
        with open(target, "r", encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        warnings.append(
            "语料文件读取/解析失败：%s: %s" % (type(exc).__name__, exc)
        )
        return result

    if isinstance(raw, list):
        festivals_raw: Any = {}
        terms_raw: Any = raw
    elif isinstance(raw, dict):
        festivals_raw = raw.get("festivals")
        if "terms" in raw:
            terms_raw = raw.get("terms")
        else:
            terms_raw = []
            warnings.append("语料缺少 terms 数组")
    else:
        warnings.append("语料顶层既不是对象也不是数组，已忽略")
        return result

    result["festivals"] = normalize_festivals(festivals_raw, warnings)
    if not isinstance(terms_raw, (list, tuple)):
        warnings.append("terms 字段不是数组，已忽略")
        terms_raw = []
    terms: List[Dict[str, Any]] = []
    for index, raw_term in enumerate(terms_raw):
        normalized = normalize_term(raw_term, index, warnings)
        if normalized is not None:
            terms.append(normalized)
    result["terms"] = terms
    return result


@router.get("/slang")
def slang_rules(request: Request, user: CurrentUser) -> dict:
    """黑话规则只读列表（后台；需登录；文件异常降级返回 warnings）。"""
    return load_slang()
