"""营销订阅模块：商品、订单、自动开通子账号、到期销毁。

- 商品（products）：控制台子账号时长套餐
- 订单（orders）：bot 下单 → 支付回调 → 开通
- 子账号：buyer_tg_id 首次购买新建 web_user（source=payment），重复购买续期 expires_at
- 到期销毁：expires_at < now 且非管理员 的 web_user 自动删除（含停止其 TG 账号）
- 管理员手动创建（source=manual、expires_at=NULL）不受期限制约
"""
from __future__ import annotations

import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select

from .auth import get_current_user, hash_password
from .db import SessionLocal, get_session
from .models import Account, Order, Product, User
from .runner import runner

log = logging.getLogger("backend.subscription")
router = APIRouter()


# ───────────────────── 工具 ─────────────────────

def _rand_password(length: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _naive_utc(dt: datetime) -> datetime:
    """把任意 datetime 归一化为 naive UTC。naive 视为已是 UTC 直接返回。"""
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _gen_order_no() -> str:
    return f"HB{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}{secrets.randbelow(9000)+1000}"


async def seed_default_products(session):
    """首次启动播种默认商品（加强版 + 普通版各 4 个套餐）。

    若已存在商品但缺少某 tier 的套餐，则补齐缺失的套餐（不删除已有）。"""
    existing = (await session.execute(select(Product))).scalars().all()
    existing_names = {(p.tier, p.name) for p in existing}

    # 已有商品若未设 tier，默认归为加强版
    for p in existing:
        if not p.tier:
            p.tier = "pro"

    # 加强版：钱包网页验证、按钮彩金、关键词、kpay验证（不含法拉利xjhb）
    pro_defaults = [
        Product(name="天卡", price=5.0, days=1, tier="pro", sort=0, note="1天体验"),
        Product(name="周卡", price=18.88, days=7, tier="pro", sort=1, note="7天有效"),
        Product(name="月卡", price=70.0, days=30, tier="pro", sort=2, note="30天有效"),
        Product(name="季卡", price=180.0, days=90, tier="pro", sort=3, note="90天有效"),
    ]
    # 普通版：关键词、按钮彩金、kpay验证（网页验证需自备 key）
    std_defaults = [
        Product(name="天卡", price=4.0, days=1, tier="std", sort=0, note="1天体验"),
        Product(name="周卡", price=15.0, days=7, tier="std", sort=1, note="7天有效"),
        Product(name="月卡", price=60.0, days=30, tier="std", sort=2, note="30天有效"),
        Product(name="季卡", price=156.0, days=90, tier="std", sort=3, note="90天有效"),
    ]
    added = 0
    for p in pro_defaults + std_defaults:
        if (p.tier, p.name) not in existing_names:
            session.add(p)
            added += 1
    await session.commit()
    if added:
        log.info(f"🛒 已播种/补齐 {added} 个商品")


# ───────────────────── 业务服务 ─────────────────────

async def find_or_create_sub_user(session, buyer_tg_id: int, buyer_username: str | None,
                                 days: int, tier: str = "pro",
                                 max_accounts: int | None = None) -> tuple[User, str, bool]:
    """为买家开通/续期子账号。

    返回 (user, raw_password, is_new)。
    - 已存在 source=payment 且 buyer_tg_id 匹配的用户 → 续期 expires_at，密码不变
    - 不存在 → 新建，设置 expires_at = now + days
    - tier/max_accounts 在新建时设置；续期时若已有值则保持
    """
    existing = (await session.execute(
        select(User).where(User.buyer_tg_id == buyer_tg_id, User.source == "payment")
    )).scalar_one_or_none()

    # 各 tier 默认账号上限
    if max_accounts is None:
        max_accounts = 5 if tier == "pro" else 3

    now = datetime.utcnow()
    if existing:
        exp = _naive_utc(existing.expires_at) if existing.expires_at else None
        base = exp if exp and exp > now else now
        existing.expires_at = base + timedelta(days=days)
        # 续期时 tier 只升不降；账号上限取较大值，避免降级
        _tier_rank = {"std": 1, "pro": 2}
        if tier_rank := _tier_rank.get(tier, 0):
            existing_rank = _tier_rank.get(existing.tier, 0)
            if tier_rank > existing_rank:
                existing.tier = tier
        if existing.max_accounts is None or max_accounts > existing.max_accounts:
            existing.max_accounts = max_accounts
        await session.commit()
        await session.refresh(existing)
        return existing, "", False

    username = f"u{buyer_tg_id}"
    raw_pw = _rand_password(12)
    u = User(
        username=username,
        password_hash=hash_password(raw_pw),
        is_admin=False,
        expires_at=now + timedelta(days=days),
        source="payment",
        tier=tier,
        max_accounts=max_accounts,
        buyer_tg_id=buyer_tg_id,
    )
    session.add(u)
    await session.commit()
    await session.refresh(u)
    log.info(f"🆕 开通子账号 {username}（{tier}，{days} 天，上限{max_accounts}号），买家 {buyer_username or buyer_tg_id}")
    return u, raw_pw, True


async def place_order(session, product_id: int, buyer_tg_id: int,
                      buyer_username: str | None, pay_channel: str) -> Order:
    """创建订单并调用支付通道下单，返回已带 pay_url 的 Order。"""
    product = await session.get(Product, product_id)
    if not product or not product.enabled:
        raise ValueError("商品不存在或已下架")
    if pay_channel not in ("okpay", "kkpay", "telegram"):
        raise ValueError("不支持的支付通道")
    order = Order(
        order_no=_gen_order_no(),
        product_id=product.id,
        product_name=product.name,
        buyer_tg_id=buyer_tg_id,
        buyer_username=buyer_username,
        amount=product.price,
        days=product.days,
        status="pending",
        pay_channel=pay_channel,
    )
    session.add(order)
    await session.commit()
    await session.refresh(order)
    if pay_channel == "telegram":
        # Telegram 内置支付：由 bot 直接发 invoice，无需外部下单
        return order
    try:
        if pay_channel == "okpay":
            from core.pay import okpay as pay_mod
        else:
            from core.pay import kkpay as pay_mod
        res = await pay_mod.create_order(product.price, order.order_no, subject=product.name)
        order.pay_url = res.get("pay_url")
        order.pay_order_no = res.get("pay_order_no")
        await session.commit()
    except Exception as e:
        log.exception(f"支付下单失败: {e}")
        order.status = "failed"
        await session.commit()
        raise
    return order


async def deliver_order(session, order: Order) -> tuple[User | None, str]:
    """支付成功后开通子账号并标记订单已交付。

    返回 (user, raw_password)。续期时 raw_password 为空字符串。
    """
    if order.status == "delivered":
        u = await session.get(User, order.web_user_id) if order.web_user_id else None
        return u, ""
    product = await session.get(Product, order.product_id)
    days = product.days if product else order.days
    tier = product.tier if product else "pro"
    try:
        u, raw_pw, is_new = await find_or_create_sub_user(
            session, order.buyer_tg_id, order.buyer_username, days, tier=tier)
    except Exception as e:
        log.error(f"开通子账号失败 order={order.order_no}: {e}")
        order.status = "failed"
        await session.commit()
        await _notify_admin_order(order, product, ok=False, reason=str(e))
        raise
    order.status = "delivered"
    order.web_user_id = u.id
    order.delivered_at = datetime.utcnow()
    await session.commit()
    await _notify_buyer(u, raw_pw, is_new, order)
    await _notify_admin_order(order, product, ok=True)
    return u, raw_pw


async def _notify_admin_order(order: Order, product: Product | None,
                              ok: bool, reason: str = ""):
    """给管理员发订单成交/失败通知。"""
    from .marketing_bot import send_admin_message, _invoice_amount
    uname = order.buyer_username or str(order.buyer_tg_id)
    buyer = f"@{uname}" if order.buyer_username else f"ID:{order.buyer_tg_id}"
    pname = product.name if product else order.product_name or "未知商品"
    # 显示实际收款金额（Stars 优先，否则法币）
    if order.pay_channel == "telegram" and product:
        amount_str = f"{_invoice_amount(product)} ⭐"
    else:
        amount_str = f"¥{order.amount}"
    status = "✅ 成功" if ok else "❌ 失败"
    text = (f"📦 <b>新订单</b>\n"
            f"用户：{buyer}\n"
            f"订单号：<code>{order.order_no}</code>\n"
            f"金额：{amount_str}\n"
            f"商品：{pname}\n"
            f"状态：{status}")
    if not ok and reason:
        text += f"\n原因：{reason}"
    await send_admin_message(text)


async def _notify_buyer(user: User, raw_pw: str, is_new: bool, order: Order | None = None):
    """支付成功后通过营销 bot 给买家发账号密码。"""
    from core.config import config
    token = config.marketing_bot_token
    if not token or not user.buyer_tg_id:
        return
    import httpx
    order_no = order.order_no if order else ""
    if is_new:
        exp = user.expires_at.strftime('%Y-%m-%d %H:%M') if user.expires_at else '永久'
        text = (f"✅ 开通成功！\n"
                f"控制台：{config.console_url}\n"
                f"账号：{user.username}\n"
                f"密码：{raw_pw}\n"
                f"到期：{exp}\n\n"
                f"订单号：{order_no}\n"
                f"请妥善保管，到期后自动销毁。\n"
                f"售后请联系客服并提供订单号。")
    else:
        exp = user.expires_at.strftime('%Y-%m-%d %H:%M') if user.expires_at else '永久'
        text = (f"✅ 续期成功！\n"
                f"账号：{user.username}\n"
                f"新到期：{exp}\n\n"
                f"订单号：{order_no}")
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage",
                             json={"chat_id": user.buyer_tg_id, "text": text})
            # 置顶账号密码消息，避免消息太多找不到
            try:
                data = r.json()
                if data.get("ok") and data.get("result", {}).get("message_id"):
                    msg_id = data["result"]["message_id"]
                    await c.post(
                        f"https://api.telegram.org/bot{token}/pinChatMessage",
                        json={"chat_id": user.buyer_tg_id,
                              "message_id": msg_id,
                              "disable_notification": True})
            except Exception as pe:
                log.warning(f"置顶消息失败: {pe}")
    except Exception as e:
        log.warning(f"通知买家失败: {e}")


async def expire_scan() -> int:
    """扫描到期的付费子账号并销毁（停止其 TG 账号、解除绑定、删除用户）。

    管理员手动开通的（expires_at=NULL）以及 is_admin=True 的不受影响。
    返回销毁数量。
    """
    now = datetime.utcnow()
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(User).where(
                User.expires_at.isnot(None),
                User.expires_at < now,
                User.is_admin.is_(False),
            )
        )).scalars().all()
        if not rows:
            return 0
        for u in rows:
            accs = (await s.execute(
                select(Account).where(Account.owner_id == u.id))).scalars().all()
            for acc in accs:
                try:
                    await runner.stop(acc.id)
                except Exception as e:
                    log.debug(f"停止账号 {acc.id} 失败: {e}")
                acc.enabled = False
                acc.status = "stopped"
                acc.owner_id = None
            log.info(f"🗑 销毁到期子账号 {u.username}（买家 {u.buyer_tg_id}）")
            await s.delete(u)
        await s.commit()
        return len(rows)


async def recover_paid_orders() -> int:
    """恢复卡在 paid 状态但未 delivered 的订单（deliver_order 中途失败时）。
    重试发货，返回恢复数量。
    """
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(Order).where(Order.status == "paid")
        )).scalars().all()
        if not rows:
            return 0
        n = 0
        for o in rows:
            try:
                await deliver_order(s, o)
                n += 1
            except Exception as e:
                log.exception(f"恢复订单 {o.order_no} 失败: {e}")
        return n


async def daily_report() -> str:
    """生成每日经营报表并返回文本。统计口径（北京时间日界）：
    - 启动：accounts.last_started_at 落在今日 [00:00, 次日00:00) 北京时间
    - 付款：orders.paid_at 落在今日，状态为 paid/delivered
    - 销售金额：上述订单的 amount 之和（CNY）
    """
    bj = timezone(timedelta(hours=8))
    now_bj = datetime.now(bj)
    today_bj = now_bj.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_bj = today_bj + timedelta(days=1)
    # 北京时间 → UTC（数据库存 naive UTC）
    today_utc = today_bj.astimezone(timezone.utc).replace(tzinfo=None)
    tomorrow_utc = tomorrow_bj.astimezone(timezone.utc).replace(tzinfo=None)
    async with SessionLocal() as s:
        # 今日启动账号数
        today_starts = (await s.execute(
            select(func.count(Account.id)).where(
                Account.last_started_at >= today_utc,
                Account.last_started_at < tomorrow_utc,
            ))).scalar() or 0
        # 总启动账号数（曾经启动过）
        total_starts = (await s.execute(
            select(func.count(Account.id)).where(
                Account.last_started_at.isnot(None)))).scalar() or 0
        # 今日付款订单
        paid_orders = (await s.execute(
            select(Order).where(
                Order.paid_at >= today_utc,
                Order.paid_at < tomorrow_utc,
                Order.status.in_(("paid", "delivered")),
            ))).scalars().all()
        today_payers = len({o.buyer_tg_id for o in paid_orders})
        today_sales = round(sum(o.amount for o in paid_orders), 2)
        # 总销售金额
        total_sales = (await s.execute(
            select(func.coalesce(func.sum(Order.amount), 0)).where(
                Order.status.in_(("paid", "delivered"))))).scalar() or 0
        total_sales = round(float(total_sales), 2)

    date_str = today_bj.strftime("%Y-%m-%d")
    msg = (
        f"📊 <b>每日经营报表</b> ({date_str})\n\n"
        f"📈 <b>今日</b>\n"
        f"• 启动账号：{today_starts} 个\n"
        f"• 付款人数：{today_payers} 人\n"
        f"• 销售金额：¥{today_sales}\n\n"
        f"💰 <b>累计</b>\n"
        f"• 总启动账号：{total_starts} 个\n"
        f"• 总销售金额：¥{total_sales}"
    )
    return msg


def check_user_active(user: User) -> None:
    """登录/鉴权时校验子账号是否到期。管理员和永久账号不受限。"""
    if user.is_admin or not user.expires_at:
        return
    if _naive_utc(user.expires_at) < datetime.utcnow():
        raise HTTPException(403, "账号已到期，请联系管理员续费")


# ───────────────────── 路由 ─────────────────────

@router.get("/api/products")
async def list_products(tier: str | None = None, s=Depends(get_session)):
    """公开：营销 bot 拉取商品列表。可按 tier 过滤（pro/std）。"""
    q = select(Product).where(Product.enabled.is_(True))
    if tier:
        q = q.where(Product.tier == tier)
    q = q.order_by(Product.sort, Product.id)
    rows = (await s.execute(q)).scalars().all()
    return [{"id": r.id, "name": r.name, "price": r.price, "days": r.days,
             "tier": r.tier, "note": r.note} for r in rows]


class _OrderIn(BaseModel):
    product_id: int
    buyer_tg_id: int
    buyer_username: str | None = None
    pay_channel: str = "okpay"  # okpay / kkpay


@router.post("/api/subscription/order")
async def create_order(body: _OrderIn, s=Depends(get_session)):
    """bot 下单：创建订单 + 调支付通道，返回 pay_url。"""
    try:
        order = await place_order(s, body.product_id, body.buyer_tg_id,
                                  body.buyer_username, body.pay_channel)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"order_no": order.order_no, "pay_url": order.pay_url, "amount": order.amount}


class _MockPayIn(BaseModel):
    order_no: str


@router.post("/api/subscription/mock_pay")
async def mock_pay(body: _MockPayIn, s=Depends(get_session)):
    """联调用：模拟支付成功，直接交付（仅限开发）。"""
    order = (await s.execute(
        select(Order).where(Order.order_no == body.order_no))).scalar_one_or_none()
    if not order:
        raise HTTPException(404, "订单不存在")
    if order.status in ("delivered",):
        raise HTTPException(400, "订单已交付")
    order.status = "paid"
    order.paid_at = datetime.utcnow()
    user, pw = await deliver_order(s, order)
    return {"ok": True, "username": user.username if user else None,
            "expires_at": user.expires_at.isoformat() if user and user.expires_at else None}


@router.post("/api/subscription/webhook/{channel}")
async def pay_webhook(channel: str, request: Request, s=Depends(get_session)):
    """支付回调。{channel} = okpay / kkpay。验签后交付。"""
    if channel not in ("okpay", "kkpay"):
        raise HTTPException(400, "未知通道")
    payload = await request.json()
    if channel == "okpay":
        from core.pay import okpay as pay_mod
    else:
        from core.pay import kkpay as pay_mod
    if not pay_mod.verify_callback(payload):
        raise HTTPException(400, "验签失败")

    order_no = payload.get("order_no") or payload.get("out_trade_no") or payload.get("trade_no")
    if not order_no:
        raise HTTPException(400, "缺少订单号")
    order = (await s.execute(
        select(Order).where(Order.order_no == order_no))).scalar_one_or_none()
    if not order:
        raise HTTPException(404, "订单不存在")
    if order.status in ("paid", "delivered"):
        return {"ok": True, "msg": "已处理"}
    order.status = "paid"
    order.paid_at = datetime.utcnow()
    order.raw_callback = str(payload)[:2000]
    await deliver_order(s, order)
    return {"ok": True}


# ───── Admin: 商品 / 订单管理 ─────

class _ProductIn(BaseModel):
    name: str
    price: float
    days: int
    tier: str = "pro"
    enabled: bool = True
    sort: int = 0
    note: str | None = None


@router.get("/api/admin/products")
async def admin_products(user: User = Depends(get_current_user), s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403)
    rows = (await s.execute(select(Product).order_by(Product.sort, Product.id))).scalars().all()
    return [{"id": r.id, "name": r.name, "price": r.price, "days": r.days,
             "tier": r.tier, "enabled": r.enabled, "sort": r.sort, "note": r.note} for r in rows]


@router.post("/api/admin/products")
async def admin_create_product(body: _ProductIn, user: User = Depends(get_current_user),
                               s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403)
    p = Product(**body.model_dump())
    s.add(p)
    await s.commit()
    await s.refresh(p)
    return {"ok": True, "id": p.id}


@router.put("/api/admin/products/{pid}")
async def admin_update_product(pid: int, body: _ProductIn, user: User = Depends(get_current_user),
                               s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403)
    p = await s.get(Product, pid)
    if not p:
        raise HTTPException(404)
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    await s.commit()
    return {"ok": True}


@router.delete("/api/admin/products/{pid}")
async def admin_delete_product(pid: int, user: User = Depends(get_current_user),
                               s=Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403)
    p = await s.get(Product, pid)
    if not p:
        raise HTTPException(404)
    await s.delete(p)
    await s.commit()
    return {"ok": True}


@router.get("/api/admin/orders")
async def admin_orders(user: User = Depends(get_current_user), s=Depends(get_session),
                       status: str | None = None, limit: int = 100):
    if not user.is_admin:
        raise HTTPException(403)
    q = select(Order).order_by(Order.id.desc()).limit(limit)
    if status:
        q = select(Order).where(Order.status == status).order_by(Order.id.desc()).limit(limit)
    rows = (await s.execute(q)).scalars().all()
    return [{"id": r.id, "order_no": r.order_no, "product_name": r.product_name,
             "buyer_tg_id": r.buyer_tg_id, "amount": r.amount, "days": r.days,
             "status": r.status, "pay_channel": r.pay_channel,
             "created_at": r.created_at.isoformat() if r.created_at else None,
             "paid_at": r.paid_at.isoformat() if r.paid_at else None,
             "web_user_id": r.web_user_id} for r in rows]
