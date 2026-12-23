"""PostgreSQL 访问层：psycopg3 连接池 + 简单查询辅助。

连接池在应用 lifespan 中打开；PostgreSQL 暂不可用时接口返回 503 E_DB_UNAVAILABLE。
psycopg_pool 的 wait() 超时会把池标记为 closed，因此失败时清空引用并在后续请求中
限频重建连接池 —— PostgreSQL 恢复后无需重启进程即可自愈。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import psycopg
import psycopg_pool
from psycopg.rows import dict_row

from .errors import PortalError

logger = logging.getLogger(__name__)

# PostgreSQL 启动时不可用后，最多每 5 秒尝试重新建池一次，避免每个请求都阻塞在建池上。
RECONNECT_INTERVAL_S = 5.0

# ---------- 监室（cell）幂等迁移（v4，2026-12-07） ----------
# 与 app/portal/sql/schema.sql 的 v4 段等价；放在启动时执行，避免升级包漏跑 SQL。
# 迁移只新增表/列/索引并回填，不改动 room 文本，可重复执行。

CELL_SCHEMA_DDL: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS cell (
      cell_id    TEXT PRIMARY KEY,
      area_id    TEXT NOT NULL REFERENCES prison_area(area_id),
      name       TEXT NOT NULL,
      capacity   INTEGER,
      status     TEXT NOT NULL DEFAULT 'normal',
      deleted_at BIGINT,
      created_at BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
    )
    """,
    "ALTER TABLE inmate ADD COLUMN IF NOT EXISTS cell_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_cell_area ON cell(area_id)",
    "CREATE INDEX IF NOT EXISTS idx_inmate_cell ON inmate(cell_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_cell_area_name_active "
    "ON cell(area_id, name) WHERE deleted_at IS NULL",
)

#: 迁移生成 cell_id 的固定前缀（大写字母 + 短哈希，不会与 CRUD 的 C-001 序号冲突）。
CELL_MIGRATION_ID_PREFIX = "C-M"

# ---------- 设备绑定规则迁移（v6，2026-12-15） ----------
# 与 app/portal/sql/schema.sql 的 v6 段、scripts/db/device_binding_20261215.sql 等价：
# device.cell_id（设备所在监室）+ node_id 未删除内唯一索引。只加列/索引，不回填旧数据。

DEVICE_BINDING_SCHEMA_DDL: Tuple[str, ...] = (
    "ALTER TABLE device ADD COLUMN IF NOT EXISTS cell_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_device_cell ON device(cell_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_device_node_active "
    "ON device(node_id) WHERE node_id IS NOT NULL AND deleted_at IS NULL",
)

# ---------- 复核记录表迁移（v11，2026-12-21 复核页合同 §3） ----------
# 与 app/portal/sql/schema.sql 的 review_record 段等价；只新增表/索引，不改旧表。

REVIEW_SCHEMA_DDL: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS review_record (
      item_type   TEXT NOT NULL,
      item_id     TEXT NOT NULL,
      decision    TEXT NOT NULL,
      note        TEXT,
      reviewer    TEXT,
      reviewed_at BIGINT,
      created_at  BIGINT NOT NULL,
      prev_level  SMALLINT,
      PRIMARY KEY (item_type, item_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_review_record_reviewed "
    "ON review_record(item_type, reviewed_at DESC)",
)


def migration_cell_id(area_id: Any, room: Any) -> str:
    """迁移用确定性 cell_id：同一 (area_id, room) 永远得到同一个 ID（幂等）。"""
    digest = hashlib.sha1(
        ("%s|%s" % (str(area_id or "").strip(), str(room or "").strip())).encode("utf-8")
    ).hexdigest()[:8]
    return CELL_MIGRATION_ID_PREFIX + digest


def backfill_cells(db: Any) -> Dict[str, int]:
    """按现有 inmate.area_id/room 建监室并回填 inmate.cell_id（幂等）。

    规则：
    - 只处理未删除且 room 非空、area_id 非空、cell_id 仍为空的犯人；
    - 同一 (area_id, room) 复用已有未删除 cell，避免重复建；
    - 若同名 cell 已被软删则恢复（deleted_at=NULL）后回填，保持迁移后不丢人；
    - 建的 cell 名 = btrim(room)，保留 inmate.room 文本不动。
    """
    stats = {"cells_created": 0, "cells_restored": 0, "inmates_linked": 0}
    rows = db.fetch_all(
        "SELECT DISTINCT i.area_id AS area_id, btrim(i.room) AS room "
        "FROM inmate i "
        "WHERE i.deleted_at IS NULL AND i.area_id IS NOT NULL "
        "AND i.room IS NOT NULL AND btrim(i.room) <> '' AND i.cell_id IS NULL "
        "ORDER BY i.area_id, btrim(i.room)"
    ) or []
    rooms_by_area: Dict[str, List[str]] = {}
    for row in rows:
        area_id = str(row.get("area_id") or "").strip()
        room = str(row.get("room") or "").strip()
        if not area_id or not room:
            continue
        rooms_by_area.setdefault(area_id, [])
        if room not in rooms_by_area[area_id]:
            rooms_by_area[area_id].append(room)
    for area_id, rooms in rooms_by_area.items():
        existing = db.fetch_all(
            "SELECT cell_id, name, deleted_at FROM cell WHERE area_id = %s",
            (area_id,),
        ) or []
        by_name: Dict[str, Tuple[str, Any]] = {}
        for row in existing:
            name = str(row.get("name") or "").strip()
            cell_id = str(row.get("cell_id") or "").strip()
            if not name or not cell_id:
                continue
            current = by_name.get(name)
            # 未删除的优先；同名多条（历史脏数据）时任取一条未删除的
            if current is None or (current[1] is not None and row.get("deleted_at") is None):
                by_name[name] = (cell_id, row.get("deleted_at"))
        for room in rooms:
            hit = by_name.get(room)
            if hit is None:
                cell_id = migration_cell_id(area_id, room)
                db.execute(
                    "INSERT INTO cell (cell_id, area_id, name, status) "
                    "VALUES (%s, %s, %s, 'normal') ON CONFLICT (cell_id) DO NOTHING",
                    (cell_id, area_id, room),
                )
                stats["cells_created"] += 1
            elif hit[1] is not None:
                cell_id = hit[0]
                db.execute(
                    "UPDATE cell SET deleted_at = NULL WHERE cell_id = %s",
                    (cell_id,),
                )
                stats["cells_restored"] += 1
            else:
                cell_id = hit[0]
            linked = db.execute(
                "UPDATE inmate SET cell_id = %s "
                "WHERE area_id = %s AND btrim(room) = %s "
                "AND cell_id IS NULL AND deleted_at IS NULL",
                (cell_id, area_id, room),
            )
            stats["inmates_linked"] += int(linked or 0)
    return stats


def ensure_cell_schema(db: Any, *, backfill: bool = True) -> Dict[str, int]:
    """幂等建 cell 表/补 inmate.cell_id/建索引/建 review_record，并按现有数据回填。

    返回回填统计；任何 SQL 错误由调用方决定是否只告警（启动流程不应因此失败）。
    """
    for statement in CELL_SCHEMA_DDL:
        db.execute(statement)
    # 设备绑定规则（v6）：补 device.cell_id 与 node_id 唯一索引，可重复执行。
    for statement in DEVICE_BINDING_SCHEMA_DDL:
        db.execute(statement)
    # 复核记录表（v11，2026-12-21）：新增表 + 索引，可重复执行；不改旧表。
    for statement in REVIEW_SCHEMA_DDL:
        db.execute(statement)
    stats = {"cells_created": 0, "cells_restored": 0, "inmates_linked": 0}
    if backfill:
        stats.update(backfill_cells(db))
    return stats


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


class PortalDB:
    """psycopg_pool 连接池封装；所有查询使用参数化 SQL。"""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 8,
        timeout_s: float = 3.0,
    ) -> None:
        self.dsn = str(dsn or "")
        self.timeout_s = float(timeout_s or 3.0)
        self._min_size = max(1, int(min_size))
        self._max_size = max(self._min_size, int(max_size))
        self._pool: Optional[psycopg_pool.ConnectionPool] = None
        self._last_open_attempt = 0.0
        self._open_lock = threading.Lock()
        #: cell 迁移（建表/补列/回填）成功一次后置 True，连接池重建时不重复跑。
        self._cell_schema_ready = False
        self._cell_schema_last_attempt = 0.0

    # ---------- 生命周期 ----------

    def _close_pool(self) -> None:
        pool, self._pool = self._pool, None
        if pool is None:
            return
        try:
            if not pool.closed:
                pool.close()
        except Exception as exc:  # 关闭阶段异常不影响进程退出
            logger.warning("关闭 PostgreSQL 连接池失败: %s", exc)

    def open(self, wait_s: float = 2.0) -> bool:
        """打开（或重建）连接池；返回 PostgreSQL 是否已就绪（失败不抛异常）。"""
        self._last_open_attempt = time.monotonic()
        if self._pool is not None and self._pool.closed:
            self._pool = None
        if self._pool is None:
            try:
                pool = psycopg_pool.ConnectionPool(
                    conninfo=self.dsn,
                    min_size=self._min_size,
                    max_size=self._max_size,
                    open=False,
                    timeout=self.timeout_s,
                    name="wscf-portal",
                )
                pool.open(wait=False)
                self._pool = pool
            except Exception as exc:  # 配置错误等：记录但不阻塞服务启动
                logger.warning("PostgreSQL 连接池初始化失败: %s", exc)
                self._close_pool()
                return False
        try:
            self._pool.wait(timeout=max(0.1, float(wait_s)))
        except Exception as exc:
            logger.warning(
                "PostgreSQL 暂不可用（%s），接口将返回 503，约每 %.0f 秒自动重试",
                exc,
                RECONNECT_INTERVAL_S,
            )
            self._close_pool()
            return False
        logger.info("PostgreSQL 连接池就绪 dsn=%s", mask_dsn(self.dsn))
        self._ensure_cell_schema()
        return True

    def _ensure_cell_schema(self) -> None:
        """启动/重连后执行监室幂等迁移；失败只告警，不阻塞 portal 启动。"""
        if self._cell_schema_ready:
            return
        self._cell_schema_last_attempt = time.monotonic()
        try:
            stats = ensure_cell_schema(self)
        except Exception as exc:  # 库不可用/权限不足：各接口仍按原逻辑工作
            logger.warning(
                "cell 表迁移失败（可手工执行 app/portal/sql/schema.sql）: %s", exc
            )
            return
        self._cell_schema_ready = True
        logger.info("cell 表迁移完成 %s", stats)

    def _ensure_pool(self) -> bool:
        """连接池可用则返回 True；不可用时限频重建（支持 PostgreSQL 恢复自愈）。"""
        pool = self._pool
        if pool is not None and not pool.closed:
            if (
                not self._cell_schema_ready
                and time.monotonic() - float(self._cell_schema_last_attempt or 0.0) >= 30.0
            ):
                self._ensure_cell_schema()
            return True
        with self._open_lock:
            pool = self._pool
            if pool is not None and not pool.closed:
                return True
            if (
                time.monotonic() - float(self._last_open_attempt or 0.0)
                < RECONNECT_INTERVAL_S
            ):
                return False
            return self.open(wait_s=min(1.0, self.timeout_s))

    def close(self) -> None:
        """关闭连接池（幂等）。"""
        self._close_pool()

    def healthy(self, timeout_s: float = 1.0) -> bool:
        """轻量健康检查（SELECT 1）。"""
        if not self._ensure_pool():
            return False
        pool = self._pool
        if pool is None:
            return False
        try:
            with pool.connection(timeout=timeout_s) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            return True
        except Exception as exc:
            logger.debug("PostgreSQL 健康检查失败: %s", exc)
            return False

    # ---------- 查询辅助 ----------

    @contextmanager
    def connection(self, timeout_s: Optional[float] = None) -> Iterator[psycopg.Connection]:
        """借出一条连接；退出块时自动提交（异常回滚）。"""
        if not self._ensure_pool() or self._pool is None:
            raise PortalError("E_DB_UNAVAILABLE", "数据库暂不可用，请稍后重试", 503)
        try:
            with self._pool.connection(timeout=timeout_s or self.timeout_s) as conn:
                yield conn
        except PortalError:
            raise
        except (
            psycopg_pool.PoolTimeout,
            psycopg_pool.PoolClosed,
            psycopg.OperationalError,
        ) as exc:
            logger.warning("PostgreSQL 访问失败: %s", exc)
            raise PortalError("E_DB_UNAVAILABLE", "数据库暂不可用，请稍后重试", 503) from exc

    def fetch_all(
        self, sql: str, params: Optional[Sequence[Any]] = None
    ) -> List[Dict[str, Any]]:
        """执行查询返回全部行（dict）。"""
        with self.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params)
                return [dict(row) for row in cur.fetchall()]

    def fetch_one(
        self, sql: str, params: Optional[Sequence[Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """执行查询返回首行或 None。"""
        with self.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
                return dict(row) if row else None

    def fetch_val(
        self, sql: str, params: Optional[Sequence[Any]] = None, default: Any = None
    ) -> Any:
        """执行单列查询并返回首行首列。"""
        row = self.fetch_one(sql, params)
        if not row:
            return default
        return next(iter(row.values()))

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> int:
        """执行写语句，返回受影响行数。"""
        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return int(cur.rowcount or 0)

    def execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> int:
        """批量执行写语句，返回受影响行数。"""
        if not rows:
            return 0
        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, rows)
                return int(cur.rowcount or 0)
