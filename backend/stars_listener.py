"""Stars 到账监听器。

用收款账号（config.stars_payee_user_id）的 Telegram 会话启动一个独立的
telethon client，监听收到的 Stars 转账消息（MessageActionPaymentSentMe），
匹配买家 pending 订单并自动交付。
"""
import asyncio
import logging
import math

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import MessageActionPaymentSentMe

from core.config import config
from core.crypto import decrypt_session
from backend.db import SessionLocal
from backend.models import Order, Product
from backend.subscription import deliver_order

log = logging.getLogger("stars_listener")

_listener_client: TelegramClient | None = None


def _stars_for_product(p: Product) -> int:
    """商品应收 Stars 数（与 marketing_bot._invoice_amount 一致）。"""
    if p.stars:
        return max(1, int(p.stars))
    usdt = p.price / config.cny_per_usdt
    return max(1, math.ceil(usdt * config.stars_per_usdt))


async def _notify_buyer(buyer_tg_id: int, user, raw_password: str, order: Order):
    """用营销 bot 通知买家开通结果。"""
    if not config.marketing_bot_token:
        return
    from backend.marketing_bot import _tg
    if user:
        exp = user.expires_at.strftime("%Y-%m-%d %H:%M") if user.expires_at else "永久"
        text = (f"✅ 支付成功，已开通！\n"
                f"套餐：{order.product_name}\n"
                f"到期：{exp}\n"
                f"控制台：{config.console_url}\n"
                f"账号：`{user.username}`\n"
                f"密码：`{raw_password}`\n"
                f"（订单 {order.order_no}）")
    else:
        text = f"✅ 支付成功，已续期。（订单 {order.order_no}）"
    try:
        await _tg(config.marketing_bot_token, "sendMessage",
                  chat_id=buyer_tg_id, text=text, parse_mode="Markdown")
    except Exception as e:
        log.warning("通知买家失败 %s: %s", buyer_tg_id, e)


async def _handle_stars(event):
    msg = event.message
    action = msg.action
    if not isinstance(action, MessageActionPaymentSentMe):
        return
    if action.currency != "XTR":
        return
    amount = action.total_amount
    payer_id = getattr(msg.from_id, "user_id", None) if msg.from_id else None
    if not payer_id:
        return
    log.info("收到 Stars 转账: payer=%s amount=%s", payer_id, amount)

    async with SessionLocal() as s:
        from sqlalchemy import select
        result = await s.execute(
            select(Order).where(
                Order.buyer_tg_id == payer_id,
                Order.status == "pending",
            ).order_by(Order.created_at)
        )
        matched = None
        for o in result.scalars():
            prod = await s.get(Product, o.product_id)
            if prod and _stars_for_product(prod) == amount:
                matched = o
                break
        if not matched:
            log.warning("未匹配到订单 payer=%s amount=%s", payer_id, amount)
            return
        matched.status = "paid"
        matched.provider_charge_id = f"stars:{msg.id}"
        await s.commit()
        user, pwd = await deliver_order(s, matched)
        await s.refresh(matched)
        await _notify_buyer(payer_id, user, pwd, matched)
        log.info("订单交付成功 order=%s", matched.order_no)


async def start_stars_listener():
    global _listener_client
    if not config.stars_payee_user_id:
        log.info("未配置 STARS_PAYEE_USER_ID，跳过 Stars 监听")
        return
    import sqlite3
    c = sqlite3.connect("hongbao.db")
    row = c.execute(
        "SELECT session_string FROM accounts WHERE user_id=?",
        (config.stars_payee_user_id,),
    ).fetchone()
    c.close()
    if not row or not row[0]:
        log.error("收款账号 %s 未登录，无法启动 Stars 监听", config.stars_payee_user_id)
        return
    ss = decrypt_session(row[0])
    _listener_client = TelegramClient(
        StringSession(ss), config.api_id, config.api_hash
    )
    await _listener_client.connect()
    me = await _listener_client.get_me()
    log.info("⭐ Stars 监听器已启动: @%s (%s)", me.username, me.id)
    _listener_client.add_event_handler(_handle_stars, events.NewMessage())
    # 保持运行，不阻塞：client 已在 loop 中
    # 不调用 run_until_disconnected，由 app 事件循环驱动


async def stop_stars_listener():
    global _listener_client
    if _listener_client:
        await _listener_client.disconnect()
        _listener_client = None
