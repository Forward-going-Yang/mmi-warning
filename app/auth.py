"""账号与鉴权（最小实现）：3 个固定账号、登录发 JWT、按角色控制权限。

设计取舍（2026-11-28）：只做登录与权限区分，不做注册/短信/改密，避免本末倒置。
账号由数据库初始化时写入，密码统一 123456（首次上线前必须改）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional


# 角色 -> 权限集合；root 用通配符
ROLE_PERMISSIONS: Dict[str, set] = {
    "root": {"*"},
    "leader": {
        "view_clues", "review_clue", "view_ledger", "view_rules",
        "view_staff", "view_suppressed", "ack_push", "export",
    },
    "officer": {"view_clues", "review_clue", "ack_push"},
}

ROLE_LABELS = {"root": "系统管理员", "leader": "带班领导", "officer": "值班民警"}

# 初始化写入的 3 个账号（警号、姓名、角色、手机）
SEED_USERS = (
    {"police_id": "900001", "name": "系统管理员", "role": "root", "phone": "13800000001"},
    {"police_id": "900002", "name": "带班领导", "role": "leader", "phone": "13800000002"},
    {"police_id": "900003", "name": "值班民警", "role": "officer", "phone": "13800000003"},
)
DEFAULT_PASSWORD = "123456"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
TOKEN_TTL_S = 8 * 3600

# 无需登录的路径（健康检查、边缘上报、登录本身）
OPEN_PATHS = (
    "/", "/v1/health", "/v1/events", "/v1/ingest", "/v1/auth/login",
    "/docs", "/redoc", "/openapi.json",
)


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """scrypt 加盐哈希，格式 scrypt$n$r$p$salt$hash（不依赖第三方库）。"""
    raw = str(password or "")
    if not raw:
        raise ValueError("密码不能为空")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        raw.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32
    )
    return "scrypt$%d$%d$%d$%s$%s" % (
        SCRYPT_N, SCRYPT_R, SCRYPT_P, salt.hex(), digest.hex(),
    )


def verify_password(password: str, stored: str) -> bool:
    """校验密码；格式不合法一律返回 False。"""
    try:
        algo, n, r, p, salt_hex, digest_hex = str(stored or "").split("$")
        if algo != "scrypt":
            return False
        digest = hashlib.scrypt(
            str(password or "").encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), dklen=32,
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _jwt_secret() -> str:
    """JWT 密钥：优先环境变量，其次 ~/.config/wscf/jwt.secret（自动生成）。"""
    env = os.environ.get("WSCF_JWT_SECRET")
    if env:
        return env
    path = Path(os.path.expanduser("~/.config/wscf/jwt.secret"))
    try:
        if path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
        value = secrets.token_hex(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n", encoding="utf-8")
        path.chmod(0o600)
        return value
    except OSError:
        return "wscf-demo-secret-change-me"


def _b64url(data: bytes) -> str:
    """URL 安全 base64（去 padding）。"""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    """base64url 解码（补 padding）。"""
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def issue_token(user: Dict[str, Any], ttl_s: int = TOKEN_TTL_S) -> str:
    """签发 HS256 JWT（内置实现，不依赖 PyJWT）。"""
    now = int(time.time())
    payload = {
        "sub": str(user.get("police_id") or ""),
        "uid": str(user.get("user_id") or ""),
        "name": str(user.get("name") or ""),
        "role": str(user.get("role") or "officer"),
        "staff_id": str(user.get("staff_id") or user.get("police_id") or ""),
        "room_scope": str(user.get("room_scope") or ""),
        "iat": now,
        "exp": now + int(ttl_s),
    }
    header = {"alg": "HS256", "typ": "JWT"}
    segments = [
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")),
        _b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")),
    ]
    signing_input = ".".join(segments).encode("ascii")
    signature = hmac.new(_jwt_secret().encode("utf-8"), signing_input, hashlib.sha256).digest()
    segments.append(_b64url(signature))
    return ".".join(segments)


def decode_token(token: str) -> Optional[Dict[str, Any]]:
    """校验签名与过期时间；失败返回 None。"""
    try:
        head, body, sig = str(token or "").split(".")
        signing_input = (head + "." + body).encode("ascii")
        expected = hmac.new(_jwt_secret().encode("utf-8"), signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(_b64url(expected), sig):
            return None
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
        return payload
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def bearer_token(headers: Any) -> str:
    """从 Authorization: Bearer xxx 里取 token。"""
    raw = str(headers.get("authorization") or headers.get("Authorization") or "")
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return ""


def has_perm(role: str, perm: str) -> bool:
    """判断角色是否具备权限。"""
    perms = ROLE_PERMISSIONS.get(str(role or ""), set())
    return "*" in perms or perm in perms


def required_permission(method: str, path: str) -> Optional[str]:
    """请求 -> 所需权限；None 表示公开。"""
    path = str(path or "")
    method = str(method or "GET").upper()
    if any(path == p or path.startswith(p + "/") for p in OPEN_PATHS):
        return None
    if path.startswith("/v1/users"):
        return "manage_users"
    if path.startswith("/v1/ledger"):
        return "view_ledger"
    if path.startswith("/v1/suppressed"):
        return "view_suppressed"
    if path.startswith("/v1/staff"):
        return "edit_staff" if method != "GET" else "view_staff"
    if path.startswith("/v1/rules"):
        return "edit_rules" if method != "GET" else "view_rules"
    if path.startswith("/v1/schedule"):
        return "edit_rules" if method != "GET" else "view_rules"
    if path.startswith("/v1/push") and method == "POST":
        return "ack_push"
    if path.endswith("/review"):
        return "review_clue"
    if path.startswith("/v1/"):
        return "view_clues"
    return None
