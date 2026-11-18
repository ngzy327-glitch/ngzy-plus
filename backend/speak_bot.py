"""批量发言控制 bot：管理员在 Telegram 私聊里选账号、填群、填内容并执行发送。

仅允许设置中指定的管理员 Telegram 用户（私聊）使用，其余一律静默忽略。
流程：/speak → 勾选账号（分页多选）→ 输入群链接 → 输入发言内容 → 确认发送 → 逐号结果回报。
发送引擎复用 routers/speak.create_speak_job（与控制台同一套权限与任务）。
Bot API getUpdates 长轮询；配置（系统设置）：
  speak_bot_enabled / speak_bot_token / speak_bot_admin_ids
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx
from sqlalchemy import select

from core.config import config
from .db import SessionLocal
from .models import Account, User
from .routers.speak import SpeakError, create_speak_job, get_speak_job
from .runner import runner
from .settings_store import get_settings

log = logging.getLogger("speak-bot")
STATUS = {"state": "disabled", "username": ""}

_PAGE = 8          # 每页账号数
_FORM_TTL = 600    # 向导状态有效期（秒）


def clip(text, limit=3500):
    out = []
    used = 0
    for ch in str(text):
        n = len(ch.encode("utf-16-le")) // 2
        if used + n > limit - 1:
            return "".join(out) + "…"
        out.append(ch)
        used += n
    return "".join(out)


def disp_group(g):
    """目标群展示：数字 ID 原样，用户名加 @。"""
    return g if re.fullmatch(r"-?[0-9]+", g or "") else "@" + g


def admin_ids(raw):
    return {int(x) for x in re.split(r"[,\s]+", raw or "") if x.isdecimal() and 0 < int(x) < 2**63}


class _Form:
    """单管理员的发言向导状态。"""
    __slots__ = ("expiry", "stage", "selected", "page", "group", "text", "delay")

    def __init__(self, selected):
        self.expiry = time.monotonic() + _FORM_TTL
        self.stage = "accounts"      # accounts → group → text → delay → confirm
        self.selected = set(selected)
        self.page = 0
        self.group = ""
        self.text = ""
        self.delay = 3.0

    def touch(self):
        self.expiry = time.monotonic() + _FORM_TTL


async def list_accounts():
    """全部账号 + 管理员归属标记 + 连接状态。"""
    async with SessionLocal() as s:
        admin_uids = set((await s.execute(
            select(User.id).where(User.is_admin.is_(True)))).scalars().all())
        rows = (await s.execute(select(Account).order_by(Account.id))).scalars().all()
    return [{
        "id": a.id,
        "name": a.name or a.phone or f"账号{a.id}",
        "mine": (a.owner_id is None) or (a.owner_id in admin_uids),
        "connected": runner.is_connected(a.id),
    } for a in rows]


class SpeakBot:
    def __init__(self, send, allowed, authorize=None):
        self.send = send
        self.allowed = set(allowed)
        self.authorize = authorize
        self.forms: dict[int, _Form] = {}

    # ── 基础收发 ──
    async def say(self, uid, text, buttons=None):
        data = {"chat_id": uid, "text": clip(text), "disable_web_page_preview": True}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        await asyncio.wait_for(self.send("sendMessage", **data), 15)

    async def edit(self, uid, message_id, text, buttons=None):
        data = {"chat_id": uid, "message_id": message_id,
                "text": clip(text), "disable_web_page_preview": True}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        try:
            await asyncio.wait_for(self.send("editMessageText", **data), 15)
        except Exception:
            await self.say(uid, text, buttons)  # 内容没变等场景回退新消息

    def _form(self, uid):
        f = self.forms.get(uid)
        if f and f.expiry < time.monotonic():
            self.forms.pop(uid, None)
            return None
        return f

    # ── 向导各阶段渲染 ──
    @staticmethod
    def _accounts_text(f):
        return (f"📣 批量发言 · 第 1/3 步：勾选账号（已选 {len(f.selected)} 个）\n"
                "🟢=在线 ⚪=离线（离线账号将临时建连）｜「我的」=管理员账号\n"
                "点账号名切换勾选，完成后点底部「下一步」。/cancel 取消")

    async def show_accounts(self, uid, f, message_id=None):
        rows = await list_accounts()
        total_pages = max(1, (len(rows) + _PAGE - 1) // _PAGE)
        f.page = max(0, min(f.page, total_pages - 1))
        start = f.page * _PAGE
        page_rows = rows[start:start + _PAGE]
        buttons = []
        for a in page_rows:
            mark = "✅" if a["id"] in f.selected else "⬜"
            net = "🟢" if a["connected"] else "⚪"
            tag = "" if a["mine"] else "·子"
            buttons.append([{"text": clip(f"{mark} {net} {a['name']}{tag} · #{a['id']}", 60),
                             "callback_data": f"sp:t:{a['id']}"}])
        nav = []
        if f.page:
            nav.append({"text": "⬅ 上一页", "callback_data": f"sp:pg:{f.page - 1}"})
        nav.append({"text": f"{f.page + 1}/{total_pages}", "callback_data": "sp:noop"})
        if start + _PAGE < len(rows):
            nav.append({"text": "下一页 ➡", "callback_data": f"sp:pg:{f.page + 1}"})
        buttons.append(nav)
        buttons.append([
            {"text": "全选本页", "callback_data": "sp:all"},
            {"text": "清空", "callback_data": "sp:none"},
        ])
        buttons.append([{"text": f"✅ 下一步（已选 {len(f.selected)} 个）", "callback_data": "sp:done"}])
        if message_id:
            await self.edit(uid, message_id, self._accounts_text(f), buttons)
        else:
            await self.say(uid, self._accounts_text(f), buttons)

    async def ask_group(self, uid, f, message_id=None):
        f.stage = "group"
        text = (f"📣 批量发言 · 第 2/3 步：发送目标群链接\n"
                f"已选 {len(f.selected)} 个账号。支持 @群用户名、t.me/群用户名（公开群）\n"
                "或群数字 ID（如 -1001234567890，控制台群组页可查；私有群需账号已在群内）。\n"
                "邀请链接（t.me/+xxx）不能用于发言，请先在控制台批量加群。/cancel 取消")
        if message_id:
            await self.edit(uid, message_id, text)
        else:
            await self.say(uid, text)

    async def ask_text(self, uid, f):
        f.stage = "text"
        await self.say(uid, f"📣 批量发言 · 第 3/3 步：发送发言内容（纯文本，最长 4000 字）\n"
                           f"目标群：{disp_group(f.group)}｜/cancel 取消")

    async def ask_delay(self, uid, f):
        f.stage = "delay"
        buttons = [[{"text": "0.5秒", "callback_data": "sp:d:0.5"},
                    {"text": "1秒", "callback_data": "sp:d:1"},
                    {"text": "3秒", "callback_data": "sp:d:3"},
                    {"text": "5秒", "callback_data": "sp:d:5"},
                    {"text": "10秒", "callback_data": "sp:d:10"}]]
        await self.say(uid, "📣 设置发送间隔（0.1~10 秒）\n" 
                            "点按钮快速选择，或直接输入数字（如 2.5）。\n"
                            "实际按 0.6~1.4 倍随机抖动，间隔越大越安全。/cancel 取消", buttons)

    async def confirm(self, uid, f):
        f.stage = "confirm"
        preview = f.text if len(f.text) <= 300 else f.text[:300] + "…"
        buttons = [[{"text": "🚀 确认发送", "callback_data": "sp:go"},
                    {"text": "❌ 取消", "callback_data": "sp:x"}]]
        await self.say(uid, f"📣 确认批量发言\n账号数：{len(f.selected)}\n目标群：{disp_group(f.group)}\n发送间隔：{f.delay} 秒\n"
                           f"内容预览：\n{preview}\n\n确认后按随机间隔逐号发送。", buttons)

    # ── 执行与回报 ──
    async def execute(self, uid, f):
        self.forms.pop(uid, None)
        try:
            job = await create_speak_job(
                user_id=0, is_admin=True,
                account_ids=sorted(f.selected), group=f.group, text=f.text, delay=f.delay)
        except SpeakError as e:
            await self.say(uid, f"❌ 提交失败：{e}")
            return
        except Exception:
            log.warning("批量发言任务创建失败")
            await self.say(uid, "❌ 提交失败，请稍后重试。")
            return
        eta = int(job["total"] * job["delay"])
        await self.say(uid, f"✅ 任务已提交：{job['total']} 个账号 → {disp_group(job['group'])}\n"
                           f"预计约 {eta // 60} 分 {eta % 60} 秒完成，结果稍后回报。")
        asyncio.create_task(self._report(uid, job["id"]))

    async def _report(self, uid, job_id):
        try:
            while True:
                await asyncio.sleep(2)
                job = get_speak_job(job_id, user_id=0, is_admin=True)
                if not job or job["state"] == "done":
                    break
            if not job:
                await self.say(uid, "⚠️ 任务状态已过期，请在控制台查看结果。")
                return
            accs = job["accounts"]
            sent = [a for a in accs if a["status"] == "sent"]
            skipped = [a for a in accs if a["status"] == "skipped"]
            failed = [a for a in accs if a["status"] in ("failed", "invalid")]
            head = (f"📣 批量发言完成 · {disp_group(job['group'])}\n"
                    f"✅ 成功 {len(sent)}　⏭ 跳过 {len(skipped)}　❌ 失败 {len(failed)}")
            mark = {"sent": "✅", "skipped": "⏭"}
            lines = []
            for a in accs:
                m = mark.get(a["status"], "❌")
                line = f"{m} {a['account_name']}"
                if a.get("error"):
                    line += f" — {a['error']}"
                lines.append(line)
            body, rest = [], lines
            while rest:
                chunk = []
                while rest and len("\n".join([*chunk, rest[0]])) < 3200:
                    chunk.append(rest.pop(0))
                body.append("\n".join(chunk))
            for i, part in enumerate(body[:4]):
                await self.say(uid, (head + "\n\n" + part) if i == 0 else part)
            if len(body) > 4:
                await self.say(uid, f"…其余 {sum(len(p.splitlines()) for p in body[4:])} 条结果略，"
                                    "可在控制台批量发言中查看完整结果。")
        except Exception:
            log.warning("批量发言结果回报失败")

    # ── 更新处理 ──
    async def handle(self, update):
        cb = update.get("callback_query")
        msg = cb.get("message", {}) if cb else update.get("message", {})
        sender = (cb or msg).get("from", {}).get("id")
        chat = msg.get("chat", {})
        if sender not in self.allowed or chat.get("type") != "private" or chat.get("id") != sender:
            return
        try:
            if self.authorize and not await asyncio.wait_for(self.authorize(sender), 5):
                return
            async with asyncio.timeout(40):
                if cb:
                    await asyncio.wait_for(
                        self.send("answerCallbackQuery", callback_query_id=cb["id"]), 10)
                    await self._callback(sender, cb.get("data", ""), msg.get("message_id"))
                    return
                text = (msg.get("text") or "").strip()
                command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
                if command in ("/start", "/speak"):
                    rows = await list_accounts()
                    preselect = {a["id"] for a in rows if a["mine"] and a["connected"]}
                    f = _Form(preselect)
                    self.forms[sender] = f
                    await self.show_accounts(sender, f)
                    return
                if command == "/cancel":
                    self.forms.pop(sender, None)
                    await self.say(sender, "已取消。")
                    return
                f = self._form(sender)
                if f and text and not text.startswith("/"):
                    f.touch()
                    if f.stage == "group":
                        f.group = text
                        await self.ask_text(sender, f)
                    elif f.stage == "text":
                        f.text = text
                        await self.ask_delay(sender, f)
                    elif f.stage == "delay":
                        try:
                            v = float(text)
                        except ValueError:
                            await self.say(sender, "间隔要是 0.1~10 之间的数字，请重新输入。")
                            return
                        if not 0.1 <= v <= 10:
                            await self.say(sender, "间隔范围是 0.1~10 秒，请重新输入。")
                            return
                        f.delay = v
                        await self.confirm(sender, f)
                    else:
                        await self.show_accounts(sender, f)
                else:
                    await self.say(sender, "发送 /speak 开始批量发言，/cancel 取消。")
        except Exception:
            log.warning("批量发言指令处理失败")
            await self.say(sender, "处理失败，请发送 /speak 重新开始。")

    async def _callback(self, uid, data, message_id):
        f = self._form(uid)
        if not f:
            if message_id:
                await self.edit(uid, message_id, "向导已过期，请发送 /speak 重新开始。")
            return
        f.touch()
        if data == "sp:noop":
            return
        if data == "sp:x":
            self.forms.pop(uid, None)
            await self.edit(uid, message_id, "已取消。")
            return
        if data.startswith("sp:t:") and f.stage == "accounts":
            aid = int(data[5:])
            if aid in f.selected:
                f.selected.discard(aid)
            else:
                f.selected.add(aid)
            await self.show_accounts(uid, f, message_id)
            return
        if data.startswith("sp:pg:") and f.stage == "accounts":
            f.page = int(data[6:])
            await self.show_accounts(uid, f, message_id)
            return
        if data == "sp:all" and f.stage == "accounts":
            rows = await list_accounts()
            start = f.page * _PAGE
            for a in rows[start:start + _PAGE]:
                f.selected.add(a["id"])
            await self.show_accounts(uid, f, message_id)
            return
        if data == "sp:none" and f.stage == "accounts":
            f.selected.clear()
            await self.show_accounts(uid, f, message_id)
            return
        if data == "sp:done" and f.stage == "accounts":
            if not f.selected:
                await self.say(uid, "请至少勾选一个账号。")
                return
            await self.ask_group(uid, f, message_id)
            return
        if data.startswith("sp:d:") and f.stage == "delay":
            f.delay = float(data[5:])
            await self.confirm(uid, f)
            return
        if data == "sp:go" and f.stage == "confirm":
            await self.edit(uid, message_id, "🚀 已确认，正在提交任务…")
            await self.execute(uid, f)
            return


async def configuration():
    async with SessionLocal() as s:
        return await get_settings(s, None)


async def run():
    offset = 0
    current = None
    controller = None
    while True:
        try:
            d = await configuration()
            token = d.get("speak_bot_token", "")
            allowed = admin_ids(d.get("speak_bot_admin_ids", ""))
            if d.get("speak_bot_enabled") != "1" or not token or not allowed:
                STATUS.update(state="disabled", username="")
                await asyncio.sleep(10)
                continue
            if token in {config.marketing_bot_token, config.notify_bot_token,
                         d.get("notify_bot_token"), d.get("chat_log_bot_token")}:
                STATUS.update(state="token_conflict", username="")
                await asyncio.sleep(10)
                continue
            async with httpx.AsyncClient(timeout=35) as http:
                async def call(method, **payload):
                    response = await http.post(
                        f"https://api.telegram.org/bot{token}/{method}", json=payload)
                    data = response.json()
                    if not data.get("ok"):
                        raise RuntimeError("Bot API request failed")
                    return data
                signature = (token, tuple(sorted(allowed)))
                if signature != current:
                    me = await asyncio.wait_for(call("getMe"), 15)
                    webhook = await asyncio.wait_for(call("getWebhookInfo"), 15)
                    if webhook.get("result", {}).get("url"):
                        STATUS.update(state="webhook_conflict", username="")
                        await asyncio.sleep(10)
                        continue
                    offset = 0

                    async def authorize(uid):
                        latest = await configuration()
                        return (latest.get("speak_bot_enabled") == "1"
                                and latest.get("speak_bot_token") == token
                                and uid in admin_ids(latest.get("speak_bot_admin_ids", "")))

                    controller = SpeakBot(call, allowed, authorize=authorize)
                    current = signature
                    STATUS.update(state="running", username=me["result"].get("username", ""))
                    log.info("📣 批量发言 bot 已启动: @%s", STATUS["username"])
                controller.send = call
                updates = await asyncio.wait_for(call(
                    "getUpdates", offset=offset, timeout=5,
                    allowed_updates=["message", "callback_query"]), 15)
                for update in updates.get("result", []):
                    await controller.handle(update)
                    offset = update["update_id"] + 1
        except asyncio.CancelledError:
            raise
        except Exception:
            STATUS.update(state="connection_error")
            log.warning("批量发言机器人连接失败，将重试")
            await asyncio.sleep(5)
