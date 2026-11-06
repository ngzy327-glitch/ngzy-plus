"""红包模块开关路由：列表 / 切换 / 模块独立配置 / 模块运行状态。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import get_session
from ..models import User
from ..runner import runner
from ..schemas import ModuleBatchToggle, ModuleOut, ModuleUpdate
from ..settings_store import (
    MODULE_CONFIG_FIELDS,
    get_module_config,
    get_modules,
    modules_dict,
    update_module,
    update_module_config,
)

router = APIRouter(prefix="/api/modules", tags=["modules"])


def _require_admin(user: User):
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可修改模块配置")


@router.get("", response_model=list[ModuleOut])
async def list_modules(user: User = Depends(get_current_user),
                       s: AsyncSession = Depends(get_session)):
    return await get_modules(s)


@router.put("/{key}", response_model=ModuleOut)
async def toggle_module(key: str, body: ModuleUpdate,
                        user: User = Depends(get_current_user),
                        s: AsyncSession = Depends(get_session)):
    if key == "vbipay":
        # vbipay 仅对「管理员添加的账号」（source=manual）开放；
        # 自助购买/自动创建的账号一律未开放，前端点击会提示并自动弹回。
        if not (user.is_admin or (user.source or "") == "manual"):
            raise HTTPException(403, "暂时未开放")
    else:
        _require_admin(user)
    m = await update_module(s, key, body.enabled)
    if not m:
        raise HTTPException(404, "模块不存在")
    mods = await modules_dict(s)
    runner.hot_reload_settings(modules=mods)
    return m


@router.post("/batch")
async def batch_toggle_modules(body: ModuleBatchToggle,
                               user: User = Depends(get_current_user),
                               s: AsyncSession = Depends(get_session)):
    """一键全开/全关所有红包模块（保存后热推送到运行中 grabber）。"""
    if not user.is_admin:
        raise HTTPException(403, "仅管理员可批量操作")
    _require_admin(user)
    mods = await get_modules(s)
    for m in mods:
        m.enabled = body.enabled
    await s.commit()
    runner.hot_reload_settings(modules=await modules_dict(s))
    return {"ok": True, "count": len(mods), "enabled": body.enabled}


_SENSITIVE_MODULE_KEYS = {"vision_api_key", "vision_providers_json",
                          "capmonster_key", "twocaptcha_key"}


@router.get("/{key}/config")
async def read_module_config(key: str, user: User = Depends(get_current_user),
                             s: AsyncSession = Depends(get_session)):
    if key not in MODULE_CONFIG_FIELDS:
        raise HTTPException(404, "该模块无独立配置")
    fields = await get_module_config(s, key)
    if not user.is_admin:
        # 普通用户只读：按字段名打码，覆盖 JSON 里内嵌 api_key 的 textarea 字段
        fields = [{**f, "value": "***"} if f.get("key") in _SENSITIVE_MODULE_KEYS and f.get("value")
                  else f for f in fields]
    return fields


@router.put("/{key}/config")
async def write_module_config(key: str, body: dict,
                              user: User = Depends(get_current_user),
                              s: AsyncSession = Depends(get_session)):
    _require_admin(user)
    if key not in MODULE_CONFIG_FIELDS:
        raise HTTPException(404, "该模块无独立配置")
    await update_module_config(s, key, body)
    result = await get_module_config(s, key)
    cfg_vals = {f["key"]: f["value"] for f in result}
    runner.hot_reload_module_config(key, cfg_vals)

    # 福利来：实时调整 token 池参数
    if key == "fulilai":
        await _apply_pool_config(cfg_vals)

    return result


async def _apply_pool_config(cfg: dict):
    """保存福利来配置后立即应用 token 池参数（含 Key / 服务商热切换）。"""
    from core.claimers.fulilai import get_pool, pool_resize, pool_set_running
    try:
        size = int(cfg.get("pool_size") or "1")
    except (TypeError, ValueError):
        size = 1
    key = (cfg.get("capmonster_key") or "").strip()
    provider = (cfg.get("provider") or "").strip()
    if key:
        # 复用单例并就地更新 Key/服务商，正在运行的领取器无需重建
        get_pool(key, pool_size=size, provider=provider)
    else:
        pool_resize(size)
    enabled = cfg.get("pool_enabled", "1") != "0"
    await pool_set_running(enabled)


@router.get("/{key}/status")
async def module_status(key: str, user: User = Depends(get_current_user)):
    """模块运行状态（福利来=token 池状态，验证码=已识别字体数）。"""
    if key == "fulilai":
        from core.claimers.fulilai import pool_status
        return pool_status()
    if key == "captcha":
        from core.emoji_decoder import _count_glyphs
        return {"glyph_count": await _count_glyphs()}
    raise HTTPException(404, "该模块无运行状态")
