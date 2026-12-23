"""GET /api/app/build：SPA 构建指纹，供前端检测新构建后自动 reload（F-001 §6.8）。

返回当前 portal 托管的 `web-dist/<mode>/index.html` 的 sha256 指纹；
前端加载时记下 token，之后每 30s 轮询，变化即 reload（有任务时延后、`?demo=1` 只提示）。
不依赖登录态（指纹不含敏感信息，且登录页也需要能检测更新）。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request

from .common import get_config

logger = logging.getLogger(__name__)

router = APIRouter(tags=["app-build"])


def _fingerprint(index: Path) -> Optional[Dict[str, Any]]:
    """计算 index.html 指纹；文件不可读返回 None。"""
    try:
        data = index.read_bytes()
        stat = index.stat()
    except OSError as exc:
        logger.debug("读取 SPA index.html 失败 %s: %s", index, exc)
        return None
    return {
        "token": hashlib.sha256(data).hexdigest()[:16],
        "size": int(stat.st_size),
        "mtime": int(stat.st_mtime),
    }


@router.get("/app/build")
def app_build(request: Request) -> dict:
    """当前 SPA 构建指纹；token 为 None 表示 index.html 不可读。"""
    config = get_config(request)
    index = Path(config.resolved_web_dist) / "index.html"
    info = _fingerprint(index)
    if info is None:
        return {"token": None, "size": None, "mtime": None, "error": "index.html 不可读"}
    return {"token": info["token"], "size": info["size"], "mtime": info["mtime"], "error": None}
