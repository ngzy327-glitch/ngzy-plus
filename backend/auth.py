"""Web 用户认证：密码哈希、token 签发/验证、当前用户依赖。

- 密码：pbkdf2_hmac(sha256)，salt 内嵌，格式 pbkdf2$iter$salt$hash
- Token：HMAC-SHA256 签名，格式 user_id.expire.signature（无第三方依赖）
- 首次启动若无用户，自动创建 admin（密码来自 .env ADMIN_PASSWORD；未配置则生成随机密码并打印一次）
"""
import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_session
from .models import User

log = logging.getLogger("backend.auth")

# 签名密钥：优先 TOKEN_SECRET，其次复用 SESSION_ENCRYPT_KEY；都没有则生成随机会话密钥，
# 避免使用可预测的 "changeme-secret" 被伪造 token（代价是重启后登录态失效）。
_TOKEN_SECRET = os.getenv("TOKEN_SECRET") or os.getenv("SESSION_ENCRYPT_KEY")
if not _TOKEN_SECRET:
    _TOKEN_SECRET = secrets.token_hex(32)
    log.warning("TOKEN_SECRET 未配置，已生成临时密钥：重启后所有登录态失效，请在 .env 设置 TOKEN_SECRET")
_TOKEN_TTL = 7 * 86400  # 7 天
_PBKDF2_ITERS = int(os.getenv("PBKDF2_ITERS", "600000"))

# 登录失败限流：同一 IP + 用户名在窗口内失败达到上限后临时锁定（进程内实现）
_LOGIN_MAX_FAILS = int(os.getenv("LOGIN_MAX_FAILS", "5"))
_LOGIN_LOCK_SECONDS = int(os.getenv("LOGIN_LOCK_SECONDS", "300"))
_login_failures: dict[str, list[float]] = {}
_login_lock = asyncio.Lock()


def login_attempt_key(username: str, request: Request) -> str:
    host = request.client.host if request.client else "?"
    return f"{host}:{(username or '').strip().lower()}"


async def check_login_allowed(key: str):
    now = time.time()
    async with _login_lock:
        fails = [t for t in _login_failures.get(key, []) if now - t < _LOGIN_LOCK_SECONDS]
        if fails:
            _login_failures[key] = fails
        else:
            _login_failures.pop(key, None)
        if len(fails) >= _LOGIN_MAX_FAILS:
            retry = max(1, int(_LOGIN_LOCK_SECONDS - (now - fails[0]) + 1))
            raise HTTPException(429, f"尝试次数过多，请 {retry} 秒后再试")


async def record_login_failure(key: str):
    now = time.time()
    async with _login_lock:
        fails = [t for t in _login_failures.get(key, []) if now - t < _LOGIN_LOCK_SECONDS]
        fails.append(now)
        _login_failures[key] = fails


async def clear_login_failures(key: str):
    async with _login_lock:
        _login_failures.pop(key, None)


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, _PBKDF2_ITERS)
    import base64
    return f"pbkdf2${_PBKDF2_ITERS}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def verify_password(pw: str, hashed: str) -> bool:
    try:
        import base64
        parts = hashed.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2":
            return False
        iters = int(parts[1])
        salt = base64.b64decode(parts[2])
        expected = base64.b64decode(parts[3])
        actual = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def make_token(user_id: int) -> str:
    import base64
    exp = int(time.time()) + _TOKEN_TTL
    payload = f"{user_id}.{exp}"
    sig = hmac.new(_TOKEN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}.{sig}".encode()).decode().rstrip("=")


def verify_token(token: str) -> Optional[int]:
    import base64
    try:
        # 补 padding
        pad = "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(token + pad).decode()
        user_id_str, exp_str, sig = raw.rsplit(".", 2)
        payload = f"{user_id_str}.{exp_str}"
        expected_sig = hmac.new(_TOKEN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        if int(exp_str) < time.time():
            return None
        return int(user_id_str)
    except Exception:
        return None


# 仅头像端点允许通过 query 参数传递 token（<img src> 无法带请求头），
# 其余端点一律要求 Authorization 头，避免 token 出现在 URL/日志/Referer 中泄露。
_QUERY_TOKEN_ALLOWED_PATHS = ("/avatar", "/avatar/")


def _query_token_allowed(path: str) -> bool:
    """仅头像类 GET 端点允许 query token。"""
    return any(p in path for p in _QUERY_TOKEN_ALLOWED_PATHS)


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(None),
    token: Optional[str] = None,
    s: AsyncSession = Depends(get_session),
) -> User:
    """从 Authorization: Bearer <token> 解析当前用户。

    仅头像端点允许 GET ?token= 查询参数（<img src> 无法带请求头）；
    其余端点一律要求 Authorization 头，避免 token 出现在 URL/日志后被泄露。
    """
    raw = None
    if request.method == "GET" and token and _query_token_allowed(request.url.path):
        raw = token
    if authorization and authorization.lower().startswith("bearer "):
        raw = authorization.split(" ", 1)[1].strip()
    if not raw:
        raise HTTPException(401, "未登录")
    user_id = verify_token(raw)
    if user_id is None:
        raise HTTPException(401, "登录已过期，请重新登录")
    user = await s.get(User, user_id)
    if not user:
        raise HTTPException(401, "用户不存在")
    # 子账号到期校验
    from .subscription import check_user_active
    check_user_active(user)
    return user


async def seed_admin_user(session: AsyncSession):
    """首次启动创建默认管理员（密码来自 ADMIN_PASSWORD，未配置则生成随机密码）。"""
    existing = (await session.execute(select(User))).scalars().first()
    if existing:
        return
    admin_pw = os.getenv("ADMIN_PASSWORD", "").strip()
    generated = False
    if not admin_pw:
        admin_pw = secrets.token_urlsafe(12)
        generated = True
    admin = User(username="admin", password_hash=hash_password(admin_pw), is_admin=True)
    session.add(admin)
    await session.commit()
    if generated:
        log.warning(f"未配置 ADMIN_PASSWORD，已创建默认管理员 admin，随机密码: {admin_pw}"
                    f"（请登录后修改密码并写入 .env）")
    else:
        log.info("已创建默认管理员: admin（密码来自 .env ADMIN_PASSWORD）")
