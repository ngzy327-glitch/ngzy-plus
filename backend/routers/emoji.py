"""Custom Emoji 手动映射库路由：导入 / 查询 / 删除。

用户把「会员符号 doc_id → 字母/数字」喂入此库，解码时优先命中，
不再依赖 AI 识别。
"""
import base64
import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.types import (
    DocumentAttributeCustomEmoji,
    DocumentAttributeSticker,
    InputStickerSetShortName,
)

from ..auth import get_current_user
from ..db import SessionLocal, get_session
from ..models import Account, EmojiManualMapping, User
from ..schemas import EmojiManualImport, EmojiManualOut, EmojiSetFetch, EmojiSetItem
from core.config import config
from core.crypto import decrypt_session
from deepseek_bot import red_cache as cache

router = APIRouter(prefix="/api/emoji", tags=["emoji"])


def _parse_short_name(raw: str) -> str:
    """从 t.me/addemoji/XXX 链接或纯名称中提取 short_name。"""
    m = re.search(r"addemoji/([A-Za-z0-9_]+)", raw)
    if m:
        return m.group(1)
    return raw.strip()


@router.get("/manual", response_model=list[EmojiManualOut])
async def list_manual(user: User = Depends(get_current_user),
                      s: AsyncSession = Depends(get_session)):
    rows = (await s.execute(
        select(EmojiManualMapping).order_by(EmojiManualMapping.doc_id)
    )).scalars().all()
    return rows


@router.post("/manual")
async def import_manual(body: EmojiManualImport,
                        user: User = Depends(get_current_user),
                        s: AsyncSession = Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可导入")
    if not body.items:
        return {"imported": 0}

    doc_ids = [it.doc_id for it in body.items]
    existing = (await s.execute(
        select(EmojiManualMapping).where(EmojiManualMapping.doc_id.in_(doc_ids))
    )).scalars().all()
    exist_map = {r.doc_id: r for r in existing}

    backfill: dict[str, str] = {}
    for it in body.items:
        row = exist_map.get(it.doc_id)
        if row:
            row.character = it.character
            row.native_emoji = it.native_emoji
            row.note = it.note
        else:
            s.add(EmojiManualMapping(
                doc_id=it.doc_id, character=it.character,
                native_emoji=it.native_emoji, note=it.note,
                source="manual",
            ))
        backfill[f"emoji:manual:{it.doc_id}"] = it.character

    await s.commit()
    if backfill:
        await cache.mset(backfill)
    return {"imported": len(body.items)}


@router.delete("/manual/{doc_id}")
async def delete_manual(doc_id: int, user: User = Depends(get_current_user),
                        s: AsyncSession = Depends(get_session)):
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可删除")
    await s.execute(
        delete(EmojiManualMapping).where(EmojiManualMapping.doc_id == doc_id)
    )
    await s.commit()
    await cache.delete(f"emoji:manual:{doc_id}")
    return {"deleted": doc_id}


@router.post("/set", response_model=list[EmojiSetItem])
async def fetch_emoji_set(body: EmojiSetFetch,
                          user: User = Depends(get_current_user),
                          s: AsyncSession = Depends(get_session)):
    """根据 emoji 包 short_name 拉取所有 custom emoji（doc_id + alt + 缩略图）。"""
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可操作")

    short_name = _parse_short_name(body.short_name)
    if not short_name:
        raise HTTPException(400, "请提供 emoji 包名称或链接")

    # 取一个已登录账号的 session
    account = (await s.execute(
        select(Account).where(Account.session_string.isnot(None)).limit(1)
    )).scalar_one_or_none()
    if not account:
        raise HTTPException(500, "没有可用的已登录账号")

    session = decrypt_session(account.session_string)
    client = TelegramClient(StringSession(session), config.api_id, config.api_hash)
    try:
        await client.connect()
        result = await client(GetStickerSetRequest(
            stickerset=InputStickerSetShortName(short_name=short_name),
            hash=0,
        ))
    except Exception as e:
        raise HTTPException(502, f"拉取 emoji 包失败：{e}")
    finally:
        await client.disconnect()

    docs = result.documents if hasattr(result, "documents") else []
    items: list[EmojiSetItem] = []
    for doc in docs:
        alt = ""
        for attr in getattr(doc, "attributes", []) or []:
            if isinstance(attr, (DocumentAttributeSticker, DocumentAttributeCustomEmoji)):
                alt = getattr(attr, "alt", "") or alt
        # 下载缩略图
        thumb_b64 = ""
        try:
            thumb = await client.download_media(doc, file=bytes, thumb=-1)
            if thumb:
                thumb_b64 = base64.b64encode(thumb).decode()
        except Exception:
            pass
        items.append(EmojiSetItem(doc_id=doc.id, alt=alt, thumb_b64=thumb_b64))

    return items
