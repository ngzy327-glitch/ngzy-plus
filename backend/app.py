"""FastAPI 入口：CORS + 路由 + 启动建表/播种。

启动：uvicorn backend.app:app --reload --port 8000
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy import select

from core.config import config

from .auth import get_current_user, hash_password, make_token, seed_admin_user, verify_password
from .db import SessionLocal, get_session, init_db
from .models import Account, User
from .routers import (accounts, blocklist, emoji, groups, join, modules, overview, speak,
                      reclaim, records, settings, webapp_logs, thinkpacket)
from .runner import runner
from .settings_store import seed_defaults
from .subscription import expire_scan, recover_paid_orders, router as sub_router, seed_default_products

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
for _n in ("telethon", "httpx", "httpcore", "openai", "asyncio"):
    logging.getLogger(_n).setLevel(logging.WARNING)


class _AccessNoiseFilter(logging.Filter):
    """过滤 uvicorn access log 噪音：200 正常请求 + 头像 404（群组无头像属预期）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access":
            return True
        msg = record.getMessage()
        if "200" in msg:
            return False
        if "/api/groups/avatar/" in msg and "404" in msg:
            return False
        return True


logging.getLogger("uvicorn.access").addFilter(_AccessNoiseFilter())

log = logging.getLogger("backend")


async def _autostart():
    """根据 DB 中 enabled=True 的账号自动恢复监听。"""
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(Account).where(
                Account.enabled.is_(True),
                Account.session_string.isnot(None)))).scalars().all()
    if not rows:
        return
    # 预登记整批账号：全部就绪后只推一条汇总，避免逐个弹「账号已启动」
    runner.begin_boot(rows)
    started = 0
    for acc in rows:
        try:
            await runner.start(acc)
            started += 1
        except Exception as e:
            log.error(f"自动启动账号 {acc.id} 失败: {e}")
            runner.note_boot_failed(acc.id, str(e))
    log.info(f"🔁 自动恢复 {started} 个账号监听")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    async with SessionLocal() as s:
        await seed_defaults(s)
        await seed_admin_user(s)
        await seed_default_products(s)
    log.info("✅ 后端就绪（DB 已建表/播种）")
    # 账号自动恢复放到后台执行，不阻塞 uvicorn 端口监听。
    autostart_task = None
    if config.autostart_accounts:
        autostart_task = asyncio.create_task(_autostart(), name="autostart-accounts")
    else:
        log.info("AUTOSTART_ACCOUNTS=false，跳过自动恢复账号监听")

    # 到期子账号销毁扫描（每分钟一次）
    async def _expire_loop():
        while True:
            try:
                n = await expire_scan()
                if n:
                    log.info(f"⏰ 到期销毁扫描：销毁 {n} 个子账号")
                r = await recover_paid_orders()
                if r:
                    log.info(f"🔄 订单恢复：成功发货 {r} 个卡住的订单")
            except Exception as e:
                log.exception(f"到期扫描异常: {e}")
            await asyncio.sleep(60)
    expire_task = asyncio.create_task(_expire_loop(), name="expire-sub-accounts")

    # 每日 00:00（北京时间 UTC+8）发送经营报表给管理员
    async def _daily_report_loop():
        from .marketing_bot import send_admin_message
        from .subscription import daily_report
        from datetime import timezone as tz
        bj = timezone(timedelta(hours=8))
        while True:
            try:
                now = datetime.now(bj)
                next_run = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                wait_s = (next_run - now).total_seconds()
                await asyncio.sleep(wait_s)
                msg = await daily_report()
                ok = await send_admin_message(msg)
                log.info(f"📊 每日报表已发送: {'成功' if ok else '失败'}")
            except Exception as e:
                log.exception(f"每日报表异常: {e}")
                await asyncio.sleep(60)
    report_task = asyncio.create_task(_daily_report_loop(), name="daily-report")

    # 营销 bot（独立 token 时启动）
    marketing_task = None
    if config.marketing_bot_token and config.aux_bots_enabled:
        from .marketing_bot import run as run_marketing_bot
        marketing_task = asyncio.create_task(run_marketing_bot(), name="marketing-bot")
        log.info("🤖 营销 bot 已启动")

    # Dedicated private-history bot: idle until enabled in admin settings.
    chat_log_task = None
    if config.aux_bots_enabled:
        from .chat_log_bot import run as run_chat_log_bot
        chat_log_task = asyncio.create_task(run_chat_log_bot(), name="chat-log-bot")

    # 批量发言控制 bot（独立 token，仅管理员私聊可用）
    speak_task = None
    if config.aux_bots_enabled:
        from .speak_bot import run as run_speak_bot
        speak_task = asyncio.create_task(run_speak_bot(), name="speak-bot")

    # Stars 到账监听（后台启动，等待 runner 中收款号 client 就绪后复用）
    # 只在辅助 bot 开启的那台跑，避免同一收款 session 双 IP 使用
    if config.stars_listener_enabled:
        try:
            from .stars_listener import start_stars_listener
            asyncio.create_task(start_stars_listener(), name="stars-listener")
        except Exception as e:
            log.warning("Stars 监听启动失败: %s", e)

    # 推特监控（轮询 RSSHub，新推文推送到监控频道）
    twitter_task = None
    try:
        from .twitter_watch import start_twitter_watch
        twitter_task = asyncio.create_task(start_twitter_watch(), name="twitter-watch")
    except Exception as e:
        log.warning("推特监控启动失败: %s", e)

    # 领取模块热重载：改 core/claimers/*.py 后自动生效，不重启进程
    # （监控机器人/通知机器人/Telethon 连接全部保持，不再因更新而断线）
    from .runner import _watch_claimer_sources
    hot_task = asyncio.create_task(_watch_claimer_sources(), name="claimer-hot-reload")

    try:
        yield
    finally:
        try:
            from .stars_listener import stop_stars_listener
            await stop_stars_listener()
        except Exception:
            pass
        for t in (autostart_task, expire_task, marketing_task, twitter_task, hot_task, chat_log_task, speak_task):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        await runner.stop_all()
        from core.browser import shutdown_playwright
        await shutdown_playwright()
        from core.cache import close as close_redis
        await close_redis()


_ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").lower() == "true"

app = FastAPI(title="浅秋科技v1", lifespan=lifespan,
              docs_url="/docs" if _ENABLE_DOCS else None,
              redoc_url=None,
              openapi_url="/openapi.json" if _ENABLE_DOCS else None)

# 跨域默认关闭（前端同源部署 / Vite 代理无需 CORS）；确需跨域时用 CORS_ORIGINS 显式放行
_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.include_router(accounts.router)
app.include_router(settings.router)
app.include_router(modules.router)
app.include_router(groups.router)
app.include_router(join.router)
app.include_router(speak.router)
app.include_router(reclaim.router)
app.include_router(records.router)
app.include_router(webapp_logs.router)
app.include_router(blocklist.router)
app.include_router(overview.router)
app.include_router(thinkpacket.router)
app.include_router(emoji.router)
app.include_router(sub_router)


_ERR_MAP = {
    "SESSION_ENCRYPT_KEY 未配置": "服务端 Session 解密密钥未配置，请检查 .env 中的 SESSION_ENCRYPT_KEY",
    "session 失效": "账号 Session 已失效，请重新登录",
}


@app.exception_handler(Exception)
async def _global_error(request: Request, exc: Exception):
    raw = str(exc)
    msg = "服务器内部错误"
    for pattern, zh in _ERR_MAP.items():
        if pattern in raw:
            msg = zh
            break
    log.error("请求 %s 异常: %s", request.url.path, raw)
    return JSONResponse(status_code=500, content={"detail": msg})


@app.get("/api/health")
async def health():
    return {"ok": True}


# ── Web 用户认证 ──────────────────────────────────────────────

class _LoginIn(BaseModel):
    username: str
    password: str


class _UserCreate(BaseModel):
    username: str
    password: str
    is_admin: bool = False
    tier: str | None = None
    max_accounts: int | None = None  # None 时按 tier 默认；显式 -1/0 表示不限制
    days: int | None = None          # None/0 表示永久；正数=开通后有效期天数


@app.post("/api/auth/login")
async def auth_login(body: _LoginIn, request: Request, s=Depends(get_session)):
    from sqlalchemy import select as _sel
    from .auth import check_login_allowed, clear_login_failures, login_attempt_key, record_login_failure
    key = login_attempt_key(body.username, request)
    await check_login_allowed(key)
    user = (await s.execute(_sel(User).where(User.username == body.username))).scalar_one_or_none()
    if not user or not verify_password(body.password, user.password_hash):
        await record_login_failure(key)
        raise HTTPException(401, "用户名或密码错误")
    # 子账号到期校验（管理员/永久账号放行）
    from .subscription import check_user_active
    check_user_active(user)
    await clear_login_failures(key)
    token = make_token(user.id)
    return {"token": token, "user": {"id": user.id, "username": user.username,
                                     "is_admin": user.is_admin, "source": user.source or ""}}


@app.get("/api/auth/me")
async def auth_me(user: User = Depends(get_current_user)):
    return {"id": user.id, "username": user.username, "is_admin": user.is_admin,
            "source": user.source or ""}


@app.post("/api/auth/users")
async def create_user(body: _UserCreate, user: User = Depends(get_current_user),
                      s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可创建用户")
    if len(body.password) < 8:
        raise HTTPException(400, "密码至少 8 位")
    from sqlalchemy import select as _sel
    exists = (await s.execute(_sel(User).where(User.username == body.username))).scalar_one_or_none()
    if exists:
        raise HTTPException(400, "用户名已存在")
    from datetime import datetime, timedelta
    # 管理员手动创建的子账号：默认无账号数限制、永久；tier 仅用于标识（pro/std）
    # Bot 购买的子账号（source=payment）由 subscription.find_or_create_sub_user 接管限额：
    #   tier=pro → 5 号；tier=std → 3 号
    tier = (body.tier or "pro") if not body.is_admin else None
    if body.max_accounts is None:
        max_acc = None  # admin 手动创建默认无限
    elif body.max_accounts <= 0:
        max_acc = None
    else:
        max_acc = body.max_accounts
    expires_at = None
    if body.days and body.days > 0:
        expires_at = datetime.utcnow() + timedelta(days=body.days)
    u = User(username=body.username, password_hash=hash_password(body.password),
             is_admin=body.is_admin, tier=tier, max_accounts=max_acc,
             expires_at=expires_at, source="manual")
    s.add(u)
    await s.commit()
    await s.refresh(u)
    return {"ok": True, "id": u.id, "username": u.username,
            "tier": u.tier, "max_accounts": u.max_accounts,
            "expires_at": u.expires_at.isoformat() if u.expires_at else None}


@app.get("/api/auth/users")
async def list_users(user: User = Depends(get_current_user), s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可查看用户列表")
    from sqlalchemy import select as _sel
    rows = (await s.execute(_sel(User).order_by(User.id))).scalars().all()
    return [{"id": r.id, "username": r.username, "is_admin": r.is_admin,
             "tier": r.tier, "max_accounts": r.max_accounts,
             "expires_at": r.expires_at.isoformat() if r.expires_at else None,
             "buyer_tg_id": r.buyer_tg_id, "source": r.source,
             "created_at": r.created_at.isoformat() if r.created_at else None} for r in rows]


@app.delete("/api/auth/users/{uid}")
async def delete_user(uid: int, user: User = Depends(get_current_user),
                      s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可删除用户")
    if uid == user.id:
        raise HTTPException(400, "不能删除自己")
    target = await s.get(User, uid)
    if not target:
        raise HTTPException(404, "用户不存在")
    # 先停止其名下所有监听，避免删除用户后账号继续在后台领取红包
    accs = (await s.execute(
        select(Account).where(Account.owner_id == uid))).scalars().all()
    for acc in accs:
        await runner.stop(acc.id)
        acc.enabled = False
        acc.status = "stopped"
        acc.owner_id = None
    await s.delete(target)
    await s.commit()
    return {"ok": True, "accounts_detached": len(accs)}


_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"

if _DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=_DIST / "assets"), name="static")

    @app.get("/{full_path:path}")
    async def _spa(full_path: str):
        file = _DIST / full_path
        if file.is_file():
            return FileResponse(file)
        return FileResponse(_DIST / "index.html")
