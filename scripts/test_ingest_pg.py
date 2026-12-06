#!/usr/bin/env python3
"""ingest 数据源切换纯单元测试：不连接 PostgreSQL，也不依赖中心 SQLite 文件。

覆盖点（对应 P3 数据源改造验收）：
  1. WSCF_INGEST_SOURCE / WSCF_PORTAL_CORE_DSN 解析：默认 sqlite、postgres 必填 DSN、
     非法值报错、CLI 覆盖优先级；
  2. SQL 与占位符随 source 切换：postgres 读 core.transcripts / core.clues / core.rules，
     sqlite 默认 SQL 与 rowid 语义保持不变；
  3. 游标键与行游标：SQLite 用 transcript_id / clue_rowid，core 用 created_at；
  4. core.transcripts 回填 + 增量游标推进（假连接）；
  5. core.clues created_at 游标 + (created_at, clue_id) 键集翻页 + 同毫秒边界去重；
  6. 黑话 rules 读取随 source 切换（PG 假连接 / SQLite 内存库）；
  7. CLI 参数解析（--source / --core-dsn）。

运行（离线，无真实 PG）：
    python scripts/test_ingest_pg.py
    .venv-portal/bin/python scripts/test_ingest_pg.py
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import types
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------- 依赖缺失时的最小 stub（测试只校验构造逻辑，不连库） ----------


def _install_stubs() -> None:
    """系统 python 可能没有 psycopg：装最小 stub，保证模块可导入且绝不连库。"""
    try:
        import psycopg  # noqa: F401
        from psycopg.types.json import Jsonb  # noqa: F401
    except ImportError:
        stub = types.ModuleType("psycopg")

        class PsycopgError(Exception):
            """stub psycopg.Error。"""

        stub.Error = PsycopgError
        stub.OperationalError = PsycopgError
        stub.connect = lambda *a, **k: (_ for _ in ()).throw(
            PsycopgError("stub: 测试不连接 PostgreSQL")
        )

        rows_mod = types.ModuleType("psycopg.rows")
        rows_mod.dict_row = lambda *a, **k: None
        types_mod = types.ModuleType("psycopg.types")
        json_mod = types.ModuleType("psycopg.types.json")

        class Jsonb:  # noqa: N801 - 与 psycopg 同名
            """stub Jsonb。"""

            def __init__(self, obj):
                self.obj = obj

        json_mod.Jsonb = Jsonb
        types_mod.json = json_mod
        stub.rows = rows_mod
        stub.types = types_mod
        sys.modules["psycopg"] = stub
        sys.modules["psycopg.rows"] = rows_mod
        sys.modules["psycopg.types"] = types_mod
        sys.modules["psycopg.types.json"] = json_mod

    try:
        import psycopg_pool  # noqa: F401
    except ImportError:
        pool_mod = types.ModuleType("psycopg_pool")

        class PoolTimeout(Exception):
            """stub PoolTimeout。"""

        class PoolClosed(Exception):
            """stub PoolClosed。"""

        class ConnectionPool:
            """stub ConnectionPool。"""

            def __init__(self, *a, **k):
                raise RuntimeError("stub: 测试不连接 PostgreSQL")

        pool_mod.ConnectionPool = ConnectionPool
        pool_mod.PoolTimeout = PoolTimeout
        pool_mod.PoolClosed = PoolClosed
        sys.modules["psycopg_pool"] = pool_mod


_install_stubs()

from app.portal import ingest as ingest_mod  # noqa: E402
from app.portal.config import PortalConfig  # noqa: E402


# ---------- 环境变量 / 假对象 ----------


@contextlib.contextmanager
def patched_env(**values):
    """临时设置 ingest 相关环境变量，退出时完全还原。"""
    keys = (ingest_mod.ENV_INGEST_SOURCE, ingest_mod.ENV_PORTAL_CORE_DSN)
    saved = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    for key, value in values.items():
        if value is not None:
            os.environ[key] = str(value)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class FakePortalDB:
    """替代 PortalDB：内存游标 + 记录写入，不连 PostgreSQL。"""

    def __init__(self, cursors=None):
        self.cursors = dict(cursors or {})
        self.executes = []

    def fetch_one(self, sql, params=None):
        if "FROM ingest_state" in sql:
            key = params[0]
            if key in self.cursors:
                return {"value": self.cursors[key]}
            return None
        return None  # message 查询：测试里没有已存在消息

    def fetch_all(self, sql, params=None):
        return []  # device 列表：测试不关心

    def execute(self, sql, params=None):
        self.executes.append((sql, params))
        if "INSERT INTO ingest_state" in sql:
            self.cursors[params[0]] = int(params[1])
        return 1

    def execute_many(self, sql, rows):
        self.executes.append((sql, list(rows)))
        return len(rows)

    def close(self):
        pass

    def count_sql(self, needle):
        return len([sql for sql, _ in self.executes if needle in sql])


class FakePgCursor:
    """模拟 psycopg cursor（dict_row 由连接返回 dict 行，这里直接返回 dict）。"""

    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append((sql, params))
        self._rows = self.conn.responder(sql, params)
        return self

    def fetchall(self):
        return list(self._rows)


class FakePgConnection:
    """模拟 core schema 连接：记录 SQL/参数，按 responder 返回 dict 行。"""

    def __init__(self, responder):
        self.responder = responder
        self.queries = []
        self.closed = False

    def cursor(self):
        return FakePgCursor(self)

    def close(self):
        self.closed = True


def transcript_row(transcript_id, **overrides):
    row = {
        "id": transcript_id,
        "node_id": "cell-07-bed-01",
        "ts": 1796000000000 + transcript_id,
        "text": "测试转写 %d" % transcript_id,
        "emotion_label": None,
        "emotion_score": None,
        "emotion_detail": None,
    }
    row.update(overrides)
    return row


def clue_row(clue_id, created_at, **overrides):
    row = {
        "_created_at": created_at,
        "clue_id": clue_id,
        "ts": 1796000000000 + created_at,
        "node_id": "cell-07-bed-01",
        "risk_dir": "none",
        "level": 1,
        "status": "new",
        "chair_summary": "线索 %s" % clue_id,
        "suggested_action": None,
    }
    row.update(overrides)
    return row


def make_worker(source, cursors=None):
    """构造 worker 并把 portal 写库替换成内存假对象（不连任何真实库）。"""
    config = PortalConfig(dsn="postgresql://stub@127.0.0.1:5432/stub")
    core_dsn = (
        "postgresql://stub@127.0.0.1:5432/stub_core"
        if source == ingest_mod.INGEST_SOURCE_POSTGRES
        else None
    )
    worker = ingest_mod.IngestWorker(config, source=source, core_dsn=core_dsn)
    worker.pg = FakePortalDB(cursors)
    worker._lexicon_loaded = True
    return worker


class TranscriptResponder:
    """模拟 core.transcripts / SQLite transcripts 的 SQL 语义。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def __call__(self, sql, params):
        ordered = sorted(self.rows, key=lambda row: row["id"])
        if "ORDER BY id DESC" in sql:
            return list(reversed(ordered))[: int(params[0])]
        if "WHERE id > %s" in sql:
            last, limit = params
            return [row for row in ordered if row["id"] > int(last)][: int(limit)]
        return []


class ClueResponder:
    """模拟 core.clues 的 created_at 游标 + (created_at, clue_id) 键集翻页语义。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def __call__(self, sql, params):
        if "ORDER BY created_at DESC, clue_id DESC" in sql:
            ordered = sorted(
                self.rows, key=lambda row: (row["_created_at"], row["clue_id"]),
                reverse=True,
            )
            return ordered[: int(params[0])]
        if "(created_at, clue_id) >" in sql:
            last, after_id, limit = params
            rows = [
                row
                for row in sorted(
                    self.rows, key=lambda row: (row["_created_at"], row["clue_id"])
                )
                if (row["_created_at"], row["clue_id"]) > (int(last), str(after_id))
            ]
            return rows[: int(limit)]
        return []


# ---------- 配置 / CLI ----------


class SettingsTest(unittest.TestCase):
    """数据源环境变量解析与切换。"""

    def test_default_is_sqlite(self):
        settings = ingest_mod.resolve_ingest_settings(env={})
        self.assertEqual(settings.source, ingest_mod.INGEST_SOURCE_SQLITE)
        self.assertFalse(settings.is_postgres)
        self.assertEqual(settings.core_dsn, "")

    def test_blank_source_is_sqlite(self):
        self.assertEqual(
            ingest_mod.parse_ingest_source("  "), ingest_mod.INGEST_SOURCE_SQLITE
        )
        self.assertEqual(
            ingest_mod.parse_ingest_source(None), ingest_mod.INGEST_SOURCE_SQLITE
        )

    def test_source_case_and_spaces(self):
        self.assertEqual(
            ingest_mod.parse_ingest_source(" POSTGRES "),
            ingest_mod.INGEST_SOURCE_POSTGRES,
        )

    def test_postgres_requires_core_dsn(self):
        with self.assertRaises(ValueError) as ctx:
            ingest_mod.resolve_ingest_settings(
                env={"WSCF_INGEST_SOURCE": "postgres"}
            )
        self.assertIn("WSCF_PORTAL_CORE_DSN", str(ctx.exception))

    def test_postgres_with_core_dsn(self):
        dsn = "postgresql://wscf:pw@127.0.0.1:5432/wscf_portal"
        settings = ingest_mod.resolve_ingest_settings(
            env={
                "WSCF_INGEST_SOURCE": "postgres",
                "WSCF_PORTAL_CORE_DSN": "  " + dsn + "  ",
            }
        )
        self.assertTrue(settings.is_postgres)
        self.assertEqual(settings.core_dsn, dsn)

    def test_invalid_source_raises(self):
        with self.assertRaises(ValueError):
            ingest_mod.resolve_ingest_settings(
                env={"WSCF_INGEST_SOURCE": "mysql"}
            )

    def test_cli_override_beats_env(self):
        settings = ingest_mod.resolve_ingest_settings(
            env={
                "WSCF_INGEST_SOURCE": "sqlite",
                "WSCF_PORTAL_CORE_DSN": "postgresql://env/db",
            },
            source="postgres",
            core_dsn="postgresql://cli/db",
        )
        self.assertEqual(settings.source, ingest_mod.INGEST_SOURCE_POSTGRES)
        self.assertEqual(settings.core_dsn, "postgresql://cli/db")

    def test_worker_reads_env(self):
        with patched_env(WSCF_INGEST_SOURCE="postgres", WSCF_PORTAL_CORE_DSN="postgresql://x/y"):
            worker = make_worker(ingest_mod.INGEST_SOURCE_POSTGRES)
        self.assertEqual(worker.source, ingest_mod.INGEST_SOURCE_POSTGRES)
        self.assertTrue(worker.is_postgres_source)
        self.assertEqual(worker.transcript_cursor_key, "transcript_id_pg")
        self.assertEqual(worker.clue_cursor_key, "clue_created_at_pg")

    def test_worker_postgres_without_core_dsn_raises(self):
        with patched_env(WSCF_INGEST_SOURCE="postgres"):
            with self.assertRaises(ValueError):
                ingest_mod.IngestWorker(
                    PortalConfig(dsn="postgresql://stub/db"),
                    source=ingest_mod.INGEST_SOURCE_POSTGRES,
                )

    def test_main_rejects_postgres_without_core_dsn(self):
        with patched_env():
            self.assertEqual(
                ingest_mod.main(["--source", "postgres", "--core-dsn", ""]), 2
            )

    def test_cli_parses_source_and_core_dsn(self):
        parser = ingest_mod.build_arg_parser()
        args = parser.parse_args(
            [
                "--once",
                "--source",
                "postgres",
                "--core-dsn",
                "postgresql://cli/core",
                "--interval",
                "1.5",
            ]
        )
        self.assertTrue(args.once)
        self.assertEqual(args.source, "postgres")
        self.assertEqual(args.core_dsn, "postgresql://cli/core")
        self.assertEqual(args.interval, 1.5)
        defaults = parser.parse_args([])
        self.assertIsNone(defaults.source)  # None = 交给 WSCF_INGEST_SOURCE
        self.assertIsNone(defaults.core_dsn)


# ---------- core 连接参数（不真实连接） ----------


class CoreConnectionTest(unittest.TestCase):
    """open_core_connection 的 search_path / autocommit / dict_row 参数。"""

    def test_sets_search_path_and_dict_rows(self):
        captured = {}

        def fake_connect(dsn, **kwargs):
            captured["dsn"] = dsn
            captured["kwargs"] = kwargs
            return FakePgConnection(lambda sql, params: [])

        class FakeError(Exception):
            """伪 psycopg.Error。"""

        fake_module = types.SimpleNamespace(Error=FakeError, connect=fake_connect)
        with unittest.mock.patch.object(ingest_mod, "psycopg", fake_module):
            conn = ingest_mod.open_core_connection("postgresql://wscf:pw@127.0.0.1:5432/wscf_portal")
        self.assertEqual(captured["dsn"], "postgresql://wscf:pw@127.0.0.1:5432/wscf_portal")
        self.assertTrue(captured["kwargs"]["autocommit"])
        self.assertIs(captured["kwargs"]["row_factory"], ingest_mod.dict_row)
        self.assertEqual(conn.queries[0][0], "SET search_path TO public, core")

    def test_blank_dsn_raises(self):
        with self.assertRaises(ingest_mod.CoreSourceUnavailable):
            ingest_mod.open_core_connection("   ")

    def test_connect_failure_is_wrapped(self):
        def broken_connect(dsn, **kwargs):
            raise FakeConnectError("refused")

        class FakeError(Exception):
            """伪 psycopg.Error。"""

        class FakeConnectError(FakeError):
            """伪连接失败。"""

        fake_module = types.SimpleNamespace(Error=FakeError, connect=broken_connect)
        with unittest.mock.patch.object(ingest_mod, "psycopg", fake_module):
            with self.assertRaises(ingest_mod.CoreSourceUnavailable) as ctx:
                ingest_mod.open_core_connection("postgresql://x/y")
        self.assertIn("PostgreSQL core 打开失败", str(ctx.exception))

    def test_fetch_rows_resets_stale_core_connection(self):
        worker = make_worker(ingest_mod.INGEST_SOURCE_POSTGRES)

        class FakeError(Exception):
            """伪 psycopg.Error。"""

        class BrokenConnection(FakePgConnection):
            """execute 直接抛连接错误。"""

            def cursor(self):
                raise FakeError("server closed the connection")

        broken = BrokenConnection(lambda sql, params: [])
        worker._core_conn = broken
        fake_module = types.SimpleNamespace(Error=FakeError)
        with unittest.mock.patch.object(ingest_mod, "psycopg", fake_module):
            with self.assertRaises(ingest_mod.CoreSourceUnavailable):
                worker._fetch_rows(broken, "SELECT 1")
        self.assertIsNone(worker._core_conn)


# ---------- SQL / 游标构造 ----------


class SqlCursorTest(unittest.TestCase):
    """SQL、占位符与游标键随 source 切换。"""

    def test_sqlite_transcript_sql_unchanged(self):
        sql = ingest_mod.build_transcript_after_sql(ingest_mod.INGEST_SOURCE_SQLITE)
        self.assertIn("FROM transcripts", sql)
        self.assertNotIn("core.", sql)
        self.assertIn("WHERE id > ?", sql)
        self.assertIn("ORDER BY id ASC LIMIT ?", sql)

    def test_postgres_transcript_sql_uses_core(self):
        sql = ingest_mod.build_transcript_after_sql(ingest_mod.INGEST_SOURCE_POSTGRES)
        self.assertIn("FROM core.transcripts", sql)
        self.assertIn("WHERE id > %s", sql)
        self.assertIn("ORDER BY id ASC LIMIT %s", sql)
        backfill = ingest_mod.build_transcript_backfill_sql(
            ingest_mod.INGEST_SOURCE_POSTGRES
        )
        self.assertIn("ORDER BY id DESC LIMIT %s", backfill)

    def test_sqlite_clue_sql_uses_rowid(self):
        self.assertIn("rowid AS _rowid", ingest_mod.CLUE_SQL)
        sql = ingest_mod.build_clue_after_sql(ingest_mod.INGEST_SOURCE_SQLITE)
        self.assertIn("WHERE rowid > ?", sql)
        self.assertIn("ORDER BY rowid ASC LIMIT ?", sql)

    def test_postgres_clue_sql_uses_created_at(self):
        self.assertIn("created_at AS _created_at", ingest_mod.CLUE_SQL_POSTGRES)
        self.assertNotIn("rowid", ingest_mod.CLUE_SQL_POSTGRES)
        sql = ingest_mod.build_clue_after_sql(ingest_mod.INGEST_SOURCE_POSTGRES)
        self.assertIn("FROM core.clues", sql)
        self.assertIn("(created_at, clue_id) > (%s, %s)", sql)
        self.assertIn("ORDER BY created_at ASC, clue_id ASC LIMIT %s", sql)
        backfill = ingest_mod.build_clue_backfill_sql(
            ingest_mod.INGEST_SOURCE_POSTGRES
        )
        self.assertIn("ORDER BY created_at DESC, clue_id DESC LIMIT %s", backfill)

    def test_slang_sql_switch(self):
        self.assertIn("FROM rules", ingest_mod.slang_sql("sqlite"))
        self.assertNotIn("core.", ingest_mod.slang_sql("sqlite"))
        self.assertIn("FROM core.rules", ingest_mod.slang_sql("postgres"))

    def test_cursor_keys_are_source_specific(self):
        self.assertEqual(
            ingest_mod.transcript_cursor_key("sqlite"),
            ingest_mod.CURSOR_TRANSCRIPT_SQLITE,
        )
        self.assertEqual(
            ingest_mod.clue_cursor_key("sqlite"), ingest_mod.CURSOR_CLUE_SQLITE
        )
        self.assertEqual(
            ingest_mod.transcript_cursor_key("postgres"),
            ingest_mod.CURSOR_TRANSCRIPT_POSTGRES,
        )
        self.assertEqual(
            ingest_mod.clue_cursor_key("postgres"), ingest_mod.CURSOR_CLUE_POSTGRES
        )
        # rowid 与 created_at 语义不同，绝不能共用同一个游标键
        self.assertNotEqual(
            ingest_mod.CURSOR_CLUE_SQLITE, ingest_mod.CURSOR_CLUE_POSTGRES
        )

    def test_row_cursor_extraction(self):
        self.assertEqual(
            ingest_mod.transcript_row_cursor({"id": "42"}), 42
        )
        self.assertEqual(
            ingest_mod.clue_row_cursor({"_rowid": 7}, "sqlite"), 7
        )
        self.assertEqual(
            ingest_mod.clue_row_cursor({"_created_at": 1796000000123}, "postgres"),
            1796000000123,
        )


# ---------- PostgreSQL core 增量语义 ----------


class PgTranscriptSyncTest(unittest.TestCase):
    """core.transcripts：自增 id 回填 + 增量游标。"""

    def test_backfill_then_incremental(self):
        rows = [transcript_row(1), transcript_row(2), transcript_row(3)]
        conn = FakePgConnection(TranscriptResponder(rows))
        worker = make_worker(ingest_mod.INGEST_SOURCE_POSTGRES)

        inserted = worker._sync_transcripts(conn, {})
        self.assertEqual(inserted, 3)
        self.assertEqual(worker.pg.cursors["transcript_id_pg"], 3)
        self.assertIn("FROM core.transcripts", conn.queries[0][0])
        self.assertEqual(conn.queries[0][1], (ingest_mod.TRANSCRIPT_BACKFILL,))
        self.assertEqual(worker.pg.count_sql("INSERT INTO message"), 3)

        # 增量：只读 id > 3
        more = rows + [transcript_row(4), transcript_row(5)]
        conn2 = FakePgConnection(TranscriptResponder(more))
        inserted = worker._sync_transcripts(conn2, {})
        self.assertEqual(inserted, 2)
        self.assertEqual(worker.pg.cursors["transcript_id_pg"], 5)
        self.assertIn("WHERE id > %s", conn2.queries[0][0])
        self.assertEqual(conn2.queries[0][1], (3, ingest_mod.BATCH_SIZE))

    def test_sqlite_default_path_still_works(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE transcripts (id INTEGER PRIMARY KEY, node_id TEXT, ts INTEGER, "
            "text TEXT, emotion_label TEXT, emotion_score REAL, emotion_detail TEXT)"
        )
        conn.execute(
            "INSERT INTO transcripts (id, node_id, ts, text, emotion_label, "
            "emotion_score, emotion_detail) VALUES (1, 'cell-07-bed-01', 1796000000001, "
            "'正常', NULL, NULL, NULL), (2, 'cell-07-bed-01', 1796000000002, '亢奋', "
            "'亢奋', 8.5, '{\"primary\":\"亢奋\"}')"
        )
        worker = make_worker(ingest_mod.INGEST_SOURCE_SQLITE)
        inserted = worker._sync_transcripts(conn, {})
        conn.close()
        self.assertEqual(inserted, 2)
        self.assertEqual(worker.pg.cursors["transcript_id"], 2)
        # 偏离转写挂 L3，正常转写不挂级别
        params = [p for sql, p in worker.pg.executes if "INSERT INTO message" in sql]
        self.assertEqual(len(params), 2)
        self.assertEqual(params[0][6], None)
        self.assertEqual(params[1][6], ingest_mod.DEVIATION_LEVEL)


class PgClueSyncTest(unittest.TestCase):
    """core.clues：created_at 游标 + 同毫秒边界去重 + 键集翻页。"""

    def test_backfill_then_boundary_dedupe(self):
        rows = [
            clue_row("C1", 100),
            clue_row("C2", 200),
            clue_row("C3", 200),  # 与 C2 同一毫秒，后写入
            clue_row("C4", 300),
        ]
        worker = make_worker(ingest_mod.INGEST_SOURCE_POSTGRES)
        conn = FakePgConnection(ClueResponder(rows))

        synced = worker._sync_clues(conn, {})
        # 回填按 created_at DESC 取最近 CLUE_BACKFILL=100 条：本测试 4 条全部读到
        self.assertEqual(synced, 4)
        self.assertEqual(worker.pg.cursors["clue_created_at_pg"], 300)
        self.assertEqual(worker._clue_boundary_ts, 300)
        self.assertEqual(worker._clue_boundary_ids, {"C4"})
        self.assertIn("FROM core.clues", conn.queries[0][0])
        self.assertEqual(conn.queries[0][1], (ingest_mod.CLUE_BACKFILL,))

        # 第二轮：从 created_at=300 重读边界，C4 已处理不应重复，C5(300)/C6(400) 应处理
        rows.extend([clue_row("C5", 300), clue_row("C6", 400)])
        conn2 = FakePgConnection(ClueResponder(rows))
        verdicts_before = worker.pg.count_sql("INSERT INTO verdict")
        synced = worker._sync_clues(conn2, {})
        self.assertEqual(synced, 2)
        self.assertEqual(
            worker.pg.count_sql("INSERT INTO verdict") - verdicts_before, 2
        )
        self.assertEqual(worker.pg.cursors["clue_created_at_pg"], 400)
        self.assertEqual(worker._clue_boundary_ids, {"C6"})
        self.assertIn("(created_at, clue_id) > (%s, %s)", conn2.queries[0][0])
        self.assertEqual(conn2.queries[0][1][0], 300)
        self.assertEqual(conn2.queries[0][1][1], "")

        # 第三轮：没有新行，边界 C6 被跳过，不产生新的 verdict
        conn3 = FakePgConnection(ClueResponder(rows))
        verdicts_before = worker.pg.count_sql("INSERT INTO verdict")
        synced = worker._sync_clues(conn3, {})
        self.assertEqual(synced, 0)
        self.assertEqual(
            worker.pg.count_sql("INSERT INTO verdict") - verdicts_before, 0
        )

    def test_same_millisecond_group_paginates_with_small_batch(self):
        rows = [clue_row("C%02d" % index, 500) for index in range(1, 6)]
        worker = make_worker(
            ingest_mod.INGEST_SOURCE_POSTGRES,
            cursors={"clue_created_at_pg": 500},
        )
        original = ingest_mod.BATCH_SIZE
        ingest_mod.BATCH_SIZE = 2
        try:
            conn = FakePgConnection(ClueResponder(rows))
            synced = worker._sync_clues(conn, {})
        finally:
            ingest_mod.BATCH_SIZE = original
        self.assertEqual(synced, 5)  # 同一毫秒 5 条全部通过翻页读到
        self.assertEqual(worker.pg.cursors["clue_created_at_pg"], 500)
        self.assertEqual(
            worker._clue_boundary_ids, {"C01", "C02", "C03", "C04", "C05"}
        )
        after_params = [
            params for sql, params in conn.queries if "(created_at, clue_id) >" in sql
        ]
        self.assertGreaterEqual(len(after_params), 2)  # 确实发生了翻页
        self.assertEqual(after_params[1][1], "C02")
        self.assertEqual(after_params[2][1], "C04")

    def test_sqlite_clue_rowid_path_still_works(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE clues (clue_id TEXT PRIMARY KEY, ts INTEGER, node_id TEXT, "
            "risk_dir TEXT, level INTEGER, status TEXT, chair_summary TEXT, "
            "suggested_action TEXT)"
        )
        conn.executemany(
            "INSERT INTO clues VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("C1", 1796000000001, "cell-07-bed-01", "none", 1, "new", "a", None),
                ("C2", 1796000000002, "cell-07-bed-01", "none", 2, "new", "b", None),
            ],
        )
        worker = make_worker(ingest_mod.INGEST_SOURCE_SQLITE)
        synced = worker._sync_clues(conn, {})
        conn.close()
        self.assertEqual(synced, 2)
        self.assertEqual(worker.pg.cursors["clue_rowid"], 2)
        self.assertEqual(worker.pg.count_sql("INSERT INTO verdict"), 2)


# ---------- 黑话 rules 读取 ----------


class SlangSourceTest(unittest.TestCase):
    """黑话规则：postgres 读 core.rules，sqlite 默认读 rules，解析逻辑一致。"""

    def _content(self):
        return json.dumps(
            {
                "entries": [
                    {"term": "老铁", "meaning": "朋友", "aliases": ["铁子"]},
                    {"term": "", "meaning": "空词条应忽略"},
                ]
            },
            ensure_ascii=False,
        )

    def test_postgres_reads_core_rules(self):
        row = {"content": self._content()}
        conn = FakePgConnection(lambda sql, params: [row])
        worker = make_worker(ingest_mod.INGEST_SOURCE_POSTGRES)
        entries = worker._read_source_slang(conn)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["term"], "老铁")
        self.assertEqual(entries[0]["aliases"], ["铁子"])
        self.assertIn("FROM core.rules", conn.queries[0][0])

    def test_sqlite_reads_rules(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE rules (version TEXT, kind TEXT, content TEXT, "
            "active INTEGER, published_at INTEGER)"
        )
        conn.execute(
            "INSERT INTO rules VALUES ('v1', 'slang', ?, 1, 1)", (self._content(),)
        )
        worker = make_worker(ingest_mod.INGEST_SOURCE_SQLITE)
        entries = worker._read_source_slang(conn)
        conn.close()
        self.assertEqual([item["term"] for item in entries], ["老铁"])

    def test_no_rules_returns_empty(self):
        worker = make_worker(ingest_mod.INGEST_SOURCE_POSTGRES)
        conn = FakePgConnection(lambda sql, params: [])
        self.assertEqual(worker._read_source_slang(conn), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
