"""监所管理 Portal 后端：FastAPI + PostgreSQL + SQLite→PG 同步 worker。

入口：
- app.portal.main:app：HTTP 服务（/api/* 接口 + admin/screen SPA 静态托管）
- python -m app.portal.ingest：中心 SQLite → PostgreSQL 同步 worker
- python -m app.portal.dev_seed：本地开发演示消息（勿在生产执行）
"""

from app import __version__

__all__ = ["__version__"]
