"""批量发言：指定一批账号，向同一个群发送一条文本消息。

目标群手动输入（@用户名 或 t.me/xxx 公开群链接）。邀请链接（t.me/+hash）
无法用于直接发言，需先用批量加群入群。

运行中的账号复用监听 client，未运行的账号临时建连、发完断开。
账号间随机间隔（delay × 0.6~1.4 抖动），避免多号同秒发言触发风控。

接口与批量加群一致的异步任务模式：
  POST /api/speak/send        {account_ids, group, text, delay} → {job_id}
  GET  /api/speak/jobs/{id}   轮询进度与逐号结果

控制台与 Telegram 控制 bot（speak_bot）共用 create_speak_job()/get_speak_job()。
"""
import asyncio
import logging
import random
import re
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from telethon.errors import (
    ChannelPrivateError,
    ChatWriteForbiddenError,
    FloodWaitError,
    SlowModeWaitError,
    UserBannedInChannelError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)

from ..auth import get_current_user
from ..db import SessionLocal
from ..models import Account, User
from ..runner import runner
from ..schemas import SpeakBatch
from .join import _temp_client

log = logging.getLogger("backend.speak")
router = APIRouter(prefix="/api/speak", tags=["speak"])

_JOB_TTL = 3600  # 任务结果保留 1 小时
_JOBS: dict[str, dict] = {}
_MAX_ACCOUNTS = 200
_MAX_TEXT = 4000


class SpeakError(Exception):
    """可读的业务错误（HTTP 层转 400，bot 层直接展示）。"""


def parse_group_target(raw: str) -> str | None:
    """@username / t.me/xxx → 群用户名；群数字 ID（含 -100 开头）原样返回；
    邀请链接/无效输入返回 None。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"-?[0-9]{5,20}", raw):
        return raw  # 群数字 ID：私有群需账号已在群内，由发送阶段按号判定
    if raw.startswith("@"):
        val = raw[1:]
    elif "t.me/" in raw:
        path = raw.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
        if path.startswith("+") or path.startswith("joinchat/") or path.startswith("c/"):
            return None  # 邀请链接/私有群无法按用户名发言
        val = path.split("/", 1)[0]
    else:
        val = raw
    if not re.fullmatch(r"[A-Za-z0-9_]{4,64}", val or ""):
        return None
    return val


async def _speak_one(client, username: str, text: str) -> dict:
    """单账号发言，返回 {status, title, error}。status: sent/skipped/invalid/failed。"""
    is_id = re.fullmatch(r"-?[0-9]+", username) is not None
    try:
        entity = await client.get_entity(int(username) if is_id else username)
    except (UsernameInvalidError, UsernameNotOccupiedError, ValueError):
        if is_id:
            # 数字 ID 解析不到实体 ≈ 该账号不在群里（无法缓存到 peer）
            return {"status": "skipped", "title": None,
                    "error": "不在该群或 ID 无法识别，已跳过"}
        return {"status": "invalid", "title": None, "error": "群用户名无效或不存在"}
    except FloodWaitError as e:
        return {"status": "failed", "title": None, "error": f"触发限流，需等待 {e.seconds}s"}
    except Exception as e:
        return {"status": "failed", "title": None, "error": f"解析群失败：{e}"}
    title = getattr(entity, "title", None) or username
    try:
        await client.send_message(entity, text)
        return {"status": "sent", "title": title, "error": ""}
    except ChatWriteForbiddenError:
        return {"status": "skipped", "title": title, "error": "不在该群或无发言权限，已跳过"}
    except ChannelPrivateError:
        return {"status": "skipped", "title": title, "error": "不在该群中，已跳过"}
    except UserBannedInChannelError:
        return {"status": "failed", "title": title, "error": "该账号在此群被禁言/封禁"}
    except SlowModeWaitError as e:
        return {"status": "failed", "title": title, "error": f"群慢速模式，需等待 {e.seconds}s"}
    except FloodWaitError as e:
        return {"status": "failed", "title": title, "error": f"触发限流，需等待 {e.seconds}s"}
    except Exception as e:
        return {"status": "failed", "title": title, "error": str(e)}


async def _run_speak_job(job: dict, accs: list, username: str, text: str, delay: float):
    """逐号发送（串行 + 随机间隔），每号结果写入 job["accounts"]。"""
    for idx, acc in enumerate(accs):
        entry = {"account_id": acc.id, "account_name": acc.name or acc.phone,
                 "status": "running", "title": None, "error": ""}
        job["accounts"].append(entry)
        client = None
        own = False
        try:
            g = runner.grabber(acc.id)
            if g is not None and getattr(g, "client", None) and g.client.is_connected():
                client = g.client
            else:
                client = await _temp_client(acc)
                own = client is not None
                if client is None:
                    raise RuntimeError("账号没有 session，无法发言")
            r = await _speak_one(client, username, text)
            entry.update(r)
        except Exception as e:
            entry.update({"status": "failed", "error": str(e)})
        finally:
            job["done"] += 1
            if own and client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        if idx < len(accs) - 1:
            await asyncio.sleep(delay * random.uniform(0.6, 1.4))
    job["state"] = "done"
    sent = sum(1 for a in job["accounts"] if a["status"] == "sent")
    log.info(f"📣 批量发言完成：{sent}/{len(accs)} 个账号已向 @{username} 发言")


def _prune_jobs():
    now = time.time()
    for jid, j in list(_JOBS.items()):
        if now - j.get("created_at", now) > _JOB_TTL:
            _JOBS.pop(jid, None)


async def create_speak_job(*, user_id: int, is_admin: bool, account_ids: list[int],
                           group: str, text: str, delay: float = 3.0) -> dict:
    """校验并创建发言任务（控制台与 bot 共用）。参数非法抛 SpeakError。"""
    username = parse_group_target(group)
    if not username:
        raise SpeakError("无法识别的群链接。请填 @群用户名、t.me/群用户名（公开群）"
                         "或群数字 ID（如 -1001234567890，私有群需账号已在群内）；"
                         "邀请链接请先批量加群。")
    text = (text or "").strip()
    if not text:
        raise SpeakError("发言内容不能为空")
    if len(text) > _MAX_TEXT:
        raise SpeakError(f"发言内容最长 {_MAX_TEXT} 字")
    ids = [int(i) for i in dict.fromkeys(account_ids or [])]
    if not ids:
        raise SpeakError("请选择至少一个账号")
    if len(ids) > _MAX_ACCOUNTS:
        raise SpeakError(f"单次最多 {_MAX_ACCOUNTS} 个账号")

    async with SessionLocal() as s:
        q = select(Account).where(Account.id.in_(ids))
        if not is_admin:
            q = q.where(Account.owner_id == user_id)
        accs = (await s.execute(q)).scalars().all()
    if not accs:
        raise SpeakError("没有可操作的账号（子账户只能操作自己添加的账号）")

    delay = max(0.1, min(float(delay or 3.0), 10.0))
    _prune_jobs()
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id, "state": "running", "created_at": time.time(),
        "owner_id": user_id, "is_admin": bool(is_admin),
        "group": username, "text": text, "delay": delay,
        "total": len(accs), "done": 0, "accounts": [],
    }
    _JOBS[job_id] = job
    asyncio.create_task(_run_speak_job(job, accs, username, text, delay))
    return job


def get_speak_job(job_id: str, *, user_id: int, is_admin: bool) -> dict | None:
    job = _JOBS.get(job_id)
    if not job:
        return None
    if not is_admin and job.get("owner_id") != user_id:
        return None
    return job


@router.post("/send")
async def speak_send(body: SpeakBatch, user: User = Depends(get_current_user)):
    try:
        job = await create_speak_job(
            user_id=user.id, is_admin=user.is_admin,
            account_ids=body.account_ids, group=body.group,
            text=body.text, delay=body.delay)
    except SpeakError as e:
        raise HTTPException(400, str(e)) from None
    return {"job_id": job["id"], "total": job["total"]}


@router.get("/jobs/{job_id}")
async def speak_job(job_id: str, user: User = Depends(get_current_user)):
    job = get_speak_job(job_id, user_id=user.id, is_admin=user.is_admin)
    if not job:
        raise HTTPException(404, "任务不存在或已过期")
    return job
