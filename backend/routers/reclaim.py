"""人工重领：映射库/规则更新后，对群内最近红包重新分发所有账号并回传识别结果。"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import get_current_user
from ..models import User
from ..runner import runner

log = logging.getLogger("backend.reclaim")
router = APIRouter(prefix="/api/reclaim", tags=["reclaim"])


class ReclaimReq(BaseModel):
    chat_id: int
    limit: int = 40          # 扫描最近多少条消息找红包
    max_packets: int = 2     # 最多重领几个红包（从新到旧）


@router.post("/latest")
async def reclaim_latest(body: ReclaimReq, user: User = Depends(get_current_user)):
    """仅管理员：重领指定群/频道最近的红包，返回算式识别与逐账号结果。"""
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可用")
    try:
        packets = await runner.reclaim_latest(body.chat_id, body.limit, body.max_packets)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.error(f"人工重领失败: {e}")
        raise HTTPException(500, f"重领失败: {e}")
    return {"packets": packets}


class VbipayProbeReq(BaseModel):
    account_id: int = Field(gt=0)
    url: str = Field(max_length=4096)


@router.post("/vbipay")
async def probe_vbipay(body: VbipayProbeReq, user: User = Depends(get_current_user)):
    """Submit this exact packet through one existing account; never scan or broadcast.

    This is a real claim, not a simulation. No sessions leave the server and no
    account is started, stopped, or removed from the whitelist by this endpoint.
    """
    import asyncio
    import time
    from types import SimpleNamespace
    from urllib.parse import urlparse
    from core.detector import find_vbipay

    if not user.is_admin:
        raise HTTPException(403, "仅管理员可用")
    if len(body.url) > 4096:
        raise HTTPException(400, "链接过长")
    try:
        parsed = urlparse(body.url)
    except ValueError:
        raise HTTPException(400, "链接无效")
    allowed = (parsed.scheme == "https" and parsed.hostname == "t.me"
               and parsed.path.lower() in ("/vbipaybot", "/vbipaybot/vpay")) or (
                   parsed.scheme == "https" and parsed.hostname == "mobile.vbipay.com"
                   and parsed.path in ("/activity/tg-red-packet/claim",
                                       "/activity/tg-red-packet/detail"))
    if not allowed or parsed.username or parsed.password or parsed.fragment:
        raise HTTPException(400, "仅支持 VBiPay 红包链接")
    try:
        if parsed.port not in (None, 443):
            raise ValueError()
    except ValueError:
        raise HTTPException(400, "链接端口无效")
    match = find_vbipay(SimpleNamespace(raw_text=body.url, text=body.url,
                                       entities=[], reply_markup=None))
    if not match:
        raise HTTPException(400, "无法识别红包单号")
    g = runner.grabber(body.account_id)
    if g is None or not runner.is_connected(body.account_id):
        raise HTTPException(409, "指定账号未运行或未连接")
    if not g.run.claim_enabled:
        raise HTTPException(409, "指定账号的领取开关已关闭")
    allowed_accounts = g.run.vbipay_accounts
    if allowed_accounts and body.account_id not in allowed_accounts:
        raise HTTPException(409, "指定账号不在 VBiPay 白名单")
    if not g.run.modules.get("vbipay", False):
        raise HTTPException(409, "指定账号的 VBiPay 领取器未启动")
    # Avoid creating a second browser while the account is already processing.
    if g._vbipay is not None and g._vbipay._claim_lock.locked():
        raise HTTPException(409, "指定账号正在处理另一条 VBiPay 红包")
    tm = {"detect": time.time(), "mode": "vbipay"}
    from core.claimers.base import ClaimResult
    result = ClaimResult(False, retryable=True, error_reason="试领未完成")
    try:
        ready = await asyncio.wait_for(g._ensure_browser(), 35)
        if not ready or g._vbipay is None:
            raise HTTPException(409, "账号浏览器未就绪")
        result = await asyncio.wait_for(g._vbipay.claim(match[1], tm, match[0]), 80)
        return {"account_id": body.account_id, "ok": result.ok,
                "amount": result.amount, "retryable": result.retryable,
                "step": tm.get("step"), "reason": result.error_reason,
                "trace": tm.get("trace", [])}
    except TimeoutError:
        tm["fail_reason"] = "试领超时，结果未确认；不要自动重复提交"
        result.error_reason = tm["fail_reason"]
        raise HTTPException(504, tm["fail_reason"])
    finally:
        tm["done"] = time.time()
        rp = SimpleNamespace(webapp_bot=match[0])
        try:
            await asyncio.wait_for(g._emit_webapp_log("单账号 VBiPay 试领", rp, result, tm), 5)
        except Exception:
            log.warning("单账号试领日志未保存 account_id=%s", body.account_id)
