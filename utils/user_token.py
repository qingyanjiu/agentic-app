"""当前对话连接的用户登录令牌（X-User-Token，用于 frontend 鉴权模式）。"""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Optional

USER_TOKEN_HEADER = "X-User-Token"
_USER_TOKEN: ContextVar[str] = ContextVar("user_token", default="")


def normalize_user_token(raw: Optional[str]) -> str:
    """去掉首尾空白与可选的 Bearer 前缀；空值返回空串。"""
    value = (raw or "").strip()
    if value[:7].lower() == "bearer ":
        value = value[7:].strip()
    return value


def set_user_token(raw: Optional[str]) -> Token:
    """把本连接的用户令牌放进当前上下文（asyncio task 会继承）。"""
    return _USER_TOKEN.set(normalize_user_token(raw))


def reset_user_token(token: Token) -> None:
    """连接结束时恢复上下文，避免协程复用串号。"""
    _USER_TOKEN.reset(token)


def get_user_token() -> str:
    """当前连接的用户令牌；没有时返回空串。"""
    return _USER_TOKEN.get() or ""


def user_token_headers() -> dict[str, str]:
    """MCP 请求需要追加的头；没有令牌时返回空字典。"""
    token = get_user_token()
    return {USER_TOKEN_HEADER: token} if token else {}
