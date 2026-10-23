"""指纹管理路由：查IP/测试指纹/更新指纹开关/领取日志"""
import logging
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import SessionLocal
from ..models import Account, FingerprintLog
from ..schemas import AccountOut
from .accounts import _out

log = logging.getLogger("backend.fingerprint")
router = APIRouter(prefix="/api/fingerprint", tags=["fingerprint"])


# === 指纹模板库 ===
FINGERPRINT_TEMPLATES = {
    "iPhone 15 Pro (iOS 17.5)": {
        "device_model": "iPhone 15 Pro", "system_version": "iOS 17.5",
        "app_version": "10.9", "lang_code": "zh-hans", "system_lang_code": "zh-Hans",
    },
    "iPhone 13 (iOS 16.5)": {
        "device_model": "iPhone 13", "system_version": "iOS 16.5",
        "app_version": "10.9", "lang_code": "zh-hans", "system_lang_code": "zh-Hans",
    },
    "Samsung S24 (Android 14)": {
        "device_model": "SM-S928B", "system_version": "Android 14",
        "app_version": "10.9", "lang_code": "zh-hans", "system_lang_code": "zh-Hans",
    },
    "Google Pixel 8 (Android 14)": {
        "device_model": "Pixel 8", "system_version": "Android 14",
        "app_version": "10.9", "lang_code": "en", "system_lang_code": "en-US",
    },
    "Windows Chrome": {
        "device_model": "Desktop", "system_version": "Windows 11",
        "app_version": "10.9", "lang_code": "zh-hans", "system_lang_code": "zh-Hans",
    },
    "Mac Chrome": {
        "device_model": "Desktop", "system_version": "macOS 14",
        "app_version": "10.9", "lang_code": "zh-hans", "system_lang_code": "zh-Hans",
    },
}


class FingerprintUpdate(BaseModel):
    """PUT /api/fingerprint/{account_id} — 更新账号指纹配置"""
    device_json: dict | None = None
    fingerprint_enabled: bool | None = None
    web_profile: str | None = None
    ai_enabled: bool | None = None
    proxy: str | None = None


# === GET /api/fingerprint/templates ===
@router.get("/templates")
async def list_templates(_=Depends(get_current_user)):
    """可选设备指纹模板（前端下拉）。"""
    return FINGERPRINT_TEMPLATES


# === GET /api/fingerprint/accounts ===
@router.get("/accounts")
async def list_accounts(_=Depends(get_current_user)):
    """所有账号 + 指纹状态（从 DB 读）。"""
    async with SessionLocal() as s:
        rows = (await s.execute(select(Account).order_by(Account.id))).scalars().all()
    return [_out(a) for a in rows]


# === PUT /api/fingerprint/{account_id} ===
@router.put("/{account_id}")
async def update_account(account_id: int, body: FingerprintUpdate, _=Depends(get_current_user)):
    """更新账号指纹配置（开关 / 设备 / 代理 / AI 路径）。"""
    async with SessionLocal() as s:
        acc = await s.get(Account, account_id)
        if not acc:
            raise HTTPException(404, "账号不存在")
        for field in ("device_json", "fingerprint_enabled", "web_profile",
                      "ai_enabled", "proxy"):
            val = getattr(body, field)
            if val is not None:
                setattr(acc, field, val)
        await s.commit()
        await s.refresh(acc)
    return _out(acc)


# === POST /api/fingerprint/{account_id}/toggle ===
@router.post("/{account_id}/toggle")
async def toggle_account(account_id: int, enabled: bool, _=Depends(get_current_user)):
    """快捷开关指纹启用（开/关）。"""
    async with SessionLocal() as s:
        acc = await s.get(Account, account_id)
        if not acc:
            raise HTTPException(404, "账号不存在")
        acc.fingerprint_enabled = enabled
        await s.commit()
    return {"account_id": account_id, "fingerprint_enabled": enabled}


# === GET /api/fingerprint/{account_id}/ip ===
@router.get("/{account_id}/ip")
async def check_ip(account_id: int, _=Depends(get_current_user)):
    """用账号代理查出口 IP（httpx 走 proxy）。"""
    import httpx, asyncio
    from core.grabber import _parse_proxy

    async with SessionLocal() as s:
        acc = await s.get(Account, account_id)
        if not acc:
            raise HTTPException(404, "账号不存在")
        proxy = getattr(acc, "proxy", None)

    proxy_url = _parse_proxy(proxy) if proxy else None
    # _parse_proxy 是 local 函数，简化：直接返回 proxy
    try:
        kwargs = {"timeout": 10.0}
        if proxy:
            kwargs["proxy"] = proxy
        async with httpx.AsyncClient(**kwargs) as c:
            r = await c.get("https://api.ipify.org?format=json")
            data = r.json()
        return {"ip": data.get("ip"), "proxy": proxy, "ok": True}
    except Exception as e:
        return {"ip": None, "proxy": proxy, "ok": False, "error": str(e)}


# === GET /api/fingerprint/{account_id}/test ===
@router.get("/{account_id}/test")
async def test_fingerprint(account_id: int, _=Depends(get_current_user)):
    """指纹匹配度检测（需要账号运行中，否则返回 idle）。"""
    from ..runner import runner
    info = runner.is_running(account_id)
    return {"account_id": account_id, "running": info, "note": "指纹匹配度 = Telethon 自动处理, 无量化指标"}


# === GET /api/fingerprint/{account_id}/logs ===
@router.get("/{account_id}/logs")
async def account_logs(account_id: int, limit: int = 50, _=Depends(get_current_user)):
    """该账号最近 N 条领取日志（含指纹/代理/路径）。"""
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(FingerprintLog)
            .where(FingerprintLog.account_id == account_id)
            .order_by(desc(FingerprintLog.created_at))
            .limit(limit)
        )).scalars().all()
    return [
        {
            "id": r.id, "chat_title": r.chat_title, "kind": r.kind,
            "wallet": r.wallet, "amount": r.amount, "ok": r.ok,
            "result_msg": r.result_msg, "path": r.path,
            "fingerprint_used": r.fingerprint_used, "proxy_used": r.proxy_used,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
