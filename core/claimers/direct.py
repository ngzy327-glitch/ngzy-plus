"""模块1 关键词领取：点击群内含关键词的 callback 按钮即到账，无验证码，最快路径。

跨账号共享：callback data 是固定 bytes，检测账号提取后所有账号共用，
其他账号无需 re-fetch 群消息，直接用 (chat_id, msg_id, data) 点击。

判定优先级：
1. EMPTY_KW / BLOCKED_KW 命中 → 失败（不重试）
2. 提取到金额 → 成功（兼容所有钱包）
3. SUCCESS_KW 命中 → 成功
4. 有回调文本但无法判定 → 视为成功（乐观策略，展示原文）
5. 无回调文本 → 可重试
"""
import logging
import time

from telethon.tl import functions
from telethon.tl.types import Message

from .base import (BLOCKED_KW, BUSY_KW, EMPTY_KW, PENDING_KW, SUCCESS_KW,
                   ClaimResult, extract_amount, is_already_claimed, is_fail_marked)

log = logging.getLogger("core.direct")

# 回执要求先去验证（如「🔐 请前往 @kpay 进行真人验证」）：不能算领取成功
VERIFY_KW = ("请前往", "请先", "私聊", "机器人验证", "真人验证", "验证后领取", "完成验证")

# 流水/门槛未达标（紫荆城等钱包会在回执里报「流水未达标，不能领取」，不能算成功）
TURNOVER_KW = ("未达标", "不能领取", "无法领取", "流水不足", "流水未", "不满足条件")

# 未知回执里只有带这些正向词才算到账（与 captcha 的 POSITIVE_KW 同口径），
# 避免把「这不是你的空投」这类拒绝文案当成功
POSITIVE_KW = ("恭喜", "获得", "到账", "到帳", "存入", "已发放", "已派发", "奖励")


# 点击前解析 chat → InputPeer 的缓存上限（群数量到上限后整体清空，避免无限增长）
_PEER_CACHE_MAX = 512


class DirectClaimer:
    def __init__(self, client):
        self.client = client
        self._peers: dict[int, object] = {}

    async def _input_peer(self, chat_id: int):
        """chat_id → InputPeer，命中缓存免去每次点击前的实体解析往返。"""
        peer = self._peers.get(chat_id)
        if peer is not None:
            return peer
        peer = await self.client.get_input_entity(chat_id)
        if len(self._peers) > _PEER_CACHE_MAX:
            self._peers.clear()
        self._peers[chat_id] = peer
        return peer

    async def claim(self, event, msg: Message, data: bytes, tm: dict) -> ClaimResult:
        """检测账号本地领取：复用 event 的 input_chat（最快，免解析 peer）。"""
        tm["mode"] = "direct"
        try:
            peer = await event.get_input_chat()
            res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=peer, msg_id=msg.id, data=data))
            tm["submit"] = time.time()
            text = res.message or ""
            url = getattr(res, "url", None) or ""
        except Exception as e:
            log.debug(f"直接领取异常: {e}")
            return ClaimResult(False, retryable=True)
        return self._judge(text, tm, url)

    async def claim_fast(self, chat_id: int, msg_id: int, data: bytes, tm: dict) -> ClaimResult:
        """跨账号快路径：仅凭 (chat_id, msg_id, data) 点击，不需要群消息对象。

        callback 只需 peer + msg_id + data，省去 get_messages 的 100-300ms 往返。"""
        tm["mode"] = "direct"
        try:
            peer = await self._input_peer(chat_id)
            res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=peer, msg_id=msg_id, data=data))
            tm["submit"] = time.time()
            text = res.message or ""
            url = getattr(res, "url", None) or ""
        except Exception as e:
            log.debug(f"直接领取异常(fast): {e}")
            return ClaimResult(False, retryable=True)
        return self._judge(text, tm, url)

    def _judge(self, text: str, tm: dict, url: str = "") -> ClaimResult:
        """统一判定 callback 反馈文本 → ClaimResult。

        部分钱包（如紫荆城）点击成功/失败都不回文字，而是返回一个 url
        （打开注册/网页），或者干脆空回执。不能把这些当成「未抢到」盲目重试。"""
        tm["feedback"] = text
        amount = extract_amount(text)

        # 1) 已被领完/门槛不满足 → 立即失败
        if any(k in text for k in EMPTY_KW):
            log.info(f"🈳 {text.strip()}")
            return ClaimResult(False, amount, retryable=False)
        # 整句只有「已领取」：红包已被领完/已领过
        if is_already_claimed(text):
            log.info(f"🈳 {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="exhausted")
        if any(k in text for k in BLOCKED_KW) or any(k in text for k in TURNOVER_KW):
            log.info(f"🚫 {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="blocked")

        # 2.5) 要求先去验证 → 未领取，不能按「非空文本」乐观判成功
        if any(k in text for k in VERIFY_KW):
            log.info(f"🔐 需先完成验证，本次未领取: {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="blocked")

        # 2.6) 机器人用 ❌/⛔/🚫 明确拒绝 → 同样不能乐观判成功
        if is_fail_marked(text):
            log.info(f"❌ 明确失败提示: {text.strip()}")
            return ClaimResult(False, amount, retryable=False, error_reason="blocked")

        # 2.7) 只是「获得红包资格，快去抢」→ 本次未到账，可再点一次
        if any(k in text for k in PENDING_KW):
            log.info(f"🎫 仅获得资格，本次未到账: {text.strip()}")
            return ClaimResult(False, amount, retryable=True, error_reason="blocked")

        # 2.8) 瞬时繁忙 → 稍后重试
        if any(k in text for k in BUSY_KW):
            log.info(f"⏳ 机器人繁忙，稍后重试: {text.strip()}")
            return ClaimResult(False, amount, retryable=True)

        # 2) 提取到金额 → 成功
        if amount:
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "direct", retryable=False)

        # 3) 关键词命中 → 成功
        if any(k in text for k in SUCCESS_KW):
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "direct", retryable=False)

        # 4) 未知文案只认正向词，避免把拒绝文案当成功
        if text and any(k in text for k in POSITIVE_KW):
            tm["amount"] = time.time()
            log.info(f"💰 {text.strip()}")
            return ClaimResult(True, amount, "direct", retryable=False)

        # 5) 有文字但无法判定 → 可重试（可能是未覆盖的拒绝/中间态）
        if text:
            log.info(f"❓ 回执无法判定: {text.strip()}")
            return ClaimResult(False, amount, retryable=True)

        # 5) 有链接无文字 → 要求打开网页/注册领取，不是「未抢到」，也不该重试
        if url:
            tm["feedback"] = f"需打开网页领取: {url}"
            log.info(f"🔗 无文字回执，机器人返回链接: {url}")
            return ClaimResult(False, retryable=False, error_reason="blocked")

        # 6) 空回执（部分钱包静默到账/静默拒绝）→ 不盲目重试，由上层查红包状态确认
        tm["feedback"] = "无回执（机器人未返回文字）"
        return ClaimResult(False, retryable=False, error_reason="no_feedback")
