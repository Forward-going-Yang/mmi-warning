"""Portal FastAPI 应用入口。

- module-level app = create_app()，供 uvicorn app.portal.main:app 直接加载
- /api/* 为契约接口；其余路径按 WSCF_PORTAL_MODE 托管 admin/screen SPA
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import __version__

from .api import (
    app_build,
    areas,
    clues,
    capture,
    clues_related,
    devices,
    emotion_compare,
    emotion_live,
    health,
    history,
    inmates,
    model_control,
    models,
    recording,
    reviews,
    screen_recording,
    rules,
    screen,
    services,
    staff,
    tree,
)
from .api import auth as auth_api
from .auth import PortalAuth
from .config import PortalConfig, get_config
from .db import PortalDB, mask_dsn
from .errors import PortalError
from .static import attach_spa

logger = logging.getLogger(__name__)


class PortalState:
    """应用级单例：配置、PostgreSQL 连接池、账号源。"""

    def __init__(self, config: PortalConfig) -> None:
        self.config = config
        self.db = PortalDB(config.dsn, timeout_s=config.db_timeout_s)
        self.auth = PortalAuth(config)

    def start(self) -> None:
        self.db.open(wait_s=2.0)
        self._ensure_schema_extensions()

    def _ensure_schema_extensions(self) -> None:
        """把新增列补到已建好的库上（幂等，失败只告警不影响启动）。

        与 app/portal/sql/migrate_v3.sql 等价；放在启动时做，避免升级包漏跑 SQL。
        """
        try:
            self.db.execute(
                "ALTER TABLE message ADD COLUMN IF NOT EXISTS emotion_detail JSONB"
            )
        except Exception as exc:  # pragma: no cover - 库不可用由各接口统一返回 503
            logger.warning("message.emotion_detail 补列失败（可手工执行 migrate_v3.sql）: %s", exc)

    def stop(self) -> None:
        self.db.close()


def _summarize_validation(exc: RequestValidationError) -> str:
    parts = []
    for item in (exc.errors() or [])[:3]:
        location = ".".join(
            str(part) for part in (item.get("loc") or []) if part not in ("body",)
        )
        message = str(item.get("msg") or "参数不合法")
        parts.append(("%s: %s" % (location, message)) if location else message)
    return "；".join(parts) or "请求参数不合法"


def create_app(config: Optional[PortalConfig] = None) -> FastAPI:
    """构建 FastAPI 应用（测试可传入自定义配置）。"""
    cfg = config or get_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = PortalState(cfg)
        app.state.portal = state
        state.start()
        logger.info(
            "Portal 启动 mode=%s db=%s center=%s edge=%s sqlite=%s dev=%s",
            cfg.mode,
            mask_dsn(cfg.dsn),
            cfg.center_api,
            cfg.edge_api,
            cfg.sqlite_path,
            cfg.dev,
        )
        try:
            yield
        finally:
            state.stop()

    app = FastAPI(
        title="监所管理 Portal API",
        version=__version__,
        description="前后端分离监所管理 Portal：/api 契约见 docs/portal-api.md。",
        lifespan=lifespan,
    )
    app.state.portal_config = cfg

    @app.exception_handler(PortalError)
    async def _portal_error_handler(
        request: Request, exc: PortalError
    ) -> JSONResponse:
        return JSONResponse(exc.payload(), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            {
                "error": {
                    "code": "E_INVALID_PAYLOAD",
                    "message": _summarize_validation(exc),
                }
            },
            status_code=400,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        return JSONResponse(
            {
                "error": {
                    "code": "E_HTTP_%s" % exc.status_code,
                    "message": str(exc.detail),
                }
            },
            status_code=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未处理的异常 path=%s", request.url.path)
        return JSONResponse(
            {"error": {"code": "E_INTERNAL", "message": "服务内部错误"}},
            status_code=500,
        )

    api_router = APIRouter(prefix="/api")
    for module in (
        health,
        app_build,
        auth_api,
        models,
        model_control,
        staff,
        areas,
        inmates,
        devices,
        clues,
        clues_related,
        history,
        rules,
        screen,
        capture,
        services,
        tree,
        emotion_compare,
        emotion_live,
        recording,
        reviews,
        screen_recording,
    ):
        api_router.include_router(module.router)
    app.include_router(api_router)

    dist = attach_spa(app, cfg)
    logger.info(
        "SPA 静态目录 mode=%s dist=%s exists=%s", cfg.mode, dist, dist.is_dir()
    )
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    _config = get_config()
    uvicorn.run(
        "app.portal.main:app",
        host=_config.host,
        port=_config.port,
        log_level=os.environ.get("WSCF_PORTAL_LOG_LEVEL", "info"),
    )
