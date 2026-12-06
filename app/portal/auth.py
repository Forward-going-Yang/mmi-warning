"""Portal 登录与鉴权。

账号来源：优先 PostgreSQL core.users（P3/P4 后唯一账号库），SQLite users 仅作旧部署回退；
密码用 app.auth.verify_password 校验；JWT 复用 app.auth.issue_token / decode_token（HS256，密钥同中心服务）。
选择规则：WSCF_PORTAL_ACCOUNT_SOURCE=postgres|sqlite|auto（默认 auto：有 DSN 用 PG，否则 SQLite）。

演示模式（WSCF_PORTAL_DEV=1）下，仅当 SQLite 不可用时接受 900001/900002/900003 + 123456，
用于本地没有中心库时联调；SQLite 可用时永远以库中账号为准。
"""

from __future__ import annotations

import hmac
import logging
import sqlite3
import urllib.parse
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from typing import Annotated

from fastapi import Depends, Request

from app import auth as core_auth

from .config import PortalConfig
from .errors import PortalError

logger = logging.getLogger(__name__)

# 演示模式回退账号（仅 WSCF_PORTAL_DEV=1 且 SQLite 不可用时生效）。
DEV_PASSWORD = "123456"
DEV_ACCOUNTS: Dict[str, Dict[str, str]] = {
    "900001": {
        "user_id": "U-000001",
        "police_id": "900001",
        "name": "系统管理员",
        "role": "root",
        "staff_id": "900001",
        "room_scope": "",
    },
    "900002": {
        "user_id": "U-000002",
        "police_id": "900002",
        "name": "带班领导",
        "role": "leader",
        "staff_id": "900002",
        "room_scope": "",
    },
    "900003": {
        "user_id": "U-000003",
        "police_id": "900003",
        "name": "值班民警",
        "role": "officer",
        "staff_id": "900003",
        "room_scope": "cell-07",
    },
}


def _user_info(
    user_id: Any,
    police_id: Any,
    name: Any,
    role: Any,
    staff_id: Any,
    room_scope: Any,
) -> Dict[str, Any]:
    """构造契约 UserInfo。"""
    role_text = str(role or "officer")
    return {
        "user_id": str(user_id or ""),
        "police_id": str(police_id or ""),
        "name": str(name or ""),
        "role": role_text,
        "role_label": core_auth.ROLE_LABELS.get(role_text, role_text),
        "staff_id": str(staff_id or police_id or ""),
        "room_scope": str(room_scope or ""),
    }


def user_info_from_token(payload: Dict[str, Any]) -> Dict[str, Any]:
    """JWT payload -> 契约 UserInfo。"""
    payload = payload or {}
    return _user_info(
        payload.get("uid"),
        payload.get("sub"),
        payload.get("name"),
        payload.get("role"),
        payload.get("staff_id"),
        payload.get("room_scope"),
    )


class SQLiteAccountSource:
    """只读 SQLite users 表账号源。"""

    def __init__(self, path: str) -> None:
        self.path = str(path or "")

    def _connect(self) -> sqlite3.Connection:
        raw = self.path.strip()
        if not raw:
            raise FileNotFoundError("WSCF_SQLITE_PATH 未配置")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.is_file():
            raise FileNotFoundError(str(path))
        uri = "file:%s?mode=ro" % urllib.parse.quote(str(path), safe="/:")
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn

    def available(self) -> bool:
        """SQLite 账号库是否可读（文件存在且 users 表可查询）。"""
        try:
            with closing(self._connect()) as conn:
                conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            return True
        except Exception as exc:
            logger.debug("SQLite 账号库不可用 path=%s: %s", self.path, exc)
            return False

    def find_user(self, police_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """按警号查账号；返回 (found|not_found|unavailable, row)。"""
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM users WHERE police_id = ? LIMIT 1",
                    (str(police_id or "").strip(),),
                ).fetchone()
            if row is None:
                return "not_found", None
            return "found", dict(row)
        except Exception as exc:
            logger.warning("读取 SQLite 账号库失败 path=%s: %s", self.path, exc)
            return "unavailable", None



class PostgresAccountSource:
    """PostgreSQL core.users 账号源（唯一库模式）。"""

    def __init__(self, dsn: str) -> None:
        self.dsn = str(dsn or "")

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        if not self.dsn:
            raise RuntimeError("WSCF_PORTAL_DSN 未配置")
        return psycopg.connect(
            self.dsn,
            autocommit=True,
            row_factory=dict_row,
            connect_timeout=3,
            options="-c statement_timeout=3000",
        )

    def available(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1 FROM core.users LIMIT 1").fetchone()
            return True
        except Exception as exc:
            logger.debug("PG 账号库不可用 dsn=%s: %s", self.dsn.split("@")[-1], exc)
            return False

    def find_user(self, police_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """按警号查账号；返回 (found|not_found|unavailable, row)。"""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM core.users WHERE police_id = %s LIMIT 1",
                    (str(police_id or "").strip(),),
                ).fetchone()
            if row is None:
                return "not_found", None
            return "found", dict(row)
        except Exception as exc:
            logger.warning("读取 PG 账号库失败 dsn=%s: %s", self.dsn.split("@")[-1], exc)
            return "unavailable", None

class PortalAuth:
    """登录入口：SQLite 只读 + 开发模式回退。"""

    def __init__(self, config: PortalConfig) -> None:
        self.config = config
        source = str(getattr(config, "account_source", "auto") or "auto").lower()
        if source == "auto":
            source = "postgres" if config.dsn else "sqlite"
        self.source_name = source
        self.sqlite = SQLiteAccountSource(config.sqlite_path)
        self.pg = PostgresAccountSource(config.dsn) if source == "postgres" else None

    def available(self) -> bool:
        if self.pg is not None:
            return self.pg.available()
        return self.sqlite.available()

    def authenticate(self, police_id: str, password: str) -> Dict[str, Any]:
        """校验警号 + 密码，返回契约 UserInfo；失败抛 PortalError。"""
        police_id = str(police_id or "").strip()
        password = str(password or "")
        finder = self.pg if self.pg is not None else self.sqlite
        status, row = finder.find_user(police_id)
        if status == "found" and row is not None:
            try:
                enabled = int(row.get("status") or 0) == 1
            except (TypeError, ValueError):
                enabled = False
            verified = core_auth.verify_password(
                password, str(row.get("password_hash") or "")
            )
            if not enabled or not verified:
                raise PortalError("E_AUTH_FAILED", "警号或密码错误", 401)
            return _user_info(
                row.get("user_id"),
                row.get("police_id") or police_id,
                row.get("name"),
                row.get("role"),
                row.get("staff_id"),
                row.get("room_scope"),
            )
        if status == "not_found":
            raise PortalError("E_AUTH_FAILED", "警号或密码错误", 401)
        # SQLite 不可用
        if self.config.dev:
            account = DEV_ACCOUNTS.get(police_id)
            if account is not None and hmac.compare_digest(password, DEV_PASSWORD):
                logger.info("演示模式回退账号登录: %s", police_id)
                return _user_info(
                    account["user_id"],
                    account["police_id"],
                    account["name"],
                    account["role"],
                    account["staff_id"],
                    account["room_scope"],
                )
            raise PortalError("E_AUTH_FAILED", "警号或密码错误", 401)
        raise PortalError("E_AUTH_UNAVAILABLE", "账号库不可用，请联系管理员", 503)


# ---------- FastAPI 鉴权依赖 ----------


def current_user(request: Request) -> Dict[str, Any]:
    """从 Authorization: Bearer 解析 JWT；失败 401。"""
    token = core_auth.bearer_token(request.headers)
    payload = core_auth.decode_token(token)
    if not payload:
        raise PortalError("E_AUTH_REQUIRED", "未登录或登录已过期", 401)
    return payload


CurrentUser = Annotated[Dict[str, Any], Depends(current_user)]


def require_roles(*roles: str):
    """生成角色校验依赖（403 E_FORBIDDEN）。"""
    allowed = {str(role) for role in roles}

    def dependency(user: CurrentUser) -> Dict[str, Any]:
        if allowed and str(user.get("role") or "") not in allowed:
            raise PortalError("E_FORBIDDEN", "当前账号无权限", 403)
        return user

    return dependency


RequireManager = Depends(require_roles("root", "leader"))
