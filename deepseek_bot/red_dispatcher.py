"""red_dispatcher — FAST 快路径 vs AI 思考路径 分流器（2026-10-23）

职责: 红包进来时判断 red 原生能不能处理
  能处理 → 直接交给 grabber 走 claimers 快路径（毫秒级）
  不能处理 → 调 red_ai_solver 让 fasi AI 思考 → 产出决策 → 再交给 grabber 执行

分流点:
  1. direct / dm_captcha / webapp / fulilai → red 原生全支持 → FAST 路径
  2. captcha:
     a. solve_expr_with_buttons() 解得出 → FAST 路径（算式答案直接用）
     b. 解不出（None） → 检查 account.ai_enabled → True 走 AI / False 走 retryable=False 跳过
"""
import logging
import time

from .red_ai_solver import solve_redpacket

log = logging.getLogger("red.dispatcher")


async def dispatch_captcha(
    run,            # RunConfig（有 ai_enabled）
    chat_id: int,
    msg_id: int,
    expr: str,      # red 原生尝试解析的 captcha 表达式（解不出时为 None 或原文）
    buttons: list[tuple[str, bytes]],
    msg_text: str = "",  # 原始红包消息文本（AI 思考需要完整上下文）
    account_name: str = "",
) -> dict | None:
    """captcha 分流器 — red 解不出时调 AI。

    返回 dict（AI 决策） 或 None（不需要 AI，让调用方走原始 claimer）。
    不直接点按钮 — 只产决策，执行交给 grabber。
    """
    # 账号没开 AI → 跳过
    if not getattr(run, "ai_enabled", True):
        log.debug(f"🤖 AI 路径关闭 [{account_name}]")
        return None

    # 没有按钮也没法点
    if not buttons:
        return None

    log.info(f"🤖 captcha 分流器触发 [{account_name}]: expr={expr!r}, msg={msg_text[:80]!r}")
    decision = await solve_redpacket(
        question=msg_text or expr or "",
        buttons=buttons,
        account_name=account_name,
    )
    if decision:
        log.info(f"🤖 AI 路径产出决策 [{account_name}]: button[{decision['button_index']}] = {buttons[decision['button_index']][0]!r}")
    return decision
