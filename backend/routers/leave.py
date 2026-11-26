"""批量退群：把一批群/频道交给多个账号退出。

与批量加群共用目标解析思路、临时建连、权限规则和任务结构
（accounts / items / targets / done / total / state），控制 bot 与控制台共用
create_leave_job / get_leave_job。

支持输入：@用户名、t.me/用户名、-100 数字群 ID、t.me/c/<id>/<msg> 消息链接、
t.me/+邀请码。退群成功后把该账号从 monitored_groups.source_accounts 里移除。

另提供 resolve_chat_id：把群链接/用户名解析成数字 chat_id，供「重领」指令使用。
"""
import asyncio
import logging
import re
import time
import uuid

from sqlalchemy import select
from telethon import functions, types
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatIdInvalidError,
    FloodWaitError,
    UserNotParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.utils import get_peer_id

from ..db import SessionLocal
from ..models import Account, MonitoredGroup
from ..runner import runner
from .join import JoinError, _MAX_TARGETS, _temp_client

log = logging.getLogger("backend.leave")

_LEAVE_JOBS: dict[str, dict] = {}
_JOB_TTL = 3600


def parse_leave_targets(text: str) -> list[tuple[str, str, str]]:
    """多行文本 → [(原始展示, 类型, 值)]；类型 username / id / invite。"""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        kind, val = "username", raw
        if re.fullmatch(r"-?\d{5,20}", raw):
            kind, val = "id", raw
        elif raw.startswith("@"):
            val = raw[1:]
        elif "t.me/" in raw:
            path = raw.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
            if path.startswith("+"):
                kind, val = "invite", path[1:]
            elif path.startswith("joinchat/"):
                kind, val = "invite", path[len("joinchat/"):]
            elif path.startswith("c/"):
                m = re.match(r"c/(\d+)", path)
                if not m:
                    continue
                kind, val = "id", "-100" + m.group(1)
            else:
                val = path
        elif raw.startswith("+"):
            kind, val = "invite", raw[1:]
        if not val:
            continue
        key = f"{kind}:{val}"
        if key in seen:
            continue
        seen.add(key)
        out.append((raw, kind, val))
    return out


async def _entity_for(client, kind, val):
    """目标 → (实体, input_peer, chat_id)；邀请链接先查会话。"""
    if kind == "invite":
        chk = await client(functions.messages.CheckChatInviteRequest(val))
        chat = getattr(chk, "chat", None)
        if chat is None:
            raise ValueError("账号不在该群，邀请链接无法关联到会话")
        entity = chat
    else:
        entity = await client.get_entity(int(val) if kind == "id" else val)
    return entity, await client.get_input_entity(entity), get_peer_id(entity)


async def _leave_one(client, raw: str, kind: str, val: str) -> dict:
    """退出单个目标，返回 {raw, status, title, error, chat_id}。"""
    item = {"raw": raw, "status": "", "title": None, "error": "", "chat_id": None}
    try:
        entity, peer, cid = await _entity_for(client, kind, val)
        item["chat_id"] = cid
        item["title"] = getattr(entity, "title", None)
        try:
            # 超级群 / 频道
            await client(functions.channels.LeaveChannelRequest(peer))
        except (ChannelInvalidError, ChatIdInvalidError, TypeError):
            # 基本群（非超级群）：没有 channel 可退，改为把自己从会话里移除
            await client(functions.messages.DeleteChatUserRequest(
                cid, types.InputUserSelf()))
        item["status"] = "left"
        return item
    except UserNotParticipantError:
        item.update(status="not_member", error="账号不在该群")
        return item
    except (UsernameInvalidError, UsernameNotOccupiedError, ChannelPrivateError,
            ChannelInvalidError, ChatIdInvalidError, ValueError, TypeError):
        item.update(status="invalid", error="群不存在 / 私有群 / 链接无效")
        return item
    except FloodWaitError as e:
        item.update(status="failed", error=f"触发限流，需等待 {e.seconds}s")
        return item
    except Exception as e:
        item.update(status="failed", error=str(e))
        return item


async def _run_leave_account(acc: Account, targets, delay: float, job: dict,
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
                raise RuntimeError("账号没有 session，无法退群")
        for i, (raw, kind, val) in enumerate(targets):
            item = await _leave_one(client, raw, kind, val)
            entry["items"].append(item)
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


async def _prune_group_sources(chat_ids: set[int], account_id: int):
    """退群成功后，把该账号从 monitored_groups.source_accounts 里移除。

    只清理归属标记、不删群行 —— 其他账号可能还在群里，控制台列表也仍需保留。
    """
    if not chat_ids:
        return
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(MonitoredGroup).where(MonitoredGroup.chat_id.in_(list(chat_ids)))
        )).scalars().all()
        for row in rows:
            src = {int(x) for x in (row.source_accounts or "").split(",")
                   if x.strip().isdigit()}
            if account_id in src:
                src.discard(account_id)
                row.source_accounts = ",".join(str(x) for x in sorted(src))
        await s.commit()


async def _run_leave_job(accs, targets, delay, job):
    sem = asyncio.Semaphore(3)
    lock = asyncio.Lock()
    left_by_acc: dict[int, set[int]] = {}

    async def _one(acc, idx):
        await asyncio.sleep(idx * 0.3)
        async with sem:
            entry = await _run_leave_account(acc, targets, delay, job, lock)
            left_by_acc[acc.id] = {
                it["chat_id"] for it in entry["items"]
                if it["status"] == "left" and it.get("chat_id") is not None
            }

    results = await asyncio.gather(
        *(_one(a, i) for i, a in enumerate(accs)), return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            log.warning(f"批量退群异常: {r}")
    try:
        for aid, cids in left_by_acc.items():
            await _prune_group_sources(cids, aid)
    except Exception as e:
        log.warning(f"退群后清理监控列表失败: {e}")
    job["state"] = "done"
    left = sum(1 for a in job["accounts"] for it in a["items"]
               if it["status"] == "left")
    log.info(f"🚪 批量退群完成：{len(accs)} 账号 × {len(targets)} 目标，退出 {left} 次")


def _prune_jobs():
    now = time.time()
    for jid, j in list(_LEAVE_JOBS.items()):
        if now - j.get("created_at", now) > _JOB_TTL:
            _LEAVE_JOBS.pop(jid, None)


async def create_leave_job(*, user_id: int, is_admin: bool, account_ids: list[int],
                           text: str, delay: float = 2.0) -> dict:
    """校验并创建退群任务（控制台与 bot 共用）。参数非法抛 JoinError。"""
    targets = parse_leave_targets(text or "")
    if not targets:
        raise JoinError("没有可识别的群。请发 @群用户名、t.me/群用户名、-100 群 ID 或群消息链接")
    if len(targets) > _MAX_TARGETS:
        raise JoinError(f"单次最多 {_MAX_TARGETS} 个目标")
    ids = [int(i) for i in dict.fromkeys(account_ids or [])]
    if not ids:
        raise JoinError("请选择至少一个账号")

    async with SessionLocal() as s:
        q = select(Account).where(Account.id.in_(ids))
        if not is_admin:
            q = q.where(Account.owner_id == user_id)
        accs = (await s.execute(q)).scalars().all()
    if not accs:
        raise JoinError("没有可操作的账号（子账户只能操作自己添加的账号）")

    delay = max(0.5, min(float(delay or 2.0), 10.0))
    _prune_jobs()
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id, "state": "running", "created_at": time.time(),
        "owner_id": user_id, "is_admin": bool(is_admin), "delay": delay,
        "total": len(accs) * len(targets), "done": 0, "accounts": [],
        "targets": [raw for raw, _, _ in targets],
    }
    _LEAVE_JOBS[job_id] = job
    asyncio.create_task(_run_leave_job(accs, targets, delay, job))
    return job


def get_leave_job(job_id: str, *, user_id: int, is_admin: bool) -> dict | None:
    job = _LEAVE_JOBS.get(job_id)
    if not job:
        return None
    if not is_admin and job.get("owner_id") != user_id:
        return None
    return job


async def resolve_chat_id(raw: str) -> int:
    """把 @用户名 / t.me 链接 / -100 数字 ID 解析成 Telegram 数字 chat_id。

    优先用已在线的监听账号解析（免建连）；都没有时要求直接给数字 ID。
    """
    v = (raw or "").strip()
    if re.fullmatch(r"-?\d{5,20}", v):
        return int(v)
    m = re.search(r"t\.me/c/(\d+)", v)
    if m:
        return int("-100" + m.group(1))

    target, invite = v, None
    if "t.me/" in v:
        path = v.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
        if path.startswith("+"):
            invite, target = path[1:], None
        elif path.startswith("joinchat/"):
            invite, target = path[len("joinchat/"):], None
        else:
            target = path
    elif v.startswith("@"):
        target = v[1:]

    for _aid, info in list(getattr(runner, "_runs", {}).items()):
        g = info.get("grabber")
        client = getattr(g, "client", None)
        if client is None or not client.is_connected():
            continue
        try:
            if invite:
                chk = await client(functions.messages.CheckChatInviteRequest(invite))
                chat = getattr(chk, "chat", None)
                if chat is not None:
                    return get_peer_id(chat)
                continue
            return get_peer_id(await client.get_entity(target))
        except Exception:
            continue
    raise RuntimeError("没有在线账号能解析该群，请直接填 -100 开头的群数字 ID")
