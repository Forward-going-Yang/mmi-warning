"""黑话规则接口（P5 只读 + P6 增删改）：后台「黑话注入」页的数据源。

真相源与口径
------------
- PG：public.slang_terms 是唯一真相源（app/portal/slang_store.py 负责行/条目归一与读写）；
  GET 优先读 PG；表不存在或为空时回退 config/slang_terms.json；
- JSON：config/slang_terms.json（相对 portal 进程 cwd；WSCF_SLANG_PATH 覆盖）仅作
  导出备份 / 历史兼容（pipeline 仍按 mtime 热加载）；
- 顶层形状兼容两种：{"festivals": {...}, "terms": [...]} 或直接 [...]（数组）；
- 字段口径见 docs/grading-model.md §7 与 .deploy/REDESIGN_CONTRACT.md §C；
- v4（2026-12-07）新增 term.meaning（解释）字段与 CRUD；
- v5（2026-12-09）：POST/PUT/DELETE 以 PG 为主，写后原子导出 JSON 备份（保留 festivals /
  未知条目扩展字段），root 权限、audit_log 与坏 JSON 保护不变。

契约
----
- GET /api/rules/slang（需 JWT）
  * 返回 {path, updated_at, festivals, terms:[{id, term, meaning?, aliases, category,
    severity, weight, conditions, season_note, source, enabled}], warnings}；
  * meaning 仅在语料条目里存在该字段时返回（历史语料未填解释时省略，前端按「未填」展示）；
  * 文件缺失 / JSON 损坏 / 字段类型不对：HTTP 200 + terms:[]（或尽量解析出的条目）
    + warnings:[中文说明]，绝不 500；updated_at 为文件 mtime 的 ISO 时间（文件不存在时 null）。
- POST /api/rules/slang body {term, meaning?, category?, severity?, weight?, conditions?,
    aliases?, asr_variants?, match?, risk_dir?, season_note?, source?, enabled?, examples?}
  * 仅 root（403 E_FORBIDDEN；未登录 401 E_AUTH_REQUIRED）；追加语料条目；
  * term 为空/非法 400 E_INVALID_PAYLOAD；term 重复 409 E_DUPLICATE_TERM；
  * 返回 {ok:true, item:{...归一化条目...}, path, updated_at}。
- PUT /api/rules/slang/{id} body 同上（可只传部分字段）
  * 未提供的字段（含 conditions 与未知扩展字段）原样保留；term 改名后重复同样 409；
  * id 不存在 404 E_NOT_FOUND；返回结构同 POST。
- DELETE /api/rules/slang/{id} -> {ok:true, id, deleted:true, path, updated_at}；不存在 404。
- 写文件约定（POST/PUT/DELETE 共用）：
  * 原子写：同目录 tmp 文件 + fsync + os.replace，避免半截文件被 pipeline 读到；
  * 写前备份：config/slang_terms.json.bak（覆盖为上一次内容）；
  * 审计：public.audit_log，action=rules.slang.create|update|delete；
  * 语料 JSON 损坏时拒绝写入（500 E_CORPUS_INVALID），避免把坏文件覆盖成空语料。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from .. import slang_store
from ..auth import CurrentUser, require_roles
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/rules", tags=["rules"])

#: 语料路径覆盖环境变量（部署时 portal cwd=/home/wscf/wscf）。
SLANG_PATH_ENV = slang_store.SLANG_PATH_ENV
#: 默认语料相对路径（相对 portal 进程 cwd；也是 JSON 导出备份路径）。
DEFAULT_SLANG_RELATIVE = slang_store.DEFAULT_SLANG_RELATIVE
#: 语料文件读写/路径解析统一由 slang_store 提供（此处保留同名别名，兼容旧单测）。
resolve_slang_path = slang_store.resolve_slang_path
file_updated_at = slang_store.file_updated_at
read_document = slang_store.read_document
write_document = slang_store.write_document

#: conditions 中「字符串列表」语义的键。
CONDITION_LIST_KEYS: Tuple[str, ...] = (
    "time_windows",
    "rooms",
    "required_context",
    "exclude_context",
)
#: conditions 中已知的所有键（其余键原样透传，便于前端/语料扩展）。
CONDITION_KNOWN_KEYS: Tuple[str, ...] = ("months", "festivals") + CONDITION_LIST_KEYS


# ---------- 纯函数：归一（离线单测直接覆盖） ----------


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
    item: Dict[str, Any] = {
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
    # v4：meaning（解释）——历史语料没有该字段时省略，避免与旧版响应形状不一致。
    if "meaning" in raw:
        item["meaning"] = _text(raw.get("meaning"))
    return item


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


def load_slang_from_db(db: Any = None, path: Optional[str] = None) -> Dict[str, Any]:
    """GET 数据源：优先 PG slang_terms；表不存在/为空/不可用时回退 JSON 语料。

    - PG 有数据：terms 来自 PG，festivals 取 JSON 备份（保留历史节日表）；
    - PG 空表 / 表不存在：完全回退旧 JSON 行为（含 warnings / updated_at 口径）；
    - 响应形状保持 {path, updated_at, festivals, terms, warnings} 不变。
    """
    target = (
        os.path.abspath(os.path.expanduser(str(path)))
        if path is not None
        else resolve_slang_path()
    )
    if db is not None:
        pg_terms, status = slang_store.read_terms_state(db)
        if status == "unavailable":
            result = load_slang(target)
            result["warnings"].insert(0, "PostgreSQL 暂不可用，已回退 JSON 语料")
            return result
        if status == "ok" and pg_terms:
            warnings: List[str] = []
            try:
                document = read_document(target)
            except PortalError:
                document = {"terms": []}
                warnings.append(
                    "JSON 备份语料无法解析，已忽略（以 PostgreSQL slang_terms 为准）"
                )
            festivals = normalize_festivals(document.get("festivals"), warnings)
            terms: List[Dict[str, Any]] = []
            for index, row in enumerate(pg_terms):
                normalized = normalize_term(row, index, warnings)
                if normalized is not None:
                    terms.append(normalized)
            latest = slang_store.latest_updated_at(db)
            return {
                "path": target,
                "updated_at": slang_store.iso_from_ms(latest)
                or file_updated_at(target),
                "festivals": festivals,
                "terms": terms,
                "warnings": warnings,
            }
    return load_slang(target)


@router.get("/slang")
def slang_rules(request: Request, user: CurrentUser) -> dict:
    """黑话规则列表（后台；需登录；PG 优先，文件异常降级返回 warnings）。"""
    try:
        db: Any = common.get_db(request)
    except PortalError:  # 应用状态未就绪时仍可按 JSON 只读展示
        db = None
    return load_slang_from_db(db)


# ---------- 写语料（P6：CRUD，仅 root） ----------

#: 写操作锁：单进程内串行化「读文件 -> 改 -> 原子写」，避免并发互相覆盖。
_WRITE_LOCK = threading.Lock()
#: 写前备份后缀：config/slang_terms.json -> config/slang_terms.json.bak。
BACKUP_SUFFIX = slang_store.BACKUP_SUFFIX
#: term 长度上限（黑话很短，过长多为误粘贴）。
MAX_TERM_LEN = 64
#: 语料不可解析时的错误码（拒绝写入，避免把坏文件覆盖成空语料）。
CORPUS_INVALID_CODE = slang_store.CORPUS_INVALID_CODE
#: 新条目 source 缺省值。
DEFAULT_SOURCE = slang_store.DEFAULT_SOURCE
#: 新条目 match 缺省值（与语料样例一致：子串、忽略大小写）。
DEFAULT_MATCH: Dict[str, Any] = {"mode": "substring", "case_sensitive": False}

#: 请求体里按「文本」落盘的字段（None -> 空串）。
TEXT_FIELDS: Tuple[str, ...] = (
    "meaning",
    "category",
    "severity",
    "risk_dir",
    "season_note",
    "source",
)
#: 请求体里按「字符串数组」落盘的字段。
LIST_FIELDS: Tuple[str, ...] = ("aliases", "asr_variants")
#: 请求体里按「对象」落盘的字段。
DICT_FIELDS: Tuple[str, ...] = ("match", "conditions")

#: 写接口仅 root（与契约 §C「仅 root 权限」一致）。
RequireRoot = Depends(require_roles("root"))


# ---------- 纯函数：校验 / 归一（离线单测直接覆盖） ----------


def _actor(user: Any) -> str:
    """审计 actor：优先警号，其次 sub（JWT 里两者都有）。"""
    payload = user if isinstance(user, dict) else {}
    return _text(payload.get("police_id")) or _text(payload.get("sub")) or "root"


def _today() -> str:
    """条目 updated_at 用本地日期（与语料样例 2026-12-06 同口径）。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def validate_term(value: Any) -> str:
    """校验并归一 term：空/超长/控制字符 -> 400 E_INVALID_PAYLOAD。"""
    term = _text(value)
    if not term:
        raise PortalError("E_INVALID_PAYLOAD", "term 不能为空", 400)
    if len(term) > MAX_TERM_LEN:
        raise PortalError(
            "E_INVALID_PAYLOAD", "term 过长（最多 %d 字）" % MAX_TERM_LEN, 400
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in term):
        raise PortalError("E_INVALID_PAYLOAD", "term 不能包含换行/制表等控制字符", 400)
    return term


def term_key(value: Any) -> str:
    """term 去重键：去空白 + casefold（英文大小写视为同一词）。"""
    return _text(value).casefold()


def find_term_index(
    terms: List[Any], term: Any, skip_index: Optional[int] = None
) -> Optional[int]:
    """按 term 文本查重；返回命中的下标（跳过 skip_index），无重复返回 None。"""
    key = term_key(term)
    if not key:
        return None
    for index, item in enumerate(terms):
        if index == skip_index or not isinstance(item, dict):
            continue
        if term_key(item.get("term")) == key:
            return index
    return None


def term_entry_id(entry: Any, index: int) -> str:
    """条目 id：优先语料里的 id，缺失时按序号生成（与 normalize_term 同口径）。"""
    if isinstance(entry, dict):
        entry_id = _text(entry.get("id"))
        if entry_id:
            return entry_id
    return "slang-%04d" % (index + 1)


def find_entry_index(terms: List[Any], term_id: Any) -> Optional[int]:
    """按 id 找条目下标（兼容历史条目缺 id 时按序号生成的 id）。"""
    target = _text(term_id)
    if not target:
        return None
    for index, entry in enumerate(terms):
        if isinstance(entry, dict) and term_entry_id(entry, index) == target:
            return index
    return None


def next_term_id(terms: List[Any]) -> str:
    """生成下一个条目 id：slang-0001 起，取既有最大序号 + 1。"""
    max_seq = 0
    for index, entry in enumerate(terms):
        entry_id = term_entry_id(entry, index)
        if not entry_id.startswith("slang-"):
            continue
        suffix = entry_id[len("slang-"):]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return "slang-%04d" % (max_seq + 1)


def _coerce_text(value: Any) -> str:
    """可空文本字段 -> 去空白字符串（None -> 空串）。"""
    return _text(value)


def _coerce_list(value: Any, label: str) -> List[str]:
    """字符串数组字段 -> 去重列表；非数组 400。"""
    if value is None:
        return []
    if isinstance(value, str):
        items: List[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise PortalError("E_INVALID_PAYLOAD", "%s 需为字符串数组" % label, 400)
    result: List[str] = []
    for item in items:
        text = _text(item)
        if text and text not in result:
            result.append(text)
    return result


def _coerce_dict(value: Any, label: str) -> Dict[str, Any]:
    """对象字段 -> dict；None -> {}；其它类型 400。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PortalError("E_INVALID_PAYLOAD", "%s 需为对象" % label, 400)
    return dict(value)


def _coerce_weight(value: Any) -> Optional[float]:
    """权重：数值/数字字符串 -> int 或 float；布尔/非法值 400。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise PortalError("E_INVALID_PAYLOAD", "weight 需为数值", 400)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise PortalError("E_INVALID_PAYLOAD", "weight 需为数值", 400) from None
    if number != number or number in (float("inf"), float("-inf")):
        raise PortalError("E_INVALID_PAYLOAD", "weight 需为有限数值", 400)
    return int(number) if float(number).is_integer() else round(number, 4)


def _coerce_bool(value: Any, label: str) -> bool:
    """布尔字段：bool / 0-1 / true-false 字符串，其余 400。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    text = _text(value).lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise PortalError("E_INVALID_PAYLOAD", "%s 需为布尔值" % label, 400)


# ---------- 请求体 ----------


class SlangTermIn(BaseModel):
    """POST/PUT /api/rules/slang 请求体（未提供字段在 PUT 时原样保留）。

    契约核心字段：term / meaning / category / severity / weight / conditions；
    其余可选字段（aliases/asr_variants/match/risk_dir/season_note/source/enabled/examples）
    为语料既有字段，便于后台一次编辑完整条目；未知字段也允许透传落盘。
    """

    model_config = ConfigDict(extra="allow")

    term: Optional[str] = None
    meaning: Optional[str] = None
    category: Optional[str] = None
    severity: Optional[str] = None
    weight: Optional[Any] = None
    conditions: Optional[Dict[str, Any]] = None
    aliases: Optional[List[str]] = None
    asr_variants: Optional[List[str]] = None
    match: Optional[Dict[str, Any]] = None
    risk_dir: Optional[str] = None
    season_note: Optional[str] = None
    source: Optional[str] = None
    enabled: Optional[Any] = None
    examples: Optional[Any] = None


def payload_updates(body: SlangTermIn) -> Dict[str, Any]:
    """请求体 -> 归一化后的「待落盘字段」；只包含显式提供的字段（含显式 null）。"""
    provided = set(getattr(body, "model_fields_set", None) or set())
    extras = dict(getattr(body, "model_extra", None) or {})
    if "id" in provided or "id" in extras:
        raise PortalError("E_INVALID_PAYLOAD", "id 由服务端生成/维护，不可修改", 400)
    updates: Dict[str, Any] = {}
    for key in provided:
        value = getattr(body, key, None)
        if key == "term":
            updates["term"] = value
        elif key in TEXT_FIELDS:
            updates[key] = _coerce_text(value)
        elif key in LIST_FIELDS:
            updates[key] = _coerce_list(value, key)
        elif key == "weight":
            updates["weight"] = _coerce_weight(value)
        elif key in DICT_FIELDS:
            updates[key] = _coerce_dict(value, key)
        elif key == "enabled":
            updates["enabled"] = _coerce_bool(value, "enabled")
        elif key == "examples":
            updates["examples"] = value
        else:  # 未来新增的已知字段：原样透传
            updates[key] = value
    for key, value in extras.items():
        updates[str(key)] = value
    return updates


# ---------- 语料文件读写（委托 slang_store：原子写 + 写前备份） ----------

#: 写目标路径：显式 path（单测用）> 环境变量 > 默认相对路径。
_target_path = slang_store.target_path


def build_new_entry(body: SlangTermIn, terms: List[Any]) -> Dict[str, Any]:
    """POST：由请求体构造新条目（term 必填且不重复；未提供字段用语料默认值）。"""
    updates = payload_updates(body)
    if "term" not in updates:
        raise PortalError("E_INVALID_PAYLOAD", "term 必填", 400)
    term = validate_term(updates.pop("term"))
    duplicate = find_term_index(terms, term)
    if duplicate is not None:
        raise PortalError("E_DUPLICATE_TERM", "term 已存在：%s" % term, 409)
    entry: Dict[str, Any] = {
        "id": next_term_id(terms),
        "term": term,
        "meaning": _text(updates.pop("meaning", "")),
        "aliases": updates.pop("aliases", []),
        "asr_variants": updates.pop("asr_variants", []),
        "category": updates.pop("category", ""),
        "risk_dir": updates.pop("risk_dir", ""),
        "severity": updates.pop("severity", ""),
    }
    if "weight" in updates:
        entry["weight"] = updates.pop("weight")
    entry["match"] = updates.pop("match", dict(DEFAULT_MATCH))
    entry["conditions"] = updates.pop("conditions", {})
    entry["season_note"] = updates.pop("season_note", "")
    entry["source"] = updates.pop("source", DEFAULT_SOURCE)
    if "examples" in updates:
        entry["examples"] = updates.pop("examples")
    entry["enabled"] = updates.pop("enabled", True)
    entry["updated_at"] = _today()
    entry.update(updates)  # 未知扩展字段原样落盘
    return entry


def build_updated_entry(
    entry: Dict[str, Any],
    body: SlangTermIn,
    terms: List[Any],
    index: int,
) -> Tuple[Dict[str, Any], List[str]]:
    """PUT：部分字段合并（未提供字段原样保留）；返回 (新条目, 本次改动字段名)。"""
    updates = payload_updates(body)
    updated = dict(entry)
    updated["id"] = term_entry_id(entry, index)
    if "term" in updates:
        term = validate_term(updates.pop("term"))
        duplicate = find_term_index(terms, term, skip_index=index)
        if duplicate is not None:
            raise PortalError("E_DUPLICATE_TERM", "term 已存在：%s" % term, 409)
        updated["term"] = term
    changed = sorted(updates.keys())
    for key, value in updates.items():
        updated[key] = value
    updated["updated_at"] = _today()
    return updated, changed


def _response_item(entry: Dict[str, Any], index: int) -> Dict[str, Any]:
    """写接口返回的单条（与 GET terms 项同形状）。"""
    item = normalize_term(entry, index, [])
    return item if item is not None else {}


# ---------- 写路径：PG 真相源 + JSON 导出备份 ----------


def _load_write_state(
    db: Any, path: Optional[str]
) -> Tuple[str, Dict[str, Any], List[Any], str, bool]:
    """写前读取「业务条目 + JSON 文档」，决定本次写 PG 还是回退 JSON。

    返回 (target, document, terms, mode, write_pg)：
    - mode=pg：PG 已有数据；terms 为 PG 条目（真相源），写后导出 JSON 备份；
    - mode=seed：PG 表存在但为空，先用 JSON 语料幂等初始化 PG（避免只落单条导致
      语料不完整），terms 仍用 JSON 条目以保留扩展字段；
    - mode=json：PG 表不存在（尚未执行 schema.sql），保持旧 JSON 文件 CRUD；
    - write_pg：本次写操作是否落 PG。

    坏 JSON 保护不变：JSON 文档无法解析时抛 500 E_CORPUS_INVALID，绝不覆盖坏文件。
    """
    target = _target_path(path)
    document = read_document(target)
    json_terms = document["terms"]
    pg_terms, status = slang_store.read_terms_state(db)
    if status == "unavailable":
        raise PortalError("E_DB_UNAVAILABLE", "数据库暂不可用，请稍后重试", 503)
    if status == "ok" and pg_terms:
        return target, document, list(pg_terms), "pg", True
    if status == "ok" and json_terms:
        # 延迟到校验通过、真正要写时才初始化（404/409 等失败路径不产生副作用）。
        return target, document, json_terms, "seed", True
    return target, document, json_terms, "json", status == "ok"


def _seed_pg_if_needed(
    db: Any, terms: List[Any], mode: str, write_pg: bool
) -> None:
    """mode=seed（表存在但为空）：写前用 JSON 语料幂等初始化 PG。"""
    if write_pg and mode == "seed":
        slang_store.upsert_terms(db, terms, ignore_conflicts=True)


def _export_document(
    document: Dict[str, Any], items: List[Any], mode: str
) -> Dict[str, Any]:
    """构造 JSON 导出文档：mode=pg 时以 PG 条目为准，合并旧条目的扩展字段。"""
    if mode != "pg":
        exported = dict(document)
        exported["terms"] = items
        return exported
    legacy: Dict[str, Dict[str, Any]] = {}
    for index, entry in enumerate(document.get("terms") or []):
        if isinstance(entry, dict):
            legacy[term_entry_id(entry, index)] = entry
    exported_terms: List[Dict[str, Any]] = []
    today = _today()
    for index, item in enumerate(items):
        merged = dict(legacy.get(term_entry_id(item, index), {}))
        merged.update(item)
        merged.setdefault("updated_at", today)
        exported_terms.append(merged)
    exported = {key: value for key, value in document.items() if key != "terms"}
    exported["terms"] = exported_terms
    return exported


def _write_pg_or_raise(writer: Any, entry: Dict[str, Any]) -> None:
    """执行 PG 写；唯一冲突翻译成 409 契约错误，其它异常原样抛出。"""
    try:
        writer(entry)
    except Exception as exc:  # noqa: BLE001 - 只翻译唯一冲突，其余保留原始错误
        error = slang_store.duplicate_error(exc, entry.get("term"))
        if error is not None:
            raise error from exc
        raise


def create_term(
    db: Any, body: SlangTermIn, user: Any, path: Optional[str] = None
) -> Dict[str, Any]:
    """新增黑话 term：写 PG（表未迁移时写 JSON）+ 原子导出 .bak + audit_log。"""
    with _WRITE_LOCK:
        target, document, terms, mode, write_pg = _load_write_state(db, path)
        entry = build_new_entry(body, terms)
        if write_pg:
            _seed_pg_if_needed(db, terms, mode, write_pg)
            _write_pg_or_raise(lambda value: slang_store.create_term(db, value), entry)
        final_terms = list(terms)
        final_terms.append(entry)
        target = write_document(
            _export_document(document, final_terms, mode), target
        )
    common.audit(
        db,
        _actor(user),
        "rules.slang.create",
        str(entry.get("id")),
        {"term": entry.get("term"), "meaning": entry.get("meaning")},
    )
    return {
        "ok": True,
        "item": _response_item(entry, len(final_terms) - 1),
        "path": target,
        "updated_at": file_updated_at(target),
    }


def update_term(
    db: Any, term_id: str, body: SlangTermIn, user: Any, path: Optional[str] = None
) -> Dict[str, Any]:
    """编辑黑话 term（部分字段）；不存在 404；改名重复 409；写 PG + JSON 备份。"""
    with _WRITE_LOCK:
        target, document, terms, mode, write_pg = _load_write_state(db, path)
        index = find_entry_index(terms, term_id)
        if index is None:
            raise PortalError("E_NOT_FOUND", "黑话 term 不存在：%s" % term_id, 404)
        updated, changed = build_updated_entry(terms[index], body, terms, index)
        terms[index] = updated
        if write_pg:
            _seed_pg_if_needed(db, terms, mode, write_pg)
            _write_pg_or_raise(lambda value: slang_store.update_term(db, value), updated)
        target = write_document(_export_document(document, terms, mode), target)
    common.audit(
        db,
        _actor(user),
        "rules.slang.update",
        term_entry_id(updated, index),
        {"term": updated.get("term"), "fields": changed},
    )
    return {
        "ok": True,
        "item": _response_item(updated, index),
        "path": target,
        "updated_at": file_updated_at(target),
    }


def delete_term(
    db: Any, term_id: str, user: Any, path: Optional[str] = None
) -> Dict[str, Any]:
    """删除黑话 term；不存在 404；写 PG + JSON 备份。"""
    with _WRITE_LOCK:
        target, document, terms, mode, write_pg = _load_write_state(db, path)
        index = find_entry_index(terms, term_id)
        if index is None:
            raise PortalError("E_NOT_FOUND", "黑话 term 不存在：%s" % term_id, 404)
        removed = terms.pop(index)
        if write_pg:
            _seed_pg_if_needed(db, terms, mode, write_pg)
            slang_store.delete_term(db, term_entry_id(removed, index))
        target = write_document(_export_document(document, terms, mode), target)
    common.audit(
        db,
        _actor(user),
        "rules.slang.delete",
        term_entry_id(removed, index),
        {"term": removed.get("term") if isinstance(removed, dict) else ""},
    )
    return {
        "ok": True,
        "id": _text(term_id),
        "deleted": True,
        "path": target,
        "updated_at": file_updated_at(target),
    }


# ---------- 路由（写操作仅 root） ----------


@router.post("/slang")
def create_slang_term(
    body: SlangTermIn,
    request: Request,
    user: Dict[str, Any] = RequireRoot,
) -> dict:
    """新增黑话 term（仅 root）。"""
    return create_term(common.get_db(request), body, user)


@router.put("/slang/{term_id}")
def update_slang_term(
    term_id: str,
    body: SlangTermIn,
    request: Request,
    user: Dict[str, Any] = RequireRoot,
) -> dict:
    """编辑黑话 term（仅 root；部分字段）。"""
    return update_term(common.get_db(request), term_id, body, user)


@router.delete("/slang/{term_id}")
def delete_slang_term(
    term_id: str,
    request: Request,
    user: Dict[str, Any] = RequireRoot,
) -> dict:
    """删除黑话 term（仅 root）。"""
    return delete_term(common.get_db(request), term_id, user)
