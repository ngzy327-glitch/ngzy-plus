"""Custom Emoji 手动映射库路由：导入 / 查询 / 删除。

用户把「会员符号 doc_id → 字母/数字」喂入此库，解码时优先命中，
不再依赖 AI 识别。
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import get_session
from ..models import EmojiManualMapping, User
from ..schemas import EmojiManualImport, EmojiManualOut
from deepseek_bot import red_cache as cache

router = APIRouter(prefix="/api/emoji", tags=["emoji"])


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
