"""模块2 窗口验证码：群内消息 + 按钮选项，点对应按钮领取。

两类红包分开处理：
1) 算式验证码（X + Y = ?）：需要解题，答案对所有账号固定，
   经 Redis（rp_answer:{chat}:{msg}）跨账号共享，一个账号解出后其他账号复用。
   缓存值带 expr 指纹 —— 红包 bot 会编辑同一条消息轮换验证码，
   内容变了就不复用旧答案，避免拿上一轮的 6402 去点这一轮的 9130。
2) 明文固定验证码（「请选择正确的验证码 9130」）：答案直接写在文案里，
   detector 提取的 expr 本身就是答案，**不需要计算、不需要共享缓存**，
   每个账号直接用它点按钮即可。这类红包没用到 emoji 映射，
   匹配失败时静默弃领，绝不推「emoji 映射异常」告警（那是算式红包专用）。

按钮 callback data 固定，其他账号无需 re-fetch 群消息，直接点击。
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

# 算式特征字符：含运算符 / 等号 / 问号 → 需要计算。
# 明文固定验证码（9130 / ABC / hsns）不含这些字符，expr 本身就是答案。
_CALC_CHARS = set("+-−×✖*/÷＋－＊／=＝?？")


def _is_calc_expr(expr: str) -> bool:
    """expr 是否为需要计算的算式（X + Y = ? / A + B = ?）。

    detector 对「请选择正确的验证码 9130」提取出的 expr 是纯数字串 9130，
    没有运算符也没有 = ?，属于明文固定验证码，不需要解题。
    """
    return any(ch in _CALC_CHARS for ch in (expr or ""))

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
        btn_labels = [l for l, _ in buttons]
        ans_key = f"rp_answer:{chat_id}:{msg_id}"

        # 区分算式红包与明文固定验证码：后者答案就在文案里，不需要计算，
        # 也不需要跨账号共享答案。红包 bot 会编辑同一条消息轮换验证码
        # （9130 → 6402 …），若按 chat:msg 缓存答案，旧答案会被复用到新
        # 验证码的按钮上，导致「答案不在选项中」的误判与误报告警。
        calc = _is_calc_expr(expr)
        is_plain = not calc and not emoji_answer
        answer = None

        if emoji_answer:
            # 汤臣钱包 emoji 验证码：答案直接由 detector 从备注提取，无需解题
            answer = emoji_answer
            log.info(f"🔑 emoji 验证码答案: {answer}")
        elif is_plain:
            # 固定格式验证码：expr 归一化后就是答案，不读不写答案缓存
            answer = _normalize_operand(expr).upper()
            if not answer:
                log.warning(f"无法解析固定验证码: {expr!r}")
                return ClaimResult(False, retryable=False)
            log.info(f"🔑 固定验证码（无需计算）: {answer}")
        else:
            # 算式红包：答案缓存带 expr 指纹，内容变了就不复用旧答案
            try:
                from core import cache
                cached = await cache.get(ans_key)
                if cached:
                    saved_expr, sep, saved_ans = cached.partition("\t")
                    if sep and saved_expr == expr and saved_ans:
                        answer = saved_ans
                        log.info(f"♻️ 复用答案 {answer}（{expr}）")
            except Exception:
                pass
            if answer is None:
                answer, corrections = solve_expr_with_buttons(expr, btn_labels)
                if answer is None:
                    # 算式解不出（emoji 未解码 / 操作数异常）→ 弃领并推映射告警
                    log.warning(f"无法解析算式: {expr!r}")
                    await _alert_emoji_issue(
                        chat_id, msg_id, expr, "", buttons,
                        "算式无法解析（emoji 映射缺失或操作数未解码）")
                    return ClaimResult(False, retryable=False,
                                       error_reason="emoji_map_missing")
                if corrections:
                    tm["corrections"] = corrections
                try:
                    from core import cache
                    await cache.set(ans_key, f"{expr}\t{answer}", ex=60)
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
            if is_plain:
                # 固定格式验证码：没经过解题、没用到 emoji 映射，按钮里没有它
                # 通常是按钮已刷新或文案提取偏差，补映射也没用 → 静默弃领，
                # 不点按钮、不重试、不推「emoji 映射异常」告警（避免误报）。
                log.warning(f"固定验证码 {answer} 不在选项中: {[l for l, _ in buttons]}")
                tm["feedback"] = (f"固定验证码「{answer}」不在按钮选项中"
                                  "（按钮可能已刷新），已放弃领取")
                return ClaimResult(False, retryable=False,
                                   error_reason="plain_captcha_mismatch")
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
            # 回执明确答错。按用户要求不再重识别/重试，弃领。
            # 算式红包 = emoji 映射多半有误 → 推红包链接等人工补映射；
            # 固定验证码 = 按钮刷新/文案偏差，补映射没用 → 静默，不误报。
            log.warning(f"❌ 验证码错误，答案 {answer} 有误，放弃领取")
            if not is_plain:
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
                               error_reason=("plain_captcha_mismatch" if is_plain
                                             else "emoji_map_missing"))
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
