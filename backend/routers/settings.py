"""系统配置路由：读取 / 更新（AI 模型、key、通知 bot、重试次数等）。
更新后自动热推送到运行中的 grabber，无需重启。

配置按归属分离：
- 管理员：全局配置（owner_id=None）；
- 子账户：自己的配置（首次读取/保存时复制管理员当前值作为初始策略），
  之后随意修改只影响自己的账号，不影响管理员或其他子账户。"""
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import get_session
from ..models import User
from ..runner import runner
from ..schemas import SettingsUpdate
from ..settings_store import (ensure_settings_seed, get_settings, parse_filter_settings,
                              parse_notify_primary_id, parse_wallet_whitelist,
                              update_settings)

router = APIRouter(prefix="/api/settings", tags=["settings"])

# 领取策略过滤相关的设置键（任一变更即整组重新解析热推送）
_FILTER_KEYS = {"filter_keywords", "filter_currency_mode", "filter_currencies",
                "filter_min_amounts", "filter_skip_conditions",
                "filter_block_wallets", "filter_block_tokens"}


# 仅管理员可见的敏感配置键：普通用户读取时一律打码，避免泄露第三方 API Key / Bot Token
_SENSITIVE_KEYS = {"vision_api_key", "vision_providers_json",
                   "notify_bot_token", "capmonster_key", "twocaptcha_key"}


def _owner(user: User) -> int | None:
    """配置归属：管理员用全局（None），子账户用自己的 user id。"""
    return None if user.is_admin else user.id


def _mask(data: dict, user: User) -> dict:
    """普通用户看不到第三方 Key / Bot Token（自己命名空间里也是打码显示）。"""
    if user.is_admin:
        return data
    data = dict(data)
    for k in _SENSITIVE_KEYS:
        if data.get(k):
            data[k] = "***"
    return data


@router.get("")
async def read_settings(user: User = Depends(get_current_user),
                        s: AsyncSession = Depends(get_session)):
    await ensure_settings_seed(s, user)
    return _mask(await get_settings(s, _owner(user)), user)


@router.put("")
async def write_settings(body: SettingsUpdate, user: User = Depends(get_current_user),
                         s: AsyncSession = Depends(get_session)):
    owner = _owner(user)
    await ensure_settings_seed(s, user)
    # 前端回传的打码占位值 "***" 原样忽略，避免把真实 Key 覆盖成星号
    data = {k: v for k, v in body.model_dump().items()
            if v is not None and v != "***"}
    await update_settings(s, data, owner)
    result = await get_settings(s, owner)

    # 热更新运行中的 grabber
    hot = {}
    if "notify_primary_id" in data:
        # 首要通知账号：保存后立即切换运行中账号的通知目标（按归属隔离）
        hot["notify_primary_id"] = parse_notify_primary_id(result)
    if "direct_keywords" in data:
        raw = data["direct_keywords"]
        hot["direct_keywords"] = [k.strip() for k in raw.split(",") if k.strip()]
    if "max_attempts" in data:
        try:
            hot["max_attempts"] = int(data["max_attempts"])
        except (TypeError, ValueError):
            pass
    if _FILTER_KEYS & data.keys():
        # 过滤配置整组解析（以保存后的全量设置为准，与 build_runconfig 同口径）
        hot.update(parse_filter_settings(result))
    if "wallet_whitelist" in data:
        # 钱包白名单热更新（识别放行；屏蔽策略/过滤仍然至上）
        hot["wallet_whitelist"] = parse_wallet_whitelist(result)
    if hot:
        # 只热推给同一归属的账号：管理员改动不影响子账户，反之亦然
        runner.hot_reload_settings(owner_id=owner, **hot)

    return _mask(result, user)
