"""PostgreSQL 访问层：psycopg3 连接池 + 简单查询辅助。

连接池在应用 lifespan 中打开；PostgreSQL 暂不可用时接口返回 503 E_DB_UNAVAILABLE。
psycopg_pool 的 wait() 超时会把池标记为 closed，因此失败时清空引用并在后续请求中
限频重建连接池 —— PostgreSQL 恢复后无需重启进程即可自愈。
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence

import psycopg
import psycopg_pool
from psycopg.rows import dict_row

from .errors import PortalError

logger = logging.getLogger(__name__)

# PostgreSQL 启动时不可用后，最多每 5 秒尝试重新建池一次，避免每个请求都阻塞在建池上。
RECONNECT_INTERVAL_S = 5.0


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
        return True

    def _ensure_pool(self) -> bool:
        """连接池可用则返回 True；不可用时限频重建（支持 PostgreSQL 恢复自愈）。"""
        pool = self._pool
        if pool is not None and not pool.closed:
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
