"""批量注册：让选中的账号给目标机器人发送 /start（可带邀请码）。

控制 bot 指令「@机器人 注册 @xxx机器人 / t.me/xxx机器人?start=邀请码」使用。
与批量加群/退群共用：账号权限（子账户只能操作自己的号）、在线 client 复用、
离线账号临时建连、任务结构（accounts / items / targets / done / total / state）。

刻意不暴露 HTTP 接口：批量给陌生 bot 发 /start 有 spam 风控，只允许管理员
通过控制 bot 的确认卡片触发。

每个目标发一条 /start（有 start 参数则 /start <param>），并短暂等待 bot 的
首条回执用于回报（忽略「正在抢 / 验证通过」这类进行中提示）。
"""
import asyncio
import logging
import re
import time
import uuid
from urllib.parse import parse_qs

from sqlalchemy import select
from telethon import events
from telethon.errors import FloodWaitError

from ..db import SessionLocal
from ..models import Account
from ..runner import runner
from .join import _temp_client

log = logging.getLogger("backend.register")

_MAX_TARGETS = 50       # 批量给陌生 bot 发 /start，上限比加群更保守
_REGISTER_JOBS: dict[str, dict] = {}
_JOB_TTL = 3600
_REPLY_TIMEOUT = 6.0

_TME_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,40})(?:\?([^\s]+))?",
    re.IGNORECASE)
_MENTION_RE = re.compile(r"^@([A-Za-z0-9_]{3,40})$")
_PROGRESS_KW = ("验证通过", "驗證通過", "正在抢", "正在搶", "正在处理",
                "处理中", "请稍候", "稍等", "正在验证")


class RegisterError(Exception):
    """可读的业务错误（bot 层直接展示）。"""


def parse_register_targets(text: str) -> list[tuple[str, str, str]]:
    """多行文本 → [(原始展示, bot_username, start_param)]。

    支持 @机器人用户名、t.me/机器人?start=邀请码、纯 t.me/机器人。
    去重按 (bot, start)；忽略空行与 # 注释行。
    """
    out: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        bot = start = None
        m = _MENTION_RE.match(raw)
        if m:
            bot = m.group(1)
        else:
            m = _TME_RE.search(raw)
            if m:
                bot = m.group(1)
                q = parse_qs(m.group(2) or "")
                start = (q.get("start") or [None])[0]
        if not bot:
            continue
        start = start or ""
        key = (bot.lower(), start)
        if key in seen:
            continue
        seen.add(key)
        out.append((raw, bot, start))
    return out


async def _register_one(client, raw: str, bot: str, start: str) -> dict:
    """给单个 bot 发 /start，并短暂等待首条回执（忽略进行中提示）。"""
    item = {"raw": raw, "bot": bot, "start": start,
            "status": "", "reply": "", "error": "", "command": ""}
    try:
        full = await client.get_entity(bot)
        entity = await client.get_input_entity(full)
        bot_id = full.id
    except Exception as e:
        item.update(status="invalid", error=f"找不到机器人：{e}")
        return item

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    async def _on_reply(ev):
        t = (ev.message.text or "").strip()
        if not t or fut.done():
            return
        if any(k in t for k in _PROGRESS_KW):
            return
        fut.set_result(t)

    cmd = f"/start {start}" if start else "/start"
    item["command"] = cmd
    client.add_event_handler(_on_reply, events.NewMessage(from_users=bot_id))
    try:
        await client.send_message(entity, cmd)
        try:
            item["reply"] = (await asyncio.wait_for(fut, _REPLY_TIMEOUT))[:160]
        except asyncio.TimeoutError:
            pass
        item["status"] = "sent"
    except FloodWaitError as e:
        item.update(status="failed", error=f"触发限流，需等待 {e.seconds}s")
    except Exception as e:
        item.update(status="failed", error=str(e))
    finally:
        client.remove_event_handler(_on_reply)
    return item


async def _run_register_account(acc: Account, targets, delay: float, job: dict,
                                lock: asyncio.Lock):
    entry = {"account_id": acc.id, "account_name": acc.name or acc.phone,
             "status": "running", "items": []}
    job["accounts"].append(entry)

    g = runner.grabber(acc.id)
    client = None
    own = False
    try:
        if g is not None and getattr(g, "client", None) and g.client.is_connected():
            client = g.client
        else:
            client = await _temp_client(acc)
            own = client is not None
            if client is None:
                raise RuntimeError("账号没有 session，无法注册")
        for i, (raw, bot, start) in enumerate(targets):
            entry["items"].append(await _register_one(client, raw, bot, start))
            async with lock:
                job["done"] += 1
            if i < len(targets) - 1:
                await asyncio.sleep(delay)
    except Exception as e:
        entry["status"] = "error"
        entry["error"] = str(e)
        async with lock:
            job["done"] += max(0, len(targets) - len(entry["items"]))
    finally:
        entry["status"] = "done" if entry["status"] == "running" else entry["status"]
        if own and client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
    return entry


async def _run_register_job(accs, targets, delay, job):
    sem = asyncio.Semaphore(3)
    lock = asyncio.Lock()

    async def _one(acc, idx):
        await asyncio.sleep(idx * 0.3)
        async with sem:
            return await _run_register_account(acc, targets, delay, job, lock)

    results = await asyncio.gather(
        *(_one(a, i) for i, a in enumerate(accs)), return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            log.warning(f"批量注册异常: {r}")
    job["state"] = "done"
    sent = sum(1 for a in job["accounts"] for it in a["items"]
               if it["status"] == "sent")
    log.info(f"📝 批量注册完成：{len(accs)} 账号 × {len(targets)} 目标，已发送 {sent} 次")


def _prune_jobs():
    now = time.time()
    for jid, j in list(_REGISTER_JOBS.items()):
        if now - j.get("created_at", now) > _JOB_TTL:
            _REGISTER_JOBS.pop(jid, None)


async def create_register_job(*, user_id: int, is_admin: bool,
                              account_ids: list[int], text: str,
                              delay: float = 2.0) -> dict:
    """校验并创建注册任务（控制 bot 调用）。参数非法抛 RegisterError。"""
    targets = parse_register_targets(text or "")
    if not targets:
        raise RegisterError("没有可识别的机器人。\n"
                            "例：@机器人 注册 @snapex_game\n"
                            "或：@机器人 注册 https://t.me/snapex_game?start=邀请码")
    if len(targets) > _MAX_TARGETS:
        raise RegisterError(f"单次最多 {_MAX_TARGETS} 个目标")
    ids = [int(i) for i in dict.fromkeys(account_ids or [])]
    if not ids:
        raise RegisterError("请选择至少一个账号")

    async with SessionLocal() as s:
        q = select(Account).where(Account.id.in_(ids))
        if not is_admin:
            q = q.where(Account.owner_id == user_id)
        accs = (await s.execute(q)).scalars().all()
    if not accs:
        raise RegisterError("没有可操作的账号（子账户只能操作自己添加的账号）")

    delay = max(0.5, min(float(delay or 2.0), 10.0))
    _prune_jobs()
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id, "state": "running", "created_at": time.time(),
        "owner_id": user_id, "is_admin": bool(is_admin), "delay": delay,
        "total": len(accs) * len(targets), "done": 0, "accounts": [],
        "targets": [raw for raw, _, _ in targets],
    }
    _REGISTER_JOBS[job_id] = job
    asyncio.create_task(_run_register_job(accs, targets, delay, job))
    return job


def get_register_job(job_id: str, *, user_id: int, is_admin: bool) -> dict | None:
    job = _REGISTER_JOBS.get(job_id)
    if not job:
        return None
    if not is_admin and job.get("owner_id") != user_id:
        return None
    return job
