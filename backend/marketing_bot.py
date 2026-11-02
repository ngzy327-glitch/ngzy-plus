"""营销 bot：售卖控制台子账号。

- /start → 商品列表（inline keyboard）
- 点击商品 → 选择支付通道（OkPay / KKPay）→ 调后端下单 → 返回支付链接
- 支付成功后由后端 deliver_order 通过本 bot 给买家发账号密码

用 Bot API getUpdates 长轮询，无第三方依赖。token 来自 config.marketing_bot_token。
"""
from __future__ import annotations

import asyncio
import logging

import httpx
from sqlalchemy import select

from core.config import config
from .db import SessionLocal
from .models import Product
from .subscription import place_order

log = logging.getLogger("marketing-bot")
_API = "https://api.telegram.org/bot{token}/{method}"


async def _tg(token: str, method: str, **kwargs):
    async with httpx.AsyncClient(timeout=35) as c:
        r = await c.post(_API.format(token=token, method=method), json=kwargs)
        return r.json()


async def _products_keyboard():
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(Product).where(Product.enabled.is_(True))
            .order_by(Product.sort, Product.id))).scalars().all()
    if not rows:
        return None
    kb = []
    for p in rows:
        label = f"{p.name}  ¥{p.price}  ({p.days}天)"
        kb.append([{"text": label, "callback_data": f"buy:{p.id}"}])
    return {"inline_keyboard": kb}


async def _channel_keyboard(product_id: int):
    return {"inline_keyboard": [
        [{"text": "💳 OkPay", "callback_data": f"pay:{product_id}:okpay"},
         {"text": "💳 KKPay", "callback_data": f"pay:{product_id}:kkpay"}],
    ]}


async def handle_update(token: str, upd: dict):
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        text = msg.get("text", "")
        if text in ("/start", "/start@" + (await _bot_username(token))):
            kb = await _products_keyboard()
            if not kb:
                await _tg(token, "sendMessage", chat_id=chat_id, text="暂无可售商品")
            else:
                await _tg(token, "sendMessage", chat_id=chat_id,
                          text="🛒 选择套餐：", reply_markup=kb)
        return

    if "callback_query" in upd:
        cb = upd["callback_query"]
        cid = cb["message"]["chat"]["id"]
        mid = cb["message"]["message_id"]
        data = cb.get("data", "")
        await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"])
        if data.startswith("buy:"):
            pid = int(data.split(":")[1])
            await _tg(token, "editMessageReplyMarkup", chat_id=cid, message_id=mid,
                      reply_markup=await _channel_keyboard(pid))
        elif data.startswith("pay:"):
            _, pid, ch = data.split(":")
            buyer = cb["from"]
            buyer_id = buyer["id"]
            buyer_un = buyer.get("username")
            async with SessionLocal() as s:
                try:
                    order = await place_order(s, int(pid), buyer_id, buyer_un, ch)
                except ValueError as e:
                    await _tg(token, "sendMessage", chat_id=cid, text=f"❌ {e}")
                    return
            text = (f"💰 订单 {order.order_no}\n"
                    f"金额：¥{order.amount}\n"
                    f"请完成支付：{order.pay_url}\n\n"
                    f"支付成功后账号密码会自动发送到这里。")
            await _tg(token, "sendMessage", chat_id=cid, text=text,
                      reply_markup={"inline_keyboard": [[
                          {"text": "我已支付，查询状态",
                           "callback_data": f"query:{order.order_no}"}]]})
        elif data.startswith("query:"):
            order_no = data.split(":", 1)[1]
            from .models import Order
            async with SessionLocal() as s:
                o = (await s.execute(
                    select(Order).where(Order.order_no == order_no))).scalar_one_or_none()
            if not o:
                await _tg(token, "sendMessage", chat_id=cid, text="订单不存在")
            elif o.status == "delivered":
                await _tg(token, "sendMessage", chat_id=cid,
                          text=f"✅ 订单 {order_no} 已交付，账号已发至本对话（如未收到请联系客服）")
            else:
                await _tg(token, "sendMessage", chat_id=cid,
                          text=f"⏳ 订单 {order_no} 状态：{o.status}，支付成功后自动开通")


_username_cache: str | None = None


async def _bot_username(token: str) -> str:
    global _username_cache
    if _username_cache:
        return _username_cache
    try:
        r = await _tg(token, "getMe")
        _username_cache = r.get("result", {}).get("username", "")
    except Exception:
        _username_cache = ""
    return _username_cache or ""


async def run():
    token = config.marketing_bot_token
    if not token:
        log.warning("MARKETING_BOT_TOKEN 未配置，营销 bot 不启动")
        return
    offset = 0
    log.info("🤖 营销 bot 启动")
    while True:
        try:
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.get(_API.format(token=token, method="getUpdates"),
                                params={"offset": offset, "timeout": 30,
                                        "allowed_updates": ["message", "callback_query"]})
                data = r.json()
            if not data.get("ok"):
                log.warning(f"getUpdates 失败: {data}")
                await asyncio.sleep(5)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    await handle_update(token, upd)
                except Exception as e:
                    log.exception(f"处理更新失败: {e}")
        except Exception as e:
            log.warning(f"bot 轮询异常: {e}")
            await asyncio.sleep(5)
