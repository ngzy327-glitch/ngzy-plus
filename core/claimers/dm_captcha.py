"""模块4 私信验证码：群内红包跳转 bot 私聊领取（wlqb 等）。

可共享的只有从群消息提取的 start_param。/start 后 bot 的私聊回执有两种形态，
本模块都兼容：
- A) 直接到账：bot 收到 /start 立即回 `🧧领取红包 +60.72 WLCOIN`，无需再解题
- B) 私聊出题：bot 先回算式 + callback 选项，需解题点按钮后才到账

流程：
1. 群消息含红包关键词 + bot URL 按钮（t.me/bot?start=xxx），无群内 callback 选项
2. 给 bot 发 /start xxx
3. 竞速等待：先到「到账回执」→ 直接成功(A)；先到「算式题」→ 解题点按钮(B)
"""
import asyncio
import logging
import time

from telethon import events
from telethon.tl import functions

from core.buttons import btn_text, btn_type, cb_data
from core.charset import MATH_RE, normalize_operand, solve_expr_with_buttons
from .base import BLOCKED_KW, EMPTY_KW, SUCCESS_KW, WRONG_KW, ClaimResult, extract_amount

log = logging.getLogger("core.dm_captcha")


def _parse_dm_quiz(msg) -> tuple[str, list[tuple[str, bytes]]] | None:
    """从私聊消息中提取算式；选项按钮可能为空（纯文本作答的算术题）。"""
    text = getattr(msg, "text", None) or getattr(msg, "raw_text", None) or ""
    m = MATH_RE.search(text)
    if not m:
        return None
    expr = m.group(0)
    buttons: list[tuple[str, bytes]] = []
    for row in getattr(getattr(msg, "reply_markup", None), "rows", None) or []:
        for btn in row.buttons:
            if btn_type(btn) == "callback":
                label = btn_text(btn).strip()
                if label:
                    buttons.append((label, cb_data(btn)))
    return expr, buttons


class DmCaptchaClaimer:
    """私信验证码领取器：群内触发 → 私聊解题。"""

    def __init__(self, client):
        self.client = client

    async def _submit_dm_answer(self, dm_msg, expr: str,
                                buttons: list[tuple[str, bytes]], tm: dict,
                                result_fut) -> ClaimResult:
        """解出算式并按题型提交：有选项→点按钮；无选项→把答案发成文本。"""
        btn_labels = [l for l, _ in buttons]
        answer, _ = solve_expr_with_buttons(expr, btn_labels)
        if answer is None:
            log.warning(f"无法解析私聊算式: {expr!r}")
            return ClaimResult(False, retryable=False)
        log.info(f"🧮 私聊验证: {expr} → {answer}")
        tm["solve"] = time.time()

        if not buttons:
            # 纯文本算术题：直接发送答案，等待 bot 的到账回执
            try:
                await self.client.send_message(dm_msg.sender_id, answer)
                tm["submit"] = time.time()
            except Exception as e:
                log.debug(f"私聊作答发送异常: {e}")
                return ClaimResult(False, retryable=True)
            status, dm_text = "timeout", ""
            try:
                status, dm_text = await asyncio.wait_for(result_fut, 15.0)
            except asyncio.TimeoutError:
                pass
            text = dm_text or ""
            amount = extract_amount(text)
            if status == "ok" or amount or any(k in text for k in SUCCESS_KW):
                tm["feedback"] = text
                log.info(f"💰 {text.strip()}")
                return ClaimResult(True, amount, "dm_captcha", retryable=False)
            if status in ("empty", "blocked"):
                return ClaimResult(False, amount, retryable=False)
            # 事件可能漏收：主动回查 bot 的最新回复（含被编辑的原题消息）
            try:
                msgs = await self.client.get_messages(dm_msg.sender_id, limit=8)
            except Exception:
                msgs = []
            tail = "\n".join(
                (m.text or "") for m in msgs
                if getattr(m, "id", 0) >= dm_msg.id and (m.text or "")
                and _parse_dm_quiz(m) is None
            ).strip()
            if tail:
                tm["feedback"] = tail
                amount = amount or extract_amount(tail)
                if any(k in tail for k in WRONG_KW):
                    log.warning(f"❌ 私聊验证码错误: {answer}")
                    return ClaimResult(False, amount, retryable=True)
                if any(k in tail for k in EMPTY_KW):
                    return ClaimResult(False, amount, retryable=False)
                if any(k in tail for k in BLOCKED_KW):
                    return ClaimResult(False, amount, retryable=False)
                if amount or any(k in tail for k in SUCCESS_KW):
                    log.info(f"💰 {tail.strip()}")
                    return ClaimResult(True, amount, "dm_captcha", retryable=False)
            return ClaimResult(False, retryable=True)

        # 选项题：匹配答案按钮后点击
        target_data = None
        answer_upper = answer.upper()
        for label, data in buttons:
            norm = normalize_operand(label).upper()
            if norm == answer_upper:
                target_data = data
                break
            if norm.lstrip("0") == answer_upper.lstrip("0") and answer_upper.lstrip("0"):
                target_data = data
                break
        if target_data is None:
            log.warning(f"答案 {answer} 不在私聊选项中: {[l for l, _ in buttons]}")
            return ClaimResult(False, retryable=False)

        try:
            peer = await self.client.get_input_entity(dm_msg.sender_id)
            res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=peer, msg_id=dm_msg.id, data=target_data))
            tm["submit"] = time.time()
            text = res.message or ""
        except Exception as e:
            log.debug(f"私聊点击异常: {e}")
            return ClaimResult(False, retryable=True)

        tm["feedback"] = text
        amount = extract_amount(text)
        if any(k in text for k in WRONG_KW):
            log.warning(f"❌ 私聊验证码错误: {answer}")
            return ClaimResult(False, amount, retryable=True)
        if any(k in text for k in EMPTY_KW):
            return ClaimResult(False, amount, retryable=False)
        if any(k in text for k in BLOCKED_KW):
            return ClaimResult(False, amount, retryable=False)
        if amount or any(k in text for k in SUCCESS_KW):
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "dm_captcha", retryable=False)

        # callback 无文本 → 等后续私聊到账反馈
        if not text:
            try:
                status, dm_text = await asyncio.wait_for(result_fut, 10.0)
            except asyncio.TimeoutError:
                status, dm_text = "timeout", ""
            amount = extract_amount(dm_text)
            if status == "ok":
                tm["amount"] = time.time()
                log.info(f"💰 {dm_text.strip()}")
                return ClaimResult(True, amount, "dm_captcha", retryable=False)
            if status in ("empty", "blocked"):
                return ClaimResult(False, amount, retryable=False)

        # 有回复但无法归类 → 视为到账
        if text:
            tm["amount"] = time.time()
            return ClaimResult(True, amount, "dm_captcha", retryable=False)
        return ClaimResult(False, retryable=True)

    async def claim_after_callback(self, bot, tm: dict) -> ClaimResult:
        """群内 callback 领取后，bot 私聊出算式题 → 解题点答案 → 等到账。

        用于携程等钱包：群内点「领取」callback 后，bot 不直接回金额，
        而是私聊发算式题（如 6x6=?）+ 选项按钮，需解题后才到账。
        bot 可以是 username（str）或已解析的 entity/InputPeer。
        """
        tm["mode"] = "dm_captcha"
        # bot 可能是 int id（红包消息的 via_bot）或 username；int 未缓存时直接监听 id，
        # 等私聊消息到达后再用 sender 解析 peer，避免 get_input_entity 失败。
        bot_id = bot if isinstance(bot, int) else None
        bot_entity = None
        try:
            bot_entity = await self.client.get_input_entity(bot)
        except Exception:
            if bot_id is None:
                raise
        if bot_id is None and bot_entity is not None:
            bot_full = await self.client.get_entity(bot_entity)
            bot_id = bot_full.id

        loop = asyncio.get_running_loop()
        captcha_fut: asyncio.Future = loop.create_future()
        result_fut: asyncio.Future = loop.create_future()

        async def _on_dm(ev):
            msg = ev.message
            quiz = _parse_dm_quiz(msg)
            if quiz and not captcha_fut.done():
                captcha_fut.set_result((msg, quiz))
                return
            text = msg.text or ""
            if not result_fut.done():
                if any(k in text for k in EMPTY_KW):
                    result_fut.set_result(("empty", text))
                elif any(k in text for k in BLOCKED_KW):
                    result_fut.set_result(("blocked", text))
                elif any(k in text for k in (*SUCCESS_KW, "🎉", "🧧")):
                    result_fut.set_result(("ok", text))

        self.client.add_event_handler(_on_dm, events.NewMessage(from_users=bot_id))
        try:
            # callback 已点击，直接等 bot 私聊回执（到账 or 算式题）
            done, pending = await asyncio.wait(
                {captcha_fut, result_fut}, timeout=18.0,
                return_when=asyncio.FIRST_COMPLETED)

            # A) 直接到账（无需解题）
            if result_fut in done:
                status, dm_text = result_fut.result()
                amount = extract_amount(dm_text)
                if status == "ok":
                    tm["submit"] = tm["amount"] = time.time()
                    log.info(f"💰 {dm_text.strip()}")
                    return ClaimResult(True, amount, "dm_captcha", retryable=False)
                if status in ("empty", "blocked"):
                    log.info(f"🈳 {dm_text.strip()}")
                    return ClaimResult(False, amount, retryable=False)

            # B) 私聊出题 → 走解题流程
            if captcha_fut not in done:
                log.debug("未收到私聊验证码/到账回执")
                return ClaimResult(False, retryable=True)
            dm_msg, (expr, buttons) = captcha_fut.result()
            tm["captcha_received"] = time.time()
            return await self._submit_dm_answer(dm_msg, expr, buttons, tm, result_fut)

        finally:
            self.client.remove_event_handler(_on_dm)

    async def claim(self, bot_username: str, start_param: str, tm: dict) -> ClaimResult:
        tm["mode"] = "dm_captcha"
        t0 = time.time()

        bot_entity = await self.client.get_input_entity(bot_username)
        bot_full = await self.client.get_entity(bot_entity)
        bot_id = bot_full.id
        log.info(f"🔎 私聊验证 [{bot_username}] bot_id={bot_id} 解析 {(time.time()-t0)*1000:.0f}ms")

        loop = asyncio.get_running_loop()
        captcha_fut: asyncio.Future = loop.create_future()
        result_fut: asyncio.Future = loop.create_future()
        unknown: list[str] = []      # 未识别的私聊文本（之后可能还有正式回执）
        unknown_timer = None

        def _settle_unknown():
            # 未识别文本后 2.5s 内没有更明确回执 → 以它收尾，不再干等
            if unknown and not result_fut.done() and not captcha_fut.done():
                result_fut.set_result(("unknown", unknown[-1]))

        async def _on_dm(ev):
            nonlocal unknown_timer
            msg = ev.message
            text = msg.text or ""
            el = time.time() - tm.get("start_sent", t0)
            log.info(f"📨 私聊消息 [{bot_username}] +{el:.1f}s: {text[:100]!r}")
            quiz = _parse_dm_quiz(msg)
            if quiz and not captcha_fut.done():
                captcha_fut.set_result((msg, quiz))
                return
            if result_fut.done():
                return
            # 顺序要紧：「已领取过红包」含「领取红包」，EMPTY/BLOCKED 必须先判
            if any(k in text for k in EMPTY_KW):
                result_fut.set_result(("empty", text))
            elif any(k in text for k in BLOCKED_KW):
                result_fut.set_result(("blocked", text))
            elif any(k in text for k in (*SUCCESS_KW, "🎉", "🧧")):
                result_fut.set_result(("ok", text))
            elif text.strip():
                unknown.append(text)
                if unknown_timer is not None:
                    unknown_timer.cancel()
                unknown_timer = loop.call_later(2.5, _settle_unknown)

        self.client.add_event_handler(_on_dm, events.NewMessage(from_users=bot_id))
        try:
            await self.client.send_message(bot_entity, f"/start {start_param}")
            tm["start_sent"] = time.time()
            log.info(f"📤 私聊验证 [{bot_username}] /start 已发送，等待回执…")

            # 竞速：到账回执 vs 私聊算式题，谁先来用谁
            done, pending = await asyncio.wait(
                {captcha_fut, result_fut}, timeout=6.0,
                return_when=asyncio.FIRST_COMPLETED)

            # A) 直接到账（无需解题）
            if result_fut in done:
                status, dm_text = result_fut.result()
                amount = extract_amount(dm_text)
                if status == "ok":
                    tm["submit"] = tm["amount"] = time.time()
                    log.info(f"💰 {dm_text.strip()}")
                    return ClaimResult(True, amount, "dm_captcha", retryable=False)
                if status in ("empty", "blocked"):
                    log.info(f"🈳 {dm_text.strip()}")
                    return ClaimResult(False, amount, retryable=False)
                if status == "unknown":
                    # bot 有回复但无法归类：带原文立刻收尾，报告可见真实原因
                    tm["submit"] = time.time()
                    tm["feedback"] = dm_text
                    log.info(f"❓ 私聊回执未识别 [{bot_username}]: {dm_text.strip()[:100]!r}")
                    return ClaimResult(False, amount, retryable=False)

            # B) 私聊出题 → 走解题流程
            if captcha_fut not in done:
                el = time.time() - tm["start_sent"]
                log.info(f"⏱️ 私聊验证超时 [{bot_username}] {el:.1f}s 内 bot 无响应")
                return ClaimResult(False, retryable=True)
            dm_msg, (expr, buttons) = captcha_fut.result()
            tm["captcha_received"] = time.time()
            log.info(f"🧮 私聊算式 [{bot_username}] +{(tm['captcha_received']-tm['start_sent'])*1000:.0f}ms: {expr}")
            return await self._submit_dm_answer(dm_msg, expr, buttons, tm, result_fut)

        finally:
            self.client.remove_event_handler(_on_dm)
            if unknown_timer is not None:
                unknown_timer.cancel()
