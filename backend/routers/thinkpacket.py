"""思考红包路由：AI 路径触发的 captcha 红包列表/回放/重试 + 独立屏蔽策略"""
import logging
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import SessionLocal
from ..models import Account, ThinkpacketTrigger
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


# === GET /api/thinkpacket/config （必须先于 /{tid} 注册）===
@router.get("/config")
async def read_config(_=Depends(get_current_user)):
    """思考红包独立策略：开关 / 接管钱包 / 单包最低金额 / 答题库。"""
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
async def write_config(body: ThinkConfig, _=Depends(get_current_user)):
    """保存后立即热推送到运行中的 grabber，无需重启。"""
    async with SessionLocal() as s:
        await update_settings(s, {
            "think_filter_enabled": "1" if body.enabled else "0",
            "think_wallet_whitelist": body.wallet_whitelist,
            "think_min_per_packet": body.min_per_packet,
            "captcha_qa_bank": body.qa_bank,
        })
        st = await get_settings(s)
    runner.hot_reload_settings(**parse_think_settings(st),
                              qa_bank=parse_qa_bank(st))
    return {"ok": True, **parse_think_settings(st)}



# === GET /api/thinkpacket/triggers ===
@router.get("/triggers")
async def list_triggers(limit: int = 50, status: str | None = None,
                        _=Depends(get_current_user)):
    """最近触发 AI 路径的红包列表（可按状态过滤）。"""
    async with SessionLocal() as s:
        stmt = select(ThinkpacketTrigger).order_by(desc(ThinkpacketTrigger.created_at)).limit(limit)
        if status:
            from sqlalchemy import and_
            stmt = select(ThinkpacketTrigger).where(
                ThinkpacketTrigger.status == status
            ).order_by(desc(ThinkpacketTrigger.created_at)).limit(limit)
        rows = (await s.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id, "account_name": r.account_name,
            "chat_title": r.chat_title, "kind": r.kind,
            "original_text": (r.original_text or "")[:200],
            "ai_reasoning": r.ai_reasoning, "ai_decision": r.ai_decision,
            "status": r.status, "result_msg": r.result_msg,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


# === GET /api/thinkpacket/{id} ===
@router.get("/{tid}")
async def get_trigger(tid: int, _=Depends(get_current_user)):
    """单条 AI 红包详情（含完整 buttons 列表）。"""
    async with SessionLocal() as s:
        r = await s.get(ThinkpacketTrigger, tid)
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
async def retry_trigger(tid: int, _=Depends(get_current_user)):
    """手动让 AI 重试解题 —— 仅标记状态 pending，实际重跑由分流器下次捕获时触发。"""
    async with SessionLocal() as s:
        r = await s.get(ThinkpacketTrigger, tid)
        if not r:
            raise HTTPException(404, "记录不存在")
        r.status = "pending"
        r.ai_reasoning = None
        r.ai_decision = None
        r.result_msg = None
        await s.commit()
    return {"id": tid, "status": "pending", "note": "等待分流器下次检测到同红包时触发 AI 重试"}
