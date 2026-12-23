"""增量同步 worker：中心 SQLite（默认）或 PostgreSQL core schema -> PostgreSQL public。

用法：
    python -m app.portal.ingest [--once] [--interval 0.5] [--slang-interval 60.0]
                               [--source sqlite|postgres] [--core-dsn DSN]

数据源（环境变量，CLI 参数可覆盖）：
- WSCF_INGEST_SOURCE=sqlite（默认）| postgres，决定增量数据从哪读；
- WSCF_PORTAL_CORE_DSN：source=postgres 时必填，pipeline 主库（core schema）DSN，例如
  postgresql://wscf:***@127.0.0.1:5432/wscf_portal。连接后 search_path=public,core，
  SQL 显式写 core.transcripts / core.clues / core.rules；游标仍写 public.ingest_state。

行为（两种数据源一致）：
- 数据源只读访问；SQLite 文件不存在 / PG 不可用时每 10 秒重试，不影响 Portal API 服务。
- 首次运行回填最近 200 条 transcripts 与最近 100 条 clues，之后增量同步；游标在 PG ingest_state：
  * SQLite：transcripts 用 id、clues 用 rowid，游标键 transcript_id / clue_rowid（默认行为不变）；
  * PostgreSQL core：transcripts 用自增 id（游标键 transcript_id_pg）；clues 主键 clue_id、
    无自增列，用 created_at（毫秒）作游标（键 clue_created_at_pg），并以
    (created_at, clue_id) 键集翻页；每轮从游标时间戳重读同一毫秒的边界行并按 clue_id 去重，
    保证同一毫秒内后写入的线索不漏、不重复。
- transcripts -> message(source='transcript')：只有「声学偏离」转写（emotion_label 为
  亢奋/低落且 emotion_score>0）才挂 level=3（category=emotion/声学偏离）；正常转写
  level=NULL（前端白色正文、无级别徽标）。旧英文情绪标签按无偏离处理。
  边缘直写（source='edge'，source_id=event_id）的消息优先：投影前按 (node_id, ts)
  再按 (node_id, ts, text) 查重，命中则跳过，不覆盖边缘写入的 acoustic_tags/slang。
- WSCF_INGEST_TRANSCRIPTS=false（默认 true）可停用 transcripts 投影；线索投影
  （verdict + 给消息挂 clue_id，含 source='edge' 的消息）保持。
- clues -> verdict upsert，并给同 node、时间差不超过 120s 且尚未挂线索的最近一条
  transcript message 补 level/category/clue_id；L1/L2 以线索为准。匹配不到时插入
  合成消息(source='clue')。
- 首次循环会把旧版「转写一律 L3」的历史消息一次性归一为 level=NULL（偏离转写除外）。
- 每 60 秒把数据源 rules(kind='slang', active=1) 的 content.entries 同步到 PG slang 表
  （sqlite 读中心 SQLite rules，postgres 读 core.rules；匹配与落库逻辑不变）。
- 每次循环按 node 最近活动更新 device.status / last_seen_at（>10 分钟无活动置 offline）。
- 所有 SQL 参数化；异常只记日志，不中断循环。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import PortalConfig, get_config
from .db import PortalDB, mask_dsn
from .errors import PortalError

logger = logging.getLogger("app.portal.ingest")

SLANG_MAX = 3
ACTIVITY_WINDOW_MS = 10 * 60 * 1000
MATCH_WINDOW_MS = 120 * 1000
TRANSCRIPT_BACKFILL = 200
CLUE_BACKFILL = 100
BATCH_SIZE = 500
DEFAULT_LEVEL = 3
DEFAULT_CATEGORY = "context"
DEFAULT_CATEGORY_ZH = "语境留档"
# 个人基线偏离：只有「亢奋/低落」且偏离分 > 0 的转写才算声学偏离 → L3。
# 正常转写不挂级别（level=NULL），旧 emotion2vec 英文标签同样按无偏离处理。
DEVIATION_LABELS: Tuple[str, ...] = ("亢奋", "低落")
DEVIATION_LEVEL = 3
DEVIATION_CATEGORY = "emotion"
DEVIATION_CATEGORY_ZH = "声学偏离"
# 一次性历史数据归一的 ingest_state 游标键（旧版把每条转写都写成 L3）。
MESSAGE_LEVEL_MIGRATION_KEY = "message_level_null_v1"

RISK_CATEGORY: Dict[str, Tuple[str, str]] = {
    "suicide": ("suicide", "自杀风险"),
    "assault": ("assault", "暴力冲突"),
    "self_harm": ("self_harm", "自伤风险"),
    "none": ("context", "语境留档"),
}

# ---------- 数据源选择（默认 sqlite，保持既有部署行为不变） ----------

INGEST_SOURCE_SQLITE = "sqlite"
INGEST_SOURCE_POSTGRES = "postgres"
VALID_INGEST_SOURCES: Tuple[str, ...] = (INGEST_SOURCE_SQLITE, INGEST_SOURCE_POSTGRES)
ENV_INGEST_SOURCE = "WSCF_INGEST_SOURCE"
ENV_PORTAL_CORE_DSN = "WSCF_PORTAL_CORE_DSN"
# transcript -> message 投影开关（默认 true=保持旧行为）。设为 false 时只停用转写投影，
# 线索投影（verdict + 给消息挂 clue_id）不受影响；用于边缘直写消息（source='edge'）的部署。
ENV_INGEST_TRANSCRIPTS = "WSCF_INGEST_TRANSCRIPTS"
_TRANSCRIPTS_TRUE = ("1", "true", "yes", "on")
# 边缘直写 message 与中心 transcript 投影的匹配窗口（毫秒）。
# 同一 event 的 ts 理论上完全一致；留几秒窗口兜底时延/时钟对齐差异。
EDGE_MESSAGE_MATCH_MS = 5000

# 游标键按数据源分开：core.clues 用 created_at 毫秒，绝不能沿用 SQLite 的 rowid 键。
CURSOR_TRANSCRIPT_SQLITE = "transcript_id"
CURSOR_CLUE_SQLITE = "clue_rowid"
CURSOR_TRANSCRIPT_POSTGRES = "transcript_id_pg"
CURSOR_CLUE_POSTGRES = "clue_created_at_pg"


class IngestSourceUnavailable(RuntimeError):
    """增量数据源暂时不可用（按 10 秒节奏重试）。"""


class SqliteUnavailable(IngestSourceUnavailable):
    """SQLite 不存在或暂时无法读取（按 10 秒节奏重试）。"""


class CoreSourceUnavailable(IngestSourceUnavailable):
    """PostgreSQL core 数据源不存在或暂时无法连接（按 10 秒节奏重试）。"""


@dataclass(frozen=True)
class IngestSettings:
    """ingest 数据源配置（source + 仅 postgres 需要的 core DSN + 投影开关）。"""

    source: str = INGEST_SOURCE_SQLITE
    core_dsn: str = ""
    # transcript -> message 投影开关（WSCF_INGEST_TRANSCRIPTS，默认 true）。
    transcripts: bool = True

    @property
    def is_postgres(self) -> bool:
        return self.source == INGEST_SOURCE_POSTGRES


def ingest_transcripts_enabled(
    env: Optional[Dict[str, str]] = None,
) -> bool:
    """WSCF_INGEST_TRANSCRIPTS -> 是否投影 transcripts（默认 true）。

    未配置/空值按 true（兼容旧部署）；显式 false/0/no/off 关闭转写投影，
    线索投影（_sync_clues）保持。
    """
    environment: Dict[str, str] = os.environ if env is None else env
    raw = str(environment.get(ENV_INGEST_TRANSCRIPTS) or "").strip().lower()
    if not raw:
        return True
    return raw in _TRANSCRIPTS_TRUE


def parse_ingest_source(raw: Any) -> str:
    """WSCF_INGEST_SOURCE -> 规范化数据源；未配置按 sqlite（兼容旧部署）。"""
    value = str(raw or "").strip().lower()
    if not value:
        return INGEST_SOURCE_SQLITE
    if value not in VALID_INGEST_SOURCES:
        raise ValueError(
            "%s=%r 不合法，只支持 %s"
            % (ENV_INGEST_SOURCE, raw, "/".join(VALID_INGEST_SOURCES))
        )
    return value


def resolve_ingest_settings(
    env: Optional[Dict[str, str]] = None,
    *,
    source: Optional[str] = None,
    core_dsn: Optional[str] = None,
) -> IngestSettings:
    """解析数据源配置；CLI 传入的 source/core_dsn 优先于环境变量。

    source=postgres 时 WSCF_PORTAL_CORE_DSN 必填，缺失抛 ValueError（启动时快速失败）。
    """
    environment: Dict[str, str] = os.environ if env is None else env
    chosen = parse_ingest_source(
        source if source is not None else environment.get(ENV_INGEST_SOURCE)
    )
    raw_dsn = core_dsn if core_dsn is not None else environment.get(ENV_PORTAL_CORE_DSN)
    resolved_dsn = str(raw_dsn or "").strip()
    if chosen == INGEST_SOURCE_POSTGRES and not resolved_dsn:
        raise ValueError(
            "%s=%s 时必须配置 %s（pipeline 主库 DSN）"
            % (ENV_INGEST_SOURCE, INGEST_SOURCE_POSTGRES, ENV_PORTAL_CORE_DSN)
        )
    return IngestSettings(
        source=chosen,
        core_dsn=resolved_dsn,
        transcripts=ingest_transcripts_enabled(environment),
    )


# ---------- 数据源 SQL（sqlite 用 ? 占位，postgres 用 %s） ----------

TRANSCRIPT_SQL = (
    "SELECT id, node_id, ts, text, emotion_label, emotion_score, emotion_detail "
    "FROM transcripts"
)
TRANSCRIPT_SQL_POSTGRES = (
    "SELECT id, node_id, ts, text, emotion_label, emotion_score, emotion_detail "
    "FROM core.transcripts"
)
CLUE_SQL = (
    "SELECT rowid AS _rowid, clue_id, ts, node_id, risk_dir, level, status, "
    "chair_summary, suggested_action FROM clues"
)
# core.clues 主键 clue_id、无自增列：created_at 是插入毫秒时间戳，用作增量游标；
# clue_id 只用于同一毫秒内的键集翻页与去重。
CLUE_SQL_POSTGRES = (
    "SELECT created_at AS _created_at, clue_id, ts, node_id, risk_dir, level, status, "
    "chair_summary, suggested_action FROM core.clues"
)
SLANG_SQL = (
    "SELECT content FROM rules WHERE kind = 'slang' AND active = 1 "
    "ORDER BY published_at DESC"
)
SLANG_SQL_POSTGRES = (
    "SELECT content FROM core.rules WHERE kind = 'slang' AND active = 1 "
    "ORDER BY published_at DESC"
)

TRANSCRIPT_SQL_BY_SOURCE: Dict[str, str] = {
    INGEST_SOURCE_SQLITE: TRANSCRIPT_SQL,
    INGEST_SOURCE_POSTGRES: TRANSCRIPT_SQL_POSTGRES,
}
CLUE_SQL_BY_SOURCE: Dict[str, str] = {
    INGEST_SOURCE_SQLITE: CLUE_SQL,
    INGEST_SOURCE_POSTGRES: CLUE_SQL_POSTGRES,
}


def param_placeholder(source: str) -> str:
    """psycopg 用 %s，sqlite3 用 ?。"""
    return "%s" if source == INGEST_SOURCE_POSTGRES else "?"


def transcript_sql(source: str) -> str:
    return TRANSCRIPT_SQL_BY_SOURCE[parse_ingest_source(source)]


def clue_sql(source: str) -> str:
    return CLUE_SQL_BY_SOURCE[parse_ingest_source(source)]


def slang_sql(source: str) -> str:
    return SLANG_SQL_POSTGRES if source == INGEST_SOURCE_POSTGRES else SLANG_SQL


def transcript_cursor_key(source: str) -> str:
    return (
        CURSOR_TRANSCRIPT_POSTGRES
        if source == INGEST_SOURCE_POSTGRES
        else CURSOR_TRANSCRIPT_SQLITE
    )


def clue_cursor_key(source: str) -> str:
    return (
        CURSOR_CLUE_POSTGRES
        if source == INGEST_SOURCE_POSTGRES
        else CURSOR_CLUE_SQLITE
    )


def transcript_row_cursor(row: Any) -> int:
    return _to_int(row["id"])


def clue_row_cursor(row: Any, source: str) -> int:
    if source == INGEST_SOURCE_POSTGRES:
        return _to_int(row["_created_at"])
    return _to_int(row["_rowid"])


def build_transcript_backfill_sql(source: str) -> str:
    return transcript_sql(source) + " ORDER BY id DESC LIMIT " + param_placeholder(source)


def build_transcript_after_sql(source: str) -> str:
    ph = param_placeholder(source)
    return transcript_sql(source) + " WHERE id > " + ph + " ORDER BY id ASC LIMIT " + ph


def build_clue_backfill_sql(source: str) -> str:
    if source == INGEST_SOURCE_POSTGRES:
        return CLUE_SQL_POSTGRES + " ORDER BY created_at DESC, clue_id DESC LIMIT %s"
    return CLUE_SQL + " ORDER BY rowid DESC LIMIT ?"


def build_clue_after_sql(source: str) -> str:
    if source == INGEST_SOURCE_POSTGRES:
        # 键集翻页：同一 created_at（毫秒）内按 clue_id 继续；跨毫秒正常推进。
        return (
            CLUE_SQL_POSTGRES
            + " WHERE (created_at, clue_id) > (%s, %s)"
            + " ORDER BY created_at ASC, clue_id ASC LIMIT %s"
        )
    return CLUE_SQL + " WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"


def open_core_connection(dsn: str) -> Any:
    """连接 pipeline 主库 core schema：autocommit + dict_row，search_path 含 core/public。"""
    raw = str(dsn or "").strip()
    if not raw:
        raise CoreSourceUnavailable("%s 未配置" % ENV_PORTAL_CORE_DSN)
    conn = None
    try:
        conn = psycopg.connect(raw, autocommit=True, row_factory=dict_row)
        with conn.cursor() as cur:
            # public 在前避免 core.devices 等同名表意外遮蔽 portal 的 public 表；
            # 读 core 的 SQL 全部显式带 core. 前缀，因此两种顺序都不影响本模块。
            cur.execute("SET search_path TO public, core")
    except psycopg.Error as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise CoreSourceUnavailable("PostgreSQL core 打开失败: %s" % exc) from exc
    return conn


def now_ms() -> int:
    return int(time.time() * 1000)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp_level(value: Any) -> int:
    level = _to_int(value, DEFAULT_LEVEL)
    return level if level in (1, 2, 3) else DEFAULT_LEVEL


def _parse_emotion(label: Any, score: Any) -> Tuple[Optional[str], Optional[float]]:
    """transcripts.emotion_label/emotion_score -> (标签, 偏离分)。

    标签可能是新口径的中文三态（亢奋/低落/正常），也可能是旧 emotion2vec 的
    英文标签（angry/fearful/...）；旧标签原样返回，由 _deviation_level 判为无偏离。
    """
    emotion = str(label or "").strip() or None
    value: Optional[float] = None
    if score is not None and score != "":
        try:
            value = float(score)
        except (TypeError, ValueError):
            value = None
    return emotion, value


def _deviation_level(emotion: Optional[str], score: Optional[float]) -> Optional[int]:
    """有声学偏离返回 L3，否则 None。

    口径（2026-12-03 情绪基线替换）：emotion_label ∈ {亢奋, 低落} 且
    emotion_score > 0 才算偏离；「正常」、空标签、旧英文标签、分数缺失/为 0
    都是正常转写，不挂级别。
    """
    if emotion in DEVIATION_LABELS and score is not None and score > 0:
        return DEVIATION_LEVEL
    return None


def _json_load(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None


def category_for(risk_dir: Any, level: Any = None) -> Tuple[str, str]:
    """clue.risk_dir -> (message/verdict.category, category_zh)。

    risk_dir 为 none 时流水线通常按关键词硬信号命中（显式危险词），此时 L1/L2 归为
    「言语关键词」而不是「语境留档」，避免大屏出现「L1 + 语境留档」的割裂展示。
    """
    key = str(risk_dir or "none").strip().lower()
    try:
        level_num = int(level)
    except (TypeError, ValueError):
        level_num = 3
    if key == "none":
        # 流水线的硬信号（显式危险词）risk_dir 也是 none，L1/L2 归为言语关键词
        return ("keyword", "言语关键词") if level_num in (1, 2) else ("context", "语境留档")
    return RISK_CATEGORY.get(key, (key or DEFAULT_CATEGORY, "语境留档"))


def match_slang(text: Any, lexicon: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    """term + aliases 子串匹配，最多 3 条 {term, meaning}。"""
    source = str(text or "")
    if not source or not lexicon:
        return []
    hits: List[Dict[str, str]] = []
    seen = set()
    for item in lexicon:
        term = str(item.get("term") or "").strip()
        if not term or term in seen:
            continue
        needles = [term] + [
            str(alias) for alias in item.get("aliases") or [] if alias
        ]
        if any(needle and needle in source for needle in needles):
            hits.append({"term": term, "meaning": str(item.get("meaning") or "")})
            seen.add(term)
            if len(hits) >= SLANG_MAX:
                break
    return hits


def _sqlite_uri(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        raise SqliteUnavailable("WSCF_SQLITE_PATH 未配置")
    resolved = Path(raw).expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    if not resolved.is_file():
        raise SqliteUnavailable("SQLite 文件不存在: %s" % resolved)
    return "file:%s?mode=ro" % urllib.parse.quote(str(resolved), safe="/:")


def open_sqlite(path: str) -> sqlite3.Connection:
    """只读打开中心 SQLite（不写中心库）。"""
    try:
        conn = sqlite3.connect(_sqlite_uri(path), uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise SqliteUnavailable("SQLite 打开失败: %s" % exc) from exc


class IngestWorker:
    """SQLite / PostgreSQL core -> PostgreSQL public 增量同步。"""

    def __init__(
        self,
        config: PortalConfig,
        *,
        interval: float = 0.5,
        slang_interval: float = 60.0,
        source: Optional[str] = None,
        core_dsn: Optional[str] = None,
    ) -> None:
        self.config = config
        self.interval = max(0.5, float(interval))
        self.slang_interval = max(5.0, float(slang_interval))
        # 未显式传参时读 WSCF_INGEST_SOURCE / WSCF_PORTAL_CORE_DSN；默认 sqlite。
        self.settings = resolve_ingest_settings(source=source, core_dsn=core_dsn)
        self.source = self.settings.source
        self.core_dsn = self.settings.core_dsn
        self.transcript_cursor_key = transcript_cursor_key(self.source)
        self.clue_cursor_key = clue_cursor_key(self.source)
        # 边缘直写消息时用 WSCF_INGEST_TRANSCRIPTS=false 停用转写投影（线索投影照旧）。
        self.transcripts_enabled = bool(self.settings.transcripts)
        self.pg = PortalDB(config.dsn, timeout_s=config.db_timeout_s)
        self._lexicon: List[Dict[str, Any]] = []
        self._lexicon_loaded = False
        self._last_slang_sync = 0.0
        self._cycles = 0
        self._levels_migrated = False
        # 旧库尚未补 acoustic_tags 列时为 False：message 插入降级为不写该列（默认 []）。
        self._message_acoustic_tags_supported = True
        self._core_conn: Optional[Any] = None
        # core.clues 同一毫秒边界已处理过的 clue_id（仅内存；崩溃重启后重读是幂等的）
        self._clue_boundary_ts: Optional[int] = None
        self._clue_boundary_ids: set = set()

    @property
    def is_postgres_source(self) -> bool:
        return self.source == INGEST_SOURCE_POSTGRES

    def close(self) -> None:
        """释放 core 连接与 portal 连接池（幂等）。"""
        self._reset_core_connection()
        self.pg.close()

    # ---------- 数据源连接 ----------

    def _open_source(self) -> Any:
        """借出本轮数据源连接：SQLite 每轮新开；PG core 连接进程内复用（出错时复位）。"""
        if self.is_postgres_source:
            conn = self._core_conn
            if conn is None or bool(getattr(conn, "closed", False)):
                conn = open_core_connection(self.core_dsn)
                self._core_conn = conn
                logger.info("已连接 core 数据源 dsn=%s", mask_dsn(self.core_dsn))
            return conn
        return open_sqlite(self.config.sqlite_path)

    def _close_source(self, conn: Any) -> None:
        if self.is_postgres_source:
            return  # 复用连接，进程退出/出错时由 _reset_core_connection 关闭
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def _reset_core_connection(self) -> None:
        conn, self._core_conn = self._core_conn, None
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass

    def _fetch_rows(
        self, conn: Any, sql: str, params: Optional[Sequence[Any]] = None
    ) -> List[Dict[str, Any]]:
        """执行只读查询并统一返回 dict 行（sqlite Row / psycopg dict_row 都兼容）。"""
        try:
            if self.is_postgres_source:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    return [dict(row) for row in cur.fetchall()]
            cursor = conn.execute(sql) if params is None else conn.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
        except psycopg.Error as exc:
            if self.is_postgres_source:
                self._reset_core_connection()
            raise CoreSourceUnavailable("读取 core 数据源失败: %s" % exc) from exc

    # ---------- 主循环 ----------

    def _ensure_schema_extensions(self) -> None:
        """确保 message.emotion_detail 存在（v3 迁移）；失败只告警，等重试。"""
        try:
            self.pg.execute(
                "ALTER TABLE message ADD COLUMN IF NOT EXISTS emotion_detail JSONB"
            )
        except Exception as exc:
            logger.warning("message.emotion_detail 补列失败（可手工执行 migrate_v3.sql）: %s", exc)

    def run(self, once: bool = False) -> None:
        ready = self.pg.open(wait_s=5.0)
        if not ready:
            logger.warning("PostgreSQL 暂不可用，同步将每 10 秒重试")
        else:
            self._ensure_schema_extensions()
        while True:
            try:
                self.cycle()
                self._cycles += 1
            except (IngestSourceUnavailable, sqlite3.Error) as exc:
                logger.warning(
                    "读取增量数据源失败（source=%s, %s），10 秒后重试", self.source, exc
                )
                if once:
                    return
                time.sleep(10.0)
                continue
            except PortalError as exc:
                logger.warning(
                    "写入 PostgreSQL 失败（%s），10 秒后重试", exc.message
                )
                if once:
                    return
                time.sleep(10.0)
                continue
            except Exception:
                logger.exception("同步循环异常，%s 秒后重试", self.interval)
                if once:
                    return
                time.sleep(max(1.0, self.interval))
                continue
            if once:
                return
            time.sleep(self.interval)

    def cycle(self) -> None:
        """执行一轮同步：设备映射 + 黑话词库 + 转写 + 线索 + 设备状态。"""
        conn = self._open_source()
        try:
            devices = self._load_devices()
            self._migrate_message_levels_once()
            self._maybe_sync_slang(conn, force=not self._lexicon_loaded)
            if self.transcripts_enabled:
                transcripts = self._sync_transcripts(conn, devices)
            else:
                transcripts = 0
                if self._cycles == 0:
                    logger.info(
                        "%s=false：已停用 transcript 投影（仅线索投影）",
                        ENV_INGEST_TRANSCRIPTS,
                    )
            clues = self._sync_clues(conn, devices)
            self._update_device_status()
            if transcripts or clues or self._cycles == 0:
                logger.info(
                    "同步轮次完成（source=%s）：transcripts=+%d clues=+%d "
                    "slang_terms=%d devices=%d",
                    self.source,
                    transcripts,
                    clues,
                    len(self._lexicon),
                    len(devices),
                )
        finally:
            self._close_source(conn)

    # ---------- 设备映射 ----------

    def _load_devices(self) -> Dict[str, Dict[str, Any]]:
        """未删除设备按 node_id 与 ip_address 双键索引。

        现场节点可能仍用旧 node_id（如 cell-07-bed-01），也可能直接以 IP 作为
        音频包标识，两种键都映射到同一台设备/犯人。
        """
        rows = self.pg.fetch_all(
            "SELECT d.device_id, d.node_id, d.ip_address, d.inmate_id, d.area_id, "
            "COALESCE(c.name, i.room, '') AS room "
            "FROM device d "
            "LEFT JOIN inmate i ON i.inmate_id = d.inmate_id "
            "LEFT JOIN cell c ON c.cell_id = i.cell_id "
            "WHERE d.deleted_at IS NULL "
            "AND (d.node_id IS NOT NULL OR d.ip_address IS NOT NULL)"
        )
        devices: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            node_id = str(row.get("node_id") or "").strip()
            if node_id:
                devices[node_id] = row
        for row in rows:
            ip_address = str(row.get("ip_address") or "").strip()
            if ip_address and ip_address not in devices:
                devices[ip_address] = row
        return devices

    # ---------- 黑话语境匹配（注释用） ----------

    def _recent_message_texts(self, node_id: str, ts: int, limit: int = 5) -> List[str]:
        """同节点当前句之前的近文（用于 required_context/exclude_context）。"""
        if not node_id:
            return []
        try:
            rows = self.pg.fetch_all(
                "SELECT text FROM message WHERE node_id = %s AND ts < %s "
                "ORDER BY ts DESC, message_id DESC LIMIT %s",
                (node_id, int(ts), int(limit)),
            )
        except Exception as exc:  # noqa: BLE001 - 近文查询失败按无上下文
            logger.debug("黑话近文查询失败（忽略）: %s", exc)
            return []
        return [str(row.get("text") or "") for row in reversed(list(rows or []))]

    def _match_slang_for_message(
        self,
        text: str,
        lexicon: Sequence[Dict[str, Any]],
        node_id: str,
        ts: int,
        device: Optional[Dict[str, Any]],
    ) -> List[Dict[str, str]]:
        """大屏注释用：和中心判级同一套 slang_matcher，带房间/时段/节日/范围条件。

        条件不满足的条目不再注释；无条件条目行为不变；异常时回退旧词面匹配。
        """
        entries = [dict(item) for item in (lexicon or []) if isinstance(item, dict)]
        if not entries:
            return []
        has_conditions = any(bool(item.get("conditions")) for item in entries)
        recent = self._recent_message_texts(node_id, ts) if has_conditions else []
        try:
            from app.slang_matcher import match_slang as contextual_match
        except Exception:  # pragma: no cover - 兜底：旧词面匹配
            contextual_match = None
        if contextual_match is None:
            return match_slang(text, entries)
        try:
            hits = contextual_match(
                text,
                {
                    "ts": int(ts),
                    "room": str((device or {}).get("room") or ""),
                    "recent_texts": recent,
                },
                entries,
            )
        except Exception as exc:  # noqa: BLE001 - 黑话只是注释，失败不阻断同步
            logger.warning("黑话语境匹配失败（回退词面匹配）: %s", exc)
            return match_slang(text, entries)
        meaning_by_term = {
            str(item.get("term") or ""): str(item.get("meaning") or "")
            for item in entries
        }
        out: List[Dict[str, str]] = []
        seen: set = set()
        for hit in hits or []:
            term = str(hit.get("term") or "").strip()
            if not term or term in seen:
                continue
            seen.add(term)
            out.append({"term": term, "meaning": meaning_by_term.get(term, "")})
            if len(out) >= SLANG_MAX:
                break
        return out

    # ---------- 黑话词库 ----------

    def _load_pg_slang_terms(self) -> List[Dict[str, Any]]:
        """PG public.slang_terms（8501 黑话管理页的唯一真相源）-> 词条。

        2026-12-17：修复“后台新增黑话后大屏消息不注释”——原先只读 core.rules，
        后台 API 写的是 public.slang_terms，导致两份词库分叉。
        """
        try:
            rows = self.pg.fetch_all(
                "SELECT term, meaning, aliases, category, conditions FROM slang_terms "
                "WHERE enabled = TRUE ORDER BY term"
            )
        except Exception as exc:  # noqa: BLE001 - 表缺失/旧库时回退 core.rules
            logger.debug("读取 public.slang_terms 失败（回退 core.rules）: %s", exc)
            return []
        entries: List[Dict[str, Any]] = []
        for row in rows:
            term = str(row.get("term") or "").strip()
            if not term:
                continue
            aliases = _json_load(row.get("aliases"))
            if not isinstance(aliases, list):
                aliases = []
            conditions = _json_load(row.get("conditions"))
            if not isinstance(conditions, dict):
                conditions = {}
            entries.append({
                "term": term,
                "meaning": str(row.get("meaning") or ""),
                "aliases": [str(alias) for alias in aliases if alias],
                "conditions": conditions,
                "level": None,
                "category": row.get("category"),
            })
        return entries

    def _read_source_slang(self, conn: Any) -> List[Dict[str, Any]]:
        """读取词条：PG slang_terms（后台唯一真相源）优先，缺失时回退 core.rules。

        sqlite 数据源保持原行为（读 rules）；postgres 数据源先读 slang_terms，
        保证 8501 黑话管理页新增/删除后大屏消息注释与线索词库一致。
        """
        if self.source == "postgres":
            entries = self._load_pg_slang_terms()
            if entries:
                return entries
        try:
            rows = self._fetch_rows(conn, slang_sql(self.source))
        except (sqlite3.Error, CoreSourceUnavailable) as exc:
            logger.warning("读取数据源 rules 失败（保留现有词库）: %s", exc)
            return []
        return self._parse_slang_rows(rows)

    @staticmethod
    def _parse_slang_rows(rows: Sequence[Any]) -> List[Dict[str, Any]]:
        """rules.content -> 词条列表（支持 {"entries":[...]} 或 [...]）。"""
        entries: List[Dict[str, Any]] = []
        for row in rows:
            content = _json_load(row["content"])
            raw = content.get("entries") if isinstance(content, dict) else content
            if not isinstance(raw, list):
                continue
            for item in raw:
                if not isinstance(item, dict):
                    continue
                term = str(item.get("term") or "").strip()
                if not term:
                    continue
                aliases = [
                    str(alias).strip()
                    for alias in (item.get("aliases") or [])
                    if str(alias).strip()
                ]
                entries.append(
                    {
                        "term": term,
                        "meaning": str(item.get("meaning") or ""),
                        "aliases": aliases,
                        "conditions": (
                            item.get("conditions")
                            if isinstance(item.get("conditions"), dict)
                            else {}
                        ),
                        "level": item.get("level"),
                        "category": item.get("category") or item.get("risk_dir"),
                    }
                )
            break  # 只取最新一条生效的 slang 规则
        return entries

    def _load_pg_lexicon(self) -> List[Dict[str, Any]]:
        rows = self.pg.fetch_all(
            "SELECT term, meaning, aliases FROM slang WHERE enabled = TRUE "
            "ORDER BY term"
        )
        lexicon: List[Dict[str, Any]] = []
        for row in rows:
            aliases = _json_load(row.get("aliases"))
            if not isinstance(aliases, list):
                aliases = []
            term = str(row.get("term") or "").strip()
            if not term:
                continue
            lexicon.append(
                {
                    "term": term,
                    "meaning": str(row.get("meaning") or ""),
                    "aliases": [str(alias) for alias in aliases if alias],
                }
            )
        return lexicon

    def _maybe_sync_slang(self, conn: Any, force: bool = False) -> None:
        """每 slang_interval 秒同步一次；数据源无规则时回退 PG 词库。"""
        moment = time.monotonic()
        if not force and moment - self._last_slang_sync < self.slang_interval:
            return
        self._last_slang_sync = moment
        entries = self._read_source_slang(conn)
        if entries:
            self._upsert_slang(entries)
            self._lexicon = [
                {
                    "term": item["term"],
                    "meaning": item["meaning"],
                    "aliases": list(item["aliases"]),
                    "conditions": dict(item.get("conditions") or {}),
                }
                for item in entries
            ]
            self._lexicon_loaded = True
            logger.info("黑话词库已同步：%d 条", len(entries))
            return
        if not self._lexicon_loaded:
            self._lexicon = self._load_pg_lexicon()
            self._lexicon_loaded = True
            logger.info(
                "数据源（source=%s）无 slang 规则，沿用 PG 词库：%d 条",
                self.source,
                len(self._lexicon),
            )

    def _upsert_slang(self, entries: List[Dict[str, Any]]) -> None:
        updated_at = now_ms()
        sql = (
            "INSERT INTO slang (term, meaning, aliases, level, category, enabled, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, TRUE, %s) "
            "ON CONFLICT (term) DO UPDATE SET "
            "meaning = EXCLUDED.meaning, aliases = EXCLUDED.aliases, "
            "level = EXCLUDED.level, category = EXCLUDED.category, "
            "enabled = TRUE, updated_at = EXCLUDED.updated_at"
        )
        rows = [
            (
                item["term"],
                item["meaning"],
                Jsonb(item["aliases"]),
                item.get("level"),
                item.get("category"),
                updated_at,
            )
            for item in entries
        ]
        self.pg.execute_many(sql, rows)
        # 与中心词库保持一致：中心已删除的词条在 portal 侧停用
        self.pg.execute(
            "UPDATE slang SET enabled = FALSE WHERE NOT (term = ANY(%s))",
            ([item["term"] for item in entries],),
        )

    # ---------- 游标 ----------

    def _get_cursor(self, key: str) -> Optional[int]:
        row = self.pg.fetch_one(
            "SELECT value FROM ingest_state WHERE key = %s", (key,)
        )
        if row is None:
            return None
        return _to_int(row.get("value"), 0)

    def _set_cursor(self, key: str, value: int) -> None:
        self.pg.execute(
            "INSERT INTO ingest_state (key, value, updated_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET "
            "value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
            (key, int(value), now_ms()),
        )

    def _migrate_message_levels_once(self) -> None:
        """一次性归一旧版「每条转写都 L3」的历史 message。

        未挂线索的 transcript 消息：不是声学偏离的，level 改为 NULL、分类改为
        「语境留档」；偏离转写（亢奋/低落且分数>0）保留 L3，只补分类为
        「声学偏离」。source='clue'/'dev_seed' 与 L1/L2 线索消息一律不动。
        """
        if self._levels_migrated:
            return
        if self._get_cursor(MESSAGE_LEVEL_MIGRATION_KEY) is not None:
            self._levels_migrated = True
            return
        updated = self.pg.execute(
            "UPDATE message SET level = NULL, category = %s, category_zh = %s "
            "WHERE source = 'transcript' AND clue_id IS NULL AND level = 3 "
            "AND (emotion IS NULL OR emotion NOT IN ('亢奋', '低落') "
            "     OR emotion_score IS NULL OR emotion_score <= 0)",
            (DEFAULT_CATEGORY, DEFAULT_CATEGORY_ZH),
        )
        # 旧版偏离转写（L3 + 亢奋/低落）保留级别，但把分类补成「声学偏离」。
        reclassified = self.pg.execute(
            "UPDATE message SET category = %s, category_zh = %s "
            "WHERE source = 'transcript' AND level = 3 "
            "AND emotion IN ('亢奋', '低落') AND emotion_score > 0 "
            "AND (category IS DISTINCT FROM %s OR category_zh IS DISTINCT FROM %s)",
            (
                DEVIATION_CATEGORY,
                DEVIATION_CATEGORY_ZH,
                DEVIATION_CATEGORY,
                DEVIATION_CATEGORY_ZH,
            ),
        )
        self._set_cursor(MESSAGE_LEVEL_MIGRATION_KEY, now_ms())
        self._levels_migrated = True
        logger.info(
            "历史消息级别一次性归一完成：正常转写改为无级别 %d 条，偏离转写补分类 %d 条",
            updated,
            reclassified,
        )

    # ---------- transcripts -> message ----------

    # 兼容旧调用（scripts/test_emotion_integration.py 校验 SQLite 列）：SQLite 版 SQL。
    TRANSCRIPT_SQL = TRANSCRIPT_SQL_BY_SOURCE[INGEST_SOURCE_SQLITE]

    def _sync_transcripts(
        self, conn: Any, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        """transcripts 增量同步；SQL/占位符/游标键随数据源切换（id 语义相同）。"""
        cursor = self._get_cursor(self.transcript_cursor_key)
        if cursor is None:
            rows = self._fetch_rows(
                conn,
                build_transcript_backfill_sql(self.source),
                (TRANSCRIPT_BACKFILL,),
            )
            ordered = list(reversed(rows))
            inserted = 0
            for row in ordered:
                inserted += self._insert_transcript(row, devices)
            max_id = max((transcript_row_cursor(row) for row in ordered), default=0)
            self._set_cursor(self.transcript_cursor_key, max_id)
            logger.info(
                "transcripts 首次回填（source=%s）：读取 %d 条，新增 message %d 条，"
                "游标 %d",
                self.source,
                len(ordered),
                inserted,
                max_id,
            )
            return inserted
        last = _to_int(cursor)
        inserted = 0
        while True:
            rows = self._fetch_rows(
                conn,
                build_transcript_after_sql(self.source),
                (last, BATCH_SIZE),
            )
            if not rows:
                break
            for row in rows:
                inserted += self._insert_transcript(row, devices)
            last = transcript_row_cursor(rows[-1])
            self._set_cursor(self.transcript_cursor_key, last)
            if len(rows) < BATCH_SIZE:
                break
        return inserted

    def _insert_message(
        self, build: Callable[[bool], Tuple[str, Sequence[Any]]]
    ) -> int:
        """执行 message 插入，兼容旧库缺 acoustic_tags 列（不阻断同步）。

        build(include_acoustic_tags) 返回 (SQL, 参数)：显式列清单带上 acoustic_tags
        （默认 []）。旧库未执行迁移、报 UndefinedColumn 时去掉该列重试一次，并记住
        降级状态，之后直接按旧列清单写入，避免每条消息都先失败一次。
        """
        include_tags = self._message_acoustic_tags_supported
        try:
            return int(self.pg.execute(*build(include_tags)) or 0)
        except psycopg.errors.UndefinedColumn as exc:
            if not include_tags or "acoustic_tags" not in str(exc):
                raise
            logger.warning(
                "message.acoustic_tags 列不存在，本次及后续同步降级为不写该列"
                "（默认 []）: %s",
                exc,
            )
            self._message_acoustic_tags_supported = False
            return int(self.pg.execute(*build(False)) or 0)

    def _edge_message_exists(self, node_id: str, ts: int, text: str) -> bool:
        """同一句是否已由边缘直写为 public.message（source='edge'）。

        边缘直写用 source='edge' / source_id=event_id，与中心投影的
        source='transcript' / source_id=<transcript id> 不在同一唯一键上；因此投影前
        先按 (node_id, ts) 查重（±1ms 兜底时钟取整），再按 (node_id, ts, text)
        兜底（防同一毫秒/时延误差）。命中则跳过投影，不覆盖边缘写入的
        acoustic_tags / slang 等字段。查询失败只告警并继续投影（宁多一条不丢消息）。
        """
        if not node_id:
            return False
        ts = _to_int(ts)
        try:
            row = self.pg.fetch_one(
                "SELECT message_id FROM message WHERE source = 'edge' "
                "AND node_id = %s AND ts BETWEEN %s AND %s LIMIT 1",
                (node_id, ts - 1, ts + 1),
            )
            if row is not None:
                return True
            if not text:
                return False
            row = self.pg.fetch_one(
                "SELECT message_id FROM message WHERE source = 'edge' "
                "AND node_id = %s AND text = %s AND ts BETWEEN %s AND %s LIMIT 1",
                (node_id, text, ts - EDGE_MESSAGE_MATCH_MS, ts + EDGE_MESSAGE_MATCH_MS),
            )
            return row is not None
        except Exception as exc:  # 去重查询失败不阻断投影
            logger.warning("边缘直写消息去重查询失败（继续投影）: %s", exc)
            return False

    def _insert_transcript(
        self, row: Any, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        source_id = str(_to_int(row["id"]))
        node_id = str(row["node_id"] or "")
        device = devices.get(node_id) or {}
        text = str(row["text"] or "")
        # 边缘直写优先：同一条消息不再由中心投影一份（source='transcript'）。
        # 命中时直接跳过，不动边缘行的 acoustic_tags / slang。
        if self._edge_message_exists(node_id, _to_int(row["ts"]), text):
            return 0
        emotion, emotion_score = _parse_emotion(
            row["emotion_label"], row["emotion_score"]
        )
        # 只有「声学偏离」转写挂 L3；正常话 level=NULL（前端白色正文、无级别徽标）。
        level = _deviation_level(emotion, emotion_score)
        if level is None:
            category, category_zh = DEFAULT_CATEGORY, DEFAULT_CATEGORY_ZH
        else:
            category, category_zh = DEVIATION_CATEGORY, DEVIATION_CATEGORY_ZH
        slang = self._match_slang_for_message(
            text, self._lexicon, node_id, _to_int(row["ts"]), device
        )
        detail = _json_load(row["emotion_detail"]) if "emotion_detail" in row.keys() else None
        def build(include_acoustic_tags: bool) -> Tuple[str, Sequence[Any]]:
            columns = (
                "source, source_id, node_id, device_id, inmate_id, ts, text, level, "
                "category, category_zh, emotion, emotion_score, emotion_detail, slang"
            )
            values = ["'transcript'"] + ["%s"] * 13
            params: List[Any] = [
                source_id,
                node_id or None,
                device.get("device_id"),
                device.get("inmate_id"),
                _to_int(row["ts"]),
                text,
                level,
                category,
                category_zh,
                emotion,
                emotion_score,
                Jsonb(detail) if isinstance(detail, (dict, list)) else None,
                Jsonb(slang),
            ]
            if include_acoustic_tags:
                columns += ", acoustic_tags"
                values.append("%s")
                params.append(Jsonb([]))
            columns += ", clue_id, is_read, created_at"
            values.extend(["NULL", "FALSE", "%s"])
            params.append(now_ms())
            sql = (
                "INSERT INTO message ("
                + columns
                + ") VALUES ("
                + ", ".join(values)
                + ") ON CONFLICT (source, source_id) DO NOTHING"
            )
            return sql, params

        return self._insert_message(build)

    # ---------- clues -> verdict + message ----------

    # 兼容旧调用：SQLite 版 SQL（rowid 游标）。
    CLUE_SQL = CLUE_SQL_BY_SOURCE[INGEST_SOURCE_SQLITE]

    def _sync_clues(
        self, conn: Any, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        if self.is_postgres_source:
            return self._sync_clues_postgres(conn, devices)
        return self._sync_clues_sqlite(conn, devices)

    def _sync_clues_sqlite(
        self, conn: Any, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        """SQLite 默认行为：rowid 游标，逐条推进。"""
        cursor = self._get_cursor(self.clue_cursor_key)
        if cursor is None:
            rows = self._fetch_rows(
                conn,
                build_clue_backfill_sql(INGEST_SOURCE_SQLITE),
                (CLUE_BACKFILL,),
            )
            ordered = list(reversed(rows))
            synced = 0
            for row in ordered:
                synced += self._sync_clue(row, devices)
            max_rowid = max(
                (clue_row_cursor(row, INGEST_SOURCE_SQLITE) for row in ordered),
                default=0,
            )
            self._set_cursor(self.clue_cursor_key, max_rowid)
            logger.info(
                "clues 首次回填：读取 %d 条，同步 verdict %d 条，游标 %d",
                len(ordered),
                synced,
                max_rowid,
            )
            return synced
        last = _to_int(cursor)
        synced = 0
        while True:
            rows = self._fetch_rows(
                conn,
                build_clue_after_sql(INGEST_SOURCE_SQLITE),
                (last, BATCH_SIZE),
            )
            if not rows:
                break
            for row in rows:
                synced += self._sync_clue(row, devices)
                # 线索逐条推进游标：避免崩溃重放时把同一线索挂到别的消息上
                self._set_cursor(
                    self.clue_cursor_key, clue_row_cursor(row, INGEST_SOURCE_SQLITE)
                )
            last = clue_row_cursor(rows[-1], INGEST_SOURCE_SQLITE)
            if len(rows) < BATCH_SIZE:
                break
        return synced

    def _sync_clues_postgres(
        self, conn: Any, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        """core.clues 无自增列：created_at（毫秒）游标 + (created_at, clue_id) 键集翻页。

        同一毫秒内可能先后写入多条线索：每轮都从游标毫秒重读该毫秒的行，用内存
        clue_id 集合跳过本进程已处理过的行，因此后到的同毫秒线索也能被发现（不漏）；
        崩溃重启后边界行最多重放一次，verdict upsert 与消息挂载都是幂等的（不重复）。
        """
        cursor = self._get_cursor(self.clue_cursor_key)
        if cursor is None:
            rows = self._fetch_rows(
                conn,
                build_clue_backfill_sql(INGEST_SOURCE_POSTGRES),
                (CLUE_BACKFILL,),
            )
            ordered = list(reversed(rows))
            synced = 0
            for row in ordered:
                synced += self._sync_clue(row, devices)
            max_ts = max(
                (clue_row_cursor(row, INGEST_SOURCE_POSTGRES) for row in ordered),
                default=0,
            )
            self._set_cursor(self.clue_cursor_key, max_ts)
            self._clue_boundary_ts = max_ts
            self._clue_boundary_ids = {
                str(row["clue_id"] or "").strip()
                for row in ordered
                if clue_row_cursor(row, INGEST_SOURCE_POSTGRES) == max_ts
            }
            logger.info(
                "clues 首次回填（source=postgres）：读取 %d 条，同步 verdict %d 条，"
                "created_at 游标 %d",
                len(ordered),
                synced,
                max_ts,
            )
            return synced
        last = _to_int(cursor)
        if self._clue_boundary_ts != last:
            # 进程刚启动或游标被外部改动：边界去重集合失效，重读边界行（幂等）。
            self._clue_boundary_ts = last
            self._clue_boundary_ids = set()
        synced = 0
        after_id = ""
        while True:
            rows = self._fetch_rows(
                conn,
                build_clue_after_sql(INGEST_SOURCE_POSTGRES),
                (last, after_id, BATCH_SIZE),
            )
            if not rows:
                break
            for row in rows:
                created = clue_row_cursor(row, INGEST_SOURCE_POSTGRES)
                clue_id = str(row["clue_id"] or "").strip()
                if created == last and clue_id in self._clue_boundary_ids:
                    continue
                synced += self._sync_clue(row, devices)
                if created > last:
                    last = created
                    self._clue_boundary_ids = set()
                self._clue_boundary_ids.add(clue_id)
                # 游标只按 created_at 推进；同毫秒内靠 after_id 继续翻页
                self._set_cursor(self.clue_cursor_key, last)
            after_id = str(rows[-1]["clue_id"] or "").strip()
            if len(rows) < BATCH_SIZE:
                break
        self._clue_boundary_ts = last
        return synced

    def _sync_clue(
        self, row: Any, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        clue_id = str(row["clue_id"] or "").strip()
        if not clue_id:
            return 0
        node_id = str(row["node_id"] or "")
        device = devices.get(node_id) or {}
        ts = _to_int(row["ts"])
        level = _clamp_level(row["level"])
        category, category_zh = category_for(row["risk_dir"], row["level"])
        status = str(row["status"] or "new")
        acked = status in ("closed", "dismissed")
        summary = str(row["chair_summary"] or row["suggested_action"] or "")
        created_at = now_ms()
        sql = (
            "INSERT INTO verdict (clue_id, ts, node_id, inmate_id, device_id, level, "
            "category, category_zh, summary, status, acked, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (clue_id) DO UPDATE SET "
            "ts = EXCLUDED.ts, node_id = EXCLUDED.node_id, "
            "inmate_id = COALESCE(EXCLUDED.inmate_id, verdict.inmate_id), "
            "device_id = COALESCE(EXCLUDED.device_id, verdict.device_id), "
            "level = EXCLUDED.level, category = EXCLUDED.category, "
            "category_zh = EXCLUDED.category_zh, summary = EXCLUDED.summary, "
            "status = EXCLUDED.status, acked = EXCLUDED.acked, "
            "created_at = EXCLUDED.created_at"
        )
        self.pg.execute(
            sql,
            (
                clue_id,
                ts,
                node_id or None,
                device.get("inmate_id"),
                device.get("device_id"),
                level,
                category,
                category_zh,
                summary,
                status,
                acked,
                created_at,
            ),
        )
        self._attach_clue_message(
            clue_id,
            node_id,
            device,
            ts,
            level,
            category,
            category_zh,
            summary,
        )
        return 1

    def _find_clue_message(
        self, node_id: str, ts: int
    ) -> Optional[Dict[str, Any]]:
        """找同 node、时间差 <=120s、尚未挂线索的最近一条转写消息。

        优先取 clue.ts 之前（含）最近的转写——线索由该条转写触发；
        找不到时再退化为之后 120s 内最早的一条。

        source IN ('transcript', 'edge')：边缘直写消息时（source='edge'）level /
        clue_id 由中心判级后回填，不能因为 source 不同而另插一条合成消息。
        """
        if not node_id:
            return None
        before = self.pg.fetch_one(
            "SELECT message_id, emotion, emotion_score FROM message "
            "WHERE node_id = %s AND source IN ('transcript', 'edge') "
            "AND clue_id IS NULL "
            "AND ts <= %s AND %s - ts <= %s "
            "ORDER BY ts DESC, message_id DESC LIMIT 1",
            (node_id, ts, ts, MATCH_WINDOW_MS),
        )
        if before is not None:
            return before
        return self.pg.fetch_one(
            "SELECT message_id, emotion, emotion_score FROM message "
            "WHERE node_id = %s AND source IN ('transcript', 'edge') "
            "AND clue_id IS NULL "
            "AND ts > %s AND ts - %s <= %s "
            "ORDER BY ts ASC, message_id ASC LIMIT 1",
            (node_id, ts, ts, MATCH_WINDOW_MS),
        )

    def _attach_clue_message(
        self,
        clue_id: str,
        node_id: str,
        device: Dict[str, Any],
        ts: int,
        level: int,
        category: str,
        category_zh: str,
        summary: str,
    ) -> None:
        # 幂等：已挂过该线索的消息不再改挂
        existing = self.pg.fetch_one(
            "SELECT message_id FROM message WHERE clue_id = %s LIMIT 1", (clue_id,)
        )
        if existing is not None:
            return
        target = self._find_clue_message(node_id, ts)
        if target is not None:
            # 偏离转写挂 L3 线索时保留「声学偏离」分类：该消息本身带偏离徽标，
            # 分类不能被线索的通用「语境留档」覆盖（L1/L2 仍以线索为准）。
            target_category, target_category_zh = category, category_zh
            target_emotion, target_score = _parse_emotion(
                target.get("emotion"), target.get("emotion_score")
            )
            if (
                level == DEVIATION_LEVEL
                and _deviation_level(target_emotion, target_score) is not None
            ):
                target_category = DEVIATION_CATEGORY
                target_category_zh = DEVIATION_CATEGORY_ZH
            self.pg.execute(
                "UPDATE message SET level = %s, category = %s, category_zh = %s, "
                "clue_id = %s WHERE message_id = %s",
                (
                    level,
                    target_category,
                    target_category_zh,
                    clue_id,
                    _to_int(target.get("message_id")),
                ),
            )
            return
        text = summary or ("线索：%s" % category_zh)
        slang = self._match_slang_for_message(
            text, self._lexicon, node_id, ts, device
        )
        if level == DEVIATION_LEVEL and "声学偏离" in text:
            # 没有可挂的转写时插入合成消息，同样按「声学偏离」分类展示。
            category, category_zh = DEVIATION_CATEGORY, DEVIATION_CATEGORY_ZH
        def build(include_acoustic_tags: bool) -> Tuple[str, Sequence[Any]]:
            columns = (
                "source, source_id, node_id, device_id, inmate_id, ts, text, level, "
                "category, category_zh, emotion, emotion_score, slang"
            )
            values = ["'clue'"] + ["%s"] * 9 + ["NULL", "NULL", "%s"]
            params: List[Any] = [
                clue_id,
                node_id or None,
                device.get("device_id"),
                device.get("inmate_id"),
                ts,
                text,
                level,
                category,
                category_zh,
                Jsonb(slang),
            ]
            if include_acoustic_tags:
                columns += ", acoustic_tags"
                values.append("%s")
                params.append(Jsonb([]))
            columns += ", clue_id, is_read, created_at"
            values.extend(["%s", "FALSE", "%s"])
            params.extend([clue_id, now_ms()])
            sql = (
                "INSERT INTO message ("
                + columns
                + ") VALUES ("
                + ", ".join(values)
                + ") ON CONFLICT (source, source_id) DO NOTHING"
            )
            return sql, params

        self._insert_message(build)

    # ---------- 设备状态 ----------

    def _update_device_status(self) -> None:
        """设备最近 10 分钟有消息 -> online，否则 offline；按 message.device_id 统计。

        消息入库时已按 node_id / ip_address 双键映射到 device（见 _load_devices），
        因此这里必须用 device_id 关联，而不是 node_id —— 否则「音频包 node_id 是 IP、
        设备旧 node_id 是 cell-xx」的现场设备永远显示离线。
        """
        cutoff = now_ms() - ACTIVITY_WINDOW_MS
        self.pg.execute(
            "UPDATE device d SET status = 'online', "
            "last_seen_at = GREATEST(COALESCE(d.last_seen_at, 0), m.last_ts) "
            "FROM (SELECT device_id, MAX(ts) AS last_ts FROM message "
            "      WHERE device_id IS NOT NULL AND ts >= %s GROUP BY device_id) m "
            "WHERE d.device_id = m.device_id AND d.deleted_at IS NULL",
            (cutoff,),
        )
        self.pg.execute(
            "UPDATE device d SET status = 'offline' "
            "WHERE d.deleted_at IS NULL AND NOT EXISTS ("
            "  SELECT 1 FROM message m WHERE m.device_id = d.device_id AND m.ts >= %s"
            ")",
            (cutoff,),
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """ingest CLI 参数（数据源默认取环境变量，命令行仅做临时覆盖）。"""
    parser = argparse.ArgumentParser(
        description="中心 SQLite / PostgreSQL core -> PostgreSQL 同步 worker"
    )
    parser.add_argument("--once", action="store_true", help="只跑一轮后退出（调试用）")
    parser.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒数")
    parser.add_argument(
        "--slang-interval", type=float, default=60.0, help="黑话词库同步间隔秒数"
    )
    parser.add_argument("--dsn", default=None, help="覆盖 WSCF_PORTAL_DSN")
    parser.add_argument("--sqlite-path", default=None, help="覆盖 WSCF_SQLITE_PATH")
    parser.add_argument(
        "--source",
        default=None,
        choices=list(VALID_INGEST_SOURCES),
        help="覆盖 WSCF_INGEST_SOURCE：sqlite（默认）| postgres",
    )
    parser.add_argument(
        "--core-dsn",
        default=None,
        help="覆盖 WSCF_PORTAL_CORE_DSN（--source postgres 时必填）",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = get_config()
    if args.dsn:
        config.dsn = args.dsn
    if args.sqlite_path:
        config.sqlite_path = args.sqlite_path
    try:
        worker = IngestWorker(
            config,
            interval=args.interval,
            slang_interval=args.slang_interval,
            source=args.source,
            core_dsn=args.core_dsn,
        )
    except ValueError as exc:
        logger.error("ingest 配置错误: %s", exc)
        return 2
    logger.info(
        "ingest 启动 source=%s dsn=%s core_dsn=%s sqlite=%s "
        "interval=%.1fs slang_interval=%.1fs once=%s",
        worker.source,
        mask_dsn(config.dsn),
        mask_dsn(worker.core_dsn) if worker.core_dsn else "-",
        config.sqlite_path,
        args.interval,
        args.slang_interval,
        args.once,
    )
    try:
        worker.run(once=args.once)
    except KeyboardInterrupt:
        logger.info("收到中断信号，退出")
    finally:
        worker.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
