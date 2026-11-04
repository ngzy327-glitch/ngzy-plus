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
import time

import httpx
from sqlalchemy import select

from core.config import config
from .db import SessionLocal
from .models import Order, Product, User, RedPacket, RedPacketClaim, TwitterWatch
from .subscription import deliver_order, find_or_create_sub_user, place_order

log = logging.getLogger("marketing-bot")
_API = "https://api.telegram.org/bot{token}/{method}"

_TERMS = (
    "📋 <b>服务条款</b>\n\n"
    "1. 本服务为控制台子账号使用权，按购买时长开通，到期自动销毁。\n"
    "2. 账号仅限本人使用，禁止转借、共享、出售，违者封号且不退款。\n"
    "3. 禁止利用本服务从事违法违规活动，违者立即封号并追究责任。\n"
    "4. 因用户违规导致的损失由用户自行承担。\n"
    "5. 服务正常运行期间，非不可抗力造成的中断按剩余时长比例退款。\n"
    "6. 购买即视为已阅读并同意以上条款。\n\n"
    "如有疑问请使用 /support 联系客服。"
)

_SUPPORT = (
    "💬 <b>客服支持</b>\n\n"
    "使用中遇到问题请通过以下方式联系：\n"
    "• 客服：@clvvvbl\n"
    "• 控制台：" + (config.console_url or "") + "\n"
    "• 支付问题请使用 /paysupport\n\n"
    "⚠️ 请注意：Telegram 官方客服或 @botsupport 无法处理通过本 bot 完成的购买，"
    "所有售后问题请直接联系本 bot 客服。"
)

_PAYSUPPORT = (
    "💰 <b>支付支持</b>\n\n"
    "如遇到支付相关问题（未到账、重复扣款、申请退款等）：\n\n"
    "1. 请先确认订单状态，发送订单号给客服 @clvvvbl。\n"
    "2. 退款申请需在购买后 7 天内提出，且账号未被封禁。\n"
    "3. 退款将原路退回至您的 Telegram Stars 余额。\n\n"
    "联系客服：@clvvvbl"
)

# 机器人命令菜单（≡ 按钮中展示的所有功能）
_MENU_COMMANDS = [
    {"command": "start", "description": "🛒 购买套餐（控制台子账号）"},
    {"command": "terms", "description": "📋 服务条款"},
    {"command": "support", "description": "💬 客服支持"},
    {"command": "paysupport", "description": "💰 支付支持 / 退款"},
    {"command": "refund", "description": "↩️ 管理员退款"},
    {"command": "orders", "description": "📋 近期订单（管理员）"},
    {"command": "broadcast", "description": "📢 群发公告（管理员）"},
    {"command": "redpacket", "description": "🧧 发时长红包（管理员）"},
    {"command": "gifts", "description": "🎁 礼物列表（管理员）"},
    {"command": "gift", "description": "🎁 发送 Star Gift（管理员）"},
    {"command": "recharge", "description": "💎 给 bot 充值 Stars（管理员）"},
    {"command": "balance", "description": "💎 查看 bot Stars 余额（管理员）"},
    {"command": "tw_add", "description": "🐦 添加推特监控（管理员）"},
    {"command": "tw_del", "description": "🐦 删除推特监控（管理员）"},
    {"command": "tw_list", "description": "🐦 推特监控列表（管理员）"},
]


async def _tg(token: str, method: str, **kwargs):
    async with httpx.AsyncClient(timeout=35) as c:
        r = await c.post(_API.format(token=token, method=method), json=kwargs)
        return r.json()


async def send_admin_message(text: str) -> bool:
    """通过营销 bot 给管理员发消息（用于每日报表等）。"""
    token = config.marketing_bot_token
    admin = config.marketing_admin_id
    if not token or not admin:
        return False
    try:
        res = await _tg(token, "sendMessage", chat_id=admin, text=text, parse_mode="HTML")
        return bool(res.get("ok"))
    except Exception as e:
        log.error(f"发送管理员消息失败: {e}")
        return False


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


async def _products_keyboard(tier: str = "pro"):
    """生成某一档位的商品列表按钮。tier: pro(加强) / std(普通)"""
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(Product).where(
                Product.enabled.is_(True),
                Product.tier == tier)
            .order_by(Product.sort, Product.id))).scalars().all()
    if not rows:
        return None
    kb = []
    for p in rows:
        label = f"{p.name}  ¥{p.price:g}  ({p.days}天)"
        kb.append([{"text": label, "callback_data": f"buy:{p.id}"}])
    # 返回上一级
    kb.append([{"text": "⬅️ 返回", "callback_data": "tier:back"}])
    return {"inline_keyboard": kb}


def _tier_keyboard():
    """分档选择按钮：加强 / 普通"""
    return {"inline_keyboard": [
        [{"text": "🚀 加强版", "callback_data": "tier:pro"}],
        [{"text": "⚡ 普通版", "callback_data": "tier:std"}],
    ]}


_TIER_NOTE = (
    "📝 <b>版本说明</b>\n\n"
    "🚀 <b>加强版</b>：钱包网页验证、按钮彩金、关键词、kpay验证\n"
    "   （不包含法拉利xjhb）\n"
    "   📝 可登录 <b>5</b> 个账号\n\n"
    "⚡ <b>普通版</b>：关键词、按钮彩金、kpay验证\n"
    "   （网页验证需自备 key）\n"
    "   📝 可登录 <b>3</b> 个账号\n\n"
    "📝 法拉利xjhb 需自备打码 key\n\n"
    "🤖 红包通知机器人：<b>@yfylgame</b>\n\n"
    "📌 默认金额阀值：USDT 70 / CNY 200 / TRX 333\n"
    "🚫 默认屏蔽钱包：kkcoin、wlcoin、jiba"
)

# 打赏金额（Stars）
_TIP_STARS = 88


async def _send_tip_invoice(token: str, chat_id: int, from_id: int):
    """打赏发票：固定 88 Stars，不需要 provider_token。"""
    payload = f"tip:{from_id}:{int(time.time() * 1000)}"
    await _tg(token, "sendInvoice",
              chat_id=chat_id,
              title="打赏支持",
              description=f"感谢支持，打赏 {_TIP_STARS} Stars（不兑换任何服务）",
              payload=payload,
              currency="XTR",
              prices=[{"label": "打赏", "amount": _TIP_STARS}],
              need_name=False,
              need_phone_number=False,
              need_email=False)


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


async def _handle_refund(token: str, chat_id: int, from_id: int, text: str):
    """管理员退款：/refund <订单号>。调用 refundStarPayment 退回 Stars。"""
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可执行退款")
        return
    parts = text.strip().split(maxsplit=1)
    if len(parts) < 2:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="用法：<code>/refund 订单号</code>\n先用 <code>/orders</code> 查看近期订单号",
                  parse_mode="HTML")
        return
    order_no = parts[1].strip()
    async with SessionLocal() as s:
        o = (await s.execute(
            select(Order).where(Order.order_no == order_no))).scalar_one_or_none()
        if not o:
            await _tg(token, "sendMessage", chat_id=chat_id, text="❌ 订单不存在")
            return
        if not o.telegram_charge_id:
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text="❌ 该订单无 Telegram 支付凭证，无法退款")
            return
        if o.status == "refunded":
            await _tg(token, "sendMessage", chat_id=chat_id, text="该订单已退款")
            return
        # 调用 Telegram 退款接口
        res = await _tg(token, "refundStarPayment",
                        user_id=o.buyer_tg_id,
                        telegram_payment_charge_id=o.telegram_charge_id)
        if not res.get("ok"):
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=f"❌ 退款失败：{res.get('description', '未知错误')}")
            return
        o.status = "refunded"
        await s.commit()
        # 通知买家
        try:
            await _tg(token, "sendMessage", chat_id=o.buyer_tg_id,
                      text=f"✅ 订单 {order_no} 已退款，Stars 已退回您的余额。")
        except Exception:
            pass
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text=f"✅ 订单 {order_no} 退款成功，已通知买家 {o.buyer_tg_id}")


async def _handle_orders(token: str, chat_id: int, from_id: int, text: str):
    """管理员查看近期订单：/orders [数量]，默认 10 条，最多 50 条。"""
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可查看订单")
        return
    parts = text.strip().split()
    limit = 10
    if len(parts) >= 2:
        try:
            limit = max(1, min(50, int(parts[1])))
        except ValueError:
            limit = 10
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(Order).order_by(Order.id.desc()).limit(limit)
        )).scalars().all()
    if not rows:
        await _tg(token, "sendMessage", chat_id=chat_id, text="暂无订单")
        return
    status_label = {"pending": "待支付", "paid": "已支付",
                    "delivered": "已交付", "expired": "已过期",
                    "failed": "失败", "refunded": "已退款"}
    lines = [f"📋 <b>近期订单</b>（最近 {len(rows)} 条）\n"]
    for o in rows:
        paid = o.paid_at.strftime("%m-%d %H:%M") if o.paid_at else "--"
        who = f"@{o.buyer_username}" if o.buyer_username else str(o.buyer_tg_id)
        st = status_label.get(o.status, o.status)
        lines.append(
            f"🔢 <code>{o.order_no}</code>\n"
            f"   {o.product_name or '-'} × {o.days}天  ¥{o.amount:.2f}\n"
            f"   买家 {who}  状态 <b>{st}</b>  付款 {paid}\n"
        )
    lines.append("\n💡 复制订单号后用 <code>/refund 订单号</code> 退款")
    await _tg(token, "sendMessage", chat_id=chat_id,
              text="\n".join(lines), parse_mode="HTML")


async def _handle_broadcast(token: str, chat_id: int, from_id: int, text: str):
    """管理员群发公告：/broadcast <内容>。发给所有有 buyer_tg_id 的用户。"""
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可群发公告")
        return
    content = text.strip().split(maxsplit=1)
    if len(content) < 2 or not content[1].strip():
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="用法：<code>/broadcast 公告内容</code>\n支持多行文字",
                  parse_mode="HTML")
        return
    announcement = content[1].strip()
    # 加公告前缀
    full_text = f"📢 <b>公告</b>\n\n{announcement}"
    async with SessionLocal() as s:
        users = (await s.execute(
            select(User).where(User.buyer_tg_id.isnot(None))
        )).scalars().all()
    if not users:
        await _tg(token, "sendMessage", chat_id=chat_id, text="暂无用户可发送")
        return
    targets = [u for u in users if u.buyer_tg_id and u.buyer_tg_id != from_id]
    total = len(targets)
    success, fail = 0, 0
    await _tg(token, "sendMessage", chat_id=chat_id,
              text=f"📤 开始群发，共 {total} 个用户...")
    for u in targets:
        try:
            res = await _tg(token, "sendMessage",
                            chat_id=u.buyer_tg_id,
                            text=full_text,
                            parse_mode="HTML",
                            disable_web_page_preview=True)
            if res.get("ok"):
                success += 1
            else:
                fail += 1
        except Exception:
            fail += 1
        # 限速，避免触发 Telegram 30 msg/s 限制
        await asyncio.sleep(0.05)
    await _tg(token, "sendMessage", chat_id=chat_id,
              text=f"✅ 群发完成\n成功 {success} / 失败 {fail} / 共 {total}")


async def _handle_tw(token: str, chat_id: int, from_id: int, text: str):
    """管理员管理推特监控：/tw_add <用户名>、/tw_del <用户名>、/tw_list。"""
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可管理推特监控")
        return
    parts = text.strip().split()
    cmd = parts[0].split("@")[0].lower()
    if cmd == "/tw_list":
        async with SessionLocal() as s:
            rows = (await s.execute(select(TwitterWatch))).scalars().all()
        if not rows:
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text="📭 暂无监控的推特账号\n添加：<code>/tw_add 用户名</code>",
                      parse_mode="HTML")
            return
        lines = [f"{i}. @{w.username}" for i, w in enumerate(rows, 1)]
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="🐦 <b>推特监控列表</b>\n\n" + "\n".join(lines),
                  parse_mode="HTML")
        return
    if len(parts) < 2:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text=("用法：\n"
                        "<code>/tw_add 用户名</code>  添加监控\n"
                        "<code>/tw_del 用户名</code>  删除监控\n"
                        "<code>/tw_list</code>  查看列表"),
                  parse_mode="HTML")
        return
    username = parts[1].lstrip("@").strip()
    if not username or len(username) > 64:
        await _tg(token, "sendMessage", chat_id=chat_id, text="❌ 用户名不合法")
        return
    async with SessionLocal() as s:
        w = (await s.execute(
            select(TwitterWatch).where(TwitterWatch.username == username)
        )).scalar_one_or_none()
        if cmd == "/tw_add":
            if w:
                await _tg(token, "sendMessage", chat_id=chat_id,
                          text=f"⚠️ @{username} 已在监控列表中")
                return
            s.add(TwitterWatch(username=username))
            await s.commit()
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=(f"✅ 已添加监控 @{username}\n"
                            f"首轮仅建立基线，之后的新推文才会推送到监控频道"))
        elif cmd == "/tw_del":
            if not w:
                await _tg(token, "sendMessage", chat_id=chat_id,
                          text=f"⚠️ @{username} 不在监控列表中")
                return
            await s.delete(w)
            await s.commit()
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=f"✅ 已删除监控 @{username}")


def _packet_text(packet: RedPacket) -> str:
    """红包消息正文（含剩余名额）。"""
    tier_name = "🚀 加强版" if packet.tier == "pro" else "⚡ 普通版"
    remain = max(0, packet.max_claims - packet.claimed_count)
    return (
        f"🧧 <b>时长红包</b>\n\n"
        f"🎁 赠送：{packet.days} 天 {tier_name}\n"
        f"👥 名额：{packet.claimed_count}/{packet.max_claims}  剩余 {remain}"
    )


def _packet_keyboard(packet: RedPacket) -> dict:
    """红包领取按钮（领完则置灰）。"""
    remain = packet.max_claims - packet.claimed_count
    if remain <= 0 or packet.status == "finished":
        return {"inline_keyboard": [[{"text": "🧧 红包已领完", "callback_data": "noop"}]]}
    return {"inline_keyboard": [[
        {"text": f"🧧 领取（剩 {remain}）", "callback_data": f"rp:{packet.id}"}
    ]]}


async def _handle_redpacket(token: str, chat_id: int, from_id: int, text: str):
    """管理员发时长红包：/redpacket <天数> <数量> [版本]。

    版本 pro(加强) / std(普通)，默认 pro。
    例：/redpacket 3 10        → 3天加强版，10个名额
        /redpacket 1 20 std    → 1天普通版，20个名额
    """
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可发红包")
        return
    parts = text.strip().split()
    if len(parts) < 3:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="用法：<code>/redpacket 天数 数量 [版本]</code>\n"
                       "版本：pro(加强) / std(普通)，默认 pro\n"
                       "例：<code>/redpacket 3 10</code>  → 3天加强版 10名额",
                  parse_mode="HTML")
        return
    try:
        days = int(parts[1])
        count = int(parts[2])
    except ValueError:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 天数和数量必须是整数")
        return
    if days < 1 or days > 365:
        await _tg(token, "sendMessage", chat_id=chat_id, text="❌ 天数需在 1~365 之间")
        return
    if count < 1 or count > 1000:
        await _tg(token, "sendMessage", chat_id=chat_id, text="❌ 数量需在 1~1000 之间")
        return
    tier = parts[3] if len(parts) >= 4 and parts[3] in ("pro", "std") else "pro"

    async with SessionLocal() as s:
        packet = RedPacket(
            creator_tg_id=from_id,
            days=days,
            tier=tier,
            max_claims=count,
            claimed_count=0,
            status="active",
        )
        s.add(packet)
        await s.commit()
        await s.refresh(packet)
        # 发红包消息
        res = await _tg(token, "sendMessage",
                        chat_id=chat_id,
                        text=_packet_text(packet),
                        parse_mode="HTML",
                        reply_markup=_packet_keyboard(packet))
        if res.get("ok"):
            packet.chat_id = chat_id
            packet.message_id = res["result"]["message_id"]
            await s.commit()
        else:
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=f"❌ 发送失败：{res.get('description')}")


async def _claim_redpacket(token: str, cb: dict, packet_id: int):
    """用户点击领取红包。"""
    cid = cb["message"]["chat"]["id"]
    msg_id = cb["message"]["message_id"]
    claimant = cb["from"]
    claimant_id = claimant["id"]
    claimant_uname = claimant.get("username")

    async with SessionLocal() as s:
        packet = await s.get(RedPacket, packet_id)
        if not packet:
            await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"],
                      text="红包不存在", show_alert=True)
            return
        # 是否已领过
        already = (await s.execute(
            select(RedPacketClaim).where(
                RedPacketClaim.packet_id == packet_id,
                RedPacketClaim.claimant_tg_id == claimant_id)
        )).scalar_one_or_none()
        if already:
            await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"],
                      text="您已领过这个红包啦", show_alert=True)
            return
        # 是否还有名额
        if packet.claimed_count >= packet.max_claims or packet.status == "finished":
            await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"],
                      text="手慢了，红包已领完", show_alert=True)
            await _tg(token, "editMessageReplyMarkup",
                      chat_id=cid, message_id=msg_id,
                      reply_markup=_packet_keyboard(packet))
            return
        # 开通/续期
        try:
            user, raw_pw, is_new = await find_or_create_sub_user(
                s, claimant_id, claimant_uname, packet.days, tier=packet.tier)
        except Exception as e:
            log.error(f"红包领取失败 packet={packet_id}: {e}")
            await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"],
                      text="开通失败，请稍后重试", show_alert=True)
            return
        # 记录领取
        s.add(RedPacketClaim(packet_id=packet_id,
                             claimant_tg_id=claimant_id,
                             claimant_username=claimant_uname))
        packet.claimed_count += 1
        if packet.claimed_count >= packet.max_claims:
            packet.status = "finished"
        await s.commit()
        await s.refresh(packet)

    # 回复用户
    exp = user.expires_at.strftime('%Y-%m-%d %H:%M') if user.expires_at else '永久'
    if is_new:
        from core.config import config as _cfg
        result = (f"🎉 恭喜领取成功！\n"
                  f"已赠送 {packet.days} 天时长\n\n"
                  f"控制台：{_cfg.console_url}\n"
                  f"账号：{user.username}\n"
                  f"密码：{raw_pw}\n"
                  f"到期：{exp}")
    else:
        result = (f"🎉 续期成功！\n"
                  f"已赠送 {packet.days} 天时长\n"
                  f"账号：{user.username}\n"
                  f"新到期：{exp}")
    await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"],
              text="领取成功！", show_alert=False)
    await _tg(token, "sendMessage", chat_id=claimant_id, text=result)
    # 更新红包消息剩余名额
    await _tg(token, "editMessageText",
              chat_id=cid, message_id=msg_id,
              text=_packet_text(packet), parse_mode="HTML",
              reply_markup=_packet_keyboard(packet))


async def _get_available_gifts(token: str) -> list:
    """获取可发送的礼物列表。"""
    res = await _tg(token, "getAvailableGifts")
    if not res.get("ok"):
        return []
    return res.get("result", {}).get("gifts", [])


async def _handle_gifts(token: str, chat_id: int, from_id: int):
    """管理员查看可发送的 Star Gift 列表。"""
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可查看")
        return
    gifts = await _get_available_gifts(token)
    if not gifts:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="暂无可发送的礼物，或 bot 无 Stars 余额")
        return
    lines = ["🎁 <b>可发送的 Star Gift</b>\n"]
    for i, g in enumerate(gifts, 1):
        gid = g.get("id", "")
        star = g.get("star_count", 0)
        title = g.get("title") or g.get("sticker", {}).get("emoji", "🎁")
        lines.append(f"{i}. {title}  {star} ⭐  （ID: <code>{gid}</code>）")
    lines.append("\n用法：<code>/gift 用户ID 序号或礼物ID [附言]</code>")
    lines.append("例：<code>/gift 7113024628 1</code>  发送第 1 个礼物")
    await _tg(token, "sendMessage", chat_id=chat_id,
              text="\n".join(lines), parse_mode="HTML")


async def _handle_gift(token: str, chat_id: int, from_id: int, text: str):
    """管理员发送 Star Gift 给指定用户：/gift <user_id> <序号或礼物ID> [附言]。"""
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可发送礼物")
        return
    parts = text.strip().split(maxsplit=3)
    if len(parts) < 3:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="用法：<code>/gift 用户ID 序号或礼物ID [附言]</code>\n"
                       "先用 <code>/gifts</code> 查看礼物列表",
                  parse_mode="HTML")
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 用户ID 必须是数字")
        return
    gift_arg = parts[2]

    # 解析礼物：如果是纯数字序号，从礼物列表中查找；否则当作礼物 ID
    gift_id = gift_arg
    gift_title = ""
    gift_star = 0
    if gift_arg.isdigit():
        gifts = await _get_available_gifts(token)
        idx = int(gift_arg)
        if 1 <= idx <= len(gifts):
            g = gifts[idx - 1]
            gift_id = g.get("id", "")
            gift_title = g.get("title") or g.get("sticker", {}).get("emoji", "🎁")
            gift_star = g.get("star_count", 0)
        else:
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=f"❌ 序号 {idx} 超出范围，共有 {len(gifts)} 个礼物")
            return

    # 先校验用户是否存在（能否私聊）
    chat_res = await _tg(token, "getChat", chat_id=user_id)
    if not chat_res.get("ok"):
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text=f"❌ 找不到用户 {user_id}：{chat_res.get('description')}\n"
                       f"用户必须先私聊过 bot（点过 /start）")
        return

    payload = {"user_id": user_id, "gift_id": gift_id}
    if len(parts) >= 4 and parts[3].strip():
        payload["text"] = parts[3].strip()
    res = await _tg(token, "sendGift", **payload)
    if res.get("ok"):
        info = f"{gift_title} {gift_star}⭐" if gift_title else gift_id
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text=f"✅ 已向用户 {user_id} 发送礼物 {info}")
    else:
        desc = res.get("description", "未知错误")
        hint = ""
        d = desc.lower()
        if "not found" in d:
            hint = "目标用户未私聊过 bot，请让用户先发 /start，再重试"
        elif "gift" in d:
            hint = "礼物 ID 无效，请用 /gifts 查看正确的序号或 ID"
        elif "balance" in d or "insufficient" in d:
            hint = "bot Stars 余额不足，请先 /recharge 充值"
        elif "forbidden" in d:
            hint = "用户未私聊过 bot 或已封禁 bot，请让用户先发 /start"
        else:
            hint = "请检查用户ID（需先私聊过 bot）、礼物ID、或 bot 余额"
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text=f"❌ 发送失败：{desc}\n💡 {hint}")


async def _handle_recharge(token: str, chat_id: int, from_id: int, text: str):
    """管理员给 bot 充值 Stars：/recharge <数量>。

    发送 Stars 发票，管理员支付后 Stars 进入 bot 余额，可用于发礼物。
    不走订单/交付，纯充值。
    """
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可充值")
        return
    parts = text.strip().split()
    if len(parts) < 2:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="用法：<code>/recharge Stars数量</code>\n"
                       "例：<code>/recharge 100</code>  充值 100 Stars",
                  parse_mode="HTML")
        return
    try:
        stars = int(parts[1])
    except ValueError:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 数量必须是整数")
        return
    if stars < 1:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 数量必须大于 0")
        return
    payload = f"recharge:{from_id}:{stars}:{int(time.time() * 1000)}"
    await _tg(token, "sendInvoice",
              chat_id=chat_id,
              title="Bot Stars 充值",
              description=f"充值 {stars} Stars 到 bot 余额，用于发送礼物",
              payload=payload,
              currency="XTR",
              prices=[{"label": "Stars 充值", "amount": stars}],
              need_name=False,
              need_phone_number=False,
              need_email=False)


async def _handle_balance(token: str, chat_id: int, from_id: int):
    """管理员查看 bot 的 Stars 余额。

    分页拉取全部 Star 交易流水，收入减支出即为当前余额。
    """
    if from_id != config.marketing_admin_id or config.marketing_admin_id == 0:
        await _tg(token, "sendMessage", chat_id=chat_id,
                  text="❌ 无权操作，仅管理员可查看余额")
        return
    incoming = 0
    outgoing = 0
    recent = []
    offset = 0
    limit = 100
    while True:
        res = await _tg(token, "getStarTransactions", offset=offset, limit=limit)
        if not res.get("ok"):
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=f"❌ 获取流水失败：{res.get('description')}")
            return
        txns = res.get("result", {}).get("transactions", [])
        if not txns:
            break
        for t in txns:
            amt = t.get("amount", 0)
            if t.get("source"):
                incoming += amt
                tag = "收入"
            elif t.get("receiver"):
                outgoing += amt
                tag = "支出"
            else:
                continue
            if len(recent) < 10:
                from datetime import datetime, timezone
                dt = datetime.fromtimestamp(t.get("date", 0), tz=timezone.utc)
                recent.append(f"  {dt.strftime('%m-%d %H:%M')}  {tag}  {amt} ⭐")
        if len(txns) < limit:
            break
        offset += limit
    balance = incoming - outgoing
    lines = [
        f"💎 <b>Bot Stars 余额</b>\n",
        f"当前余额：<b>{balance}</b> ⭐",
        f"累计收入：{incoming} ⭐",
        f"累计支出：{outgoing} ⭐",
    ]
    if recent:
        lines.append("\n<b>最近流水</b>")
        lines.extend(recent)
    lines.append("\n充值：<code>/recharge 数量</code>")
    await _tg(token, "sendMessage", chat_id=chat_id,
              text="\n".join(lines), parse_mode="HTML")


async def handle_update(token: str, upd: dict):
    # —— 结算支付成功 ——
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        if "successful_payment" in msg:
            sp = msg["successful_payment"]
            order_no = sp.get("invoice_payload")
            # 打赏：不走订单/交付，只道谢并通知管理员
            if (order_no or "").startswith("tip:"):
                stars = sp.get("total_amount")
                buyer = msg.get("from") or {}
                uname = buyer.get("username")
                who = f"@{uname}" if uname else str(buyer.get("id"))
                await _tg(token, "sendMessage", chat_id=chat_id,
                          text=f"🎁 感谢打赏 {stars} Stars！")
                await send_admin_message(
                    f"🎁 <b>收到打赏</b>\n用户：{who}\n金额：{stars} Stars")
                return
            # 充值：直接确认到账，不走订单
            if (order_no or "").startswith("recharge:"):
                stars = sp.get("total_amount")
                await _tg(token, "sendMessage", chat_id=chat_id,
                          text=f"✅ 充值成功！已到账 {stars} Stars，可用于发送礼物")
                await send_admin_message(
                    f"💎 <b>Bot 充值</b>\n金额：{stars} Stars")
                return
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
                from datetime import datetime
                o.paid_at = datetime.utcnow()
                o.telegram_charge_id = sp.get("telegram_payment_charge_id")
                o.provider_charge_id = sp.get("provider_payment_charge_id")
                await deliver_order(s, o)
            return
        text = msg.get("text", "")
        if text in ("/start", "/start@" + (await _bot_username(token))):
            tier_kb = _tier_keyboard()
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text="🛒 请选择版本：", reply_markup=tier_kb)
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text=_TIER_NOTE, parse_mode="HTML")
            # 快捷功能按钮
            fn_kb = {"inline_keyboard": [
                [{"text": "📋 服务条款", "callback_data": "fn:terms"},
                 {"text": "💬 客服", "callback_data": "fn:support"}],
                [{"text": "💰 支付支持", "callback_data": "fn:paysupport"}],
                [{"text": "🎁 打赏 88 Stars", "callback_data": "tip"}],
            ]}
            await _tg(token, "sendMessage", chat_id=chat_id,
                      text="其他功能：", reply_markup=fn_kb)
        elif text.startswith("/terms"):
            await _tg(token, "sendMessage", chat_id=chat_id, text=_TERMS,
                      parse_mode="HTML", disable_web_page_preview=True)
        elif text.startswith("/support"):
            await _tg(token, "sendMessage", chat_id=chat_id, text=_SUPPORT,
                      parse_mode="HTML", disable_web_page_preview=True)
        elif text.startswith("/paysupport"):
            await _tg(token, "sendMessage", chat_id=chat_id, text=_PAYSUPPORT,
                      parse_mode="HTML", disable_web_page_preview=True)
        elif text.startswith("/refund"):
            await _handle_refund(token, chat_id, msg["from"]["id"], text)
        elif text.startswith("/orders"):
            await _handle_orders(token, chat_id, msg["from"]["id"], text)
        elif text.startswith("/broadcast"):
            await _handle_broadcast(token, chat_id, msg["from"]["id"], text)
        elif text.startswith("/redpacket"):
            await _handle_redpacket(token, chat_id, msg["from"]["id"], text)
        elif text.startswith("/gifts"):
            await _handle_gifts(token, chat_id, msg["from"]["id"])
        elif text.startswith("/gift"):
            await _handle_gift(token, chat_id, msg["from"]["id"], text)
        elif text.startswith("/recharge"):
            await _handle_recharge(token, chat_id, msg["from"]["id"], text)
        elif text.startswith("/balance"):
            await _handle_balance(token, chat_id, msg["from"]["id"])
        elif text.startswith("/tw_add") or text.startswith("/tw_del") or text.startswith("/tw_list"):
            await _handle_tw(token, chat_id, msg["from"]["id"], text)
        return

    # —— 预结算校验（必须 10s 内响应）——
    if "pre_checkout_query" in upd:
        pq = upd["pre_checkout_query"]
        order_no = pq.get("invoice_payload") or ""
        total_amount = pq.get("total_amount", 0)
        ok, err = True, None
        # 打赏：固定金额，放行
        if order_no.startswith("tip:"):
            if total_amount != _TIP_STARS:
                ok, err = False, "打赏金额异常，请重新发起"
        elif order_no.startswith("recharge:"):
            # 充值：金额由管理员指定，直接放行
            pass
        else:
            async with SessionLocal() as s:
                o = (await s.execute(
                    select(Order).where(Order.order_no == order_no)
                )).scalar_one_or_none()
                if not o:
                    ok, err = False, "订单不存在，请重新发起购买"
                else:
                    product = await s.get(Product, o.product_id)
                    if not product or not product.enabled:
                        ok, err = False, "商品已下架，请重新选择"
                    else:
                        cur_price = _invoice_amount(product)
                        if cur_price != total_amount:
                            ok, err = False, f"价格已变动（当前 {cur_price}⭐），请重新发起购买"
        if ok:
            await _tg(token, "answerPreCheckoutQuery",
                      pre_checkout_query_id=pq["id"], ok=True)
        else:
            await _tg(token, "answerPreCheckoutQuery",
                      pre_checkout_query_id=pq["id"], ok=False, error_message=err)
        return

    # —— 按钮回调 ——
    if "callback_query" in upd:
        cb = upd["callback_query"]
        cid = cb["message"]["chat"]["id"]
        data = cb.get("data", "")
        await _tg(token, "answerCallbackQuery", callback_query_id=cb["id"])
        if data.startswith("tier:"):
            tier = data.split(":", 1)[1]
            if tier == "back":
                # 返回分档选择
                await _tg(token, "sendMessage", chat_id=cid,
                          text="🛒 请选择版本：", reply_markup=_tier_keyboard())
                return
            tier_name = "🚀 加强版" if tier == "pro" else "⚡ 普通版"
            kb = await _products_keyboard(tier)
            if not kb:
                await _tg(token, "sendMessage", chat_id=cid, text="暂无可售商品")
            else:
                await _tg(token, "sendMessage", chat_id=cid,
                          text=f"{tier_name} 套餐：", reply_markup=kb)
        elif data.startswith("buy:"):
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
                await _send_invoice(token, cid, product, order.order_no)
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
        elif data == "tip":
            await _send_tip_invoice(token, cid, cb["from"]["id"])
        elif data.startswith("rp:"):
            try:
                pid = int(data.split(":", 1)[1])
                await _claim_redpacket(token, cb, pid)
            except (ValueError, IndexError):
                pass
        elif data == "noop":
            pass
        elif data.startswith("fn:"):
            fn = data.split(":", 1)[1]
            if fn == "terms":
                await _tg(token, "sendMessage", chat_id=cid, text=_TERMS,
                          parse_mode="HTML", disable_web_page_preview=True)
            elif fn == "support":
                await _tg(token, "sendMessage", chat_id=cid, text=_SUPPORT,
                          parse_mode="HTML", disable_web_page_preview=True)
            elif fn == "paysupport":
                await _tg(token, "sendMessage", chat_id=cid, text=_PAYSUPPORT,
                          parse_mode="HTML", disable_web_page_preview=True)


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
    # 注册命令菜单（≡ 按钮中展示所有功能）
    try:
        await _tg(token, "setMyCommands", commands=_MENU_COMMANDS)
        log.info("📋 已注册命令菜单")
    except Exception as e:
        log.warning(f"setMyCommands 失败: {e}")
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
                try:
                    await handle_update(token, upd)
                except Exception as e:
                    log.exception(f"处理更新失败: {e}")
                # 处理后再推进 offset：避免处理尚未完成就标记已消费；
                # 即便处理异常也推进，防止坏 update 阻塞整个队列
                offset = upd["update_id"] + 1
        except Exception as e:
            log.warning(f"bot 轮询异常: {e}")
            await asyncio.sleep(5)
