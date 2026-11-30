"""超链验证红包领取器：群内文字超链 → bot 私聊 → 数字验证码按钮题 → 领取。

群里把「点击领取流水红包」做成蓝色文字超链：
    https://t.me/<bot>?start=rp361_10369459
点击后跳转 bot 私聊，bot 回一道题：
    🧧 红包领取验证
    红包个数：66
    已领取：51
    请选择正确的验证码 7216 领取红包
    [2696][3375] / [3146][7216] / [9566][2318]
本模块自动发 /start、读出验证码、点对应按钮，并等到账回执。

安全约束（用户要求：只对指定的几个 bot 生效）：
- bot 数字 ID 白名单由 core/link_verify_policy.py 从控制台热读；
- 解析出 bot_id 后先校验，不在白名单**绝不发 /start**（避免给陌生 bot 发消息被风控）；
- 答案不在按钮选项里时直接放弃，不瞎点。
"""
import asyncio
import logging
import re
import time
import unicodedata

from telethon import events
from telethon.tl import functions

from core import link_verify_policy
from core.buttons import btn_text, cb_data, iter_buttons
from .base import (BLOCKED_KW, EMPTY_KW, SUCCESS_KW, WRONG_KW, ClaimResult,
                   extract_amount, is_fail_marked)

log = logging.getLogger("core.link_verify")

# 「请选择正确的验证码 7216 领取红包」/「验证码：7216」/「正确的验证码为 7216」
_ANSWER_RE = re.compile(
    r"(?:验证码|驗證碼)\s*(?:[:：为為是]?\s*)?([0-9]{3,8})")
_QUIZ_RE = re.compile(r"(?:验证码|驗證碼|请选择|請選擇)")

_WARNED: set[int] = set()


def _norm_code(s) -> str:
    """数字验证码归一化：全角→半角、去空格/分隔符、去前导零。"""
    t = unicodedata.normalize("NFKC", str(s or "")).strip()
    t = re.sub(r"[\s\-_,，]", "", t)
    digits = "".join(ch for ch in t if ch.isdigit())
    return digits.lstrip("0") or "0"


def parse_verify_quiz(msg) -> tuple[str, list] | None:
    """从私聊消息解析 (答案, 按钮列表)；非验证题返回 None。

    按钮列表元素为 (label, callback_data|None)；callback_data 为 None 表示
    ReplyKeyboard 按钮，需要发送按钮文字而不是点 callback。
    """
    text = getattr(msg, "text", None) or getattr(msg, "raw_text", None) or ""
    if not _QUIZ_RE.search(text):
        return None
    m = _ANSWER_RE.search(text)
    if not m:
        return None
    answer = m.group(1)
    buttons = []
    for btn in iter_buttons(msg):
        label = btn_text(btn).strip()
        if label:
            buttons.append((label, cb_data(btn)))
    return answer, buttons


def _judge(text: str, tm: dict) -> ClaimResult:
    """把 bot 回执归类为 ClaimResult（验证题本身不会进这里）。"""
    tm["feedback"] = text or tm.get("feedback")
    amount = extract_amount(text)
    if any(k in text for k in WRONG_KW) or "验证码错误" in text or "驗證碼錯誤" in text:
        log.warning("❌ 超链验证：验证码答错")
        return ClaimResult(False, amount, retryable=False, error_reason="wrong_captcha")
    if is_fail_marked(text):
        return ClaimResult(False, amount, retryable=False)
    if any(k in text for k in EMPTY_KW):
        return ClaimResult(False, amount, retryable=False, error_reason="exhausted")
    if any(k in text for k in BLOCKED_KW):
        return ClaimResult(False, amount, retryable=False, error_reason="blocked")
    if amount or any(k in text for k in SUCCESS_KW):
        log.info(f"💰 超链验证领取成功: {text.strip()[:120]}")
        return ClaimResult(True, amount, "link_verify", retryable=False)
    # 有文本但归不了类：保守记为失败，不误报成功
    return ClaimResult(False, amount, retryable=False, error_reason="unknown_reply")


class LinkVerifyClaimer:
    """超链验证红包：/start → 私聊验证码按钮题 → 点答案 → 等到账。"""

    def __init__(self, client):
        self.client = client

    async def claim(self, bot_username: str, start_param: str, tm: dict) -> ClaimResult:
        tm["mode"] = "link_verify"
        t0 = time.time()

        # 1) 解析 bot 数字 ID，白名单硬校验（绝不向白名单外 bot 发 /start）
        try:
            bot_entity = await self.client.get_input_entity(bot_username)
            bot_full = await self.client.get_entity(bot_entity)
            bot_id = int(bot_full.id)
        except Exception as e:
            log.warning(f"超链验证：无法解析 bot @{bot_username}: {e}")
            return ClaimResult(False, retryable=False, error_reason="bot_resolve_failed")
        if not link_verify_policy.bot_allowed(bot_id, bot_username):
            if bot_id not in _WARNED:
                _WARNED.add(bot_id)
                log.info("⏭️ 超链验证：@%s 数字 ID=%s 不在控制台白名单，跳过（把 %s 填入控制台即启用）",
                         bot_username, bot_id, bot_id)
            return ClaimResult(False, retryable=False,
                               error_reason="link_verify_not_allowed")
        tm["bot_id"] = bot_id
        log.info(f"🔎 超链验证 @{bot_username} bot_id={bot_id} 解析 {(time.time()-t0)*1000:.0f}ms")

        loop = asyncio.get_running_loop()
        quiz_fut: asyncio.Future = loop.create_future()
        result_fut: asyncio.Future = loop.create_future()
        unknown: list[str] = []
        unknown_timer = None

        def _settle_unknown():
            if unknown and not result_fut.done() and not quiz_fut.done():
                result_fut.set_result(("unknown", unknown[-1]))

        async def _on_dm(ev):
            nonlocal unknown_timer
            msg = ev.message
            text = msg.text or ""
            quiz = parse_verify_quiz(msg)
            # 验证题优先：题干常含「领取红包」，绝不能被 SUCCESS_KW 误判成到账
            if quiz and not quiz_fut.done():
                quiz_fut.set_result((msg, quiz))
                return
            if quiz and quiz_fut.done():
                # 已提交答案后又收到/编辑出题目：只有明确答错才作为结果，其余忽略
                if not result_fut.done() and (
                        any(k in text for k in WRONG_KW)
                        or "验证码错误" in text or "驗證碼錯誤" in text):
                    result_fut.set_result(("wrong", text))
                return
            if result_fut.done() or not text.strip():
                return
            # 题干（含「请选择…验证码…领取红包」）即使没解析出答案也不能当到账
            if _QUIZ_RE.search(text) and ("验证码" in text or "驗證碼" in text):
                return
            # 明确的到账/失败回执：立刻判定，不等兜底定时器（绝对速度）
            if (any(k in text for k in WRONG_KW)
                    or "验证码错误" in text or "驗證碼錯誤" in text
                    or any(k in text for k in EMPTY_KW)
                    or any(k in text for k in BLOCKED_KW)
                    or is_fail_marked(text)
                    or extract_amount(text)
                    or any(k in text for k in SUCCESS_KW)):
                result_fut.set_result(("reply", text))
                return
            unknown.append(text)
            if unknown_timer is not None:
                unknown_timer.cancel()
            # 完全无法归类的文本：给验证题留足时间后才收尾
            unknown_timer = loop.call_later(2.0, _settle_unknown)

        self.client.add_event_handler(_on_dm, events.NewMessage(from_users=bot_id))
        self.client.add_event_handler(_on_dm, events.MessageEdited(from_users=bot_id))
        try:
            # 2) 等价于点击 t.me/<bot>?start=xxx：给 bot 发 /start <param>
            await self.client.send_message(bot_entity, f"/start {start_param}")
            tm["start_sent"] = time.time()
            log.info(f"📤 超链验证 @{bot_username} /start 已发送，等待验证题…")

            # 3) 竞速：验证题 vs 直接回执
            done, _ = await asyncio.wait(
                {quiz_fut, result_fut}, timeout=8.0,
                return_when=asyncio.FIRST_COMPLETED)
            if quiz_fut in done:
                dm_msg, (answer, buttons) = quiz_fut.result()
                tm["captcha_received"] = time.time()
                log.info(f"🧮 超链验证题 @{bot_username} 答案={answer} 按钮={[b[0] for b in buttons]}")
                return await self._submit(bot_entity, bot_id, dm_msg, answer,
                                          buttons, tm, result_fut)
            if result_fut in done:
                status, text = result_fut.result()
                # 只是无法归类的提示语（如「请使用下方菜单操作」）：再给题目一点时间，
                # 别把还在路上的验证题误判成领取失败
                if status == "unknown" and not quiz_fut.done():
                    try:
                        dm_msg, (answer, buttons) = await asyncio.wait_for(quiz_fut, 3.0)
                        tm["captcha_received"] = time.time()
                        return await self._submit(bot_entity, bot_id, dm_msg, answer,
                                                  buttons, tm, result_fut)
                    except asyncio.TimeoutError:
                        pass
                return _judge(text, tm)
            log.info(f"⏱️ 超链验证超时 @{bot_username}：8s 内 bot 无响应")
            return ClaimResult(False, retryable=True, error_reason="timeout")

        finally:
            # 不传 event 实例：Telethon 按「(event builder, callback)」配对移除，
            # 传入新建的 builder 会匹配不上，导致 handler 泄漏（参照 dm_captcha）
            self.client.remove_event_handler(_on_dm)
            if unknown_timer is not None:
                unknown_timer.cancel()

    async def _submit(self, bot_entity, bot_id, dm_msg, answer: str,
                      buttons: list, tm: dict, result_fut) -> ClaimResult:
        """答案匹配按钮 → 点 callback / 发键盘文字 → 等到账回执。"""
        target_data = None
        target_label = None
        want = _norm_code(answer)
        for label, data in buttons:
            if _norm_code(label) == want:
                target_label, target_data = label, data
                break
        if target_label is None:
            log.warning(f"⛔ 超链验证：答案 {answer} 不在按钮选项中 {[b[0] for b in buttons]}，放弃")
            return ClaimResult(False, retryable=False, error_reason="answer_not_in_options")

        try:
            if target_data:
                res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                    peer=bot_entity, msg_id=dm_msg.id, data=target_data))
                text = res.message or ""
            else:
                # ReplyKeyboard 按钮：点击等价于把按钮文字发给 bot
                await self.client.send_message(bot_entity, target_label)
                text = ""
            tm["submit"] = time.time()
        except Exception as e:
            log.warning(f"超链验证提交失败 @{bot_id}: {e}")
            return ClaimResult(False, retryable=True, error_reason="submit_failed")

        if text.strip():
            return _judge(text, tm)

        # callback / 键盘点击没有即时文本 → 等 bot 后续到账回执
        try:
            _, text = await asyncio.wait_for(result_fut, 10.0)
        except asyncio.TimeoutError:
            # 回查 bot 最近几条私聊（可能消息事件漏收）
            try:
                msgs = await self.client.get_messages(bot_entity, limit=6)
            except Exception:
                msgs = []
            text = "\n".join(
                (m.text or "") for m in msgs
                if (m.text or "") and not _QUIZ_RE.search(m.text or "")
            ).strip()
            if not text:
                log.info(f"⏱️ 超链验证 @{bot_id} 点击后 10s 无到账回执")
                return ClaimResult(False, retryable=True, error_reason="no_receipt")
        return _judge(text or "", tm)
