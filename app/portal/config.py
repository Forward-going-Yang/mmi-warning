"""Portal 运行期配置：全部来自环境变量，缺省值面向中心机默认部署。

环境变量（见 config/portal.env.example）：
- WSCF_PORTAL_DSN        PostgreSQL DSN
- WSCF_CENTER_API        中心 API（vllm/ASR/SSE），探测 /v1/health、代理 /v1/stream
- WSCF_EDGE_API          边缘盒 API，探测 /health
- WSCF_CENTER_STREAM_CONNECT_TIMEOUT  大屏 SSE 代理连接中心超时（秒，默认 3）
- WSCF_CENTER_STREAM_READ_TIMEOUT     SSE 上游空闲读超时（秒，默认 30）
- WSCF_CENTER_STREAM_MAX_S            单条 SSE 代理连接最长存活（秒，默认 600）
- WSCF_MODEL_CTL_UNLOCK_FILE          模型启停解锁 flag 文件（缺省 <repo>/config/live_control.on）
- WSCF_MODEL_CTL_XB                   模型启停 SSH 目标（缺省 xb@192.168.1.142）
- WSCF_SQLITE_PATH       中心 SQLite 路径（只读账号/同步源）
- WSCF_PORTAL_MODE       admin | screen，决定托管哪个 SPA
- WSCF_PORTAL_WEB_DIST   SPA 构建产物目录（缺省 <repo>/web-dist/<mode>）
- WSCF_PORTAL_DEV        1 = 本地开发模式（SQLite 不可用时回退演示账号）
- WSCF_PORTAL_PORT       监听端口（仅 python -m app.portal.main 使用）
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
# 默认 DSN 指向本地开发 PostgreSQL；中心机部署必须用 WSCF_PORTAL_DSN 覆盖。
DEFAULT_DSN = "postgresql://wscf:wscf_dev_pw@127.0.0.1:5432/wscf_portal"
# 中心 wscf-api（.142:8080）；现场可用 WSCF_CENTER_API 覆盖。
DEFAULT_CENTER_API = "http://192.168.1.142:8080"
# 中心 SSE 广播路径（GET，text/event-stream）。
CENTER_STREAM_PATH = "/v1/stream"
DEFAULT_EDGE_API = "http://192.168.1.164:8765"
DEFAULT_SQLITE_PATH = "/home/xb/wscf/data/wscf.db"
VALID_MODES = ("admin", "screen")


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value is None or not str(value).strip():
        return default
    return str(value).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(str(raw).strip()) if raw is not None and str(raw).strip() else default
    except ValueError:
        return default


@dataclass
class PortalConfig:
    """Portal 进程级配置（启动时读一次环境变量）。"""

    dsn: str = DEFAULT_DSN
    center_api: str = DEFAULT_CENTER_API
    edge_api: str = DEFAULT_EDGE_API
    sqlite_path: str = DEFAULT_SQLITE_PATH
    account_source: str = "auto"  # auto|postgres|sqlite（auto：有 DSN 用 PG）
    mode: str = "admin"
    web_dist: str = ""
    dev: bool = False
    port: int = 8501
    host: str = "0.0.0.0"
    probe_timeout_s: float = 2.0
    model_cache_ttl_s: float = 3.0
    # 模型启停控制（F-001）：flag 文件解锁 + 中心机 SSH 目标。
    model_ctl_unlock_file: str = str(REPO_ROOT / "config" / "live_control.on")
    model_ctl_xb_target: str = "xb@192.168.1.142"
    db_timeout_s: float = 3.0
    # 大屏 SSE 代理（GET /api/screen/stream -> 中心 /v1/stream）的超时控制。
    stream_connect_timeout_s: float = 3.0
    stream_read_timeout_s: float = 30.0
    stream_max_s: float = 600.0

    @property
    def center_health_url(self) -> str:
        return self.center_api.rstrip("/") + "/v1/health"

    @property
    def center_stream_url(self) -> str:
        """中心 SSE 广播地址；大屏只借它做「变更通知」，数据仍走 /api/screen/state。"""
        return self.center_api.rstrip("/") + CENTER_STREAM_PATH

    @property
    def edge_health_url(self) -> str:
        return self.edge_api.rstrip("/") + "/health"

    @property
    def resolved_web_dist(self) -> Path:
        """SPA 构建产物目录；未显式配置时按 mode 取 <repo>/web-dist/<mode>。"""
        raw = str(self.web_dist or "").strip()
        if raw:
            return Path(raw).expanduser()
        return REPO_ROOT / "web-dist" / self.mode


def load_config() -> PortalConfig:
    """从环境变量加载配置。"""
    mode_raw = _env("WSCF_PORTAL_MODE", "admin").lower()
    mode = mode_raw if mode_raw in VALID_MODES else "admin"
    if mode != mode_raw:
        logger.warning("WSCF_PORTAL_MODE=%r 不合法，回退 admin", mode_raw)
    try:
        port = int(_env("WSCF_PORTAL_PORT", "8501"))
    except ValueError:
        port = 8501
    return PortalConfig(
        dsn=_env("WSCF_PORTAL_DSN", DEFAULT_DSN),
        center_api=_env("WSCF_CENTER_API", DEFAULT_CENTER_API),
        edge_api=_env("WSCF_EDGE_API", DEFAULT_EDGE_API),
        sqlite_path=_env("WSCF_SQLITE_PATH", DEFAULT_SQLITE_PATH),
        account_source=_env("WSCF_PORTAL_ACCOUNT_SOURCE", "auto").lower(),
        mode=mode,
        web_dist=_env("WSCF_PORTAL_WEB_DIST", ""),
        dev=_env_bool("WSCF_PORTAL_DEV", False),
        port=port,
        host=_env("WSCF_PORTAL_HOST", "0.0.0.0"),
        probe_timeout_s=_env_float("WSCF_PORTAL_PROBE_TIMEOUT", 2.0),
        model_cache_ttl_s=_env_float("WSCF_PORTAL_MODEL_CACHE_TTL", 3.0),
        model_ctl_unlock_file=_env(
            "WSCF_MODEL_CTL_UNLOCK_FILE", str(REPO_ROOT / "config" / "live_control.on")
        ),
        model_ctl_xb_target=_env("WSCF_MODEL_CTL_XB", "xb@192.168.1.142"),
        db_timeout_s=_env_float("WSCF_PORTAL_DB_TIMEOUT", 3.0),
        # 下限保护：避免误配 0/负数把 SSE 代理变成瞬时断开或永不超时。
        stream_connect_timeout_s=max(
            0.5, _env_float("WSCF_CENTER_STREAM_CONNECT_TIMEOUT", 3.0)
        ),
        stream_read_timeout_s=max(
            1.0, _env_float("WSCF_CENTER_STREAM_READ_TIMEOUT", 30.0)
        ),
        stream_max_s=max(5.0, _env_float("WSCF_CENTER_STREAM_MAX_S", 600.0)),
    )


_CONFIG: Optional[PortalConfig] = None


def get_config() -> PortalConfig:
    """进程级配置单例（首次调用时读取环境变量）。"""
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


def reset_config() -> None:
    """清空配置缓存（仅测试/脚本重新读取环境变量时使用）。"""
    global _CONFIG
    _CONFIG = None
