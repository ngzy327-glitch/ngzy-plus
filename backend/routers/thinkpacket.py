"""思考红包路由：AI 路径触发的 captcha 红包列表/回放/重试 + 独立屏蔽策略"""
import logging
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import SessionLocal, utc_iso
from ..models import Account, ThinkpacketTrigger, User
from ..runner import runner
from ..settings_store import (get_settings, parse_qa_bank, parse_think_settings,
                              update_settings)

log = logging.getLogger("backend.thinkpacket")
router = APIRouter(prefix="/api/thinkpacket", tags=["thinkpacket"])


class ThinkConfig(BaseModel):
    enabled: bool
    wallet_whitelist: str = "kpay"
    min_per_packet: str = "kpay:10"
    qa_bank: str = ""


def _require_admin(user: User):
    """思考红包策略是全局配置，仅管理员可改。"""
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可修改思考红包策略")


async def _visible_account_ids(user: User, s: AsyncSession) -> list[int] | None:
    """当前用户可见的 account_id；管理员返回 None（不过滤）。"""
    if user.is_admin:
        return None
    return (await s.execute(
        select(Account.id).where(Account.owner_id == user.id))).scalars().all()


# === GET /api/thinkpacket/config （必须先于 /{tid} 注册）===
@router.get("/config")
async def read_config(user: User = Depends(get_current_user)):
    """思考红包独立策略：开关 / 接管钱包 / 单包最低金额 / 答题库（全局配置，仅管理员可读）。"""
    _require_admin(user)
    async with SessionLocal() as s:
        st = await get_settings(s)
    return {
        "enabled": parse_think_settings(st)["think_filter_enabled"],
        "wallet_whitelist": st.get("think_wallet_whitelist") or "",
        "min_per_packet": st.get("think_min_per_packet") or "",
        "qa_bank": st.get("captcha_qa_bank") or "",
    }


# === PUT /api/thinkpacket/config ===
@router.put("/config")
async def write_config(body: ThinkConfig, user: User = Depends(get_current_user)):
    """保存后立即热推送到运行中的 grabber，无需重启。"""
    _require_admin(user)
    async with SessionLocal() as s:
        await update_settings(s, {
            "think_filter_enabled": "1" if body.enabled else "0",
            "think_wallet_whitelist": body.wallet_whitelist,
            "think_min_per_packet": body.min_per_packet,
            "captcha_qa_bank": body.qa_bank,
        })
        st = await get_settings(s)
    # 思考红包策略是管理员全局配置，只热推给管理员自己的账号（子账户有独立副本）
    runner.hot_reload_settings(owner_id=None, **parse_think_settings(st),
                              qa_bank=parse_qa_bank(st))
    return {"ok": True, **parse_think_settings(st)}



# === GET /api/thinkpacket/triggers ===
@router.get("/triggers")
async def list_triggers(limit: int = 50, status: str | None = None,
                        user: User = Depends(get_current_user)):
    """最近触发 AI 路径的红包列表（可按状态过滤；普通用户只看自己的账号）。"""
    async with SessionLocal() as s:
        stmt = select(ThinkpacketTrigger)
        ids = await _visible_account_ids(user, s)
        if ids is not None:
            stmt = stmt.where(ThinkpacketTrigger.account_id.in_(ids))
        if status:
            stmt = stmt.where(ThinkpacketTrigger.status == status)
        stmt = stmt.order_by(desc(ThinkpacketTrigger.created_at)).limit(limit)
        rows = (await s.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id, "account_name": r.account_name,
            "chat_title": r.chat_title, "kind": r.kind,
            "original_text": (r.original_text or "")[:200],
            "ai_reasoning": r.ai_reasoning, "ai_decision": r.ai_decision,
            "status": r.status, "result_msg": r.result_msg,
            "created_at": utc_iso(r.created_at) or None,
        }
        for r in rows
    ]


# === GET /api/thinkpacket/{id} ===
@router.get("/{tid}")
async def get_trigger(tid: int, user: User = Depends(get_current_user)):
    """单条 AI 红包详情（含完整 buttons 列表）。"""
    async with SessionLocal() as s:
        r = await s.get(ThinkpacketTrigger, tid)
        if r and not user.is_admin:
            ids = await _visible_account_ids(user, s)
            if r.account_id not in ids:
                r = None
    if not r:
        raise HTTPException(404, "记录不存在")
    return {
        "id": r.id, "account_id": r.account_id,
        "account_name": r.account_name, "chat_id": r.chat_id,
        "chat_title": r.chat_title, "msg_id": r.msg_id, "kind": r.kind,
        "original_text": r.original_text, "buttons_json": r.buttons_json,
        "ai_reasoning": r.ai_reasoning, "ai_decision": r.ai_decision,
        "status": r.status, "result_msg": r.result_msg,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


# === POST /api/thinkpacket/{id}/retry ===
@router.post("/{tid}/retry")
async def retry_trigger(tid: int, user: User = Depends(get_current_user)):
    """手动让 AI 重试解题 —— 仅标记状态 pending，实际重跑由分流器下次捕获时触发。"""
    async with SessionLocal() as s:
        r = await s.get(ThinkpacketTrigger, tid)
        if not r:
            raise HTTPException(404, "记录不存在")
        if not user.is_admin:
            ids = await _visible_account_ids(user, s)
            if r.account_id not in ids:
                raise HTTPException(404, "记录不存在")
        r.status = "pending"
        r.ai_reasoning = None
        r.ai_decision = None
        r.result_msg = None
        await s.commit()
    return {"id": tid, "status": "pending", "note": "等待分流器下次检测到同红包时触发 AI 重试"}
