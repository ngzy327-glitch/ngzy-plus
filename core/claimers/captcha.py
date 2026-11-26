"""模块2 窗口验证码：群内消息含算式，按钮是选项，解题后点对应按钮。

okpay / kkpay / wlqb 等钱包的群内算式验证码（X + Y = ?），答案对所有账号固定。
跨账号共享：
- 答案经 Redis（rp_answer:{chat}:{msg}）共享，一个账号解出后其他账号直接复用
- 按钮 callback data 固定，其他账号无需 re-fetch 群消息，直接点击

字符归一化、算式求解等通用逻辑见 core/charset.py。
"""
import logging
import time

from telethon.tl import functions
from telethon.tl.types import Message

from core.charset import (
    buttons_are_digit,
    normalize_operand,
    solve_expr_with_buttons,
)
from core.notifier import notify_emoji_issue
from .base import (BLOCKED_KW, EMPTY_KW, PENDING_KW, SUCCESS_KW, WRONG_KW,
                   ClaimResult, extract_amount, is_already_claimed, is_fail_marked)


async def _alert_emoji_issue(chat_id, msg_id, expr, answer, buttons, reason):
    """映射异常告警：只记日志，任何失败都不影响领取主流程。"""
    try:
        await notify_emoji_issue(
            chat_id, msg_id, expr=expr, answer=answer,
            options=[l for l, _ in buttons], reason=reason)
    except Exception as e:
        log.debug(f"emoji 映射告警失败: {e}")

log = logging.getLogger("core.captcha")

# 向后兼容：外部模块 import 的旧名称
_normalize_operand = normalize_operand
_buttons_are_digit = buttons_are_digit

# 未知文案的正向词：只有带这些词才按成功处理
POSITIVE_KW = ("恭喜", "获得", "到账", "到帳", "存入", "已发放", "已派发", "奖励")

# 非红包回执：设置/更改类动作成功（改币种、改参数、改资料），不是红包到账
_NOT_REDPACKET_KW = ("更改成功", "修改成功", "保存成功", "设置成功", "更换成功",
                     "已更改", "已修改", "已设置", "已保存", "更新成功")


class CaptchaClaimer:
    def __init__(self, client):
        self.client = client

    async def claim(
        self,
        event,
        msg: Message,
        expr: str,
        buttons: list[tuple[str, bytes]],
        tm: dict,
        emoji_answer: str | None = None,
    ) -> ClaimResult:
        """检测账号本地领取：复用 event 的 input_chat（最快，免解析 peer）。"""
        return await self._do_claim(msg.chat_id, msg.id, expr, buttons, tm, event=event,
                                    emoji_answer=emoji_answer)

    async def claim_fast(
        self,
        chat_id: int,
        msg_id: int,
        expr: str,
        buttons: list[tuple[str, bytes]],
        tm: dict,
        emoji_answer: str | None = None,
    ) -> ClaimResult:
        """跨账号快路径：仅凭 (chat_id, msg_id, 算式, 按钮) 领取，不需要群消息对象。

        答案走 Redis 共享，按钮 data 已在 rp 中，省去 get_messages 往返。"""
        return await self._do_claim(chat_id, msg_id, expr, buttons, tm, event=None,
                                    emoji_answer=emoji_answer)

    async def _do_claim(self, chat_id, msg_id, expr, buttons, tm, event=None,
                        emoji_answer: str | None = None) -> ClaimResult:
        tm["mode"] = "captcha"

        # 验证码答案共享：同一红包其他账号已解出 → 直接用，跳过解题
        ans_key = f"rp_answer:{chat_id}:{msg_id}"
        answer = None
        try:
            from core import cache
            answer = await cache.get(ans_key)
        except Exception:
            pass

        if emoji_answer:
            # 汤臣钱包 emoji 验证码：答案直接由 detector 从备注提取，无需解题
            answer = emoji_answer
            log.info(f"🔑 emoji 验证码答案: {answer}")
        elif answer:
            log.info(f"♻️ 复用答案 {answer}（{expr}）")
        else:
            btn_labels = [l for l, _ in buttons]
            answer, corrections = solve_expr_with_buttons(expr, btn_labels)
            if answer is None:
                # 不是算式 → 消息直接给出答案（如"验证码 1390"、"验证码 ABC"）
                # expr 本身就是答案，归一化后直接使用
                plain_answer = _normalize_operand(expr).upper()
                if plain_answer:
                    answer = plain_answer
                    log.info(f"🔑 明文验证码答案: {answer}")
                else:
                    log.warning(f"无法解析算式: {expr!r}")
                    return ClaimResult(False, retryable=False)
            if corrections:
                tm["corrections"] = corrections
            # 解出的答案存 Redis 供其他账号复用
            try:
                from core import cache
                await cache.set(ans_key, answer, ex=60)
            except Exception:
                pass
            log.info(f"🧮 {expr} → {answer}")

        tm["solve"] = time.time()

        # 匹配按钮：emoji 答案直接按原文匹配；数字/字母答案走归一化匹配
        target_data = None
        if emoji_answer:
            for label, data in buttons:
                if label == emoji_answer:
                    target_data = data
                    break
        else:
            # 两轮匹配：先全表精确匹配，再去前导零匹配，避免靠前的按钮的模糊匹配
            # 抢先于靠后按钮的精确匹配（如按钮 [7, 007]、答案 007）。
            answer_upper = answer.upper()
            norm_buttons = [(_normalize_operand(l).upper(), d) for l, d in buttons]
            for norm_label, data in norm_buttons:
                if norm_label == answer_upper:
                    target_data = data
                    break
            if target_data is None:
                stripped = answer_upper.lstrip("0")
                if stripped:
                    for norm_label, data in norm_buttons:
                        if norm_label.lstrip("0") == stripped:
                            target_data = data
                            break

        if target_data is None:
            # 算出了答案，但按钮里没有它 —— 通常是 emoji 映射库缺字符/映射错误，
            # 导致解码出的算式操作数不对。绝不盲点、不交给 AI 乱猜，直接弃领并
            # 把红包链接推给管理员补映射，补完用「重领」指令再领。
            log.warning(f"答案 {answer} 不在选项中: {[l for l, _ in buttons]}")
            tm["feedback"] = f"答案 {answer} 不在选项中（疑似 emoji 映射缺失/错误）"
            await _alert_emoji_issue(
                chat_id, msg_id, expr, answer, buttons,
                f"算出的答案「{answer}」不在按钮选项中（emoji 映射缺失或错误）")
            return ClaimResult(False, retryable=False, error_reason="emoji_map_missing")

        # 防御：设置类回调（币种切换/改参数）不是红包，绝不点击。
        # 这类按钮的短字母标签易被当成验证码答案，点下去只会「✅ 更改成功」。
        from core.detector import _is_setting_callback
        if _is_setting_callback(target_data):
            log.warning(f"⛔ 疑似设置类按钮（非红包），跳过点击: {answer}")
            tm["feedback"] = "设置类按钮，非红包"
            return ClaimResult(False, retryable=False, error_reason="not_red_packet")

        try:
            if event is not None:
                peer = await event.get_input_chat()
            else:
                peer = await self.client.get_input_entity(chat_id)
            res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=peer, msg_id=msg_id, data=target_data))
            tm["submit"] = time.time()
            text = res.message or ""
        except Exception as e:
            log.debug(f"验证码领取异常: {e}")
            return ClaimResult(False, retryable=True)

        tm["feedback"] = text
        amount = extract_amount(text)

        if any(k in text for k in WRONG_KW):
            # 回执明确答错 = emoji 映射多半有误。按用户要求不再重识别/重试：
            # 弃领 + 推红包链接，等人工补完映射后用「重领」指令再领。
            log.warning(f"❌ 验证码错误，答案 {answer} 有误，放弃领取并通知补映射")
            try:
                from core import cache
                await cache.delete(ans_key)
            except Exception:
                pass
            await _alert_emoji_issue(
                chat_id, msg_id, expr, answer, buttons,
                f"点按钮后回执提示验证错误（答案 {answer}，emoji 映射可能错误）")
            # 不设置 tm["wrong_captcha"]，避免检测账号重新识别后空转重试
            return ClaimResult(False, amount, retryable=False,
                               error_reason="emoji_map_missing")
        # 设置/更改类回执（改币种、改参数）不是红包到账：不能因含「成功」判成功
        if any(k in text for k in _NOT_REDPACKET_KW):
            log.info(f"⛔ 非红包回执: {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="not_red_packet")
        if any(k in text for k in EMPTY_KW):
            log.info(f"🈳 {text.strip()}")
            return ClaimResult(False, amount, retryable=False)
        # 整句只有「已领取」：红包已被领完/已领过，不是本次到账
        if is_already_claimed(text):
            log.info(f"🈳 {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="exhausted")
        if any(k in text for k in BLOCKED_KW):
            log.info(f"🚫 {text.strip()}")
            return ClaimResult(False, amount, retryable=False)
        # 机器人用 ❌/⛔/🚫 明确拒绝 → 不能按「非空文本」乐观判成功
        if is_fail_marked(text):
            log.info(f"❌ 明确失败提示: {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="blocked")
        if amount:
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "captcha", retryable=False)
        if any(k in text for k in SUCCESS_KW):
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "captcha", retryable=False)
        # 只是「获得红包资格」→ 本次未到账，可再点一次
        if any(k in text for k in PENDING_KW):
            log.info(f"🎫 仅获得资格，本次未到账: {text.strip()}")
            return ClaimResult(False, amount, retryable=True, error_reason="blocked")
        # 未知文案只认正向词，避免把「你不在群组内」这类中性/含糊回执当成功
        if text and any(k in text for k in POSITIVE_KW):
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "captcha", retryable=False)

        return ClaimResult(False, amount, retryable=False)
