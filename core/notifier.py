"""通知机器人：领取状态由 bot 私聊推送给账号本人。

为什么用 bot 推送而不是账号自己发：
- 账号在群里自己发"已领取"会暴露开挂，bot 私聊只有本人能看到。
- 同一系统多账号共用一个 bot，bot 天然做消息归集（按 user_id 分发）。

绑定原理（Telegram 限制：bot 不能主动私聊从未交互过的用户）：
- 登录的 telethon 账号自动给 bot 发 /start，建立会话；
- 之后用 Bot API 以纯数字 user_id 私聊推送（无需 access_hash，最稳）。
"""
import logging

import httpx

from .config import config

log = logging.getLogger("core.notify")


def message_link(chat_id: int, msg_id: int) -> str | None:
    """生成 Telegram 消息直达链接。

    超级群/频道（-100 开头）用 https://t.me/c/<id>/<msg>；
    普通群/私聊用 tg://openmessage 深链（客户端内可直接跳转）。"""
    if not chat_id or not msg_id:
        return None
    cid = str(chat_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{msg_id}"
    return f"tg://openmessage?chat_id={chat_id}&message_id={msg_id}"


class Notifier:
    def __init__(self, token: str = ""):
        self.token = token or config.notify_bot_token
        self.api = f"https://api.telegram.org/bot{self.token}"
        self.enabled = bool(self.token)
        self.bot_username: str | None = None
        self.user_id: int | None = None  # 接收通知的账号本人 id
        self._http: httpx.AsyncClient | None = None

    async def bind(self, user_client, me=None) -> bool:
        """启动机器人并把当前登录账号绑定到它（账号自动 /start，幂等）。"""
        if not self.enabled:
            log.warning("未配置 NOTIFY_BOT_TOKEN，领取通知将不发送")
            return False
        self._http = httpx.AsyncClient(timeout=10.0)
        try:
            bot = await self._get_me()
            self.bot_username = bot.get("username")
            if me is None:
                me = await user_client.get_me()
            self.user_id = me.id
            # 只在「还没和 bot 建立私聊」时发一次 /start。
            # 先问 bot 侧是否已有该账号的会话（getChat 成功=已 start 过），
            # 避免每次重新部署都把 54 个账号集体再刷一遍 /start。
            need_start = True
            try:
                r = await self._http.get(f"{self.api}/getChat",
                                         params={"chat_id": self.user_id})
                need_start = not r.json().get("ok")
            except Exception:
                need_start = True
            if need_start:
                await user_client.send_message(self.bot_username, "/start")
                log.info(f"🤖 首次绑定通知机器人 @{self.bot_username}（已发 /start）")
            log.debug(f"🤖 通知机器人 @{self.bot_username} 已绑定账号 {me.first_name}({me.id})")
            return True
        except Exception as e:
            log.error(f"绑定通知机器人失败: {e}")
            self.enabled = False
            return False

    async def _get_me(self) -> dict:
        r = await self._http.get(f"{self.api}/getMe")
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("description", "getMe 失败"))
        return data["result"]

    async def send(self, text: str, user_id: int | None = None,
                   buttons: list[dict] | None = None) -> bool:
        """私聊推送通知给指定账号（默认绑定的本人）。buttons: [{"text","url"}, ...]"""
        if not self.enabled or not self._http:
            return False
        uid = user_id or self.user_id
        if not uid:
            return False
        payload: dict = {
            "chat_id": uid,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [[btn] for btn in buttons]}
        try:
            r = await self._http.post(f"{self.api}/sendMessage", json=payload)
            if not r.json().get("ok"):
                # 设置了首要通知账号时，推送失败要能看见（通常是对方还没给 bot 发过 /start）
                if user_id:
                    log.warning(f"首要通知账号 {uid} 推送失败: {r.text}")
                else:
                    log.debug(f"通知发送失败: {r.text}")
                return False
            return True
        except Exception as e:
            if user_id:
                log.warning(f"首要通知账号 {uid} 推送异常: {e}")
            else:
                log.debug(f"通知发送异常: {e}")
            return False

    async def close(self):
        if self._http:
            await self._http.aclose()
            self._http = None


async def broadcast_channel(token: str, channel_id: int, text: str,
                            buttons: list[dict] | None = None) -> bool:
    """用 bot 向通信频道发消息。buttons: [{"text": "xx", "url": "xx"}, ...]"""
    if not token or not channel_id:
        return False
    payload: dict = {
        "chat_id": channel_id,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if buttons:
        payload["reply_markup"] = {
            "inline_keyboard": [[btn] for btn in buttons]
        }
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            r = await http.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=payload,
            )
            return bool(r.json().get("ok"))
    except Exception as e:
        log.debug(f"通信频道广播失败: {e}")
        return False


async def emoji_issue_channel() -> tuple[str, int | None]:
    """系统级告警渠道：管理员全局配置里的通知机器人 + 首要通知账号。

    读取 Web 系统配置（DB），而不是 RunConfig —— 映射告警要固定发给管理员本人，
    不能随某个账号的归属配置漂移。
    """
    try:
        from backend.db import SessionLocal
        from backend.settings_store import get_settings, parse_notify_primary_id
        async with SessionLocal() as s:
            d = await get_settings(s, None)   # owner=None = 管理员全局配置
        token = (d.get("notify_bot_token") or "").strip()
        uid = parse_notify_primary_id(d)
        return token, uid
    except Exception as e:
        log.debug(f"读取告警通知渠道失败: {e}")
        return "", None


async def notify_emoji_issue(chat_id: int, msg_id: int, *, expr="", answer="",
                             options=(), reason="", wallet="") -> bool:
    """Emoji 映射缺失/错误 → 已放弃领取后，把红包消息链接推给管理员去补映射。

    同一个红包会被多个账号同时领到，用 Redis setnx 全局去重（30 分钟），
    避免 50+ 账号刷屏。发送失败只记日志，绝不影响领取主流程。
    """
    try:
        from . import cache
        if not await cache.setnx(f"notify:emoji:{chat_id}:{msg_id}", "1", ex=1800):
            return False
    except Exception as e:
        log.debug(f"emoji 告警去重失败: {e}")

    token, uid = await emoji_issue_channel()
    if not token or not uid:
        log.warning("未配置通知机器人 / 首要通知账号，跳过 emoji 映射告警")
        return False
    link = message_link(chat_id, msg_id)
    opts = " / ".join(str(x) for x in options) if options else "（无）"
    text = (
        "⚠️ Emoji 映射异常 · 本次已放弃领取\n"
        f"原因：{reason or '算式答案无法匹配按钮'}\n"
        f"红包：{link or f'chat_id={chat_id} msg_id={msg_id}'}\n"
        f"钱包：{wallet or '未知'}\n"
        f"算式：{expr or '（无）'}\n"
        f"算出答案：{answer or '（无）'}\n"
        f"按钮选项：{opts}\n\n"
        "请到控制台「Emoji 映射库」补齐 / 修正 doc_id → 字符，"
        "然后发「@机器人 重领 <群>」重新领取该红包。"
    )
    buttons = [{"text": "🧧 直达该红包", "url": link}] if link else None
    try:
        ok = await broadcast_channel(token, uid, text, buttons)
        if ok:
            log.info(f"📨 已推送 emoji 映射异常告警：{link or (chat_id, msg_id)} 答案={answer}")
        return ok
    except Exception as e:
        log.warning(f"emoji 映射告警推送失败: {e}")
        return False
