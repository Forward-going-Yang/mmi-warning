"""SPA 静态托管：/api 前缀留给接口，其余路径回退 index.html。

WSCF_PORTAL_MODE=admin|screen 决定托管 web-dist/admin 还是 web-dist/screen；
构建产物不存在时返回友好提示页（不崩溃），API 照常可用。
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)

from .config import PortalConfig

logger = logging.getLogger(__name__)

_MISSING_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>Portal 前端未构建</title>
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f172a;color:#e2e8f0;margin:0}
main{max-width:720px;margin:80px auto;padding:0 24px;line-height:1.8}
h1{color:#38bdf8}
code{background:#1e293b;padding:2px 6px;border-radius:4px}
a{color:#38bdf8}
</style></head>
<body><main>
<h1>Portal 前端尚未构建</h1>
<p>当前模式：<strong>%(mode)s</strong>；期望的构建产物目录：<code>%(dist)s</code></p>
<p>请在仓库根目录执行 <code>%(build)s</code> 完成构建，或用 WSCF_PORTAL_WEB_DIST 指向已构建目录。</p>
<p>后端已正常启动：<a href="/api/health">/api/health</a> ｜ 接口文档：<a href="/docs">/docs</a></p>
</main></body></html>
"""


def attach_spa(app: FastAPI, config: PortalConfig) -> Path:
    """挂载 SPA fallback 路由（必须在所有 /api 路由之后注册）。"""
    dist = config.resolved_web_dist

    def _missing_page() -> HTMLResponse:
        package = "admin" if config.mode == "admin" else "screen"
        html = _MISSING_PAGE % {
            "mode": config.mode,
            "dist": str(dist),
            "build": "pnpm --filter @wscf/%s build" % package,
        }
        return HTMLResponse(html, status_code=200)

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str) -> Response:
        path = str(full_path or "").strip("/")
        if path == "api" or path.startswith("api/"):
            return JSONResponse(
                {"error": {"code": "E_NOT_FOUND", "message": "接口不存在"}},
                status_code=404,
            )
        root = dist.expanduser().resolve()
        if not root.is_dir():
            return _missing_page()
        try:
            candidate = (root / path).resolve()
            candidate.relative_to(root)
        except (ValueError, OSError):
            return JSONResponse(
                {"error": {"code": "E_NOT_FOUND", "message": "路径不合法"}},
                status_code=404,
            )
        if candidate.is_file():
            return FileResponse(candidate)
        if path:
            last_segment = path.rsplit("/", 1)[-1]
            if "." in last_segment:  # 缺失的静态资源不做 SPA 回退
                return PlainTextResponse("Not Found", status_code=404)
        index = root / "index.html"
        if index.is_file():
            return FileResponse(index)
        return _missing_page()

    return dist
