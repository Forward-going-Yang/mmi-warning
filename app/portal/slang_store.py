"""黑话语料 PostgreSQL 单一真相源（slang_terms）+ 旧 JSON 语料兼容。

职责边界
--------
- PG：public.slang_terms 是后台 CRUD / 边缘注释的唯一真相源；
- JSON：config/slang_terms.json 仅作导出备份 / 历史兼容（pipeline 仍可按 mtime 热加载），
  GET 在 PG 表不存在或为空时回退读取该 JSON；
- 本模块只做「行 <-> 条目」归一、SQL 参数化读写、语料文件原子写，不含 FastAPI 路由。

表结构（由 app/portal/sql/schema.sql 维护，本模块不建表）::

    slang_terms(slang_id TEXT PK, term TEXT, meaning TEXT, aliases JSONB,
                category TEXT, severity TEXT, weight DOUBLE PRECISION,
                conditions JSONB, season_note TEXT, source TEXT, enabled BOOLEAN,
                created_at BIGINT, updated_at BIGINT)

约定
----
- id 形如 slang-0001（next_term_id 取既有最大序号 + 1）；
- lower(term) 唯一（DB 侧部分唯一索引 uq_slang_terms_term_lower，仅 enabled 行）；
- 时间字段统一 BIGINT 毫秒时间戳（与 schema 其它表一致）；
- JSONB 参数用 %s::jsonb + json.dumps 传入，便于离线单测校验参数；
- 所有读写都容错：表不存在 / DB 暂不可用时 read_terms_state 返回状态由上层决定回退。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # 离线脚本/单测环境可能只装了 psycopg 子集
    import psycopg
except ImportError:  # pragma: no cover - requirements 已固定 psycopg[binary]
    psycopg = None  # type: ignore[assignment]

from .errors import PortalError

logger = logging.getLogger(__name__)

# ---------- 常量 ----------

#: 语料路径覆盖环境变量（部署时 portal cwd=/home/wscf/wscf）。
SLANG_PATH_ENV = "WSCF_SLANG_PATH"
#: 默认语料相对路径（相对 portal 进程 cwd；也是 JSON 导出备份路径）。
DEFAULT_SLANG_RELATIVE = os.path.join("config", "slang_terms.json")
#: 写前备份后缀：config/slang_terms.json -> config/slang_terms.json.bak。
BACKUP_SUFFIX = ".bak"
#: 语料不可解析时的错误码（拒绝写入，避免把坏文件覆盖成空语料）。
CORPUS_INVALID_CODE = "E_CORPUS_INVALID"
#: 业务 id 前缀 / 宽度。
TERM_ID_PREFIX = "slang-"
TERM_ID_WIDTH = 4
#: 新条目 source 缺省值（与 rules API 保持一致）。
DEFAULT_SOURCE = "后台录入"

#: PG 表列（显式列出，避免 SELECT * 受未来加列影响）。
COLUMNS: Tuple[str, ...] = (
    "slang_id",
    "term",
    "meaning",
    "aliases",
    "category",
    "severity",
    "weight",
    "conditions",
    "season_note",
    "source",
    "enabled",
    "created_at",
    "updated_at",
)

SELECT_TERMS = "SELECT " + ", ".join(COLUMNS) + " FROM slang_terms ORDER BY slang_id"
INSERT_TERM = (
    "INSERT INTO slang_terms ("
    + ", ".join(COLUMNS)
    + ") VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)"
)
UPSERT_TERM = INSERT_TERM + (
    " ON CONFLICT (slang_id) DO UPDATE SET"
    " term = EXCLUDED.term,"
    " meaning = EXCLUDED.meaning,"
    " aliases = EXCLUDED.aliases,"
    " category = EXCLUDED.category,"
    " severity = EXCLUDED.severity,"
    " weight = EXCLUDED.weight,"
    " conditions = EXCLUDED.conditions,"
    " season_note = EXCLUDED.season_note,"
    " source = EXCLUDED.source,"
    " enabled = EXCLUDED.enabled,"
    " updated_at = EXCLUDED.updated_at"
)
DELETE_TERM = "DELETE FROM slang_terms WHERE slang_id = %s"
LATEST_UPDATED = "SELECT MAX(updated_at) AS latest FROM slang_terms"

#: 迁移/导出时参与「是否变化」比较的字段（created/updated_at 不算业务变更）。
MANAGED_FIELDS: Tuple[str, ...] = (
    "term",
    "meaning",
    "aliases",
    "category",
    "severity",
    "weight",
    "conditions",
    "season_note",
    "source",
    "enabled",
)


# ---------- 小工具：文本 / JSON / 时间 ----------


def _text(value: Any) -> str:
    """任意值 -> 去首尾空白的字符串（None -> 空串）。"""
    if value is None:
        return ""
    return str(value).strip()


def _opt_text(value: Any) -> Optional[str]:
    """可空文本：None -> None，其余去空白（空串保留为空串）。"""
    if value is None:
        return None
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
    """宽松布尔归一：bool / 0-1 / true-false / 是-否 / 启用-停用。"""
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


def _as_weight(value: Any) -> Optional[Any]:
    """权重 -> int（整数值时）或 float；布尔/非法/NaN/Inf -> None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() else round(number, 4)


def _json_list(value: Any) -> List[str]:
    """JSONB/字符串 -> 字符串列表（防御性解析）。

    - JSONB 通常已是 list；字符串形式兼容 '["a","b"]' 与历史单值 'a'；
    - 其它类型返回 []。
    """
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return []
        if text.startswith("[") or text.startswith("{"):
            try:
                data = json.loads(text)
            except (TypeError, ValueError):
                return [text]
        else:
            return [text]
    if not isinstance(data, (list, tuple)):
        return []
    return _text_list(list(data))


def _json_dict(value: Any) -> Dict[str, Any]:
    """JSONB/字符串 -> dict（防御性解析）。"""
    data = value
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return {}
    return dict(data) if isinstance(data, dict) else {}


def term_key(value: Any) -> str:
    """term 去重键：去空白 + casefold（与 lower(term) 唯一索引同语义）。"""
    return _text(value).casefold()


def now_ms() -> int:
    """当前 Unix 毫秒时间戳。"""
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def parse_timestamp_ms(value: Any) -> Optional[int]:
    """时间 -> 毫秒时间戳：数字/数字字符串/YYYY-MM-DD/ISO 字符串；无法识别返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = _text(value)
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        pass
    candidate = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return int(parsed.timestamp() * 1000)


def iso_from_ms(value: Any) -> Optional[str]:
    """毫秒时间戳 -> 本地时区 ISO 字符串（带偏移）；非法值返回 None。"""
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(stamp / 1000.0, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


def today_str() -> str:
    """条目 updated_at 用本地日期（与历史语料 2026-12-06 同口径）。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


# ---------- 条目归一 ----------


def entry_id(entry: Any, index: int) -> str:
    """条目 id：优先语料里的 id，缺失时按序号生成（slang-0001 起）。"""
    if isinstance(entry, dict):
        value = _text(entry.get("id"))
        if value:
            return value
    return "%s%0*d" % (TERM_ID_PREFIX, TERM_ID_WIDTH, index + 1)


def next_term_id(terms: Iterable[Any]) -> str:
    """生成下一个条目 id：取既有 slang-<数字> 最大序号 + 1。"""
    max_seq = 0
    for index, entry in enumerate(list(terms or [])):
        current = entry_id(entry, index)
        if not current.startswith(TERM_ID_PREFIX):
            continue
        suffix = current[len(TERM_ID_PREFIX):]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return "%s%0*d" % (TERM_ID_PREFIX, TERM_ID_WIDTH, max_seq + 1)


def row_to_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """PG 行 -> API/JSON 条目形状（字段口径与 rules.normalize_term 一致）。"""
    payload = row or {}
    return {
        "id": _text(payload.get("slang_id")),
        "term": _text(payload.get("term")),
        "meaning": _text(payload.get("meaning")),
        "aliases": _json_list(payload.get("aliases")),
        "category": _text(payload.get("category")),
        "severity": _text(payload.get("severity")),
        "weight": _as_weight(payload.get("weight")),
        "conditions": _json_dict(payload.get("conditions")),
        "season_note": _text(payload.get("season_note")),
        "source": _text(payload.get("source")),
        "enabled": _as_bool(payload.get("enabled"), default=True),
    }


def normalize_entry(
    raw: Any, index: int, warnings: Optional[List[str]] = None
) -> Optional[Dict[str, Any]]:
    """JSON 语料单条归一（迁移/旧语料兼容）；缺 term / 非对象返回 None 并告警。"""
    sink = warnings if warnings is not None else []
    if not isinstance(raw, dict):
        sink.append("terms[%d] 不是对象，已忽略" % index)
        return None
    term = _text(raw.get("term"))
    if not term:
        sink.append("terms[%d] 缺少 term，已忽略" % index)
        return None
    item = row_to_item(
        {
            "slang_id": entry_id(raw, index),
            "term": term,
            "meaning": raw.get("meaning"),
            "aliases": raw.get("aliases"),
            "category": raw.get("category"),
            "severity": raw.get("severity"),
            "weight": raw.get("weight"),
            "conditions": raw.get("conditions"),
            "season_note": raw.get("season_note"),
            "source": raw.get("source"),
            "enabled": raw.get("enabled", True),
        }
    )
    if "meaning" in raw:
        item["meaning"] = _text(raw.get("meaning"))
    return item


def comparable(item: Dict[str, Any]) -> Dict[str, Any]:
    """只取业务字段，用于迁移幂等比较（忽略 created_at/updated_at/未知扩展字段）。"""
    return {key: item.get(key) for key in MANAGED_FIELDS}


# ---------- PG 读写 ----------


def _constraint_name(exc: BaseException) -> str:
    diag = getattr(exc, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def _is_unique_violation(exc: BaseException) -> bool:
    if psycopg is not None and isinstance(exc, psycopg.errors.UniqueViolation):
        return True
    return exc.__class__.__name__ == "UniqueViolation"


def duplicate_error(exc: BaseException, term: Any = None) -> Optional[PortalError]:
    """唯一冲突 -> 契约错误；非唯一冲突返回 None（由调用方原样抛出）。"""
    if not _is_unique_violation(exc):
        return None
    name = _constraint_name(exc)
    if name in ("uq_slang_terms_term_lower", ""):
        text = _text(term)
        message = ("term 已存在：%s" % text) if text else "term 已存在"
        return PortalError("E_DUPLICATE_TERM", message, 409)
    return PortalError("E_DUPLICATE", "条目 id/唯一字段冲突，请重试", 409)


def _is_missing_relation(exc: BaseException) -> bool:
    if psycopg is not None and isinstance(
        exc, (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)
    ):
        return True
    return exc.__class__.__name__ in ("UndefinedTable", "UndefinedColumn")


def _is_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, PortalError):
        return exc.code == "E_DB_UNAVAILABLE"
    if psycopg is not None and isinstance(exc, psycopg.OperationalError):
        return True
    return exc.__class__.__name__ in (
        "OperationalError",
        "InterfaceError",
        "PoolTimeout",
        "PoolClosed",
    )


def read_terms_state(db: Any) -> Tuple[List[Dict[str, Any]], str]:
    """读 PG slang_terms；返回 (terms, status)。

    status：
    - ok：表存在且查询成功（terms 可能为空列表）；
    - missing：表/列不存在（尚未执行 schema.sql）；
    - unavailable：PostgreSQL 暂不可用（连接池 503 等）。
    """
    try:
        rows = db.fetch_all(SELECT_TERMS) or []
    except Exception as exc:  # noqa: BLE001 - 读语料是旁路能力，必须容错
        if _is_missing_relation(exc):
            logger.debug("slang_terms 表不存在，按未迁移处理: %s", exc)
            return [], "missing"
        if _is_unavailable(exc):
            logger.warning("PostgreSQL 暂不可用，无法读取 slang_terms: %s", exc)
            return [], "unavailable"
        logger.warning("读取 slang_terms 失败，按未迁移处理: %s", exc)
        return [], "missing"
    items: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = row_to_item(row)
        if item["term"]:
            items.append(item)
    return items, "ok"


def read_terms(db: Any) -> Tuple[List[Dict[str, Any]], bool]:
    """兼容旧接口：返回 (terms, PG 是否可用)。"""
    items, status = read_terms_state(db)
    return items, status == "ok"


def load_terms(db: Any) -> List[Dict[str, Any]]:
    """读 PG 全部黑话条目（按 slang_id 排序）；表不存在/不可用时返回 []。"""
    return read_terms(db)[0]


def latest_updated_at(db: Any) -> Optional[int]:
    """PG 中最新 updated_at（毫秒）；空表/不可用返回 None。"""
    try:
        row = db.fetch_one(LATEST_UPDATED) or {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取 slang_terms.updated_at 失败: %s", exc)
        return None
    return parse_timestamp_ms((row or {}).get("latest"))


def entry_params(
    entry: Dict[str, Any],
    *,
    created_at: Optional[int] = None,
    updated_at: Optional[int] = None,
) -> Tuple[Any, ...]:
    """条目 -> INSERT/UPSERT 参数（顺序与 COLUMNS 一致）。"""
    payload = entry or {}
    slang_id = _text(payload.get("id")) or _text(payload.get("slang_id"))
    term = _text(payload.get("term"))
    meaning = _text(payload.get("meaning"))
    aliases = _json_list(payload.get("aliases"))
    category = _opt_text(payload.get("category"))
    severity = _opt_text(payload.get("severity"))
    weight = _as_weight(payload.get("weight"))
    conditions = _json_dict(payload.get("conditions"))
    season_note = _opt_text(payload.get("season_note"))
    source = _opt_text(payload.get("source"))
    enabled = _as_bool(payload.get("enabled"), default=True)
    created = (
        created_at
        if created_at is not None
        else (parse_timestamp_ms(payload.get("created_at")) or now_ms())
    )
    updated = (
        updated_at
        if updated_at is not None
        else (parse_timestamp_ms(payload.get("updated_at")) or now_ms())
    )
    return (
        slang_id,
        term,
        meaning,
        json.dumps(aliases, ensure_ascii=False),
        category,
        severity,
        None if weight is None else float(weight),
        json.dumps(conditions, ensure_ascii=False),
        season_note,
        source,
        enabled,
        int(created),
        int(updated),
    )


def write_term(db: Any, entry: Dict[str, Any], *, upsert: bool = False) -> int:
    """写单条到 PG；upsert=False 为 INSERT（id 冲突报错），True 为幂等 UPSERT。"""
    sql = UPSERT_TERM if upsert else INSERT_TERM
    return int(db.execute(sql, entry_params(entry)) or 0)


def create_term(db: Any, entry: Dict[str, Any]) -> int:
    """新增黑话条目（纯 INSERT；lower(term)/id 冲突由调用方映射 409）。"""
    return write_term(db, entry, upsert=False)


def update_term(db: Any, entry: Dict[str, Any]) -> int:
    """更新黑话条目（UPSERT，保证 JSON 时代已有但 PG 缺行的条目也能落库）。"""
    return write_term(db, entry, upsert=True)


def upsert_terms(
    db: Any, entries: Sequence[Dict[str, Any]], *, ignore_conflicts: bool = False
) -> Dict[str, int]:
    """批量幂等 UPSERT（迁移/空表初始化用），返回 written/skipped 计数。

    旧 JSON 条目可能没有 id（历史语料）：这里按序号补 slang-0001 形式，保证 PG 主键完整。
    """
    stats = {"written": 0, "skipped": 0}
    for index, entry in enumerate(entries):
        payload = dict(entry or {})
        if not _text(payload.get("id")):
            payload["id"] = entry_id(payload, index)
        try:
            write_term(db, payload, upsert=True)
            stats["written"] += 1
        except Exception as exc:  # noqa: BLE001
            if ignore_conflicts and duplicate_error(exc, payload.get("term")):
                stats["skipped"] += 1
                logger.warning(
                    "upsert slang 条目跳过（唯一冲突）: %s", payload.get("term")
                )
                continue
            raise
    return stats


def delete_term(db: Any, term_id: Any) -> int:
    """按 slang_id 删除条目；返回受影响行数（不存在为 0）。"""
    return int(db.execute(DELETE_TERM, (_text(term_id),)) or 0)


# ---------- JSON 语料文件（导出备份 / 旧版兼容） ----------


def resolve_slang_path() -> str:
    """语料路径：WSCF_SLANG_PATH（去空白）> 相对 cwd 的 config/slang_terms.json。"""
    raw = str(os.environ.get(SLANG_PATH_ENV) or "").strip()
    return os.path.abspath(os.path.expanduser(raw or DEFAULT_SLANG_RELATIVE))


def target_path(path: Optional[str] = None) -> str:
    """写目标路径：显式 path（单测用）> 环境变量 > 默认相对路径。"""
    if path is None:
        return resolve_slang_path()
    return os.path.abspath(os.path.expanduser(str(path)))


def file_updated_at(path: str) -> Optional[str]:
    """文件 mtime -> 本地时区 ISO 字符串（带偏移）；文件不可 stat 时返回 None。"""
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


def read_document(path: Optional[str] = None, *, strict: bool = True) -> Dict[str, Any]:
    """读取可写语料文档：保留未知顶层字段，返回 {"terms": [...], ...}。

    - 文件不存在：返回 {"terms": []}（首次新增时创建）；
    - 顶层是数组：包成 {"terms": [...]}；
    - strict=True（默认，写路径）：坏 JSON / terms 非数组 -> 抛 500 E_CORPUS_INVALID，
      绝不覆盖坏文件；
    - strict=False（只读旁路）：坏 JSON / terms 非数组 -> 返回 {"terms": []}。
    """
    target = target_path(path)
    empty: Dict[str, Any] = {"terms": []}
    if not os.path.isfile(target):
        return empty
    try:
        with open(target, "r", encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        if strict:
            raise PortalError(
                CORPUS_INVALID_CODE,
                "语料文件无法解析，已拒绝写入（请先人工修复）：%s" % exc,
                500,
            ) from exc
        logger.warning("语料文件无法解析，按空语料处理: %s", exc)
        return empty
    if isinstance(raw, list):
        return {"terms": list(raw)}
    if not isinstance(raw, dict):
        if strict:
            raise PortalError(
                CORPUS_INVALID_CODE, "语料顶层既不是对象也不是数组，已拒绝写入", 500
            )
        return empty
    terms = raw.get("terms")
    if terms is None:
        raw["terms"] = []
    elif not isinstance(terms, list):
        if strict:
            raise PortalError(
                CORPUS_INVALID_CODE, "语料 terms 不是数组，已拒绝写入", 500
            )
        raw["terms"] = []
    return raw


def load_document(path: Optional[str] = None) -> Dict[str, Any]:
    """容错版 read_document（只读旁路；等价 strict=False）。"""
    return read_document(path, strict=False)


def load_corpus(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """兼容旧 JSON 语料：读取并归一化 terms 列表（顶层数组或 {"terms": [...]}）。

    与 load_terms(db) 相对：本函数用于 PG 尚未迁移时的回退读取 / 迁移脚本；
    任何读取/解析错误都降级为 []，不抛异常。
    """
    document = load_document(path)
    raw_terms = document.get("terms")
    if not isinstance(raw_terms, list):
        raw_terms = []
    warnings: List[str] = []
    items: List[Dict[str, Any]] = []
    for index, raw in enumerate(raw_terms):
        item = normalize_entry(raw, index, warnings)
        if item is not None:
            items.append(item)
    return items


def write_document(document: Dict[str, Any], path: Optional[str] = None) -> str:
    """原子写语料：写前备份 .bak -> 同目录 tmp + fsync + os.replace；返回目标路径。"""
    target = target_path(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    mode = 0o644
    if os.path.isfile(target):
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except OSError:
            mode = 0o644
        try:
            shutil.copyfile(target, target + BACKUP_SUFFIX)
        except OSError as exc:
            raise PortalError("E_INTERNAL", "备份语料文件失败：%s" % exc, 500) from exc
    payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".slang_terms.", suffix=".tmp", dir=directory
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise PortalError("E_INTERNAL", "写入语料文件失败：%s" % exc, 500) from exc
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return target


def mask_dsn(dsn: str) -> str:
    """日志用：隐藏 DSN 中的口令。"""
    text = str(dsn or "")
    if "://" not in text or "@" not in text:
        return text
    scheme, rest = text.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    if ":" not in creds:
        return text
    user = creds.split(":", 1)[0]
    return scheme + "://" + user + ":***@" + host
