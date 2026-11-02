"""Stars 到账监听器。

优先复用 runner 中收款账号已有的 telethon client（避免同 session 重复连接
导致互相踢下线）；若收款账号未在 runner 中运行，则独立启动一个 client。
监听收到的 Stars 转账消息（MessageActionPaymentSentMe），匹配买家 pending
订单并自动交付。
"""
import asyncio
import logging
import math
import sqlite3

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import MessageActionPaymentSentMe

from core.config import config
from core.crypto import decrypt_session
from backend.db import SessionLocal
from backend.models import Order, Product
from backend.subscription import deliver_order

log = logging.getLogger("stars_listener")

_client: TelegramClient | None = None
_reused = False  # 是否复用了 runner 的 client


def _stars_for_product(p: Product) -> int:
    if p.stars:
        return max(1, int(p.stars))
    usdt = p.price / config.cny_per_usdt
    return max(1, math.ceil(usdt * config.stars_per_usdt))


async def _notify_buyer(buyer_tg_id: int, user, raw_password: str, order: Order):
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
    # 诊断：打印收到的消息结构，用于确认钱包到账通知格式
    try:
        sender = await event.get_sender()
        log.info("DIAG msg from=@%s(%s) chat=%s id=%s text=%r",
                 getattr(sender, "username", None), getattr(sender, "id", None),
                 msg.chat_id, msg.id, (msg.text or "")[:500])
        if msg.reply_markup:
            try:
                for r in msg.reply_markup.rows:
                    for b in r.buttons:
                        log.info("DIAG btn text=%r data=%r url=%r",
                                 getattr(b, "text", None), getattr(b, "data", None),
                                 getattr(b, "url", None))
            except Exception:
                pass
    except Exception:
        pass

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


def _payee_account_id() -> int | None:
    c = sqlite3.connect("hongbao.db")
    row = c.execute(
        "SELECT id FROM accounts WHERE user_id=?", (config.stars_payee_user_id,)
    ).fetchone()
    c.close()
    return row[0] if row else None


async def start_stars_listener():
    global _client, _reused
    if not config.stars_payee_user_id:
        log.info("未配置 STARS_PAYEE_USER_ID，跳过 Stars 监听")
        return

    acc_id = _payee_account_id()
    if acc_id is None:
        log.error("收款账号 %s 未登录", config.stars_payee_user_id)
        return

    # 等待 runner 启动该账号（最多 60s），复用其 client
    from backend.runner import runner
    for _ in range(60):
        g = runner.grabber(acc_id)
        if g and getattr(g, "client", None) and g.client.is_connected():
            _client = g.client
            _reused = True
            break
        await asyncio.sleep(1)

    if _client is None:
        # 该账号未在 runner 中运行，独立启动 client
        c = sqlite3.connect("hongbao.db")
        row = c.execute(
            "SELECT session_string FROM accounts WHERE id=?", (acc_id,)
        ).fetchone()
        c.close()
        if not row or not row[0]:
            log.error("收款账号 %s 无 session", config.stars_payee_user_id)
            return
        ss = decrypt_session(row[0])
        _client = TelegramClient(StringSession(ss), config.api_id, config.api_hash)
        await _client.connect()
        _reused = False

    _client.add_event_handler(_handle_stars, events.NewMessage())
    me = await _client.get_me()
    mode = "复用 runner client" if _reused else "独立 client"
    log.info("⭐ Stars 监听器已启动: @%s (%s) [%s]", me.username, me.id, mode)


async def stop_stars_listener():
    global _client, _reused
    if _client:
        try:
            _client.remove_event_handler(_handle_stars)
        except Exception:
            pass
        if not _reused:
            await _client.disconnect()
        _client = None
