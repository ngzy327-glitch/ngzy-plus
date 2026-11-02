"""营销 bot：售卖控制台子账号（Telegram 内置支付）。

- /start → 商品列表（inline keyboard）
- 点击商品 → 创建订单 + 发送 Telegram 发票（sendInvoice）
- 用户支付 → pre_checkout_query 确认 → successful_payment 后自动开通并通知

用 Bot API getUpdates 长轮询。支付配置：
  PAYMENT_PROVIDER_TOKEN：BotFather → Payments 获取（Stars 支付留空）
  PAYMENT_CURRENCY：XTR（Stars）或 CNY/USD（法币）
"""
from __future__ import annotations

import asyncio
import logging

import httpx
from sqlalchemy import select

from core.config import config
from .db import SessionLocal
from .models import Order, Product
from .subscription import deliver_order, place_order

log = logging.getLogger("marketing-bot")
_API = "https://api.telegram.org/bot{token}/{method}"


async def _tg(token: str, method: str, **kwargs):
    async with httpx.AsyncClient(timeout=35) as c:
        r = await c.post(_API.format(token=token, method=method), json=kwargs)
        return r.json()


def _invoice_amount(product: Product) -> int:
    """Telegram 发票金额。

    - XTR(Stars)：优先用商品固定 stars；否则按汇率 ¥→USDT→Stars 向上取整
    - 法币：最小单位（分）
    """
    import math
    cur = config.payment_currency.upper()
    if cur == "XTR":
        if product.stars:
            return max(1, int(product.stars))
        usdt = product.price / config.cny_per_usdt
        return max(1, math.ceil(usdt * config.stars_per_usdt))
    return int(round(product.price * 100))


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


async def _send_invoice(token, chat_id, product: Product, order_no: str):
    """发送 Telegram 发票。"""
    currency = config.payment_currency.upper()
    provider_token = config.payment_provider_token
    # Stars 支付 provider_token 为空串
    payload = {"provider_token": provider_token} if provider_token else {}
    await _tg(token, "sendInvoice",
              chat_id=chat_id,
              title=product.name,
              description=f"{product.name} · {product.days}天控制台使用权",
              payload=order_no,
              currency=currency,
              prices=[{"label": product.name, "amount": _invoice_amount(product)}],
              need_name=False,
              need_phone_number=False,
              need_email=False,
              **payload)


async def handle_update(token: str, upd: dict):
    # —— 结算支付成功 ——
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        if "successful_payment" in msg:
            sp = msg["successful_payment"]
            order_no = sp.get("invoice_payload")
            async with SessionLocal() as s:
                o = (await s.execute(
                    select(Order).where(Order.order_no == order_no)
                )).scalar_one_or_none()
                if not o:
                    await _tg(token, "sendMessage", chat_id=chat_id,
                              text=f"❌ 订单 {order_no} 不存在")
                    return
                if o.status == "delivered":
                    return  # 幂等：已交付不再重复开通
                o.status = "paid"
                from datetime import datetime, timezone
                o.paid_at = datetime.now(timezone.utc)
                o.telegram_charge_id = sp.get("telegram_payment_charge_id")
                o.provider_charge_id = sp.get("provider_payment_charge_id")
                await deliver_order(s, o)
            return
        text = msg.get("text", "")
        if text in ("/start", "/start@" + (await _bot_username(token))):
            kb = await _products_keyboard()
            if not kb:
                await _tg(token, "sendMessage", chat_id=chat_id, text="暂无可售商品")
            else:
                await _tg(token, "sendMessage", chat_id=chat_id,
                          text="🛒 选择套餐：", reply_markup=kb)
        return

    # —— 预结算校验（必须 10s 内响应）——
    if "pre_checkout_query" in upd:
        pq = upd["pre_checkout_query"]
        await _tg(token, "answerPreCheckoutQuery",
                  pre_checkout_query_id=pq["id"], ok=True)
        return

    # —— 按钮回调 ——
    if "callback_query" in upd:
        cb = upd["callback_query"]
        cid = cb["message"]["chat"]["id"]
        data = cb.get("data", "")
        await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"])
        if data.startswith("buy:"):
            pid = int(data.split(":")[1])
            buyer = cb["from"]
            async with SessionLocal() as s:
                product = await s.get(Product, pid)
                if not product or not product.enabled:
                    await _tg(token, "sendMessage", chat_id=cid, text="❌ 商品不存在或已下架")
                    return
                try:
                    order = await place_order(s, pid, buyer["id"],
                                              buyer.get("username"), "telegram")
                except ValueError as e:
                    await _tg(token, "sendMessage", chat_id=cid, text=f"❌ {e}")
                    return
                stars = _invoice_amount(product)
                payee = config.stars_payee_user_id
                if payee:
                    payee_link = f"tg://user?id={payee}"
                    text = (f"💰 订单 {order.order_no}\n"
                            f"请向 [收款账号]({payee_link}) 转账 **{stars} Stars**\n"
                            f"（点击上面的收款账号 → 转账 → 输入 {stars}）\n\n"
                            f"到账后自动开通，账号密码会发送到这里。")
                else:
                    text = f"⚠️ 收款账号未配置，请联系管理员。订单 {order.order_no}"
                await _tg(token, "sendMessage", chat_id=cid, text=text, parse_mode="Markdown",
                          reply_markup={"inline_keyboard": [[
                              {"text": "我已转账，查询状态",
                               "callback_data": f"query:{order.order_no}"}]]})
        elif data.startswith("query:"):
            order_no = data.split(":", 1)[1]
            async with SessionLocal() as s:
                o = (await s.execute(
                    select(Order).where(Order.order_no == order_no))).scalar_one_or_none()
            if not o:
                await _tg(token, "sendMessage", chat_id=cid, text="订单不存在")
            elif o.status == "delivered":
                await _tg(token, "sendMessage", chat_id=cid,
                          text=f"✅ 订单 {order_no} 已交付，账号已发至本对话")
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
    if not config.payment_provider_token and config.payment_currency.upper() != "XTR":
        log.warning("PAYMENT_PROVIDER_TOKEN 未配置且非 Stars 支付，发票可能无法发送")
    offset = 0
    log.info(f"🤖 营销 bot 启动（支付货币：{config.payment_currency}）")
    while True:
        try:
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.get(_API.format(token=token, method="getUpdates"),
                                params={"offset": offset, "timeout": 30,
                                        "allowed_updates": ["message", "callback_query",
                                                            "pre_checkout_query"]})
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
