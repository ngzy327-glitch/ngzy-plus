"""Custom Emoji 手动映射库路由：导入 / 查询 / 删除。

用户把「会员符号 doc_id → 字母/数字」喂入此库，解码时优先命中，
不再依赖 AI 识别。导入时同时按缩略图 MD5 写 hash 级映射：
钱包每题换新包（doc_id 不复用），但同字形缩略图字节一致，
hash 级映射让一次导入对新包同样生效。
"""
import asyncio
import base64
import io
import logging
import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import (
    GetCustomEmojiDocumentsRequest,
    GetStickerSetRequest,
)
from telethon.tl.types import (
    DocumentAttributeCustomEmoji,
    DocumentAttributeSticker,
    InputStickerSetShortName,
)

from ..auth import get_current_user
from ..db import get_session
from ..models import Account, EmojiManualMapping, User
from ..schemas import (
    EmojiManualImport,
    EmojiManualOut,
    EmojiRecognize,
    EmojiRecognizeOut,
    EmojiRecognizedItem,
    EmojiSetFetch,
    EmojiSetItem,
)
from core.config import config
from core.crypto import decrypt_session
from core import cache

router = APIRouter(prefix="/api/emoji", tags=["emoji"])
log = logging.getLogger(__name__)


def _to_png_b64(raw: bytes) -> str:
    """统一转成 PNG 再 base64，前端可直接 data:image/png 渲染。
    缩到 96px 以内：预览够用，几百个 emoji 的响应体积也能压到手机上可接受的范围。"""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        im.thumbnail((96, 96), Image.LANCZOS)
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


async def _open_client(s: AsyncSession) -> TelegramClient:
    """取一个「已登录」账号的 session 并连接（拉包 / 导入映射共用）。"""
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
    try:
        await client.connect()
    except Exception as e:
        log.exception("Telegram 连接失败")
        raise HTTPException(502, f"Telegram 连接失败：{e}")
    return client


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

    # 同步写 hash 级映射：缩略图 MD5 跨包稳定，一次导入对新包（新 doc_id）同样生效。
    # 失败不影响 doc_id 级映射（已落库 + 已写 Redis），仅记警告。
    char_map = {it.doc_id: it.character for it in body.items}
    try:
        from core.emoji_decoder import _download_thumb, _save_by_hash
        client = await _open_client(s)
    except Exception as e:
        log.warning(f"hash 级映射跳过（无可用账号/连接失败，doc_id 映射已生效）: {e}")
        return {"imported": len(body.items)}
    try:
        docs = await client(GetCustomEmojiDocumentsRequest(document_id=doc_ids))
        thumbs = await asyncio.gather(*[_download_thumb(client, d) for d in docs])
        dochash_kv: dict[str, str] = {}
        for did, h, _b in thumbs:
            ch = char_map.get(did)
            if not (h and ch):
                continue
            await _save_by_hash(h, ch, doc_id=did)
            dochash_kv[f"emoji:dochash:{did}"] = h
        if dochash_kv:
            await cache.mset(dochash_kv)
            log.info(f"导入映射同步写入 {len(dochash_kv)} 条 hash 级映射")
    except Exception as e:
        log.warning(f"hash 级映射写入失败（doc_id 映射已生效）: {e}")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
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

    client = await _open_client(s)
    items: list[EmojiSetItem] = []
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

        # 缩略图并发下载：串行 56 个要 30s+，浏览器/移动端会等不及直接断开
        sem = asyncio.Semaphore(8)

        async def _thumb(doc) -> str:
            async with sem:
                try:
                    thumb = await client.download_media(doc, file=bytes, thumb=-1)
                    return _to_png_b64(thumb) if thumb else ""
                except Exception as e:
                    log.debug(f"下载 {doc.id} 缩略图失败: {e}")
                    return ""

        thumbs = await asyncio.gather(*[_thumb(d) for d in docs])
        for doc, thumb_b64 in zip(docs, thumbs):
            alt = ""
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, (DocumentAttributeSticker, DocumentAttributeCustomEmoji)):
                    alt = getattr(attr, "alt", "") or alt
            items.append(EmojiSetItem(doc_id=doc.id, alt=alt, thumb_b64=thumb_b64))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    log.info(f"emoji 包 {short_name} 拉取成功，共 {len(items)} 个")
    return items


@router.post("/recognize", response_model=EmojiRecognizeOut)
async def recognize_emoji(body: EmojiRecognize,
                          user: User = Depends(get_current_user),
                          s: AsyncSession = Depends(get_session)):
    """用视觉 AI 批量识别 emoji 字符，自动写入映射库（免逐个手填）。

    入参优先用 short_name 拉整包，其次按 doc_ids 识别指定符号。
    save=True 时同时写 doc_id 级（手动库优先命中）和缩略图 MD5 级
    （同字形换新包照样生效），识别失败的条目不写库。
    """
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可操作")
    if not (body.short_name or body.doc_ids):
        raise HTTPException(400, "请提供 emoji 包名称或 doc_id 列表")
    if not config.vision_api_key:
        raise HTTPException(400, "未配置视觉 API Key，请先在「模块配置」填写识别密钥")

    from core.emoji_decoder import _ai_identify, _download_thumb, _save_by_hash

    client = await _open_client(s)
    sem = asyncio.Semaphore(max(1, min(body.concurrency or 4, 8)))
    try:
        if body.short_name:
            short_name = _parse_short_name(body.short_name)
            try:
                result = await client(GetStickerSetRequest(
                    stickerset=InputStickerSetShortName(short_name=short_name),
                    hash=0,
                ))
            except Exception as e:
                log.exception(f"拉取 emoji 包 {short_name} 失败")
                raise HTTPException(502, f"拉取 emoji 包失败：{e}")
            docs = result.documents if hasattr(result, "documents") else []
        else:
            try:
                docs = await client(GetCustomEmojiDocumentsRequest(document_id=body.doc_ids))
            except Exception as e:
                raise HTTPException(502, f"获取 emoji 文档失败：{e}")

        async def _one(doc):
            async with sem:
                did, h, b = await _download_thumb(client, doc)
                if not (h and b):
                    return None
                ch = await _ai_identify(b, body.want_digit, None)
                return (did, h, ch) if ch else None

        found = [r for r in await asyncio.gather(*[_one(d) for d in docs]) if r]
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    if body.save and found:
        # doc_id 级：手动库，解码时优先命中（AI 只跑一次）
        doc_ids = [did for did, _, _ in found]
        existing = (await s.execute(
            select(EmojiManualMapping).where(EmojiManualMapping.doc_id.in_(doc_ids))
        )).scalars().all()
        exist_map = {r.doc_id: r for r in existing}
        backfill: dict[str, str] = {}
        for did, _h, ch in found:
            row = exist_map.get(did)
            if row:
                row.character = ch
                row.source = "ai"
            else:
                s.add(EmojiManualMapping(doc_id=did, character=ch, source="ai"))
            backfill[f"emoji:manual:{did}"] = ch
        await s.commit()
        await cache.mset(backfill)

        # hash 级：缩略图字节一致 → 新包新 doc_id 命中同一字形
        for did, h, ch in found:
            try:
                await _save_by_hash(h, ch, doc_id=did)
                await cache.set(f"emoji:dochash:{did}", h)
            except Exception as e:
                log.debug(f"写入 hash 映射失败 {did}: {e}")
        log.info(f"AI 自动识别入库 {len(found)}/{len(docs)} 个 emoji")

    return EmojiRecognizeOut(
        total=len(docs),
        recognized=len(found),
        items=[EmojiRecognizedItem(doc_id=did, character=ch) for did, _h, ch in found],
    )
