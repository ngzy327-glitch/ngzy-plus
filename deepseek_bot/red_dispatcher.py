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
import re
import time

from .red_ai_solver import solve_redpacket

log = logging.getLogger("red.dispatcher")

# 归一化：去空白/零宽/装饰符，统一大写，便于问题与按钮文字的宽松匹配
_NOISE_RE = re.compile(r"[\s\u200b\u200c\u200d\ufeff@<>《》【】\[\]（）()「」\"'“”‘’#]")


def _norm(text: str) -> str:
    return _NOISE_RE.sub("", (text or "")).upper()


def match_qa_bank(run, question: str, buttons: list[tuple[str, bytes]]) -> dict | None:
    """答题库命中：问题包含关键词 → 用答案匹配按钮文字 → 返回决策（不调 AI）。

    答案优先精确匹配按钮，其次按钮文字包含答案（如按钮为「@NG99 官方」）。
    """
    bank = getattr(run, "qa_bank", None) or {}
    if not bank or not question or not buttons:
        return None
    q = _norm(question)
    if not q:
        return None

    for keyword, answers in bank.items():
        kw = _norm(keyword)
        if not kw or kw not in q:
            continue
        wanted = [_norm(a) for a in answers if _norm(a)]
        if not wanted:
            continue
        # 1) 精确匹配（忽略大小写/空格/装饰符）
        for i, (label, _) in enumerate(buttons):
            if _norm(label) in wanted:
                log.info(f"📚 答题库命中（精确）: {keyword!r} → button[{i}] {label!r}")
                return {"mode": "click_button", "button_index": i,
                        "reasoning": f"答题库命中：{keyword}"}
        # 2) 按钮文字包含答案
        for i, (label, _) in enumerate(buttons):
            lab = _norm(label)
            if any(w in lab for w in wanted):
                log.info(f"📚 答题库命中（包含）: {keyword!r} → button[{i}] {label!r}")
                return {"mode": "click_button", "button_index": i,
                        "reasoning": f"答题库命中：{keyword}"}
        log.warning(f"📚 答题库命中问题但按钮无答案: {keyword!r} 需要 {answers}，按钮={[b[0] for b in buttons]}")
    return None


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
    # 没有按钮也没法点
    if not buttons:
        return None

    # 0) 答题库优先：已知问题直接按答案点按钮，秒级完成，不调 AI
    # （不受 ai_enabled 影响——题库是确定性规则，不是 AI）
    bank_decision = match_qa_bank(run, msg_text or expr or "", buttons)
    if bank_decision:
        return bank_decision

    # 账号没开 AI → 跳过
    if not getattr(run, "ai_enabled", True):
        log.debug(f"🤖 AI 路径关闭 [{account_name}]")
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
