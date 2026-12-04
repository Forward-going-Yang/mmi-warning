"""登录与当前账号接口（复用 app.auth 的 JWT 签发/校验）。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app import auth as core_auth

from ..auth import CurrentUser, user_info_from_token
from .common import get_auth

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginIn(BaseModel):
    """警号 + 密码。"""

    police_id: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


@router.post("/login")
def login(request: Request, body: LoginIn) -> dict:
    """登录成功返回 JWT（8 小时有效）与 UserInfo。"""
    info = get_auth(request).authenticate(body.police_id, body.password)
    token = core_auth.issue_token(info)
    return {"token": token, "user": info}


@router.get("/me")
def me(user: CurrentUser) -> dict:
    """当前登录账号信息。"""
    return user_info_from_token(user)
