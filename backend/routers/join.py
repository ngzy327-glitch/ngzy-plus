"""批量加群：把一批群/频道链接交给多个账号并发加入。

支持三种输入：@username、t.me/xxx、t.me/+hash（邀请链接）。
运行中的账号复用监听用的 client（避免同 session 双客户端冲突），
未运行的账号临时建连、加完后断开。

加群可能耗时较久（每个账号内按间隔逐个加入），因此接口是异步任务：
  POST /api/join/batch        {account_ids, text, delay, mute} → {job_id}
  GET  /api/join/jobs/{id}    轮询进度与逐条结果

可选 mute=True：加入成功后把该群在对应账号里设为永久免打扰（客户端不弹通知），
只改通知设置，不影响消息接收与抢红包；静音失败不影响加群结果。
"""
import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from telethon import TelegramClient, functions, types
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession
from telethon.utils import get_peer_id

from core.config import config
from core.crypto import decrypt_session
from core.grabber import _parse_proxy

from ..auth import get_current_user
from ..db import SessionLocal
from ..models import Account, MonitoredGroup, User
from ..runner import runner
from ..schemas import JoinBatch

log = logging.getLogger("backend.join")
router = APIRouter(prefix="/api/join", tags=["join"])

_MAX_TARGETS = 200
_JOB_TTL = 3600  # 任务结果保留 1 小时
_JOBS: dict[str, dict] = {}
# Telegram 客户端「永久静音」用的远期时间戳（2038-01-19）
_MUTE_UNTIL = datetime.fromtimestamp(2147483647, tz=timezone.utc)


def _parse_targets(text: str) -> list[tuple[str, str, str]]:
    """多行文本 → [(原始展示, 类型, 值)]；类型 username / invite。"""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        kind, val = "username", raw
        if raw.startswith("@"):
            val = raw[1:]
        elif "t.me/" in raw:
            path = raw.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
            if path.startswith("+"):
                kind, val = "invite", path[1:]
            elif path.startswith("joinchat/"):
                kind, val = "invite", path[len("joinchat/"):]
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


def _chat_meta(chat) -> dict | None:
    """Channel/Chat 对象 → 入库字段（无对象返回 None）。"""
    if chat is None:
        return None
    return {
        "chat_id": get_peer_id(chat),
        "title": getattr(chat, "title", None),
        "username": getattr(chat, "username", None),
        "members_count": getattr(chat, "participants_count", None),
        "chat_type": "channel" if chat.__class__.__name__ == "Channel" else "group",
    }


async def _mute_chat(client, chat) -> tuple[bool, str]:
    """把某个会话在本账号里设为永久免打扰；返回 (是否成功, 错误文本)。

    仅修改通知设置：客户端不再弹通知，但消息照常接收、机器人照常抢红包。
    """
    try:
        peer = await client.get_input_entity(chat)
        await client(functions.account.UpdateNotifySettingsRequest(
            peer=types.InputNotifyPeer(peer),
            settings=types.InputPeerNotifySettings(
                show_previews=False, mute_until=_MUTE_UNTIL),
        ))
        return True, ""
    except Exception as e:
        return False, str(e)


async def _apply_mute(client, chat, item, mute):
    """静音开关打开且拿得到会话对象时执行，结果写回 item（不影响加群状态）。"""
    if not mute:
        return
    if chat is None:
        item["muted"] = "skipped"
        item["mute_error"] = "无法定位会话（邀请链接且已在群中）"
        return
    ok, err = await _mute_chat(client, chat)
    item["muted"] = "ok" if ok else "failed"
    if err:
        item["mute_error"] = err[:200]


async def _join_one(client, raw: str, kind: str, val: str, *, mute: bool = False) -> dict:
    """加入单个目标，返回 {raw, status, title, error, muted}。"""
    try:
        entity = None
        if kind == "invite":
            res = await client(functions.messages.ImportChatInviteRequest(val))
        else:
            entity = await client.get_entity(val)
            res = await client(functions.channels.JoinChannelRequest(entity))
        chat = res.chats[0] if getattr(res, "chats", None) else entity
        meta = _chat_meta(chat)
        item = {"raw": raw, "status": "joined", "meta": meta,
                "title": (meta or {}).get("title"), "error": "", "muted": ""}
        await _apply_mute(client, chat, item, mute)
        return item
    except UserAlreadyParticipantError:
        # 已在群中：仍然解析一下实体，便于把群写进秒包列表 / 执行静音
        meta, entity = None, None
        if kind == "username":
            try:
                entity = await client.get_entity(val)
                meta = _chat_meta(entity)
            except Exception:
                pass
        item = {"raw": raw, "status": "already", "meta": meta,
                "title": (meta or {}).get("title"), "error": "", "muted": ""}
        await _apply_mute(client, entity, item, mute)
        return item
    except (InviteHashExpiredError, InviteHashInvalidError,
            UsernameInvalidError, UsernameNotOccupiedError, ValueError):
        return {"raw": raw, "status": "invalid", "meta": None,
                "title": None, "error": "链接/用户名无效或已过期", "muted": ""}
    except ChannelPrivateError:
        return {"raw": raw, "status": "invalid", "meta": None,
                "title": None, "error": "私有群/频道，需要有效邀请链接", "muted": ""}
    except FloodWaitError as e:
        return {"raw": raw, "status": "failed", "meta": None,
                "title": None, "error": f"触发限流，需等待 {e.seconds}s", "muted": ""}
    except Exception as e:
        return {"raw": raw, "status": "failed", "meta": None, "title": None,
                "error": str(e), "muted": ""}


async def _temp_client(acc: Account) -> TelegramClient | None:
    """未运行账号：用 DB session 临时建连（调用方负责 disconnect）。"""
    if not acc.session_string:
        return None
    client = TelegramClient(
        StringSession(decrypt_session(acc.session_string)),
        config.api_id, config.api_hash, proxy=_parse_proxy(acc.proxy))
    client.flood_sleep_threshold = 15
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("session 已失效，请重新登录")
    return client


async def _run_account(acc: Account, targets, delay: float, job: dict,
                       lock: asyncio.Lock, *, mute: bool = False):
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
                raise RuntimeError("账号没有 session，无法加群")
        for i, (raw, kind, val) in enumerate(targets):
            item = await _join_one(client, raw, kind, val, mute=mute)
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


async def _upsert_groups(metas: dict[int, dict], account_id: int):
    """把成功加入的群写入 monitored_groups（新群默认开启，已有群保留原开关）。"""
    if not metas:
        return
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(MonitoredGroup).where(MonitoredGroup.chat_id.in_(list(metas.keys()))
        ))).scalars().all()
        existing = {r.chat_id: r for r in rows}
        for cid, m in metas.items():
            row = existing.get(cid)
            if row:
                row.title = m.get("title") or row.title
                row.username = m.get("username") or row.username
                row.members_count = m.get("members_count") or row.members_count
                row.chat_type = m.get("chat_type") or row.chat_type
                src = {int(x) for x in (row.source_accounts or "").split(",") if x.strip().isdigit()}
                src.add(account_id)
                row.source_accounts = ",".join(str(x) for x in sorted(src))
            else:
                s.add(MonitoredGroup(
                    chat_id=cid,
                    title=m.get("title"),
                    username=m.get("username"),
                    members_count=m.get("members_count"),
                    chat_type=m.get("chat_type") or "group",
                    enabled=True,
                    source_accounts=str(account_id),
                ))
        await s.commit()


def _prune_jobs():
    now = time.time()
    for jid, j in list(_JOBS.items()):
        if now - j.get("created_at", now) > _JOB_TTL:
            _JOBS.pop(jid, None)


class JoinError(Exception):
    """可读的业务错误（HTTP 层转 400，bot 层直接展示）。"""


async def _run_join_job(accs, targets, delay, job):
    """并发执行：同时最多 3 个账号在建连/加群，结束后把新群写入 monitored_groups。"""
    sem = asyncio.Semaphore(3)  # 同时最多 3 个账号在建连/加群
    lock = asyncio.Lock()
    mute = bool(job.get("mute"))
    metas_by_acc: dict[int, dict] = {}

    async def _one(acc, idx):
        await asyncio.sleep(idx * 0.3)  # 轻微错峰，降低同时请求
        async with sem:
            entry = await _run_account(acc, targets, delay, job, lock, mute=mute)
            metas_by_acc[acc.id] = {
                it["meta"]["chat_id"]: it["meta"]
                for it in entry["items"] if it.get("meta")
            }

    results = await asyncio.gather(
        *(_one(a, i) for i, a in enumerate(accs)), return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            log.warning(f"批量加群异常: {r}")
    try:
        for aid, metas in metas_by_acc.items():
            await _upsert_groups(metas, aid)
    except Exception as e:
        log.warning(f"加群结果入库失败: {e}")
    job["state"] = "done"
    joined = sum(1 for a in job["accounts"] for it in a["items"] if it["status"] == "joined")
    muted = sum(1 for a in job["accounts"] for it in a["items"] if it.get("muted") == "ok")
    log.info(f"👥 批量加群完成：{len(accs)} 账号 × {len(targets)} 目标，新加入 {joined} 个"
             + (f"，静音成功 {muted} 个" if mute else ""))


async def create_join_job(*, user_id: int, is_admin: bool, account_ids: list[int],
                          text: str, delay: float = 2.0, mute: bool = False) -> dict:
    """校验并创建加群任务（控制台与 bot 共用）。参数非法抛 JoinError。

    权限规则与批量发言一致：子账户仅能操作自己添加的账号，管理员可操作全部。
    """
    targets = _parse_targets(text or "")
    if not targets:
        raise JoinError("没有可识别的群链接或用户名。请发 @群用户名、t.me/群用户名 或邀请链接")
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
        "mute": bool(mute),
        "total": len(accs) * len(targets), "done": 0, "accounts": [],
        "targets": [raw for raw, _, _ in targets],
    }
    _JOBS[job_id] = job
    asyncio.create_task(_run_join_job(accs, targets, delay, job))
    return job


def get_join_job(job_id: str, *, user_id: int, is_admin: bool) -> dict | None:
    job = _JOBS.get(job_id)
    if not job:
        return None
    if not is_admin and job.get("owner_id") != user_id:
        return None
    return job


@router.post("/batch")
async def join_batch(body: JoinBatch, user: User = Depends(get_current_user)):
    try:
        job = await create_join_job(
            user_id=user.id, is_admin=user.is_admin,
            account_ids=body.account_ids, text=body.text, delay=body.delay,
            mute=body.mute)
    except JoinError as e:
        raise HTTPException(400, str(e)) from None
    return {"job_id": job["id"], "total": job["total"]}


@router.get("/jobs/{job_id}")
async def join_job(job_id: str, user: User = Depends(get_current_user)):
    job = get_join_job(job_id, user_id=user.id, is_admin=user.is_admin)
    if not job:
        raise HTTPException(404, "任务不存在或已过期")
    return job
