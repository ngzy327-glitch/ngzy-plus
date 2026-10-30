"""Custom Emoji 手动映射库路由：导入 / 查询 / 删除。

用户把「会员符号 doc_id → 字母/数字」喂入此库，解码时优先命中，
不再依赖 AI 识别。
"""
import base64
import io
import logging
import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, delete, select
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
from ..schemas import (
    EmojiAIFill,
    EmojiManualImport,
    EmojiManualOut,
    EmojiSetFetch,
    EmojiSetItem,
)
from core.config import config
from core.crypto import decrypt_session
from deepseek_bot import red_cache as cache

router = APIRouter(prefix="/api/emoji", tags=["emoji"])
log = logging.getLogger(__name__)


def _to_png_b64(raw: bytes) -> str:
    """统一转成 PNG 再 base64，前端可直接 data:image/png 渲染。"""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        buf = io.BytesIO()
        bg.convert("RGB").save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return base64.b64encode(raw).decode()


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

    # 取一个「已登录」账号的 session（优先 running / authorized，避免挑到未登录账号）
    account = (await s.execute(
        select(Account)
        .where(Account.session_string.isnot(None))
        .order_by(
            case((Account.status == "running", 0),
                 (Account.status == "authorized", 1), else_=2),
            Account.id,
        )
        .limit(1)
    )).scalar_one_or_none()
    if not account:
        raise HTTPException(500, "没有可用的已登录账号")

    try:
        session = decrypt_session(account.session_string)
    except Exception as e:
        log.exception("解密账号 session 失败")
        raise HTTPException(500, f"账号 session 解密失败：{e}")

    client = TelegramClient(StringSession(session), config.api_id, config.api_hash)
    items: list[EmojiSetItem] = []
    try:
        await client.connect()
    except Exception as e:
        log.exception("Telegram 连接失败")
        raise HTTPException(502, f"Telegram 连接失败：{e}")

    try:
        try:
            result = await client(GetStickerSetRequest(
                stickerset=InputStickerSetShortName(short_name=short_name),
                hash=0,
            ))
        except Exception as e:
            log.exception(f"拉取 emoji 包 {short_name} 失败")
            raise HTTPException(502, f"拉取 emoji 包失败：{e}")

        docs = result.documents if hasattr(result, "documents") else []
        for doc in docs:
            alt = ""
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, (DocumentAttributeSticker, DocumentAttributeCustomEmoji)):
                    alt = getattr(attr, "alt", "") or alt
            thumb_b64 = ""
            try:
                thumb = await client.download_media(doc, file=bytes, thumb=-1)
                if thumb:
                    thumb_b64 = _to_png_b64(thumb)
            except Exception as e:
                log.debug(f"下载 {doc.id} 缩略图失败: {e}")
            items.append(EmojiSetItem(doc_id=doc.id, alt=alt, thumb_b64=thumb_b64))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    log.info(f"emoji 包 {short_name} 拉取成功，共 {len(items)} 个")
    return items


@router.post("/ai_fill")
async def ai_fill(body: EmojiAIFill, user: User = Depends(get_current_user),
                  s: AsyncSession = Depends(get_session)):
    """批量 AI 识别缩略图 → 字符（emoji 包导入时一键预填，用户核对后再导入）。"""
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可操作")
    import asyncio

    from core.emoji_decoder import _ai_identify
    from ..settings_store import get_settings

    st = await get_settings(s)
    vision_config = {
        "vision_api_key": st.get("vision_api_key") or "",
        "vision_base_url": st.get("vision_base_url") or "",
        "vision_model": st.get("vision_model") or "",
    }
    if not vision_config["vision_api_key"]:
        raise HTTPException(
            400, "未配置视觉模型 API Key：请在 系统配置 填 AI API Key，"
                 "或在 .env 设置 VISION_API_KEY")

    sem = asyncio.Semaphore(5)  # 限并发，避免视觉 API 限流

    async def one(doc_id: int, thumb_b64: str) -> dict:
        if not thumb_b64:
            return {"doc_id": doc_id, "character": ""}
        try:
            raw = base64.b64decode(thumb_b64)
        except Exception:
            return {"doc_id": doc_id, "character": ""}
        async with sem:
            ch = await _ai_identify(raw, None, vision_config)
        return {"doc_id": doc_id, "character": ch}

    results = await asyncio.gather(*[one(i.doc_id, i.thumb_b64) for i in body.items])
    filled = sum(1 for r in results if r["character"])
    log.info(f"emoji AI 批量识别: {filled}/{len(results)} 成功")
    return list(results)
