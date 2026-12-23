"""SQLite 持久层：按 docs/data-model.md 建表，读写事件、线索、证据、投票与台账。"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# 以下 DDL 逐字取自 docs/data-model.md §1，禁止改动字段与索引。
SCHEMA_SQL = """
CREATE TABLE events (
  event_id    TEXT PRIMARY KEY,
  ts          INTEGER NOT NULL,
  node_id     TEXT NOT NULL,
  box_id      TEXT NOT NULL,
  type        TEXT NOT NULL,
  trigger     TEXT NOT NULL,
  score       REAL NOT NULL,
  clip_ref    TEXT NOT NULL,
  duration_ms INTEGER NOT NULL,
  energy_db   REAL,
  payload     TEXT NOT NULL,   -- 完整原始 JSON
  created_at  INTEGER NOT NULL
);
CREATE INDEX idx_events_ts ON events(ts);
CREATE INDEX idx_events_node ON events(node_id, ts);

CREATE TABLE clues (
  clue_id          TEXT PRIMARY KEY,
  ts               INTEGER NOT NULL,
  node_id          TEXT NOT NULL,
  room             TEXT,
  risk_dir         TEXT NOT NULL,   -- suicide | self_harm | assault | none
  confidence       TEXT NOT NULL,   -- high | medium | low
  level            INTEGER NOT NULL,-- 1 | 2 | 3
  status           TEXT NOT NULL,   -- new | reviewing | closed | dismissed
  suggested_action TEXT,
  is_conclusion    INTEGER NOT NULL DEFAULT 0,  -- 恒为 0
  model_tag        TEXT,
  chair_summary    TEXT,
  round            INTEGER NOT NULL DEFAULT 1,
  event_ids        TEXT NOT NULL,   -- JSON 数组
  review_result    TEXT,            -- 民警复核结论
  risk_bearing     INTEGER NOT NULL DEFAULT 0,  -- 1=本条带风险证据（参与累计积分）
  demo_score       INTEGER NOT NULL DEFAULT 0,  -- 演示记分：本条总增量（含 L1词/L2词/情绪）
  demo_kw1         INTEGER NOT NULL DEFAULT 0,  -- 本条一级关键词分（10 的倍数）
  demo_kw2         INTEGER NOT NULL DEFAULT 0,  -- 本条二级关键词分（5 的倍数）
  demo_emo         INTEGER NOT NULL DEFAULT 0,  -- 本条情绪分（2 的倍数，已做阈值/去重）
  reviewed_by      TEXT,
  reviewed_at      INTEGER,
  created_at       INTEGER NOT NULL,
  -- 判级 v3：上下文/音频/复核状态/会话/演示标记（旧库由 ALTER 补列）
  context_refs     TEXT,
  audio_ref        TEXT,
  grade_status     TEXT,
  session_id       TEXT,
  demo             INTEGER NOT NULL DEFAULT 0,
  -- F-002：统一解释对象 ExplainV1（JSON 文本；旧库由 ALTER 补列）
  explain          TEXT
);
CREATE INDEX idx_clues_ts ON clues(ts DESC);
CREATE INDEX idx_clues_level ON clues(level, status);

CREATE TABLE IF NOT EXISTS suppressed (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           INTEGER NOT NULL,
  node_id      TEXT NOT NULL,
  room         TEXT,
  reason       TEXT NOT NULL,
  terms        TEXT NOT NULL,
  transcript   TEXT,
  kws          TEXT,
  created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_suppressed_ts ON suppressed(ts DESC);
CREATE INDEX IF NOT EXISTS idx_suppressed_node ON suppressed(node_id, ts DESC);

CREATE TABLE evidence (
  eid          TEXT PRIMARY KEY,
  clue_id      TEXT NOT NULL REFERENCES clues(clue_id),
  modality     TEXT NOT NULL,   -- text | acoustic | physiology | context
  etype        TEXT NOT NULL,
  proposition  TEXT NOT NULL,
  reliability  REAL NOT NULL,
  audio_seg    TEXT,
  video_seg    TEXT,
  created_at   INTEGER NOT NULL
);
CREATE INDEX idx_evidence_clue ON evidence(clue_id);

CREATE TABLE votes (
  clue_id      TEXT NOT NULL REFERENCES clues(clue_id),
  round        INTEGER NOT NULL,
  reviewer     TEXT NOT NULL,   -- a | b | c
  decision     TEXT NOT NULL,   -- support | oppose | abstain
  conf         REAL NOT NULL,
  reason       TEXT NOT NULL,
  objection    TEXT,
  resolved     INTEGER NOT NULL DEFAULT 0,
  created_at   INTEGER NOT NULL,
  PRIMARY KEY (clue_id, round, reviewer)
);

CREATE TABLE ledger (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           INTEGER NOT NULL,
  clue_id      TEXT NOT NULL,
  level        INTEGER NOT NULL,
  action       TEXT NOT NULL,   -- created | pushed | reviewed | closed | escalated
  actor        TEXT,
  detail       TEXT,
  created_at   INTEGER NOT NULL
);
CREATE INDEX idx_ledger_ts ON ledger(ts DESC);

CREATE TABLE rules (
  version      TEXT PRIMARY KEY,
  kind         TEXT NOT NULL,   -- keyword | slang | threshold
  content      TEXT NOT NULL,   -- JSON
  active       INTEGER NOT NULL DEFAULT 0,
  published_at INTEGER NOT NULL,
  note         TEXT
);

CREATE TABLE audit (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           INTEGER NOT NULL,
  actor        TEXT NOT NULL,
  op           TEXT NOT NULL,
  target       TEXT,
  detail       TEXT
);
CREATE INDEX idx_audit_ts ON audit(ts DESC);

-- 以下 4 张表逐字取自 docs/push-design.md §5（分级推送），禁止改动字段与索引。
-- 人员与角色
CREATE TABLE IF NOT EXISTS staff (
  staff_id   TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  role       TEXT NOT NULL,          -- duty_officer / shift_leader / command_center / medical / maintenance
  phone      TEXT,
  on_duty    INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL
);

-- 设备与推送令牌
CREATE TABLE IF NOT EXISTS devices (
  device_id  TEXT PRIMARY KEY,
  staff_id   TEXT NOT NULL REFERENCES staff(staff_id),
  platform   TEXT NOT NULL,          -- android / web
  token      TEXT NOT NULL UNIQUE,   -- App 注册后拿到，WS 连接时携带
  last_seen  INTEGER,
  created_at INTEGER NOT NULL
);

-- 推送记录
CREATE TABLE IF NOT EXISTS pushes (
  push_id    TEXT PRIMARY KEY,
  clue_id    TEXT NOT NULL,
  level      INTEGER NOT NULL,
  target     TEXT NOT NULL,          -- 角色或 staff_id
  status     TEXT NOT NULL,          -- pending / acked / escalated / expired
  payload    TEXT NOT NULL,          -- 推送内容 JSON
  created_at INTEGER NOT NULL,
  acked_at   INTEGER,
  acked_by   TEXT,
  escalated  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pushes_status ON pushes(status, level, created_at);

-- 签收记录
CREATE TABLE IF NOT EXISTS acks (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  push_id    TEXT NOT NULL,
  staff_id   TEXT NOT NULL,
  action     TEXT NOT NULL,          -- accept / dismiss
  note       TEXT,
  ts         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id       TEXT PRIMARY KEY,
    police_id     TEXT UNIQUE NOT NULL,
    name          TEXT NOT NULL,
    phone         TEXT,
    role          TEXT NOT NULL,
    staff_id      TEXT,               -- 关联 staff.staff_id（推送身份）
    room_scope    TEXT,               -- officer 的监区范围，如 cell-07
    password_hash TEXT NOT NULL,
    status        INTEGER NOT NULL DEFAULT 1,
    last_login_at INTEGER,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_police ON users(police_id);

-- 演示模式：所有片段的转写（不出线索的普通片段也存，供大屏 B 区实时显示）
CREATE TABLE IF NOT EXISTS transcripts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id        TEXT NOT NULL,
    ts             INTEGER NOT NULL,
    text           TEXT NOT NULL,
    emotion_label  TEXT,
    emotion_score  REAL,
    emotion_detail TEXT,   -- v10：五分类倾向 JSON（主分类/置信度/依据/四维），大屏用
    created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transcripts_node_ts ON transcripts(node_id, ts);
"""

# schema 版本守卫：仅使用 SQLite 内置 PRAGMA user_version，不额外建表，保持 data-model 表结构不变
# v2：新增分级推送 4 张表（staff / devices / pushes / acks，见 docs/push-design.md §5）。
# 旧库（user_version=1）启动时由幂等 DDL 自动补建新表后升到 2，无需手工迁移。
# v10：transcripts.emotion_detail（情绪五分类倾向 JSON）
SCHEMA_VERSION = 10


CLUE_STATUSES = ("new", "reviewing", "closed", "dismissed")
REVIEWERS = ("a", "b", "c")


class SchemaError(RuntimeError):
    """数据库 schema 初始化或版本校验失败。"""


def idempotent_schema_sql(sql: str = SCHEMA_SQL) -> str:
    """把 data-model 的 DDL 转换为可重复执行版本（仅追加 IF NOT EXISTS，不改字段）。"""
    result = re.sub(
        r"(?i)\bCREATE\s+TABLE(?!\s+IF\s+NOT\s+EXISTS)",
        "CREATE TABLE IF NOT EXISTS",
        sql,
    )
    result = re.sub(
        r"(?i)\bCREATE\s+INDEX(?!\s+IF\s+NOT\s+EXISTS)",
        "CREATE INDEX IF NOT EXISTS",
        result,
    )
    return result


def split_sql_statements(sql: str) -> List[str]:
    """按分号拆分 DDL 语句（SQLite DDL 无存储过程，无需复杂解析）。"""
    return [statement.strip() for statement in sql.split(";") if statement.strip()]


def now_ms() -> int:
    """当前 Unix 毫秒时间戳。"""
    return int(time.time() * 1000)


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_load(value: Optional[str], default: Any = None) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default



def _json_any(value: Any, default: Any = None) -> Any:
    """JSON 列读取：兼容 SQLite 的 JSON 文本与 PostgreSQL 已解码的 dict/list。"""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    return _json_load(value, default)


# ======================================================================
# PostgreSQL 后端（2026-12-05，P2）：与 SQLite 共用同一套 Database 方法
# - 连接：线程本地 psycopg 连接，search_path=<schema>,public
# - 方言：? -> %s；INSERT OR IGNORE/REPLACE -> ON CONFLICT；PRAGMA 走 schema_meta
# - 行：dict 兼容 sqlite3.Row 的 row["col"] 与 row[0] 两种取法
# ======================================================================

try:  # sqlite-only 环境（如开发机旧 venv）不必安装 psycopg
    import psycopg  # type: ignore
    from psycopg.rows import dict_row  # type: ignore
except Exception:  # pragma: no cover
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore


PG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY, ts BIGINT NOT NULL, node_id TEXT NOT NULL, box_id TEXT NOT NULL,
  type TEXT NOT NULL, trigger TEXT NOT NULL, score DOUBLE PRECISION NOT NULL,
  clip_ref TEXT NOT NULL, duration_ms INTEGER NOT NULL, energy_db DOUBLE PRECISION,
  payload TEXT NOT NULL, created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_node ON events(node_id, ts);
CREATE TABLE IF NOT EXISTS clues (
  clue_id TEXT PRIMARY KEY, ts BIGINT NOT NULL, node_id TEXT NOT NULL, room TEXT,
  risk_dir TEXT NOT NULL, confidence TEXT NOT NULL, level INTEGER NOT NULL,
  status TEXT NOT NULL, suggested_action TEXT, is_conclusion INTEGER NOT NULL DEFAULT 0,
  model_tag TEXT, chair_summary TEXT, round INTEGER NOT NULL DEFAULT 1,
  event_ids TEXT NOT NULL, review_result TEXT, risk_bearing INTEGER NOT NULL DEFAULT 0,
  demo_score INTEGER NOT NULL DEFAULT 0, demo_kw1 INTEGER NOT NULL DEFAULT 0,
  demo_kw2 INTEGER NOT NULL DEFAULT 0, demo_emo INTEGER NOT NULL DEFAULT 0,
  reviewed_by TEXT, reviewed_at BIGINT, created_at BIGINT NOT NULL,
  -- 判级 v3：上下文/音频/复核状态/会话/演示标记
  context_refs JSONB, audio_ref TEXT, grade_status TEXT, session_id TEXT,
  demo INTEGER NOT NULL DEFAULT 0,
  -- F-002：统一解释对象 ExplainV1（JSONB；旧库由 ALTER 补列）
  explain JSONB
);
CREATE INDEX IF NOT EXISTS idx_clues_ts ON clues(ts DESC);
CREATE INDEX IF NOT EXISTS idx_clues_level ON clues(level, status);
CREATE TABLE IF NOT EXISTS suppressed (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ts BIGINT NOT NULL,
  node_id TEXT NOT NULL, room TEXT, reason TEXT NOT NULL, terms TEXT NOT NULL,
  transcript TEXT, kws TEXT, created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_suppressed_ts ON suppressed(ts DESC);
CREATE INDEX IF NOT EXISTS idx_suppressed_node ON suppressed(node_id, ts DESC);
CREATE TABLE IF NOT EXISTS evidence (
  eid TEXT PRIMARY KEY, clue_id TEXT NOT NULL REFERENCES clues(clue_id),
  modality TEXT NOT NULL, etype TEXT NOT NULL, proposition TEXT NOT NULL,
  reliability DOUBLE PRECISION NOT NULL, audio_seg TEXT, video_seg TEXT, created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_clue ON evidence(clue_id);
CREATE TABLE IF NOT EXISTS votes (
  clue_id TEXT NOT NULL REFERENCES clues(clue_id), round INTEGER NOT NULL,
  reviewer TEXT NOT NULL, decision TEXT NOT NULL, conf DOUBLE PRECISION NOT NULL,
  reason TEXT NOT NULL, objection TEXT, resolved INTEGER NOT NULL DEFAULT 0,
  created_at BIGINT NOT NULL, PRIMARY KEY (clue_id, round, reviewer)
);
CREATE TABLE IF NOT EXISTS ledger (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ts BIGINT NOT NULL,
  clue_id TEXT NOT NULL, level INTEGER NOT NULL, action TEXT NOT NULL,
  actor TEXT, detail TEXT, created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_ts ON ledger(ts DESC);
CREATE TABLE IF NOT EXISTS rules (
  version TEXT PRIMARY KEY, kind TEXT NOT NULL, content TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 0, published_at BIGINT NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ts BIGINT NOT NULL,
  actor TEXT NOT NULL, op TEXT NOT NULL, target TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts DESC);
CREATE TABLE IF NOT EXISTS staff (
  staff_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, phone TEXT,
  on_duty INTEGER NOT NULL DEFAULT 1, created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
  device_id TEXT PRIMARY KEY, staff_id TEXT NOT NULL REFERENCES staff(staff_id),
  platform TEXT NOT NULL, token TEXT NOT NULL UNIQUE, last_seen BIGINT, created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS pushes (
  push_id TEXT PRIMARY KEY, clue_id TEXT NOT NULL, level INTEGER NOT NULL,
  target TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL,
  created_at BIGINT NOT NULL, acked_at BIGINT, acked_by TEXT,
  escalated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pushes_status ON pushes(status, level, created_at);
CREATE TABLE IF NOT EXISTS acks (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, push_id TEXT NOT NULL,
  staff_id TEXT NOT NULL, action TEXT NOT NULL, note TEXT, ts BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
  user_id TEXT PRIMARY KEY, police_id TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  phone TEXT, role TEXT NOT NULL, staff_id TEXT, room_scope TEXT,
  password_hash TEXT NOT NULL, status INTEGER NOT NULL DEFAULT 1,
  last_login_at BIGINT, created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_police ON users(police_id);
CREATE TABLE IF NOT EXISTS transcripts (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, node_id TEXT NOT NULL,
  ts BIGINT NOT NULL, text TEXT NOT NULL, emotion_label TEXT,
  emotion_score DOUBLE PRECISION, emotion_detail TEXT, created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transcripts_node_ts ON transcripts(node_id, ts);
"""

# INSERT OR REPLACE 迁移到 PG 时需要的冲突键
PG_PK = {
    "evidence": ["eid"],
    "votes": ["clue_id", "round", "reviewer"],
    "rules": ["version"],
}


class _CompatRow(Mapping):
    """同时支持 row["col"] 与 row[0]（sqlite3.Row 的两种用法）。

    用位置元组 + 名称映射实现：PG 里 SELECT SUM(a), SUM(b) 这类未命名列
    的列名会重复，dict 行工厂会丢列，这里按位置保留。
    """

    def __init__(self, columns: List[str], values: Any) -> None:
        self._values = tuple(values or ())
        self._map: Dict[str, Any] = {}
        for index, name in enumerate(columns):
            if name not in self._map and index < len(self._values):
                self._map[name] = self._values[index]

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def __iter__(self):
        return iter(self._map)

    def __len__(self) -> int:
        return len(self._map)

    def __repr__(self) -> str:
        return "CompatRow(%r)" % (self._map,)


def _pg_row_factory(cursor: Any) -> Any:
    columns = [getattr(col, "name", "") for col in (cursor.description or [])]
    return lambda values: _CompatRow(columns, values)


_RE_INSERT_IGNORE = re.compile(r"(?is)^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)")
_RE_INSERT_REPLACE = re.compile(
    r"(?is)^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)"
)


def translate_sql_for_pg(sql: str) -> str:
    """把 SQLite 方言 SQL 转成 PostgreSQL 可执行形式（仅覆盖本仓库实际用法）。"""
    text = sql.strip()
    match = _RE_INSERT_REPLACE.match(text)
    if match:
        table = match.group(1)
        columns = [c.strip() for c in match.group(2).split(",") if c.strip()]
        pk = PG_PK.get(table, [])
        rest = text[match.end():]
        new = "INSERT INTO %s (%s)%s" % (table, ", ".join(columns), rest)
        if not pk:
            return (new.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING").replace("?", "%s")
        updates = [c for c in columns if c not in pk]
        if not updates:
            return (new.rstrip().rstrip(";") + " ON CONFLICT (%s) DO NOTHING" % ", ".join(pk)).replace("?", "%s")
        sets = ", ".join("%s = EXCLUDED.%s" % (c, c) for c in updates)
        return (
            new.rstrip().rstrip(";") + " ON CONFLICT (%s) DO UPDATE SET %s" % (", ".join(pk), sets)
        ).replace("?", "%s")
    match = _RE_INSERT_IGNORE.match(text)
    if match:
        table = match.group(1)
        rest = text[match.end():]
        return (
            ("INSERT INTO %s%s" % (table, rest)).rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        ).replace("?", "%s")
    return text.replace("?", "%s")


class _PGConn:
    """psycopg 连接薄封装：execute 自动做 SQLite->PG 方言转换。"""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: Any = ()) -> Any:
        return self._conn.execute(translate_sql_for_pg(sql), tuple(params or ()))

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    @property
    def raw(self) -> Any:
        return self._conn

class Database:
    """持久层：SQLite（默认）或 PostgreSQL；每个线程一条连接，写事务串行化。"""

    def __init__(
        self,
        path: str = "data/wscf.db",
        backend: str = "sqlite",
        dsn: str = "",
        schema: str = "core",
    ) -> None:
        self.backend = "postgres" if str(backend).lower() in ("postgres", "postgresql", "pg") else "sqlite"
        self.path = str(Path(path))
        self.dsn = str(dsn or "")
        self.schema = str(schema or "core")
        if self.backend == "postgres":
            if not self.dsn:
                raise SchemaError("backend=postgres 需要 db.dsn（如 postgresql://user:pass@host:5432/db）")
            if psycopg is None:
                raise SchemaError("backend=postgres 需要安装 psycopg（pip install 'psycopg[binary]'）")
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._init_lock = threading.Lock()
        self._initialized = False
        self.init()

    # ---------- 连接与建表 ----------

    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        if self.backend == "postgres":
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.schema):
                raise SchemaError("非法 schema 名: %r" % self.schema)
            # autocommit=True：读查询不留下 idle-in-transaction（否则会持锁阻塞 DDL/运维）；
            # 写路径由 _tx() 里的 conn.raw.transaction() 显式控制事务。
            raw = psycopg.connect(
                self.dsn,
                autocommit=True,
                row_factory=_pg_row_factory,
                options="-c search_path=%s,public -c statement_timeout=30000" % self.schema,
            )
            conn = _PGConn(raw)
        else:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path, timeout=30, isolation_level=None, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
        self._local.conn = conn
        return conn

    def init(self) -> None:
        """初始化 schema；可重复执行，重启不会因表已存在而崩溃。

        使用逐条 DDL + 显式事务（sqlite3.executescript 会先隐式提交，无法保证回滚），
        并用 PRAGMA user_version 做版本守卫；版本高于当前代码时拒绝启动，避免旧代码写坏新库。
        """
        with self._init_lock:
            if self._initialized:
                return
            if self.backend == "postgres":
                self._init_pg()
                self._seed_users()
                self._initialized = True
                return
            conn = self._conn()
            try:
                with self._write_lock:
                    stored_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    if stored_version > SCHEMA_VERSION:
                        raise SchemaError(
                            "数据库 schema 版本 %d 高于当前程序支持的 %d：%s"
                            % (stored_version, SCHEMA_VERSION, self.path)
                        )
                    statements = split_sql_statements(idempotent_schema_sql())
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in statements:
                            conn.execute(statement)
                        # 旧库补列（幂等）：clues.risk_bearing 用于累计积分，只统计带风险证据的线索
                        clue_columns = {
                            row[1] for row in conn.execute("PRAGMA table_info(clues)")
                        }
                        if "risk_bearing" not in clue_columns:
                            conn.execute(
                                "ALTER TABLE clues ADD COLUMN risk_bearing INTEGER NOT NULL DEFAULT 0"
                            )
                        # v8：演示记分列
                        if "demo_score" not in clue_columns:
                            conn.execute(
                                "ALTER TABLE clues ADD COLUMN demo_score INTEGER NOT NULL DEFAULT 0"
                            )
                        # v9：记分明细（关键词分与情绪分分开累计，避免跨类连坐）
                        for col in ("demo_kw1", "demo_kw2", "demo_emo"):
                            if col not in clue_columns:
                                conn.execute(
                                    "ALTER TABLE clues ADD COLUMN %s INTEGER NOT NULL DEFAULT 0" % col
                                )
                        # v11（判级 v3）：上下文/音频/复核状态/会话/演示标记
                        for col, ddl in (
                            ("context_refs", "TEXT"),
                            ("audio_ref", "TEXT"),
                            ("grade_status", "TEXT"),
                            ("session_id", "TEXT"),
                            ("demo", "INTEGER NOT NULL DEFAULT 0"),
                            ("explain", "TEXT"),
                        ):
                            if col not in clue_columns:
                                conn.execute("ALTER TABLE clues ADD COLUMN %s %s" % (col, ddl))
                        # v10：transcripts 增加 emotion_detail（旧库补列）
                        transcript_columns = {
                            row[1] for row in conn.execute("PRAGMA table_info(transcripts)")
                        }
                        if "emotion_detail" not in transcript_columns:
                            conn.execute("ALTER TABLE transcripts ADD COLUMN emotion_detail TEXT")
                        # v6：users 增加 staff_id / room_scope（旧库补列）
                        user_columns = {
                            row[1] for row in conn.execute("PRAGMA table_info(users)")
                        }
                        if "staff_id" not in user_columns:
                            conn.execute("ALTER TABLE users ADD COLUMN staff_id TEXT")
                        if "room_scope" not in user_columns:
                            conn.execute("ALTER TABLE users ADD COLUMN room_scope TEXT")
                        conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
                        conn.execute("COMMIT")
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise
            except SchemaError:
                raise
            except Exception as exc:
                logger.error(
                    "初始化 SQLite schema 失败 path=%s: %s；可能是 schema 版本不匹配或数据库损坏，"
                    "建议先备份该文件后删除重建",
                    self.path,
                    exc,
                )
                raise SchemaError(
                    "初始化 SQLite schema 失败 (%s): %s；请备份该文件后删除重建" % (self.path, exc)
                ) from exc
            self._seed_users()
            self._initialized = True

    def _init_pg(self) -> None:
        """PostgreSQL 初始化：建 schema、幂等 DDL、schema_meta 版本守卫。"""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.schema):
            raise SchemaError("非法 schema 名: %r" % self.schema)
        raw = psycopg.connect(self.dsn, autocommit=True)
        try:
            raw.execute("CREATE SCHEMA IF NOT EXISTS %s" % self.schema)
            raw.execute("SET search_path TO %s, public" % self.schema)
            for statement in [s.strip() for s in PG_SCHEMA_SQL.split(";") if s.strip()]:
                raw.execute(statement)
            # v11（判级 v3）旧库补列（幂等）
            for col, ddl in (
                ("context_refs", "JSONB"),
                ("audio_ref", "TEXT"),
                ("grade_status", "TEXT"),
                ("session_id", "TEXT"),
                ("demo", "INTEGER NOT NULL DEFAULT 0"),
                ("explain", "JSONB"),
            ):
                raw.execute(
                    "ALTER TABLE clues ADD COLUMN IF NOT EXISTS %s %s" % (col, ddl)
                )
            row = raw.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                raw.execute(
                    "INSERT INTO schema_meta(key, value) VALUES ('schema_version', %s)",
                    (str(SCHEMA_VERSION),),
                )
            else:
                stored = int(row[0])
                if stored > SCHEMA_VERSION:
                    raise SchemaError(
                        "数据库 schema 版本 %d 高于当前程序支持的 %d：%s/%s"
                        % (stored, SCHEMA_VERSION, self.schema, self.dsn.split("@")[-1])
                    )
                if stored < SCHEMA_VERSION:
                    raw.execute(
                        "UPDATE schema_meta SET value = %s WHERE key = 'schema_version'",
                        (str(SCHEMA_VERSION),),
                    )
        finally:
            raw.close()

    def close(self) -> None:
        """关闭当前线程连接（测试/优雅退出用）。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None
        self._initialized = False

    def schema_version(self) -> int:
        """返回数据库当前 schema 版本（SQLite=PRAGMA，PostgreSQL=schema_meta）。"""
        if self.backend == "postgres":
            row = self._conn().execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            return int(row["value"]) if row is not None else 0
        return int(self._conn().execute("PRAGMA user_version").fetchone()[0])

    @contextmanager
    def _tx(self) -> Iterable[Any]:
        conn = self._conn()
        if self.backend == "postgres":
            with self._write_lock:
                with conn.raw.transaction():
                    yield conn
            return
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    # ---------- 用户与登录 ----------

    def _seed_users(self) -> None:
        """初始化 3 个固定账号（仅当表为空时写入，密码 123456）。"""
        from app import auth

        with self._tx() as conn:
            count = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            if count:
                # 老库升级：回填 staff_id / room_scope，并补齐 staff 推送身份
                self._backfill_users(conn)
                return
            now = now_ms()
            # 登录角色 -> 推送角色（打通两套体系）
            push_roles = {
                "root": "command_center",
                "leader": "shift_leader",
                "officer": "duty_officer",
            }
            # officer 默认监区（演示用；正式部署按监室配置）
            room_scopes = {"officer": "cell-07"}
            for index, item in enumerate(auth.SEED_USERS, start=1):
                staff_id = item["police_id"]
                conn.execute(
                    "INSERT INTO users (user_id, police_id, name, phone, role, staff_id, "
                    "room_scope, password_hash, status, created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
                    (
                        "U-%06d" % index,
                        item["police_id"],
                        item["name"],
                        item["phone"],
                        item["role"],
                        staff_id,
                        room_scopes.get(item["role"]),
                        auth.hash_password(auth.DEFAULT_PASSWORD),
                        now,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO staff (staff_id, name, role, phone, on_duty, created_at) "
                    "VALUES (?,?,?,?,1,?)",
                    (
                        staff_id,
                        item["name"],
                        push_roles.get(item["role"], item["role"]),
                        item["phone"],
                        now,
                    ),
                )
            logger.info("已初始化 %d 个默认账号（含 staff 推送身份；密码 %s，请尽快修改）", len(auth.SEED_USERS), auth.DEFAULT_PASSWORD)

    @staticmethod
    def _backfill_users(conn) -> None:
        """老库升级：给已有账号补 staff_id/room_scope 与 staff 推送身份（幂等）。"""
        from app import auth

        push_roles = {
            "root": "command_center",
            "leader": "shift_leader",
            "officer": "duty_officer",
        }
        room_scopes = {"officer": "cell-07"}
        now = now_ms()
        for item in auth.SEED_USERS:
            row = conn.execute(
                "SELECT user_id, staff_id, room_scope FROM users WHERE police_id = ?",
                (item["police_id"],),
            ).fetchone()
            if row is None:
                continue
            staff_id = row[1] or item["police_id"]
            room_scope = row[2] or room_scopes.get(item["role"])
            conn.execute(
                "UPDATE users SET staff_id = ?, room_scope = ? WHERE user_id = ?",
                (staff_id, room_scope, row[0]),
            )
            conn.execute(
                "INSERT OR IGNORE INTO staff (staff_id, name, role, phone, on_duty, created_at) "
                "VALUES (?,?,?,?,1,?)",
                (
                    staff_id,
                    item["name"],
                    push_roles.get(item["role"], item["role"]),
                    item["phone"],
                    now,
                ),
            )

    def get_user_by_police_id(self, police_id: str) -> Optional[Dict[str, Any]]:
        """按警号查用户。"""
        row = self._conn().execute(
            "SELECT * FROM users WHERE police_id = ?", (str(police_id or "").strip(),)
        ).fetchone()
        return dict(row) if row else None

    def list_users(self) -> List[Dict[str, Any]]:
        """列出全部账号（不含密码哈希）。"""
        rows = self._conn().execute(
            "SELECT user_id, police_id, name, phone, role, staff_id, room_scope, status, "
            "last_login_at, created_at FROM users ORDER BY user_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def add_transcript(
        self,
        node_id: str,
        ts: int,
        text: str,
        emotion_label: str = "",
        emotion_score: float = 0.0,
        emotion_detail: Optional[str] = None,
    ) -> None:
        """记录片段转写（演示模式全量，供大屏实时显示）。

        emotion_detail：情绪五分类倾向的 JSON 字符串（可为 None），
        由 app.emotion_profile 生成，大屏/后台按需解析展示。
        """
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO transcripts (node_id, ts, text, emotion_label, emotion_score, "
                "emotion_detail, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    str(node_id or ""),
                    int(ts),
                    str(text or ""),
                    str(emotion_label or ""),
                    float(emotion_score or 0.0),
                    emotion_detail,
                    now_ms(),
                ),
            )

    def mark_message_scene_excluded(
        self, node_id: str, ts: int, text: str
    ) -> int:
        """场景外消息落 public.message.category（不改表；SQLite 测试环境无 message 表则跳过）。

        P1 场景门控：excluded 消息不建线索，但大屏需要灰显；中心的 PG 与门户共库，
        直接更新 public.message 的 category/category_zh（复用现有字段）。
        """
        if self.backend != "postgres":
            return 0
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "UPDATE public.message SET category = %s, category_zh = %s "
                    "WHERE node_id = %s AND ts = %s AND text = %s",
                    ("scene_excluded", "场景外", str(node_id or ""), int(ts), str(text or "")),
                )
                return int(getattr(row, "rowcount", 0) or 0)
        except Exception as exc:  # 场景灰显失败不能影响判级/消息
            logger.warning("场景外消息标记失败（忽略）: %s", exc)
            return 0

    def list_recent_transcripts(
        self, limit: int = 50, node_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """最近转写（新的在前）。"""
        sql = "SELECT * FROM transcripts"
        params: List[Any] = []
        if node_id:
            sql += " WHERE node_id = ?"
            params.append(str(node_id))
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(int(limit))
        return [dict(row) for row in self._conn().execute(sql, params).fetchall()]

    def count_transcripts_since(self, node_id: str, since_ms: int, needle: str) -> int:
        """统计窗口内该节点转写里包含 needle 的条数（用于短语交替忽略）。

        只读查询；needle 做 LIKE 转义（% / _ / 转义符本身），空 needle 返回 0。
        """
        target = str(needle or "")
        if not target:
            return 0
        escaped = (
            target.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        row = self._conn().execute(
            "SELECT COUNT(*) FROM transcripts "
            "WHERE node_id = ? AND ts >= ? AND text LIKE ? ESCAPE '\\'",
            (str(node_id or ""), int(since_ms), "%" + escaped + "%"),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def list_transcript_texts_since(
        self, node_id: str, since_ms: int, limit: int = 400
    ) -> List[str]:
        """窗口内该节点的转写文本列表（新的在前），供"忽略标点"的短语计数使用。

        SQL LIKE 做不了标点归一化，所以把窗口内文本取回来在 Python 侧归一化后比对；
        300 s 窗口约 75 条，limit 默认 400 足够。
        """
        rows = self._conn().execute(
            "SELECT text FROM transcripts WHERE node_id = ? AND ts >= ? "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (str(node_id or ""), int(since_ms), max(1, int(limit))),
        ).fetchall()
        return [str(row[0] or "") for row in rows]

    def sum_demo_points(self, node_id: str, since_ms: int) -> Dict[str, int]:
        """窗口内该节点的分类记分（一级词/二级词/情绪分开累计）。"""
        row = self._conn().execute(
            "SELECT COALESCE(SUM(demo_kw1),0), COALESCE(SUM(demo_kw2),0), "
            "COALESCE(SUM(demo_emo),0) FROM clues WHERE node_id=? AND ts>=?",
            (str(node_id), int(since_ms)),
        ).fetchone()
        return {"kw1": int(row[0] or 0), "kw2": int(row[1] or 0), "emo": int(row[2] or 0)}

    def sum_demo_score(self, node_id: str, since_ms: int) -> int:
        """窗口内该节点的演示记分总和（关键词/情绪加分制）。"""
        row = self._conn().execute(
            "SELECT COALESCE(SUM(demo_score),0) FROM clues WHERE node_id=? AND ts>=?",
            (str(node_id), int(since_ms)),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def count_emotion_l3(self, node_id: str, since_ms: int) -> int:
        """统计窗口内该节点带情绪证据的 L3 线索数（演示模式情绪高频升级用）。"""
        row = self._conn().execute(
            "SELECT COUNT(DISTINCT c.clue_id) FROM clues c "
            "JOIN evidence e ON e.clue_id = c.clue_id "
            "WHERE c.node_id = ? AND c.level = 3 AND c.ts >= ? "
            "AND e.modality = 'emotion'",
            (str(node_id), int(since_ms)),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def touch_user_login(self, user_id: str) -> None:
        """记录最近登录时间。"""
        with self._tx() as conn:
            conn.execute("UPDATE users SET last_login_at = ? WHERE user_id = ?", (now_ms(), user_id))

    # ---------- 事件 ----------


    def insert_event(self, event: Dict[str, Any], raw: Optional[Dict[str, Any]] = None) -> bool:
        """写入原始事件，重复 event_id 幂等忽略；返回是否新插入。"""
        audio = event.get("audio") or {}
        payload = raw if raw is not None else event
        try:
            with self._tx() as conn:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO events
                       (event_id, ts, node_id, box_id, type, trigger, score,
                        clip_ref, duration_ms, energy_db, payload, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(event["event_id"]),
                        int(event["ts"]),
                        str(event["node_id"]),
                        str(event["box_id"]),
                        str(event["type"]),
                        str(event.get("trigger", "")),
                        float(event.get("score", 0.0)),
                        str(audio.get("clip_ref", "")),
                        int(audio.get("duration_ms", 0) or 0),
                        audio.get("energy_db"),
                        _json_dump(payload),
                        now_ms(),
                    ),
                )
                return cur.rowcount > 0
        except sqlite3.IntegrityError:
            return False

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute(
            "SELECT * FROM events WHERE event_id=?", (event_id,)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["payload"] = _json_load(data.get("payload"), {})
        return data

    def get_events(self, event_ids: List[str]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for event_id in event_ids or []:
            found = self.get_event(str(event_id))
            if found:
                items.append(found)
        return items

    def last_event_ts(self) -> Optional[int]:
        row = self._conn().execute("SELECT MAX(ts) AS ts FROM events").fetchone()
        return int(row["ts"]) if row and row["ts"] is not None else None

    # ---------- 线索 / 证据 / 投票 ----------

    def _next_clue_id(self, conn: Any) -> str:
        # 只认 C-000123 形式；历史/测试里出现过 C-DW-TEST2 这类非规范 id，
        # 直接按字典序取最大会解析出错误序号导致 UNIQUE 冲突。
        rows = conn.execute("SELECT clue_id FROM clues ORDER BY clue_id DESC LIMIT 50").fetchall()
        seq = 1
        for row in rows:
            match = re.fullmatch(r"C-([0-9]+)", str(row["clue_id"]))
            if match:
                seq = int(match.group(1)) + 1
                break
        return "C-%06d" % seq

    def clue_exists(self, clue_id: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM clues WHERE clue_id=?", (clue_id,)
        ).fetchone()
        return row is not None

    def find_clue_by_event(self, event_id: str) -> Optional[str]:
        """按来源事件查已生成线索，用于 /v1/events 幂等重放。"""
        if self.backend == "postgres":
            sql = (
                """SELECT clues.clue_id FROM clues, jsonb_array_elements_text(clues.event_ids::jsonb) AS je
                   WHERE je.value = ? ORDER BY clues.ts DESC LIMIT 1"""
            )
        else:
            sql = (
                """SELECT clues.clue_id FROM clues, json_each(clues.event_ids)
                   WHERE json_each.value = ? ORDER BY clues.ts DESC LIMIT 1"""
            )
        row = self._conn().execute(sql, (str(event_id),)).fetchone()
        return str(row["clue_id"]) if row else None

    def _jsonb_param(self, value: Any) -> Any:
        """JSONB 列的参数值：PG 用 psycopg Json 适配（避免 text->jsonb 无隐式转换），
        SQLite 存 JSON 文本。"""
        if value is None:
            return None
        if self.backend == "postgres" and psycopg is not None:
            try:
                from psycopg.types.json import Json

                return Json(value)
            except Exception:  # pragma: no cover - psycopg 版本差异兜底
                return _json_dump(value)
        return _json_dump(value)

    def create_clue(
        self,
        clue: Dict[str, Any],
        evidence: List[Dict[str, Any]],
        votes: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """事务内写入线索、证据、三员投票与首条台账，返回契约 §5 结构。"""
        created_at = now_ms()
        with self._tx() as conn:
            clue_id = str(clue.get("clue_id") or self._next_clue_id(conn))
            # F-002：ExplainV1 是运行时事实，落库；clue_id 由本层生成，回填进对象。
            explain_value = clue.get("explain")
            if isinstance(explain_value, dict) and not explain_value.get("clue_id"):
                explain_value = dict(explain_value)
                explain_value["clue_id"] = clue_id
            conn.execute(
                """INSERT INTO clues
                   (clue_id, ts, node_id, room, risk_dir, confidence, level, status,
                    suggested_action, is_conclusion, model_tag, chair_summary, round,
                    event_ids, review_result, risk_bearing, demo_score,
                    demo_kw1, demo_kw2, demo_emo, reviewed_by,
                    reviewed_at, created_at,
                    context_refs, audio_ref, grade_status, session_id, demo, explain)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    clue_id,
                    int(clue.get("ts", created_at)),
                    str(clue.get("node_id", "")),
                    clue.get("room"),
                    str(clue.get("risk_dir", "none")),
                    str(clue.get("confidence", "low")),
                    int(clue.get("level", 3)),
                    str(clue.get("status", "new")),
                    clue.get("suggested_action"),
                    0,  # is_conclusion 恒为 0
                    clue.get("model_tag"),
                    clue.get("chair_summary"),
                    int(clue.get("round", 1)),
                    _json_dump(clue.get("event_ids", [])),
                    clue.get("review_result"),
                    1 if clue.get("risk_bearing") else 0,
                    int(clue.get("demo_score") or 0),
                    int(clue.get("demo_kw1") or 0),
                    int(clue.get("demo_kw2") or 0),
                    int(clue.get("demo_emo") or 0),
                    clue.get("reviewed_by"),
                    clue.get("reviewed_at"),
                    created_at,
                    _json_dump(clue.get("context_refs")) if clue.get("context_refs") is not None else None,
                    clue.get("audio_ref"),
                    clue.get("grade_status"),
                    clue.get("session_id"),
                    1 if clue.get("demo") else 0,
                    self._jsonb_param(explain_value),
                ),
            )
            for item in evidence:
                conn.execute(
                    """INSERT OR REPLACE INTO evidence
                       (eid, clue_id, modality, etype, proposition, reliability,
                        audio_seg, video_seg, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        str(item["eid"]),
                        clue_id,
                        str(item["modality"]),
                        str(item["etype"]),
                        str(item["proposition"]),
                        float(item.get("reliability", 0.5)),
                        (item.get("raw_ref") or {}).get("audio_seg"),
                        (item.get("raw_ref") or {}).get("video_seg"),
                        created_at,
                    ),
                )
            for vote in votes:
                conn.execute(
                    """INSERT OR REPLACE INTO votes
                       (clue_id, round, reviewer, decision, conf, reason, objection,
                        resolved, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        clue_id,
                        int(vote.get("round", 1)),
                        str(vote["reviewer"]),
                        str(vote["decision"]),
                        float(vote.get("conf", 0.0)),
                        str(vote.get("reason", "")),
                        vote.get("objection"),
                        int(vote.get("resolved", 0)),
                        created_at,
                    ),
                )
            level = int(clue.get("level", 3))
            # L3 只做统计，不进台账（architecture §6.2）；L1/L2 才落 created 记录
            if level == 1:
                conn.execute(
                    """INSERT INTO ledger (ts, clue_id, level, action, actor, detail, created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (int(clue.get("ts", created_at)), clue_id, level, "created", "pipeline",
                     "L1 线索生成，触发告警", created_at),
                )
            elif level == 2:
                conn.execute(
                    """INSERT INTO ledger (ts, clue_id, level, action, actor, detail, created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (int(clue.get("ts", created_at)), clue_id, level, "created", "pipeline",
                     "L2 线索入库，进入复核队列", created_at),
                )
        return self.get_clue(clue_id)  # type: ignore[return-value]

    def list_clues(
        self,
        level: Optional[int] = None,
        status: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        sql = [
            "SELECT clue_id, ts, node_id, room, risk_dir, confidence, level, status,",
            "suggested_action, is_conclusion, model_tag, round, reviewed_by, reviewed_at, created_at",
            "FROM clues WHERE 1=1",
        ]
        params: List[Any] = []
        if level is not None:
            sql.append("AND level=?")
            params.append(int(level))
        if status:
            sql.append("AND status=?")
            params.append(str(status))
        if start_ms is not None:
            sql.append("AND ts>=?")
            params.append(int(start_ms))
        if end_ms is not None:
            sql.append("AND ts<=?")
            params.append(int(end_ms))
        sql.append("ORDER BY ts DESC, clue_id DESC LIMIT ? OFFSET ?")
        params.extend([max(1, int(limit)), max(0, int(offset))])
        rows = self._conn().execute(" ".join(sql), params).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["is_conclusion"] = False
            items.append(item)
        return items

    def list_clues_slim(
        self, since_ms: int, limit: int = 400
    ) -> List[Dict[str, Any]]:
        """只取 C 栏需要的列：clue_id, ts, node_id, room, risk_dir, level, status；带 ts 下界。

        与 list_clues 同序（ts DESC, clue_id DESC）的"窗口内最近 N 条"：ts 下界在 SQL 侧裁剪
        （走 idx_clues_ts），不 SELECT 无关列；分类/计数/限额/排序仍由调用方在 Python 侧完成。
        """
        rows = self._conn().execute(
            "SELECT clue_id, ts, node_id, room, risk_dir, level, status "
            "FROM clues WHERE ts >= ? ORDER BY ts DESC, clue_id DESC LIMIT ?",
            (int(since_ms), max(1, int(limit))),
        ).fetchall()
        return [dict(row) for row in rows]

    def last_seen_by_node(self, since_ms: int) -> Dict[str, int]:
        """各节点在 since_ms 之后最近一条线索的时间（毫秒）；无活动的节点不出现。

        一条 GROUP BY 替代"取回 N 行再逐条比较"的 Python 侧统计（A 栏最近活动用）。
        """
        rows = self._conn().execute(
            "SELECT node_id, MAX(ts) AS last_ts FROM clues WHERE ts >= ? GROUP BY node_id",
            (int(since_ms),),
        ).fetchall()
        return {str(row["node_id"]): int(row["last_ts"] or 0) for row in rows}

    def count_clues(
        self,
        level: Optional[int] = None,
        status: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
    ) -> int:
        sql = ["SELECT COUNT(1) AS n FROM clues WHERE 1=1"]
        params: List[Any] = []
        if level is not None:
            sql.append("AND level=?")
            params.append(int(level))
        if status:
            sql.append("AND status=?")
            params.append(str(status))
        if start_ms is not None:
            sql.append("AND ts>=?")
            params.append(int(start_ms))
        if end_ms is not None:
            sql.append("AND ts<=?")
            params.append(int(end_ms))
        row = self._conn().execute(" ".join(sql), params).fetchone()
        return int(row["n"]) if row else 0

    def get_clue(
        self, clue_id: str, include_event_ids: bool = False
    ) -> Optional[Dict[str, Any]]:
        conn = self._conn()
        row = conn.execute("SELECT * FROM clues WHERE clue_id=?", (clue_id,)).fetchone()
        if row is None:
            return None
        clue = dict(row)
        clue["is_conclusion"] = False
        if include_event_ids:
            clue["event_ids"] = _json_load(clue.get("event_ids"), [])
        else:
            clue.pop("event_ids", None)
        clue["round"] = int(clue.get("round", 1))
        clue["context_refs"] = _json_load(clue.get("context_refs"), None)
        clue["explain"] = _json_any(clue.get("explain"), None)
        clue["demo"] = bool(int(clue.get("demo") or 0))
        clue["grade_status"] = clue.get("grade_status") or "pending"

        evidence_rows = conn.execute(
            "SELECT * FROM evidence WHERE clue_id=? ORDER BY created_at, eid", (clue_id,)
        ).fetchall()
        clue["evidence"] = [
            {
                "eid": item["eid"],
                "modality": item["modality"],
                "etype": item["etype"],
                "proposition": item["proposition"],
                "reliability": float(item["reliability"]),
                "raw_ref": {
                    "audio_seg": item["audio_seg"],
                    "video_seg": item["video_seg"],
                },
            }
            for item in evidence_rows
        ]

        vote_rows = conn.execute(
            "SELECT * FROM votes WHERE clue_id=? ORDER BY round, reviewer", (clue_id,)
        ).fetchall()
        votes: Dict[str, Any] = {"round": clue["round"], "objections": [],
                                 "chair_summary": clue.get("chair_summary") or ""}
        decisions = {
            "a": {"decision": "abstain", "conf": 0.0, "reason": "未投票"},
            "b": {"decision": "abstain", "conf": 0.0, "reason": "未投票"},
            "c": {"decision": "abstain", "conf": 0.0, "reason": "未投票"},
        }
        for item in vote_rows:
            reviewer = str(item["reviewer"])
            decisions[reviewer] = {
                "decision": item["decision"],
                "conf": float(item["conf"]),
                "reason": item["reason"],
            }
            if item["decision"] == "oppose" and item["objection"] and not int(item["resolved"]):
                votes["objections"].append(
                    {"reviewer": reviewer, "reason": item["reason"]}
                )
        votes["reviewer_a"] = decisions["a"]
        votes["reviewer_b"] = decisions["b"]
        votes["reviewer_c"] = decisions["c"]
        clue["votes"] = votes
        return clue

    # ---------- 对话级批注（R7：写入 core.clues.explain.dialog_annotation） ----------

    def list_clues_for_session_window(
        self, session_id: str, start_ms: int, end_ms: int
    ) -> List[Dict[str, Any]]:
        """会话在 [start_ms, end_ms] 窗口内的线索（含 explain，用于批注触发/幂等）。"""
        rows = self._conn().execute(
            "SELECT clue_id, ts, level, explain FROM clues "
            "WHERE session_id=? AND ts>=? AND ts<=? ORDER BY ts, clue_id",
            (str(session_id), int(start_ms), int(end_ms)),
        ).fetchall()
        return [
            {
                "clue_id": str(row["clue_id"]),
                "ts": int(row["ts"] or 0),
                "level": int(row["level"] or 3),
                "explain": _json_any(row["explain"], None),
            }
            for row in rows
        ]

    def get_clue_explain(self, clue_id: str) -> Optional[Dict[str, Any]]:
        """只取 explain 列（对话批注合并写回用；线索不存在返回 None）。"""
        row = self._conn().execute(
            "SELECT explain FROM clues WHERE clue_id=?", (str(clue_id),)
        ).fetchone()
        if row is None:
            return None
        value = _json_any(row["explain"], {})
        return value if isinstance(value, dict) else {}

    def update_clue_explain(self, clue_id: str, explain: Dict[str, Any]) -> bool:
        """整体写回 explain（对话批注只合并 explain 字段，不改判级/推送/签收）。"""
        if not isinstance(explain, dict):
            return False
        with self._tx() as conn:
            row = conn.execute(
                "SELECT clue_id FROM clues WHERE clue_id=?", (str(clue_id),)
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE clues SET explain=? WHERE clue_id=?",
                (self._jsonb_param(explain), str(clue_id)),
            )
        return True

    def review_clue(
        self,
        clue_id: str,
        result: str,
        reviewed_by: str,
        status: str = "closed",
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """回写民警复核结论，写台账与审计；返回更新后的线索。"""
        if status not in CLUE_STATUSES:
            status = "closed"
        reviewed_at = now_ms()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT level FROM clues WHERE clue_id=?", (clue_id,)
            ).fetchone()
            if row is None:
                raise KeyError(clue_id)
            conn.execute(
                """UPDATE clues SET status=?, review_result=?, reviewed_by=?,
                   reviewed_at=? WHERE clue_id=?""",
                (status, result, reviewed_by, reviewed_at, clue_id),
            )
            conn.execute(
                """INSERT INTO ledger (ts, clue_id, level, action, actor, detail, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (reviewed_at, clue_id, int(row["level"]), "reviewed", reviewed_by,
                 _json_dump({"result": result, "status": status, "note": note}), reviewed_at),
            )
            conn.execute(
                """INSERT INTO audit (ts, actor, op, target, detail)
                   VALUES (?,?,?,?,?)""",
                (reviewed_at, reviewed_by, "clue.review", clue_id,
                 _json_dump({"result": result, "status": status})),
            )
        return self.get_clue(clue_id)  # type: ignore[return-value]

    # ---------- 台账 / 审计 ----------

    def add_ledger(
        self,
        clue_id: str,
        level: int,
        action: str,
        actor: Optional[str] = None,
        detail: Optional[str] = None,
        ts: Optional[int] = None,
    ) -> None:
        moment = int(ts or now_ms())
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO ledger (ts, clue_id, level, action, actor, detail, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (moment, clue_id, int(level), action, actor, detail, moment),
            )

    def list_ledger(
        self,
        limit: int = 100,
        offset: int = 0,
        level: Optional[int] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        sql = ["SELECT * FROM ledger WHERE 1=1"]
        params: List[Any] = []
        if level is not None:
            sql.append("AND level=?")
            params.append(int(level))
        if start_ms is not None:
            sql.append("AND ts>=?")
            params.append(int(start_ms))
        if end_ms is not None:
            sql.append("AND ts<=?")
            params.append(int(end_ms))
        sql.append("ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?")
        params.extend([max(1, int(limit)), max(0, int(offset))])
        rows = self._conn().execute(" ".join(sql), params).fetchall()
        return [dict(row) for row in rows]

    def add_audit(
        self, actor: str, op: str, target: Optional[str] = None, detail: Optional[Any] = None
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO audit (ts, actor, op, target, detail) VALUES (?,?,?,?,?)",
                (now_ms(), actor, op, target, _json_dump(detail) if detail is not None else None),
            )

    # ---------- 规则 ----------

    def seed_rules(self, items: List[Dict[str, Any]]) -> None:
        """规则表为空时写入内置默认规则；不覆盖已下发版本。"""
        with self._tx() as conn:
            row = conn.execute("SELECT COUNT(1) AS n FROM rules").fetchone()
            if row and int(row["n"]) > 0:
                return
            moment = now_ms()
            for item in items:
                conn.execute(
                    """INSERT OR IGNORE INTO rules
                       (version, kind, content, active, published_at, note)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        str(item["version"]),
                        str(item["kind"]),
                        _json_dump(item.get("content", {})),
                        1 if item.get("active", True) else 0,
                        moment,
                        item.get("note"),
                    ),
                )

    def get_active_rules(self, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM rules WHERE active=1"
        params: List[Any] = []
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY published_at DESC"
        rows = self._conn().execute(sql, params).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["active"] = bool(item["active"])
            item["content"] = _json_load(item["content"], {})
            items.append(item)
        return items

    def list_rules(self) -> List[Dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT * FROM rules ORDER BY published_at DESC"
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["active"] = bool(item["active"])
            item["content"] = _json_load(item["content"], {})
            items.append(item)
        return items

    def publish_rules(
        self,
        version: str,
        kind: str,
        content: Any,
        note: Optional[str] = None,
        activate: bool = True,
        actor: str = "admin",
    ) -> Dict[str, Any]:
        moment = now_ms()
        with self._tx() as conn:
            if activate:
                conn.execute("UPDATE rules SET active=0 WHERE kind=?", (kind,))
            conn.execute(
                """INSERT OR REPLACE INTO rules
                   (version, kind, content, active, published_at, note)
                   VALUES (?,?,?,?,?,?)""",
                (version, kind, _json_dump(content), 1 if activate else 0, moment, note),
            )
            conn.execute(
                "INSERT INTO audit (ts, actor, op, target, detail) VALUES (?,?,?,?,?)",
                (moment, actor, "rules.publish", version,
                 _json_dump({"kind": kind, "activate": activate})),
            )
        return {
            "version": version,
            "kind": kind,
            "content": content,
            "active": bool(activate),
            "published_at": moment,
            "note": note,
        }

    # ---------- 分级推送：人员 / 设备 / 推送 / 签收 ----------

    def add_or_update_staff(
        self,
        staff_id: str,
        name: str,
        role: str,
        phone: Optional[str] = None,
        on_duty: bool = True,
    ) -> Dict[str, Any]:
        """新增或更新人员（姓名、角色、联系方式、在岗状态），返回最新记录。"""
        key = str(staff_id or "").strip()
        if not key:
            raise ValueError("staff_id 不能为空")
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO staff (staff_id, name, role, phone, on_duty, created_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(staff_id) DO UPDATE SET
                     name=excluded.name,
                     role=excluded.role,
                     phone=excluded.phone,
                     on_duty=excluded.on_duty""",
                (key, str(name or key), str(role), phone, 1 if on_duty else 0, now_ms()),
            )
        record = self.get_staff(key)
        if record is None:  # pragma: no cover - 事务已提交，理论不可达
            raise KeyError(key)
        return record

    def get_staff(self, staff_id: str) -> Optional[Dict[str, Any]]:
        """按 staff_id 查询人员，返回把 on_duty 转成布尔值的记录。"""
        row = self._conn().execute(
            "SELECT * FROM staff WHERE staff_id=?", (str(staff_id or ""),)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["on_duty"] = bool(item.get("on_duty"))
        return item

    def list_staff(
        self, role: Optional[str] = None, on_duty: Optional[bool] = None
    ) -> List[Dict[str, Any]]:
        """按角色与在岗状态列出人员，参数为空时返回全部。"""
        sql = ["SELECT * FROM staff WHERE 1=1"]
        params: List[Any] = []
        if role:
            sql.append("AND role=?")
            params.append(str(role))
        if on_duty is not None:
            sql.append("AND on_duty=?")
            params.append(1 if on_duty else 0)
        sql.append("ORDER BY role, staff_id")
        rows = self._conn().execute(" ".join(sql), params).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["on_duty"] = bool(item.get("on_duty"))
            items.append(item)
        return items

    def register_device(
        self, staff_id: str, platform: str, device_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """为已登记人员注册推送设备并生成随机 32 字节 hex 令牌（device_name 仅回显，设计表无该列）。"""
        key = str(staff_id or "")
        if self.get_staff(key) is None:
            raise KeyError(key)
        moment = now_ms()
        device_id = "D-" + uuid.uuid4().hex[:12]
        token = secrets.token_hex(32)
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO devices (device_id, staff_id, platform, token, last_seen, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (device_id, key, str(platform or "android"), token, moment, moment),
            )
        return {
            "device_id": device_id,
            "staff_id": key,
            "platform": str(platform or "android"),
            "device_name": str(device_name) if device_name else None,
            "token": token,
            "last_seen": moment,
            "created_at": moment,
        }

    def touch_device(self, token: str) -> None:
        """刷新设备最近活跃时间。"""
        with self._tx() as conn:
            conn.execute(
                "UPDATE devices SET last_seen=? WHERE token=?", (now_ms(), str(token))
            )

    def get_device_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        """按推送令牌查已登记设备并刷新 last_seen，未登记返回 None。"""
        if not token:
            return None
        row = self._conn().execute(
            "SELECT * FROM devices WHERE token=?", (str(token),)
        ).fetchone()
        if row is None:
            return None
        self.touch_device(str(token))
        item = dict(row)
        item["last_seen"] = now_ms()
        return item

    def list_devices(self, staff_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """列出已登记设备，可按 staff_id 过滤。"""
        sql = ["SELECT * FROM devices WHERE 1=1"]
        params: List[Any] = []
        if staff_id:
            sql.append("AND staff_id=?")
            params.append(str(staff_id))
        sql.append("ORDER BY created_at DESC")
        return [dict(row) for row in self._conn().execute(" ".join(sql), params).fetchall()]

    def _next_push_id(self, conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT push_id FROM pushes ORDER BY push_id DESC LIMIT 1"
        ).fetchone()
        seq = 1
        if row is not None:
            digits = "".join(ch for ch in str(row["push_id"]) if ch.isdigit())
            if digits:
                seq = int(digits) + 1
        return "P-%06d" % seq

    def next_push_id(self) -> str:
        """取下一个推送编号（P-000001 形式）。"""
        with self._write_lock:
            return self._next_push_id(self._conn())

    def has_push(self, clue_id: str, target: str) -> bool:
        """该线索是否已经给该角色落过推送（幂等：避免重试/重放产生重复推送行）。"""
        row = self._conn().execute(
            "SELECT 1 FROM pushes WHERE clue_id=? AND target=? LIMIT 1",
            (str(clue_id), str(target)),
        ).fetchone()
        return row is not None

    def create_push(
        self,
        clue_id: str,
        level: int,
        target: str,
        payload: Any,
        push_id: Optional[str] = None,
        status: str = "pending",
    ) -> Dict[str, Any]:
        """写入一条推送记录，返回 payload 已解析为对象的记录。"""
        body = payload if isinstance(payload, str) else _json_dump(payload)
        with self._tx() as conn:
            candidate = str(push_id or "").strip()
            taken = (
                conn.execute(
                    "SELECT 1 FROM pushes WHERE push_id=?", (candidate,)
                ).fetchone()
                if candidate
                else None
            )
            if not candidate or taken is not None:
                candidate = self._next_push_id(conn)
            conn.execute(
                """INSERT INTO pushes
                   (push_id, clue_id, level, target, status, payload, created_at,
                    acked_at, acked_by, escalated)
                   VALUES (?,?,?,?,?,?,?,NULL,NULL,0)""",
                (
                    candidate,
                    str(clue_id),
                    int(level),
                    str(target),
                    str(status),
                    body,
                    now_ms(),
                ),
            )
        record = self.get_push(candidate)
        if record is None:  # pragma: no cover - 事务已提交，理论不可达
            raise KeyError(candidate)
        return record

    def get_push(self, push_id: str) -> Optional[Dict[str, Any]]:
        """按 push_id 读取推送记录，payload 解析为对象。"""
        row = self._conn().execute(
            "SELECT * FROM pushes WHERE push_id=?", (str(push_id),)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["payload"] = _json_load(item.get("payload"), {})
        item["escalated"] = bool(item.get("escalated"))
        return item

    def update_push_status(
        self,
        push_id: str,
        status: str,
        acked_by: Optional[str] = None,
        acked_at: Optional[int] = None,
        escalated: Optional[bool] = None,
    ) -> bool:
        """更新推送状态，可同时回填签收人、签收时间与升级标记；返回是否命中。"""
        with self._tx() as conn:
            cursor = conn.execute(
                """UPDATE pushes SET status=?,
                     acked_by=COALESCE(?, acked_by),
                     acked_at=COALESCE(?, acked_at),
                     escalated=COALESCE(?, escalated)
                   WHERE push_id=?""",
                (
                    str(status),
                    acked_by,
                    acked_at,
                    None if escalated is None else (1 if escalated else 0),
                    str(push_id),
                ),
            )
            return cursor.rowcount > 0

    def ack_push(
        self,
        push_id: str,
        staff_id: str,
        action: str = "accept",
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """记录签收/忽略并回写推送状态，返回签收结果。"""
        normalized = str(action or "accept").strip().lower()
        if normalized not in ("accept", "dismiss"):
            raise ValueError("invalid action: %s" % action)
        moment = now_ms()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM pushes WHERE push_id=?", (str(push_id),)
            ).fetchone()
            if row is None:
                raise KeyError(push_id)
            existing = conn.execute(
                "SELECT id FROM acks WHERE push_id=? ORDER BY id LIMIT 1", (str(push_id),)
            ).fetchone()
            if existing is not None:
                # 同一 push_id 只保留一条签收记录：重复提交覆盖动作/备注/时间，不再追加新行。
                conn.execute(
                    "UPDATE acks SET staff_id=?, action=?, note=?, ts=? WHERE id=?",
                    (str(staff_id), normalized, note, moment, int(existing["id"])),
                )
                duplicate = True
            else:
                conn.execute(
                    """INSERT INTO acks (push_id, staff_id, action, note, ts)
                       VALUES (?,?,?,?,?)""",
                    (str(push_id), str(staff_id), normalized, note, moment),
                )
                duplicate = False
            conn.execute(
                """UPDATE pushes SET status='acked', acked_at=?, acked_by=?
                   WHERE push_id=?""",
                (moment, str(staff_id), str(push_id)),
            )
            # 同一线索只要有一个岗位签收即视为已处置（设计 §4：A ack 后结束），
            # 因此把同线索其余 pending/escalated 记录一并收敛，避免误升级；
            # acked_by 留空表示“随线索一并结束”，不把签收人记到非其目标角色的推送上。
            siblings = conn.execute(
                """UPDATE pushes SET status='acked', acked_at=?, acked_by=NULL
                   WHERE clue_id=? AND push_id<>? AND status IN ('pending','escalated')""",
                (moment, row["clue_id"], str(push_id)),
            ).rowcount
        return {
            "push_id": str(push_id),
            "clue_id": row["clue_id"],
            "level": int(row["level"]),
            "target": row["target"],
            "status": "acked",
            "acked_by": str(staff_id),
            "acked_at": moment,
            "action": normalized,
            "note": note,
            "duplicate": duplicate,
            "closed_siblings": max(0, int(siblings or 0)),
        }

    def _push_rows(self, sql: str, params: List[Any]) -> List[Dict[str, Any]]:
        rows = self._conn().execute(sql, params).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["payload"] = _json_load(item.get("payload"), {})
            item["escalated"] = bool(item.get("escalated"))
            items.append(item)
        return items

    def list_pending_pushes(
        self, staff_id: Optional[str] = None, limit: int = 200
    ) -> List[Dict[str, Any]]:
        """列出未签收（pending/escalated）推送，可按 staff_id 的岗位过滤。"""
        sql = ["SELECT * FROM pushes WHERE status IN ('pending','escalated')"]
        params: List[Any] = []
        if staff_id:
            targets = [str(staff_id)]
            staff = self.get_staff(str(staff_id))
            if staff and staff.get("role"):
                targets.append(str(staff["role"]))
            placeholders = ",".join("?" for _ in targets)
            sql.append("AND target IN (%s)" % placeholders)
            params.extend(targets)
        sql.append("ORDER BY created_at DESC, push_id DESC LIMIT ?")
        params.append(max(1, int(limit)))
        return self._push_rows(" ".join(sql), params)

    def list_pushes(
        self,
        status: Optional[str] = None,
        level: Optional[int] = None,
        clue_id: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """按状态、级别或线索列出推送记录，供升级定时器与看板使用。"""
        sql = ["SELECT * FROM pushes WHERE 1=1"]
        params: List[Any] = []
        if status:
            sql.append("AND status=?")
            params.append(str(status))
        if level is not None:
            sql.append("AND level=?")
            params.append(int(level))
        if clue_id:
            sql.append("AND clue_id=?")
            params.append(str(clue_id))
        sql.append("ORDER BY created_at DESC, push_id DESC LIMIT ?")
        params.append(max(1, int(limit)))
        return self._push_rows(" ".join(sql), params)

    def add_suppressed(
        self,
        *,
        ts: int,
        node_id: str,
        room: Optional[str],
        reason: str,
        terms: List[str],
        transcript: str = "",
        kws: Optional[List[str]] = None,
    ) -> None:
        """记录一条「黑话命中但语义正常」的留档（不生成线索、不推送）。"""
        moment = now_ms()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO suppressed (ts, node_id, room, reason, terms, transcript, kws, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    int(ts),
                    str(node_id),
                    room,
                    str(reason),
                    _json_dump(list(terms or [])),
                    str(transcript or ""),
                    _json_dump(list(kws or [])),
                    moment,
                ),
            )

    def list_suppressed(
        self, limit: int = 50, node_id: Optional[str] = None, since_ms: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """查询黑话留档，按时间倒序。"""
        sql = "SELECT * FROM suppressed"
        params: List[Any] = []
        clauses: List[str] = []
        if node_id:
            clauses.append("node_id=?")
            params.append(str(node_id))
        if since_ms is not None:
            clauses.append("ts>=?")
            params.append(int(since_ms))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        items = []
        for row in self._conn().execute(sql, params).fetchall():
            item = dict(row)
            item["terms"] = _json_load(item.get("terms"), [])
            item["kws"] = _json_load(item.get("kws"), [])
            items.append(item)
        return items

    def count_suppressed_by_term(self, since_ms: Optional[int] = None) -> Dict[str, int]:
        """按黑话词统计留档次数（供看板/报告用）。"""
        sql = "SELECT terms FROM suppressed"
        params: List[Any] = []
        if since_ms is not None:
            sql += " WHERE ts>=?"
            params.append(int(since_ms))
        counts: Dict[str, int] = {}
        for row in self._conn().execute(sql, params).fetchall():
            for term in _json_load(row[0], []) or []:
                counts[str(term)] = counts.get(str(term), 0) + 1
        return counts

    def recent_clues_for_node(
        self, node_id: str, since_ms: int, limit: int = 200
    ) -> List[Dict[str, Any]]:
        """取某节点在时间窗内的线索（按时间倒序），用于累计积分。"""
        rows = self._conn().execute(
            """SELECT clue_id, ts, level, risk_dir, confidence, risk_bearing FROM clues
               WHERE node_id=? AND ts>=? ORDER BY ts DESC LIMIT ?""",
            (str(node_id), int(since_ms), max(1, int(limit))),
        ).fetchall()
        return [dict(row) for row in rows]

    def count_recent_l1(
        self, node_id: str, window_ms: int = 300000, now: Optional[int] = None
    ) -> int:
        """统计节点在最近窗口内的 L1 线索数，用于同节点群体事件判定。"""
        moment = int(now if now is not None else now_ms())
        row = self._conn().execute(
            """SELECT COUNT(1) AS n FROM clues
               WHERE node_id=? AND level=1 AND ts>=?""",
            (str(node_id), moment - int(window_ms)),
        ).fetchone()
        return int(row["n"]) if row else 0

    def push_stats(self) -> Dict[str, Any]:
        """统计整体、各目标角色与各级别的推送状态分布。"""
        counts = {"pending": 0, "acked": 0, "escalated": 0, "expired": 0}
        by_target: Dict[str, Dict[str, int]] = {}
        by_level: Dict[str, Dict[str, int]] = {}
        rows = self._conn().execute(
            """SELECT target, level, status, COUNT(1) AS n FROM pushes
               GROUP BY target, level, status"""
        ).fetchall()
        for row in rows:
            target = str(row["target"])
            level = "L%d" % int(row["level"])
            status = str(row["status"])
            number = int(row["n"])
            counts[status] = counts.get(status, 0) + number
            by_target.setdefault(target, {})[status] = number
            by_level.setdefault(level, {})[status] = number
        return {
            "total": sum(counts.values()),
            "pending": counts.get("pending", 0),
            "acked": counts.get("acked", 0),
            "escalated": counts.get("escalated", 0),
            "expired": counts.get("expired", 0),
            "by_target": by_target,
            "by_level": by_level,
            "ts": now_ms(),
        }

    # ---------- 健康 ----------

    def health(self) -> bool:
        try:
            self._conn().execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

class DualWriteDatabase:
    """双写：主库（SQLite）读/写，副库（PostgreSQL）只写；副库异常不影响主流程。"""

    WRITE_PREFIXES = (
        "add_", "insert_", "create_", "update_", "ack_", "review_", "publish_",
        "register_", "touch_", "seed_", "set_", "init",
    )

    def __init__(self, primary: "Database", secondary: "Database") -> None:
        self.primary = primary
        self.secondary = secondary

    def __getattr__(self, name: str):
        attr = getattr(self.primary, name)
        if not callable(attr) or name.startswith("_"):
            return attr

        def wrapper(*args, **kwargs):
            result = attr(*args, **kwargs)
            if name.startswith(self.WRITE_PREFIXES):
                try:
                    getattr(self.secondary, name)(*args, **kwargs)
                except Exception as exc:  # 副库失败只告警，不阻断主流程（P2 观察期）
                    logger.warning("双写失败 %s: %s", name, exc)
            return result

        return wrapper

    @property
    def backend(self) -> str:
        return "dual:%s+%s" % (self.primary.backend, self.secondary.backend)


def open_database(
    path: str = "data/wscf.db",
    backend: str = "sqlite",
    dsn: str = "",
    schema: str = "core",
    dual_write: bool = False,
) -> Any:
    """按配置打开数据库；dual_write=True 时 SQLite 主写 + PostgreSQL 副写。"""
    if dual_write and backend != "sqlite":
        raise SchemaError("dual_write 目前仅支持主库为 sqlite")
    if backend == "sqlite" and dual_write:
        primary = Database(path, backend="sqlite")
        secondary = Database(path, backend="postgres", dsn=dsn, schema=schema)
        return DualWriteDatabase(primary, secondary)
    return Database(path, backend=backend, dsn=dsn, schema=schema)
