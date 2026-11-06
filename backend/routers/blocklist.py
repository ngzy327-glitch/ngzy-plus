"""屏蔽规则路由：群组 / 频道 / 用户 / 机器人 黑名单 + 私信总开关。

命中屏蔽的红包来源会在 grabber 早期被直接忽略（不检测 / 不领取 / 不通知 / 不广播）。
增删改后热推送到运行中 grabber，无需重启。

策略按归属分离：
- 管理员：全局策略（owner_id = NULL），作用于管理员自己的账号；
- 子账户：自己的策略（owner_id = user.id），只作用于自己的账号。
  首次使用时把管理员当前策略复制一份作为初始策略（此后可随意改，互不影响）。
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import get_session
from ..models import BlockRule, User
from ..runner import runner
from ..schemas import BlockPrivateUpdate, BlockRuleIn, BlockRuleOut
from ..settings_store import (block_private_key, ensure_block_seed, get_settings,
                              update_settings)

log = logging.getLogger("backend.blocklist")
router = APIRouter(prefix="/api/blocklist", tags=["blocklist"])

_VALID_TYPES = {"group", "channel", "user", "bot"}


def _owner(user: User) -> int | None:
    """屏蔽策略归属：管理员用全局（None），子账户用自己的 user id。"""
    return None if user.is_admin else user.id


async def _hot_reload():
    """按策略归属重新装载并热推送到运行中 grabber。"""
    await runner.hot_reload_blocklist()


@router.get("")
async def list_rules(user: User = Depends(get_current_user),
                     s: AsyncSession = Depends(get_session)):
    await ensure_block_seed(s, user)
    owner = _owner(user)

    # 子账户开启「使用管理员策略」时，读取管理员规则（只读）
    use_admin = False
    if owner is not None:
        gs_own = await get_settings(s, owner)
        use_admin = (gs_own.get("use_admin_blocklist") or "0") == "1"
        if use_admin:
            owner = None  # 切换到管理员策略

    q = select(BlockRule).order_by(desc(BlockRule.created_at))
    q = q.where(BlockRule.owner_id.is_(None)) if owner is None \
        else q.where(BlockRule.owner_id == owner)
    rows = (await s.execute(q)).scalars().all()
    # 按归属读取：管理员取全局 block_private，子账户取 block_private:{uid}
    gs = await get_settings(s, owner)
    counts = {t: 0 for t in _VALID_TYPES}
    for r in rows:
        if r.target_type in counts:
            counts[r.target_type] += 1
    return {
        "rules": [BlockRuleOut.model_validate(r).model_dump(mode="json") for r in rows],
        "block_private": (gs.get("block_private") or "0") == "1",
        "counts": counts,
        "scope": "global" if owner is None else "own",
        "use_admin": use_admin,
    }


@router.post("")
async def add_rule(body: BlockRuleIn, user: User = Depends(get_current_user),
                   s: AsyncSession = Depends(get_session)):
    await ensure_block_seed(s, user)
    owner = _owner(user)

    # 子账户使用管理员策略时禁止添加
    if owner is not None:
        gs = await get_settings(s, owner)
        if (gs.get("use_admin_blocklist") or "0") == "1":
            raise HTTPException(400, "正在使用管理员屏蔽策略，请先切换到自定义模式再添加")
    if body.target_type not in _VALID_TYPES:
        raise HTTPException(400, "屏蔽类型不合法（应为 群组/频道/用户/机器人）")
    if body.target_id is None or (isinstance(body.target_id, str) and not body.target_id.strip()):
        raise HTTPException(400, "缺少屏蔽目标 ID")

    target_id = body.target_id
    target_name = body.target_name

    # 所有类型：若填的是 @用户名（字符串），统一解析为数字 ID 后存储
    if isinstance(target_id, str) and target_id.strip().startswith("@"):
        resolved = await runner.resolve_username(target_id)
        if resolved is None:
            raise HTTPException(
                400,
                f"无法解析用户名 {target_id}：请确认用户名正确，且至少有一个账号处于监听状态")
        target_id, resolved_name = resolved
        if not target_name:
            target_name = resolved_name or target_id.strip().lstrip("@")

    # 到此 target_id 必须是数字（用户/机器人正数，群/频道负数）
    try:
        target_id = int(target_id)
    except (TypeError, ValueError):
        raise HTTPException(400, "目标 ID 格式不合法，应为数字 ID 或 @用户名")

    # 群组 / 频道：必须是负数
    if body.target_type in ("group", "channel") and target_id >= 0:
        raise HTTPException(400, "群组/频道 ID 必须为负数（如 -100xxxx），或填写 @用户名")

    existing_q = select(BlockRule).where(
        BlockRule.target_type == body.target_type,
        BlockRule.target_id == int(target_id))
    existing_q = existing_q.where(BlockRule.owner_id.is_(None)) if owner is None \
        else existing_q.where(BlockRule.owner_id == owner)
    existing = (await s.execute(existing_q)).scalars().first()
    if existing:
        existing.target_name = target_name or existing.target_name
        if body.note is not None:
            existing.note = body.note
        row = existing
    else:
        row = BlockRule(owner_id=owner, target_type=body.target_type,
                        target_id=int(target_id), target_name=target_name, note=body.note)
        s.add(row)
    await s.commit()
    await s.refresh(row)
    await _hot_reload()
    return BlockRuleOut.model_validate(row).model_dump(mode="json")


@router.delete("/{rule_id}")
async def remove_rule(rule_id: int, user: User = Depends(get_current_user),
                      s: AsyncSession = Depends(get_session)):
    owner = _owner(user)

    # 子账户使用管理员策略时禁止删除
    if owner is not None:
        gs = await get_settings(s, owner)
        if (gs.get("use_admin_blocklist") or "0") == "1":
            raise HTTPException(400, "正在使用管理员屏蔽策略，请先切换到自定义模式再删除")
    row = await s.get(BlockRule, rule_id)
    if not row or row.owner_id != owner:
        raise HTTPException(404, "屏蔽规则不存在")
    await s.delete(row)
    await s.commit()
    await _hot_reload()
    return {"ok": True}


@router.put("/private")
async def set_private(body: BlockPrivateUpdate, user: User = Depends(get_current_user),
                      s: AsyncSession = Depends(get_session)):
    await ensure_block_seed(s, user)
    owner = _owner(user)
    await update_settings(s, {block_private_key(owner): "1" if body.enabled else "0"})
    await _hot_reload()
    return {"ok": True, "block_private": body.enabled}


@router.get("/use-admin")
async def get_use_admin(user: User = Depends(get_current_user),
                        s: AsyncSession = Depends(get_session)):
    """子账户查询是否使用管理员屏蔽策略。"""
    if user.is_admin:
        return {"use_admin": False, "is_admin": True}
    gs = await get_settings(s, user.id)
    return {"use_admin": (gs.get("use_admin_blocklist") or "0") == "1", "is_admin": False}


@router.put("/use-admin")
async def set_use_admin(body: dict, user: User = Depends(get_current_user),
                        s: AsyncSession = Depends(get_session)):
    """子账户切换是否使用管理员屏蔽策略。"""
    if user.is_admin:
        raise HTTPException(400, "管理员无需切换")
    enabled = body.get("enabled", False)
    # 走 u{uid}: 前缀命名空间：get_settings 只映射该形式；
    # 冒号后缀键会被 update_settings 的 SETTING_KEYS 白名单静默丢弃
    await update_settings(s, {"use_admin_blocklist": "1" if enabled else "0"},
                          owner_id=user.id)
    await _hot_reload()
    return {"ok": True, "use_admin": enabled}
