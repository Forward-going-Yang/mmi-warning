"""GET /api/health（公开）：服务与依赖健康检查。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app import __version__

from .common import get_auth, get_db, now_ms

router = APIRouter(tags=["health"])


@router.get("/health")
def health(request: Request) -> dict:
    """ok 表示 Portal 主库可用；sqlite 单独上报账号/同步源状态。"""
    db_ok = False
    try:
        db_ok = get_db(request).healthy()
    except Exception:
        db_ok = False
    sqlite_ok = False
    try:
        sqlite_ok = get_auth(request).available()
    except Exception:
        sqlite_ok = False
    return {
        "ok": bool(db_ok),
        "db": bool(db_ok),
        "sqlite": bool(sqlite_ok),
        "version": __version__,
        "ts": now_ms(),
    }
