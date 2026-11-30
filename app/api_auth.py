"""浏览器与普通 API 的会话鉴权：Header token 或签名 cookie。

MCP 的 token 本身一户一签，库里只存 sha256。浏览器不方便每次带 Header，
所以私有链接（采集页、档案页）会换成一个 HttpOnly 的签名 cookie；cookie
里只有 household_id 与过期时间，不含 token 原文，也不能被前端读取。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

from fastapi import HTTPException, Request, Response

from . import config, mcp_auth

COOKIE_NAME = "nana_session"
COOKIE_MAX_AGE = 12 * 3600
_SECRET_FILE = config.DATA_DIR / ".session_secret"


def _secret() -> bytes:
    """进程重启后仍能验证旧 cookie；测试库各自生成，互不影响。"""
    env = os.environ.get("NANA_SESSION_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    try:
        return _SECRET_FILE.read_bytes()
    except FileNotFoundError:
        pass
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    value = secrets.token_bytes(32)
    try:
        fd = os.open(_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _SECRET_FILE.read_bytes()
    with os.fdopen(fd, "wb") as fh:
        fh.write(value)
    return value


def _sign(household_id: str, expires_at: int) -> str:
    payload = f"{household_id}|{expires_at}"
    digest = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{digest}".encode("utf-8")).decode("ascii")


def _verify(value: str | None) -> str | None:
    if not value:
        return None
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii")).decode("utf-8")
        household_id, expires_at, digest = raw.rsplit("|", 2)
        payload = f"{household_id}|{expires_at}"
        expected = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(digest, expected):
            return None
        if int(expires_at) < int(time.time()):
            return None
        return household_id
    except Exception:
        return None


def _is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def make_link_token(household_id: str, ttl: int = 2 * 3600) -> str:
    """给私有页面用的短时签名票据；不含 MCP token 原文。"""
    return _sign(household_id, int(time.time()) + ttl)


def verify_link_token(value: str | None) -> str | None:
    return _verify(value)


def set_session_cookie(response: Response, request: Request, household_id: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        _sign(household_id, int(time.time()) + COOKIE_MAX_AGE),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )


def header_token(request: Request) -> str:
    raw = (request.headers.get("x-nana-token") or request.headers.get("authorization") or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def request_household(conn, request: Request) -> str:
    """返回 token / cookie 绑定的 household；无效时抛 401。"""
    raw = header_token(request)
    if raw:
        token = mcp_auth.resolve_token(conn, raw)
        if not token:
            raise HTTPException(401, "缺少有效的纳纳令牌")
        return token["household_id"]
    cookie_hid = _verify(request.cookies.get(COOKIE_NAME))
    if not cookie_hid:
        raise HTTPException(401, "缺少有效的纳纳令牌")
    return cookie_hid


def assert_household(auth_household: str, claimed: str | None) -> str:
    """请求里若显式带了户号，必须与令牌绑定户一致，否则 403。"""
    if claimed and claimed != auth_household:
        raise HTTPException(403, "无权访问其他家庭的档案")
    return auth_household
