"""批量发言 / 加群 / 退群 / 重领控制 bot：管理员在私聊或授权群里下达指令。

权限双白名单：speak_bot_admin_ids（用户）+ speak_bot_group_ids（群 ID）。
- 私聊：仅管理员本人，走逐步向导（勾选账号 → 参数 → 确认）。
- 群聊：仅白名单群内、由管理员发出的指令生效；单行指令 + 按钮确认。
        除「@本机器人 + 动词」「明确的 / 指令」「确认卡片按钮」外，
        其余消息（普通聊天、@别人、无效动词）一律静默，绝不回消息打扰群。

私聊指令：
  /start           功能菜单
  /speak           批量发言向导
  /join [群链接]   批量加群向导（带参数预填链接）
  /cancel          任何阶段取消

群内指令（@ 提及在群隐私模式下也能收到）：
  @机器人 发言 <群ID/群链接> <内容>   批量发言（内容可换行）
  @机器人 加入 <群链接…>              批量加群（可多行多个链接）
  加入指令加「静音：开」或确认卡片切换   加群成功后把群设为永久免打扰
  @机器人 退出 <群…>                  批量退群（可多行，支持群 ID / 链接）
  @机器人 重领 <群>                   重领该群最近的失败红包（补完 emoji 映射后用）
    可加「数量：3」重领最近 3 个（1~5）；默认只对当前登录的在线账号重新分发，不操作子账户账号
  @机器人 注册 <@机器人/邀请链接>     批量给账号发 /start 完成注册/开户（可多行多个）
  /speak、/join、/leave、/reclaim、/register   旧写法兼容，等价
  /id                                查看本群 ID（未授权群也对管理员开放）
  /start、/cancel                    用法说明 / 取消待确认任务

发送引擎复用 routers/speak、routers/join、routers/leave、routers/register 的任务函数，
重领复用 runner.reclaim_latest。Bot API getUpdates 长轮询。
配置（系统设置）：speak_bot_enabled / speak_bot_token /
                  speak_bot_admin_ids / speak_bot_group_ids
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
from .routers.join import JoinError, _parse_targets, create_join_job, get_join_job
from .routers.leave import (create_leave_job, get_leave_job, parse_leave_targets,
                            resolve_chat_id)
from .routers.register import (RegisterError, create_register_job,
                               get_register_job, parse_register_targets)
from .routers.speak import SpeakError, create_speak_job, get_speak_job, parse_group_target
from .runner import runner
from .settings_store import get_settings

log = logging.getLogger("speak-bot")
STATUS = {"state": "disabled", "username": "", "group_count": 0}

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


def group_ids(raw):
    """允许下达指令的群 ID：允许 -100 开头的负数，多个用逗号/空白分隔。"""
    return {int(x) for x in re.split(r"[,\s]+", raw or "")
            if re.fullmatch(r"-?[0-9]{5,20}", x) and int(x) != 0}


def _chunk_lines(lines, limit=3200):
    """把逐行结果切成不超过 limit 的消息段（单行超长也强制推进，防死循环）。"""
    body, rest = [], list(lines)
    while rest:
        chunk = []
        while rest and len("\n".join([*chunk, rest[0]])) < limit:
            chunk.append(rest.pop(0))
        if not chunk:
            chunk.append(rest.pop(0))
        body.append("\n".join(chunk))
    return body


def _link_lines(raw):
    """加群链接文本 → 有效行（去空行/注释行），用于确认卡片预览。"""
    return [l.strip() for l in (raw or "").splitlines()
            if l.strip() and not l.strip().startswith("#")]


# ── 群内单行指令解析 ──────────────────────────────────────────────
_KV_RE = re.compile(
    r"^\s*(群|目标群|目标|间隔|内容|静音|数量|范围|group|delay|text|mute|count|limit)\s*[:：]\s*(.*)$", re.I)
_KV_ALIAS = {"群": "group", "目标群": "group", "目标": "group", "group": "group",
             "间隔": "delay", "delay": "delay", "内容": "text", "text": "text",
             "静音": "mute", "mute": "mute",
             "数量": "count", "count": "count", "范围": "limit", "limit": "limit"}
_MUTE_ON = {"1", "on", "true", "yes", "y", "开", "开启", "是", "要", "静音", "免打扰"}
_MUTE_OFF = {"0", "off", "false", "no", "n", "关", "关闭", "否", "不", "不静音"}


def _split_kv(payload, allowed):
    """剥离 `键：值` 行，返回 (剩余文本, 归一化 kv)。"""
    kv, rest = {}, []
    for line in (payload or "").splitlines():
        m = _KV_RE.match(line)
        if m:
            key = _KV_ALIAS.get(m.group(1).lower())
            if key in allowed:
                kv[key] = m.group(2).strip()
                continue
        rest.append(line)
    return "\n".join(rest).strip(), kv


def parse_delay_value(raw, mode="speak"):
    """发言 0.1~10 秒 / 加群 0.5~10 秒；非法返回 None。"""
    try:
        v = float(str(raw).strip())
    except (ValueError, TypeError):
        return None
    lo = 0.5 if mode == "join" else 0.1
    return v if lo <= v <= 10.0 else None


_VERB_ALIAS = {"发言": "speak", "发送": "speak", "说话": "speak",
               "加入": "join", "加群": "join", "进群": "join", "入群": "join",
               "退出": "leave", "退群": "leave", "离开": "leave",
               "重领": "reclaim", "重新领取": "reclaim", "补领": "reclaim",
               "重抢": "reclaim",
               "注册": "register", "开户": "register", "开通": "register"}
_MENTION_RE = re.compile(r"^@([A-Za-z0-9_]{3,40})\b\s*(.*)$")


def parse_mention_directive(text, username="", bot_id=0):
    """「@机器人 发言/加入 ...」→ (mode, payload)；不是提及指令返回 (None, "")。

    payload 保留后续所有行，因此发言内容 / 多个群链接都可以换行写。
    username / bot_id 用于确认 @ 的确实是本机器人；两者都为空时放宽（测试用）。
    """
    lines = (text or "").splitlines()
    if not lines:
        return None, ""
    m = _MENTION_RE.match(lines[0].strip())
    if not m:
        return None, ""
    mention, head = m.group(1), m.group(2).strip()
    mine = ((username and mention.lower() == username.lower())
            or (bot_id and mention.isdecimal() and int(mention) == bot_id))
    if (username or bot_id) and not mine:
        return None, ""          # @ 的是别人，忽略
    parts = head.split(None, 1)
    if not parts:
        return None, ""
    mode = _VERB_ALIAS.get(parts[0])
    if not mode:
        return None, ""
    tail = parts[1].strip() if len(parts) > 1 else ""
    return mode, "\n".join([tail, *lines[1:]]).strip()


def group_help(username=""):
    """群内 /start 说明；带上真实用户名方便直接复制指令。"""
    who = "@" + username if username else "@机器人"
    return (
        "👋 群内控制指令（本群已授权）\n"
        f"· {who} 发言 <群ID/群链接> <内容>   批量发言\n"
        f"  例：{who} 发言 @group_a 大家好\n"
        f"  例：{who} 发言 -1001234567890 大家好（内容可换行）\n"
        f"· {who} 加入 <群链接>              批量加群，可多行多个链接\n"
        f"  例：{who} 加入 t.me/+邀请码 @group_b\n"
        "  加一行「静音：开」可让加入的群自动免打扰，也可在确认卡片上切换\n"
        f"· {who} 退出 <群>                  批量退群，可多行（群 ID / @用户名 / 链接）\n"
        f"  例：{who} 退出 -1001234567890 @group_b\n"
        f"· {who} 重领 <群>                  重领该群最近的红包（补完 emoji 映射后用）\n"
        "  加「数量：3」可重领最近 3 个（1~5）；默认只对当前登录的在线账号重领，不含子账户账号\n"
        f"· {who} 注册 <@机器人 / 邀请链接>   批量给账号发 /start 完成注册/开户\n"
        f"  例：{who} 注册 @snapex_game\n"
        "  例：@机器人 注册 https://t.me/snapex_game?start=邀请码（可多行多个）\n"
        "· /id 查看本群 ID（配白名单用）· /cancel 取消 · /start 看本说明\n"
        "· 兼容旧写法 /speak、/join、/leave、/reclaim、/register\n\n"
        "默认使用「我的在线账号」。发出后弹出确认卡片，可改选账号、改间隔、切换静音/数量，再点确认执行。\n"
        "只有 @ 本机器人或明确的 / 指令才会有回复；普通聊天一律静默，不打扰群。"
    )


GROUP_HELP = group_help()   # 兼容旧引用


def parse_speak_directive(payload):
    """群里 /speak 参数 → {group, text, delay, error}。目标群必填。"""
    rest, kv = _split_kv(payload, {"group", "delay", "text"})
    group = (kv.get("group") or "").strip()
    text = (kv.get("text") or "").strip()
    delay = 3.0
    if kv.get("delay"):
        v = parse_delay_value(kv["delay"], "speak")
        if v is None:
            return {"error": "间隔要是 0.1~10 之间的数字。"}
        delay = v
    if not group:
        lines = rest.splitlines()
        if lines:
            parts = lines[0].strip().split(None, 1)
            group = parts[0].strip().lstrip("|").strip()
            tail = parts[1].strip() if len(parts) > 1 else ""
            rest = "\n".join([tail, *lines[1:]]).strip()
    if not text:
        text = rest
    text = re.sub(r"^\s*\|\s*", "", text).strip()
    if not group:
        return {"error": "发言指令必须写明目标群。\n"
                         "例：@机器人 发言 @group_a 大家好\n"
                         "或：@机器人 发言 -1001234567890 大家好"}
    target = parse_group_target(group)
    if not target:
        return {"error": f"无法识别目标群「{group}」，发言指令必须写明目标群。\n"
                         "请填 @群用户名、t.me/群用户名 或 -100 开头的群数字 ID。"}
    if not text:
        return {"error": "发言内容不能为空。例：@机器人 发言 @group_a 大家好"}
    if len(text) > 4000:
        return {"error": "发言内容最长 4000 字。"}
    return {"group": target, "text": text, "delay": delay, "error": ""}


def parse_join_directive(payload):
    """群里 /join 参数 → {links, delay, mute, count, error}。

    可加一行「静音：开」（或「静音：关」）指定加入后是否设为免打扰。
    """
    rest, kv = _split_kv(payload, {"delay", "mute"})
    delay = 2.0
    if kv.get("delay"):
        v = parse_delay_value(kv["delay"], "join")
        if v is None:
            return {"error": "间隔要是 0.5~10 之间的数字。"}
        delay = v
    mute = False
    raw_mute = (kv.get("mute") or "").strip().lower()
    if raw_mute:
        if raw_mute in _MUTE_ON:
            mute = True
        elif raw_mute in _MUTE_OFF:
            mute = False
        else:
            return {"error": "静音只能写 开/关、on/off、1/0。"}
    links = rest.strip()
    targets = _parse_targets(links)
    if not targets:
        return {"error": "没有可识别的群链接。\n"
                         "例：@机器人 加入 @group_a\n"
                         "或：@机器人 加入 t.me/+邀请码 @group_b（可多行）"}
    return {"links": links, "delay": delay, "mute": mute,
            "count": len(targets), "error": ""}


def parse_leave_directive(payload):
    """群里「@机器人 退出 …」→ {links, delay, count, error}。"""
    rest, kv = _split_kv(payload, {"delay"})
    delay = 2.0
    if kv.get("delay"):
        v = parse_delay_value(kv["delay"], "join")
        if v is None:
            return {"error": "间隔要是 0.5~10 之间的数字。"}
        delay = v
    links = rest.strip()
    targets = parse_leave_targets(links)
    if not targets:
        return {"error": "没有可识别的群。\n"
                         "例：@机器人 退出 @group_a\n"
                         "或：@机器人 退出 -1001234567890（可多行多个）"}
    return {"links": links, "delay": delay, "count": len(targets), "error": ""}


def parse_reclaim_directive(payload):
    """群里「@机器人 重领 …」→ {group, count, limit, error}。"""
    rest, kv = _split_kv(payload, {"count", "limit"})
    count = 1
    if kv.get("count"):
        try:
            count = int(kv["count"])
        except (ValueError, TypeError):
            return {"error": "数量要是 1~5 的整数。"}
        if not 1 <= count <= 5:
            return {"error": "数量只能是 1~5。"}
    limit = 40
    if kv.get("limit"):
        try:
            limit = int(kv["limit"])
        except (ValueError, TypeError):
            return {"error": "范围要是 10~200 的整数。"}
        if not 10 <= limit <= 200:
            return {"error": "范围只能是 10~200 条消息。"}
    lines = [l.strip() for l in rest.splitlines() if l.strip()]
    group = lines[0] if lines else ""
    if not group:
        return {"error": "重领指令必须写明群。\n"
                         "例：@机器人 重领 @group_a\n"
                         "或：@机器人 重领 -1001234567890（可加 数量：3）"}
    # 红包消息链接 t.me/c/<id>/<msg> → 直接还原成 -100 群 ID
    m = re.search(r"t\.me/c/(\d+)", group)
    if m:
        group = "-100" + m.group(1)
    elif group.startswith("@"):
        group = group[1:]
    return {"group": group, "count": count, "limit": limit, "error": ""}


def parse_register_directive(payload):
    """群里「@机器人 注册 …」→ {links, delay, count, error}。

    每行一个目标：@机器人用户名 或 t.me/机器人?start=邀请码。
    可加「间隔：2」控制同一账号注册多个目标之间的间隔（0.5~10 秒）。
    """
    rest, kv = _split_kv(payload, {"delay"})
    delay = 2.0
    if kv.get("delay"):
        v = parse_delay_value(kv["delay"], "join")
        if v is None:
            return {"error": "间隔要是 0.5~10 之间的数字。"}
        delay = v
    links = rest.strip()
    targets = parse_register_targets(links)
    if not targets:
        return {"error": "没有可识别的机器人。\n"
                         "例：@机器人 注册 @snapex_game\n"
                         "或：@机器人 注册 https://t.me/snapex_game?start=邀请码（可多行多个）"}
    return {"links": links, "delay": delay, "count": len(targets), "error": ""}


class _Form:
    """单个会话的向导状态。mode: speak（发言）/ join（加群）/ register（注册）等。

    chat_id 是 forms 的键（私聊=用户 ID 正数，群=负数群 ID），两者不会冲突。
    is_group=True 表示群内快捷指令生成：参数已齐，交互只靠按钮。
    """
    __slots__ = ("expiry", "stage", "mode", "selected", "page",
                 "group", "text", "delay", "links", "chat_id", "is_group",
                 "mute", "count", "limit")

    def __init__(self, mode, selected, *, links="", chat_id=0, is_group=False,
                 mute=False, count=1, limit=40):
        self.expiry = time.monotonic() + _FORM_TTL
        self.mode = mode             # speak / join / leave / reclaim / register
        self.stage = "accounts"      # 私聊向导: accounts→…→confirm
                                     # 群内快捷指令直接落到 confirm
        self.selected = set(selected)
        self.page = 0
        self.group = ""              # speak: 目标群；reclaim: 要重领的群
        self.text = ""               # speak: 发言内容
        self.links = links           # join/leave: 群链接文本（可多行）
        self.delay = 3.0 if mode == "speak" else 2.0
        self.chat_id = chat_id
        self.is_group = is_group
        self.mute = bool(mute)           # join: 加入成功后设为免打扰
        self.count = int(count)          # reclaim: 重领最近几个红包
        self.limit = int(limit)          # reclaim: 扫描最近多少条消息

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


async def selectable_accounts(f):
    """勾选账号列表。重领只允许「自己登录的账号」，子账户账号不列出也不可选。"""
    rows = await list_accounts()
    if f.mode == "reclaim":
        return [a for a in rows if a["mine"]]
    return rows


class SpeakBot:
    def __init__(self, send, allowed, authorize=None, groups=None,
                 username="", bot_id=0):
        self.send = send
        self.allowed = set(allowed)
        self.groups = set(groups or ())     # 允许下达指令的群 ID（负数）
        self.username = username or ""      # 本机器人用户名，用于校验 @ 提及
        self.bot_id = bot_id or 0
        self.authorize = authorize
        self.forms: dict[int, _Form] = {}  # 键 = chat_id（私聊=用户ID，群=负数ID）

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

    async def _new_form(self, uid, mode, *, links=""):
        """私聊向导：第一步勾选账号。"""
        rows = await list_accounts()
        preselect = {a["id"] for a in rows if a["mine"] and a["connected"]}
        f = _Form(mode, preselect, links=links, chat_id=uid, is_group=False)
        self.forms[uid] = f
        await self.show_accounts(uid, f)
        return f

    async def _new_quick_form(self, chat_id, mode, *, group="", text="", links="",
                              delay=None, mute=False, count=1, limit=40):
        """群内快捷指令：参数已齐，直接落到确认卡片。"""
        rows = await list_accounts()
        preselect = {a["id"] for a in rows if a["mine"] and a["connected"]}
        f = _Form(mode, preselect, links=links, chat_id=chat_id, is_group=True,
                  mute=mute, count=count, limit=limit)
        f.group = group
        f.text = text
        f.delay = delay if delay is not None else (3.0 if mode == "speak" else 2.0)
        f.stage = "confirm"
        self.forms[chat_id] = f
        await self.group_confirm(chat_id, f)
        return f

    async def _quick(self, chat_id, mode, payload):
        """快捷指令统一入口：解析参数 → 报错或落确认卡片。

        /speak、/join、/leave、/reclaim 以及「@机器人 发言/加入/退出/重领」都走这里。
        """
        if mode == "speak":
            r = parse_speak_directive(payload)
            if r.get("error"):
                await self.say(chat_id, "❌ " + r["error"])
                return
            await self._new_quick_form(chat_id, "speak", group=r["group"],
                                       text=r["text"], delay=r["delay"])
            return
        if mode == "join":
            r = parse_join_directive(payload)
            if r.get("error"):
                await self.say(chat_id, "❌ " + r["error"])
                return
            await self._new_quick_form(chat_id, "join",
                                       links=r["links"], delay=r["delay"],
                                       mute=r.get("mute", False))
            return
        if mode == "leave":
            r = parse_leave_directive(payload)
            if r.get("error"):
                await self.say(chat_id, "❌ " + r["error"])
                return
            await self._new_quick_form(chat_id, "leave",
                                       links=r["links"], delay=r["delay"])
            return
        if mode == "reclaim":
            r = parse_reclaim_directive(payload)
            if r.get("error"):
                await self.say(chat_id, "❌ " + r["error"])
                return
            await self._new_quick_form(chat_id, "reclaim", group=r["group"],
                                       count=r["count"], limit=r["limit"])
            return
        if mode == "register":
            r = parse_register_directive(payload)
            if r.get("error"):
                await self.say(chat_id, "❌ " + r["error"])
                return
            await self._new_quick_form(chat_id, "register",
                                       links=r["links"], delay=r["delay"])
            return

    # ── 向导各阶段渲染 ──
    @staticmethod
    def _accounts_text(f):
        if f.mode == "reclaim":
            return (f"🔁 重领红包 · 勾选账号（已选 {len(f.selected)} 个）\n"
                    "🟢=在线 ⚪=离线（只有在线且已启动监听的账号会参与重领）\n"
                    "只列出默认登录的账号，子账户账号不会被控制。\n"
                    "点账号名切换勾选，完成后点「下一步」。/cancel 取消")
        if f.mode == "join":
            return (f"👥 批量加群 · 第 1/3 步：勾选账号（已选 {len(f.selected)} 个）\n"
                    "🟢=在线 ⚪=离线（离线账号将临时建连）｜名字后带「·子」=子账户账号\n"
                    "点账号名切换勾选，完成后点底部「下一步」。/cancel 取消")
        if f.mode == "leave":
            return (f"🚪 批量退群 · 勾选要退群的账号（已选 {len(f.selected)} 个）\n"
                    "🟢=在线 ⚪=离线（离线账号将临时建连）\n"
                    "点账号名切换勾选，完成后点「下一步」回到确认卡片。/cancel 取消")
        if f.mode == "register":
            return (f"📝 批量注册 · 勾选账号（已选 {len(f.selected)} 个）\n"
                    "🟢=在线 ⚪=离线（离线账号将临时建连）｜名字后带「·子」=子账户账号\n"
                    "点账号名切换勾选，完成后点「下一步」回到确认卡片。/cancel 取消")
        return (f"📣 批量发言 · 第 1/3 步：勾选账号（已选 {len(f.selected)} 个）\n"
                "🟢=在线 ⚪=离线（离线账号将临时建连）｜「我的」=管理员账号\n"
                "点账号名切换勾选，完成后点底部「下一步」。/cancel 取消")

    async def show_accounts(self, uid, f, message_id=None):
        rows = await selectable_accounts(f)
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
                "邀请链接（t.me/+xxx）不能用于发言，请先用 /join 加群。/cancel 取消")
        if message_id:
            await self.edit(uid, message_id, text)
        else:
            await self.say(uid, text)

    async def ask_links(self, uid, f, message_id=None):
        f.stage = "links"
        text = ("👥 批量加群 · 第 2/3 步：发送群链接\n"
                f"已选 {len(f.selected)} 个账号。每行一个，可一次发多个：\n"
                "· @群用户名 或 t.me/群用户名（公开群/频道）\n"
                "· t.me/+邀请码 或 +邀请码（私有群）\n"
                "加入成功的群会自动进入监控列表。/cancel 取消")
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
        extra = "" if f.is_group else "，或直接输入数字"
        if f.mode == "join":
            buttons = [[{"text": "0.5秒", "callback_data": "sp:d:0.5"},
                        {"text": "1秒", "callback_data": "sp:d:1"},
                        {"text": "2秒", "callback_data": "sp:d:2"},
                        {"text": "5秒", "callback_data": "sp:d:5"},
                        {"text": "10秒", "callback_data": "sp:d:10"}]]
            await self.say(uid, "👥 设置入群间隔（0.5~10 秒）\n"
                                f"同一账号加多个群之间的间隔。点按钮快速选择{extra}。\n"
                                "间隔越大越不容易触发限流。/cancel 取消", buttons)
            return
        buttons = [[{"text": "0.5秒", "callback_data": "sp:d:0.5"},
                    {"text": "1秒", "callback_data": "sp:d:1"},
                    {"text": "3秒", "callback_data": "sp:d:3"},
                    {"text": "5秒", "callback_data": "sp:d:5"},
                    {"text": "10秒", "callback_data": "sp:d:10"}]]
        example = "" if f.is_group else "（如 2.5）"
        await self.say(uid, "📣 设置发送间隔（0.1~10 秒）\n"
                            f"点按钮快速选择{extra}{example}。\n"
                            "实际按 0.6~1.4 倍随机抖动，间隔越大越安全。/cancel 取消", buttons)

    @staticmethod
    def _parse_delay(text, mode):
        try:
            v = float(text)
        except (ValueError, TypeError):
            return None
        lo, hi = (0.5, 10.0) if mode == "join" else (0.1, 10.0)
        return v if lo <= v <= hi else None

    async def confirm(self, uid, f, message_id=None):
        f.stage = "confirm"
        cancel = {"text": "❌ 取消", "callback_data": "sp:x"}
        if f.mode == "join":
            lines = _link_lines(f.links)
            preview = "\n".join(lines[:8])
            if len(lines) > 8:
                preview += f"\n…共 {len(lines)} 个目标"
            buttons = [
                [{"text": "🚀 确认加群", "callback_data": "sp:go"}, cancel],
                [{"text": f"🔇 加入后静音：{'开' if f.mute else '关'}",
                  "callback_data": "sp:gm"}],
            ]
            text = (f"👥 确认批量加群\n账号数：{len(f.selected)}\n"
                    f"目标（{len(lines)} 个）：\n{preview}\n"
                    f"入群间隔：{f.delay} 秒\n"
                    f"加入后静音：{'开' if f.mute else '关'}\n\n"
                    "确认后逐个账号依次加入。")
            if message_id:
                await self.edit(uid, message_id, text, buttons)
            else:
                await self.say(uid, text, buttons)
            return
        preview = f.text if len(f.text) <= 300 else f.text[:300] + "…"
        buttons = [[{"text": "🚀 确认发送", "callback_data": "sp:go"}, cancel]]
        await self.say(uid, f"📣 确认批量发言\n账号数：{len(f.selected)}\n目标群：{disp_group(f.group)}\n发送间隔：{f.delay} 秒\n"
                           f"内容预览：\n{preview}\n\n确认后按随机间隔逐号发送。", buttons)

    async def group_confirm(self, uid, f, message_id=None):
        """群内快捷指令的确认卡片：参数已齐，靠按钮改选账号 / 改间隔 / 执行。"""
        f.stage = "confirm"
        go = {"text": "🚀 确认执行", "callback_data": "sp:go"}
        cancel = {"text": "❌ 取消", "callback_data": "sp:x"}

        if f.mode == "reclaim":
            # 重领只对所选账号（默认自己登录的在线号）分发，可改选、可切数量
            buttons = [
                [go, cancel],
                [{"text": "👥 改选账号", "callback_data": "sp:ga"},
                 {"text": f"🔢 重领数量 {f.count}（点击切换 1→5）",
                  "callback_data": "sp:rc"}],
            ]
            text = (f"🔁 群指令 · 重领红包（待确认）\n"
                    f"目标群：{disp_group(f.group)}\n"
                    f"账号：{len(f.selected)} 个（默认我的在线号，仅自己登录的账号）\n"
                    f"重领数量：最近 {f.count} 个红包\n"
                    f"扫描范围：最近 {f.limit} 条消息\n\n"
                    "会清掉去重记录，只对所选的自己账号重新识别并领取，"
                    "不会操作子账户账号；算式 / 答案 / 逐账号结果稍后回报。")
        else:
            buttons = [
                [go, cancel],
                [{"text": "👥 改选账号", "callback_data": "sp:ga"},
                 {"text": f"⏱ 间隔 {f.delay}s", "callback_data": "sp:gd"}],
            ]
            if f.mode == "join":
                buttons.append([{"text": f"🔇 加入后静音：{'开' if f.mute else '关'}",
                                 "callback_data": "sp:gm"}])
                lines = _link_lines(f.links)
                preview = "\n".join(lines[:8])
                if len(lines) > 8:
                    preview += f"\n…共 {len(lines)} 个目标"
                text = (f"👥 群指令 · 批量加群（待确认）\n"
                        f"账号：{len(f.selected)} 个（默认我的在线号）\n"
                        f"目标（{len(lines)} 个）：\n{preview}\n"
                        f"入群间隔：{f.delay} 秒\n"
                        f"加入后静音：{'开' if f.mute else '关'}\n\n"
                        "点「确认执行」提交，或先改选账号 / 改间隔 / 切换静音。")
            elif f.mode == "leave":
                lines = _link_lines(f.links)
                preview = "\n".join(lines[:8])
                if len(lines) > 8:
                    preview += f"\n…共 {len(lines)} 个目标"
                text = (f"🚪 群指令 · 批量退群（待确认）\n"
                        f"账号：{len(f.selected)} 个（默认我的在线号）\n"
                        f"目标（{len(lines)} 个）：\n{preview}\n"
                        f"退群间隔：{f.delay} 秒\n\n"
                        "点「确认执行」提交，或先改选账号 / 改间隔。"
                        "退群成功后会把该账号从监控列表的来源里移除。")
            elif f.mode == "register":
                lines = _link_lines(f.links)
                preview = "\n".join(lines[:8])
                if len(lines) > 8:
                    preview += f"\n…共 {len(lines)} 个目标"
                text = (f"📝 群指令 · 批量注册（待确认）\n"
                        f"账号：{len(f.selected)} 个（默认我的在线号）\n"
                        f"目标机器人（{len(lines)} 个）：\n{preview}\n"
                        f"注册间隔：{f.delay} 秒\n\n"
                        "会给每个账号对这些机器人发送 /start（邀请码跟随链接），"
                        "并回报机器人首条回执。\n"
                        "点「确认执行」提交，或先改选账号 / 改间隔。")
            else:
                preview = f.text if len(f.text) <= 300 else f.text[:300] + "…"
                text = (f"📣 群指令 · 批量发言（待确认）\n"
                        f"账号：{len(f.selected)} 个（默认我的在线号）\n"
                        f"目标群：{disp_group(f.group)}\n"
                        f"发送间隔：{f.delay} 秒\n"
                        f"内容预览：\n{preview}\n\n"
                        "点「确认执行」提交，或先改选账号 / 改间隔。")
        if message_id:
            await self.edit(uid, message_id, text, buttons)
        else:
            await self.say(uid, text, buttons)

    # ── 执行与回报 ──
    async def execute(self, uid, f):
        if f.mode == "join":
            await self.execute_join(uid, f)
        elif f.mode == "leave":
            await self.execute_leave(uid, f)
        elif f.mode == "reclaim":
            await self.execute_reclaim(uid, f)
        elif f.mode == "register":
            await self.execute_register(uid, f)
        else:
            await self.execute_speak(uid, f)

    async def execute_speak(self, uid, f):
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

    async def execute_join(self, uid, f):
        self.forms.pop(uid, None)
        try:
            job = await create_join_job(
                user_id=0, is_admin=True,
                account_ids=sorted(f.selected), text=f.links, delay=f.delay,
                mute=bool(getattr(f, "mute", False)))
        except JoinError as e:
            await self.say(uid, f"❌ 提交失败：{e}")
            return
        except Exception:
            log.warning("批量加群任务创建失败")
            await self.say(uid, "❌ 提交失败，请稍后重试。")
            return
        extra = "，加入后自动静音" if getattr(f, "mute", False) else ""
        await self.say(uid, f"✅ 加群任务已提交：{len(f.selected)} 个账号 × {len(job['targets'])} 个目标\n"
                           f"共 {job['total']} 项{extra}，结果稍后回报。")
        asyncio.create_task(self._report_join(uid, job["id"]))

    async def execute_leave(self, uid, f):
        self.forms.pop(uid, None)
        try:
            job = await create_leave_job(
                user_id=0, is_admin=True,
                account_ids=sorted(f.selected), text=f.links, delay=f.delay)
        except JoinError as e:
            await self.say(uid, f"❌ 提交失败：{e}")
            return
        except Exception:
            log.warning("批量退群任务创建失败")
            await self.say(uid, "❌ 提交失败，请稍后重试。")
            return
        await self.say(uid, f"✅ 退群任务已提交：{len(f.selected)} 个账号 × {len(job['targets'])} 个目标\n"
                           f"共 {job['total']} 项，结果稍后回报。")
        asyncio.create_task(self._report_leave(uid, job["id"]))

    async def execute_register(self, uid, f):
        self.forms.pop(uid, None)
        try:
            job = await create_register_job(
                user_id=0, is_admin=True,
                account_ids=sorted(f.selected), text=f.links, delay=f.delay)
        except RegisterError as e:
            await self.say(uid, f"❌ 提交失败：{e}")
            return
        except Exception:
            log.warning("批量注册任务创建失败")
            await self.say(uid, "❌ 提交失败，请稍后重试。")
            return
        await self.say(uid, f"✅ 注册任务已提交：{len(f.selected)} 个账号 × {len(job['targets'])} 个目标\n"
                           f"共 {job['total']} 项，结果稍后回报。")
        asyncio.create_task(self._report_register(uid, job["id"]))

    async def _report_register(self, uid, job_id):
        try:
            while True:
                await asyncio.sleep(2)
                job = get_register_job(job_id, user_id=0, is_admin=True)
                if not job or job["state"] == "done":
                    break
            if not job:
                await self.say(uid, "⚠️ 任务状态已过期，请在控制台查看结果。")
                return
            items = [(a, it) for a in job["accounts"] for it in a.get("items", [])]
            def count(s):
                return sum(1 for _, it in items if it["status"] == s)
            head = (f"📝 批量注册完成 · {len(job['targets'])} 个目标\n"
                    f"✅ 已发送 {count('sent')}　⚠️ 机器人无效 {count('invalid')}　"
                    f"❌ 失败 {count('failed')}")
            mark = {"sent": "✅", "invalid": "⚠️"}
            lines = []
            for a, it in items:
                m = mark.get(it["status"], "❌")
                line = f"{m} {a['account_name']} · @{it['bot']}"
                if it.get("start"):
                    line += f" ({it['start'][:24]})"
                if it.get("reply"):
                    line += f" — 回执：{it['reply'][:60]}"
                if it.get("error"):
                    line += f" — {it['error']}"
                lines.append(line)
            for a in job["accounts"]:
                if a.get("status") == "error":
                    lines.append(f"❌ {a['account_name']} — {a.get('error', '')}")
            if not lines:
                lines.append("（无结果）")
            await self._send_report(uid, head, lines)
        except Exception:
            log.warning("批量注册结果回报失败")

    async def _report_leave(self, uid, job_id):
        try:
            while True:
                await asyncio.sleep(2)
                job = get_leave_job(job_id, user_id=0, is_admin=True)
                if not job or job["state"] == "done":
                    break
            if not job:
                await self.say(uid, "⚠️ 任务状态已过期，请在控制台查看结果。")
                return
            items = [(a, it) for a in job["accounts"] for it in a.get("items", [])]
            def count(s):
                return sum(1 for _, it in items if it["status"] == s)
            head = (f"🚪 批量退群完成 · {len(job['targets'])} 个目标\n"
                    f"✅ 已退出 {count('left')}　↪ 不在群 {count('not_member')}　"
                    f"⚠️ 链接无效 {count('invalid')}　❌ 失败 {count('failed')}")
            mark = {"left": "✅", "not_member": "↪", "invalid": "⚠️"}
            lines = []
            for a, it in items:
                m = mark.get(it["status"], "❌")
                title = it.get("title") or it.get("raw") or ""
                line = f"{m} {a['account_name']} · {title}"
                if it.get("error"):
                    line += f" — {it['error']}"
                lines.append(line)
            for a in job["accounts"]:
                if a.get("status") == "error":
                    lines.append(f"❌ {a['account_name']} — {a.get('error', '')}")
            if not lines:
                lines.append("（无结果）")
            await self._send_report(uid, head, lines)
        except Exception:
            log.warning("批量退群结果回报失败")

    async def execute_reclaim(self, uid, f):
        self.forms.pop(uid, None)
        group, count, limit = f.group, f.count, f.limit
        # 二次校验：重领只允许「默认登录的账号」，即使误勾子账户账号也会被过滤掉
        rows = await list_accounts()
        mine = {a["id"] for a in rows if a["mine"]}
        ids = sorted(i for i in f.selected if i in mine)
        if not ids:
            await self.say(uid, "❌ 没有可重领的账号：重领只对默认登录的账号生效，"
                                "请先点「改选账号」勾选自己在线的账号。")
            return
        online = {a["id"] for a in rows if a["connected"]}
        active = [i for i in ids if i in online]
        if not active:
            await self.say(uid, "❌ 所选账号均未在线，请先在控制台启动账号监听再重领。")
            return
        await self.say(uid, f"🔁 正在重领 {disp_group(group)} 最近 {count} 个红包…\n"
                           f"参与账号：{len(active)} 个自己登录的在线账号（不含子账户账号），"
                           "结果稍后回报。")
        # 扫描历史 + 并发领取可能超过 handle 的 40s 超时，独立任务执行
        asyncio.create_task(self._run_reclaim(uid, group, count, limit, active))

    async def _run_reclaim(self, uid, group, count, limit, account_ids=None):
        try:
            chat_id = await asyncio.wait_for(resolve_chat_id(group), 25)
            packets = await asyncio.wait_for(
                runner.reclaim_latest(chat_id, limit=limit, max_packets=count,
                                      account_ids=account_ids), 180)
        except asyncio.TimeoutError:
            await self.say(uid, "❌ 重领超时，请用「数量：1」再试一次。")
            return
        except Exception as e:
            await self.say(uid, f"❌ 重领失败：{e}")
            return
        if not packets:
            await self.say(uid, f"⚠️ 在 {disp_group(group)} 最近 {limit} 条消息里"
                                "没有找到可重领的红包（可能已过期或被删除）。")
            return
        lines = []
        for p in packets:
            lines.append(f"— #{p.get('msg_id')} · {p.get('wallet') or p.get('kind')} —")
            if p.get("expr"):
                lines.append(f"  算式：{p['expr']} → {p.get('answer') or '?'}")
            if p.get("options"):
                lines.append(f"  选项：{' / '.join(str(x) for x in p['options'])}")
            if p.get("conditions"):
                lines.append(f"  条件：{'、'.join(str(x) for x in p['conditions'])}")
            if p.get("note"):
                lines.append(f"  ⚠️ {p['note']}")
            for a in p.get("accounts", []):
                mark = "✅" if a.get("ok") else "❌"
                extra = a.get("amount") or a.get("error_reason") or ""
                lines.append(f"  {mark} {a.get('account')} {extra}")
        head = (f"🔁 重领完成 · {packets[0].get('chat') or disp_group(group)}"
                f" · {len(packets)} 个红包")
        await self._send_report(uid, head, lines)

    async def _send_report(self, uid, head, lines):
        body = _chunk_lines(lines)
        for i, part in enumerate(body[:4]):
            await self.say(uid, (head + "\n\n" + part) if i == 0 else part)
        if len(body) > 4:
            await self.say(uid, f"…其余 {sum(len(p.splitlines()) for p in body[4:])} 条结果略，"
                                "可在网页控制台查看完整结果。")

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
            await self._send_report(uid, head, lines)
        except Exception:
            log.warning("批量发言结果回报失败")

    async def _report_join(self, uid, job_id):
        try:
            while True:
                await asyncio.sleep(2)
                job = get_join_job(job_id, user_id=0, is_admin=True)
                if not job or job["state"] == "done":
                    break
            if not job:
                await self.say(uid, "⚠️ 任务状态已过期，请在控制台查看结果。")
                return
            items = [(a, it) for a in job["accounts"] for it in a.get("items", [])]
            def count(s):
                return sum(1 for _, it in items if it["status"] == s)
            head = (f"👥 批量加群完成 · {len(job['targets'])} 个目标\n"
                    f"✅ 新加入 {count('joined')}　↪ 已在群 {count('already')}　"
                    f"⚠️ 链接无效 {count('invalid')}　❌ 失败 {count('failed')}")
            if job.get("mute"):
                muted_ok = sum(1 for _, it in items if it.get("muted") == "ok")
                muted_bad = sum(1 for _, it in items
                                if it.get("muted") in ("failed", "skipped"))
                head += f"\n🔇 静音成功 {muted_ok}　⚠️ 静音未成功 {muted_bad}"
            mark = {"joined": "✅", "already": "↪", "invalid": "⚠️"}
            lines = []
            for a, it in items:
                m = mark.get(it["status"], "❌")
                title = it.get("title") or it.get("raw") or ""
                line = f"{m} {a['account_name']} · {title}"
                if it.get("error"):
                    line += f" — {it['error']}"
                if it.get("muted") == "failed":
                    line += " — 静音失败"
                elif it.get("muted") == "skipped":
                    line += " — 静音跳过"
                elif it.get("muted") == "ok":
                    line += " 🔇"
                lines.append(line)
            for a in job["accounts"]:
                if a.get("status") == "error":
                    lines.append(f"❌ {a['account_name']} — {a.get('error', '')}")
            if not lines:
                lines.append("（无结果）")
            await self._send_report(uid, head, lines)
        except Exception:
            log.warning("批量加群结果回报失败")

    # ── 更新处理 ──
    async def handle(self, update):
        cb = update.get("callback_query")
        msg = cb.get("message", {}) if cb else update.get("message", {})
        sender = (cb or msg).get("from", {}).get("id")
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        chat_type = chat.get("type")
        text = "" if cb else (msg.get("text") or "").strip()
        parts = text.split(maxsplit=1)
        command = parts[0].split("@")[0] if parts else ""
        payload = parts[1].strip() if len(parts) > 1 else ""

        # 群里明确 @ 了别人（或 /指令@别的机器人）→ 静默，避免误回复。
        # 本机器人身份已知时只放行 @本机器人；身份未知时交给下方解析放宽（测试用）。
        if parts and chat_type in ("group", "supergroup") and "@" in parts[0]:
            tail = parts[0].split("@", 1)[1]
            mine = (tail.lower() == (self.username or "").lower()
                    or (self.bot_id and tail.isdecimal() and int(tail) == self.bot_id))
            if (self.username or self.bot_id) and not mine:
                return

        # /id 对管理员在任何群都开放：先拿到群 ID，才能把它填进白名单
        if (not cb and command == "/id" and sender in self.allowed
                and chat_type in ("group", "supergroup") and chat_id is not None):
            await self.say(chat_id, f"🆔 本群 ID：{chat_id}\n"
                                    "把它填到控制台「允许下达指令的群 ID」并保存，群内指令才会生效。")
            return

        # 权限双白名单：管理员 +（私聊本人 / 已授权的群），其余一律静默忽略
        if sender not in self.allowed or chat_id is None:
            return
        is_group = chat_type in ("group", "supergroup")
        if is_group:
            if chat_id not in self.groups:
                return
        elif chat_type == "private":
            if chat_id != sender:
                return
        else:
            return
        try:
            if self.authorize and not await asyncio.wait_for(self.authorize(sender), 5):
                return
            async with asyncio.timeout(40):
                if cb:
                    await asyncio.wait_for(
                        self.send("answerCallbackQuery", callback_query_id=cb["id"]), 10)
                    await self._callback(chat_id, cb.get("data", ""), msg.get("message_id"))
                    return
                # 新格式：@机器人 发言 / 加入 —— 群内 @ 提及在隐私模式下也能收到
                mention_mode, mention_payload = parse_mention_directive(
                    text, self.username, self.bot_id)
                if mention_mode:
                    await self._quick(chat_id, mention_mode, mention_payload)
                    return
                if command == "/id":
                    await self.say(chat_id, f"🆔 当前会话 ID：{chat_id}")
                    return
                if command == "/start":
                    if is_group:
                        await self.say(chat_id, group_help(self.username))
                    else:
                        await self.say(chat_id, "👋 控制台机器人\n选择要执行的操作：", [[
                            {"text": "📣 批量发言", "callback_data": "sp:menu:speak"},
                            {"text": "👥 批量加群", "callback_data": "sp:menu:join"},
                        ]])
                    return
                if command == "/cancel":
                    self.forms.pop(chat_id, None)
                    await self.say(chat_id, "已取消。")
                    return
                if command == "/speak":
                    if is_group:
                        await self._quick(chat_id, "speak", payload)
                    else:
                        await self._new_form(chat_id, "speak")
                    return
                if command == "/join":
                    if is_group:
                        await self._quick(chat_id, "join", payload)
                    else:
                        await self._new_form(chat_id, "join", links=payload)
                    return
                if command in ("/leave", "/reclaim", "/register"):
                    # 退群 / 重领 / 注册是一次性指令（群内与私聊都用确认卡片）
                    mode = {"/leave": "leave", "/reclaim": "reclaim",
                            "/register": "register"}[command]
                    await self._quick(chat_id, mode, payload)
                    return
                f = self._form(chat_id)
                # 群内收不到普通文本（隐私模式），只认 @ 提及 / / 指令和卡片按钮
                if f and text and not text.startswith("/") and not is_group:
                    f.touch()
                    if f.mode == "join":
                        if f.stage == "links":
                            f.links = text
                            await self.ask_delay(chat_id, f)
                        elif f.stage == "delay":
                            v = self._parse_delay(text, "join")
                            if v is None:
                                await self.say(chat_id, "间隔要是 0.5~10 之间的数字，请重新输入。")
                                return
                            f.delay = v
                            await self.confirm(chat_id, f)
                        else:
                            await self.show_accounts(chat_id, f)
                    elif f.stage == "group":
                        f.group = text
                        await self.ask_text(chat_id, f)
                    elif f.stage == "text":
                        f.text = text
                        await self.ask_delay(chat_id, f)
                    elif f.stage == "delay":
                        v = self._parse_delay(text, "speak")
                        if v is None:
                            await self.say(chat_id, "间隔要是 0.1~10 之间的数字，请重新输入。")
                            return
                        f.delay = v
                        await self.confirm(chat_id, f)
                    else:
                        await self.show_accounts(chat_id, f)
                elif is_group:
                    # 普通聊天 / @错人 / 无有效动词：一律静默，绝不在群里回消息
                    return
                else:
                    await self.say(chat_id, "发送 /speak 批量发言、/join 批量加群、"
                                            "/leave 批量退群、/reclaim 重领红包、"
                                            "/register 批量注册，"
                                            "/start 查看菜单，/cancel 取消。\n"
                                            "也可直接发「@机器人 退出 <群>」、"
                                            "「@机器人 重领 <群>」或"
                                            "「@机器人 注册 @某机器人」。")
        except Exception:
            log.exception("批量发言指令处理失败")
            # 群里即使内部异常也不弹消息；私聊才提示，便于排查
            if not is_group:
                await self.say(chat_id, "处理失败，请发送 /start 重新开始。")

    async def _callback(self, uid, data, message_id):
        # 功能菜单不依赖已有向导状态
        if data in ("sp:menu:speak", "sp:menu:join"):
            if uid in self.groups:      # 群里不开放私聊向导，避免生成参数残缺的表单
                await self.say(uid, "群内请用 /speak 或 /join 直接下指令，发送 /start 查看用法。")
                return
            await self._new_form(uid, "join" if data.endswith("join") else "speak")
            return
        f = self._form(uid)
        if not f:
            if message_id:
                await self.edit(uid, message_id, "向导已过期，请发送 /start 重新开始。")
            return
        f.touch()
        if data == "sp:noop":
            return
        if data == "sp:x":
            self.forms.pop(uid, None)
            await self.edit(uid, message_id, "已取消。")
            return
        # 群内快捷指令：改选账号 / 改间隔，选完回到确认卡片
        if data == "sp:ga" and f.is_group and f.stage in ("confirm", "delay"):
            f.stage = "accounts"
            await self.show_accounts(uid, f, message_id)
            return
        if data == "sp:gd" and f.is_group and f.stage == "confirm":
            f.stage = "delay"
            lo, opts = ((0.5, ["0.5", "1", "2", "5", "10"])
                        if f.mode in ("join", "leave", "register")
                        else (0.1, ["0.5", "1", "3", "5", "10"]))
            kb = [[{"text": f"{x}秒", "callback_data": f"sp:d:{x}"} for x in opts]]
            await self.edit(uid, message_id,
                            f"⏱ 设置间隔（{lo}~10 秒）\n点按钮选择后回到确认卡片。/cancel 取消", kb)
            return
        if data == "sp:rc" and f.mode == "reclaim" and f.stage == "confirm":
            f.count = f.count % 5 + 1
            await self.group_confirm(uid, f, message_id)
            return
        if data == "sp:gm" and f.mode == "join" and f.stage == "confirm":
            # 切换「加入后静音」，原地刷新卡片，不新增消息
            f.mute = not f.mute
            if f.is_group:
                await self.group_confirm(uid, f, message_id)
            else:
                await self.confirm(uid, f, message_id)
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
            rows = await selectable_accounts(f)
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
            if f.is_group:
                await self.group_confirm(uid, f, message_id)
                return
            if f.mode == "join":
                if f.links.strip():
                    await self.ask_delay(uid, f)  # /join <链接> 带参 → 跳过链接输入
                else:
                    await self.ask_links(uid, f, message_id)
            else:
                await self.ask_group(uid, f, message_id)
            return
        if data.startswith("sp:d:") and f.stage == "delay":
            f.delay = float(data[5:])
            if f.is_group:
                await self.group_confirm(uid, f, message_id)
            else:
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
            groups = group_ids(d.get("speak_bot_group_ids", ""))
            STATUS["group_count"] = len(groups)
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
                signature = (token, tuple(sorted(allowed)), tuple(sorted(groups)))
                if signature != current:
                    me = await asyncio.wait_for(call("getMe"), 15)
                    bot_username = me["result"].get("username", "")
                    bot_numeric_id = me["result"].get("id", 0)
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

                    controller = SpeakBot(call, allowed, authorize=authorize, groups=groups,
                                          username=bot_username, bot_id=bot_numeric_id)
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
