"""人工重领：映射库/规则更新后，对群内最近红包重新分发所有账号并回传识别结果。"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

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
