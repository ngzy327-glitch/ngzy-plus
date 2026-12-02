"""九社德州（@JSDZgameBot / bot_id=9052688263）专属极速领取器。

红包形态：bot 直发群消息，卡上「领取红包」callback 按钮，38 份常在 5 秒内
被 5 群广播的几十个账号抢光（如 2026-12-01 15:43 长安不夜城那一波）。
这类秒杀包唯一的胜负手是「尽早点下第一次」：抢光后 bot 直接回「未抢到」，
callback 超时则说明已被 Telegram/bot 限流，再等 12 秒也不会变成到账。

与通用 direct 链路（core/claimers/direct.py）的区别：

1. 单次 GetBotCallbackAnswerRequest，短超时（默认 3.5s，落在秒杀窗口内）；
2. **结果一律终态 retries=False**——绝不重试。实盘通用链路里「共 24.46s」
   就是 callback 超时后 retryable=True 触发 12s×2 重试 + 1s 静默到账回查；
3. 不做静默到账确认（1s sleep + 二次 get_messages）、不做私聊验证探测、
   不做 XCQB 四选一 / AI 解题——这些对「点一下即定生死」的秒杀包全是无效开销；
4. 专用判定关键词：抢光/未抢到/已领完 → exhausted；注册/登录/流水/资格
   → blocked；金额/到账 → 成功；其余（含空回执、「一键注册」url）→ 终态
   失败，绝不乐观猜成功（避免「☑️注册成功」被误判成领取到账）；
5. 预解析 peer：检测账号复用 event.get_input_chat()（0 往返），跨账号走
   实例级 InputPeer 缓存（同群后续红包 0 往返）。

注意：Telegram ↔ bot 的 callback RPC 往返（实测 1.1~2.2s）是物理下限，
脚本压不掉；本链路能压掉的是 RPC 之后那 20 多秒的无效等待，以及把
「第一次点击」尽量提前（不 re-fetch 群消息、不做成员身份 RPC 阻塞）。
"""
import asyncio
import logging
import time

from telethon.tl import functions

from .base import ClaimResult, extract_amount, is_fail_marked

log = logging.getLogger("core.jsdz")

# 终态失败：抢光/领完/手慢（不再重试，秒杀包重试无意义）
_JSDZ_EXHAUSTED = (
    "未抢到", "未搶到", "没抢到", "沒搶到",
    "已抢光", "已搶光", "已抢完", "已搶完",
    "已领完", "已領完", "红包已领完", "紅包已領完",
    "已被领完", "已被領完", "领取过了", "領取過了",
    "手慢", "已过期", "已過期", "已结束", "已結束", "领完", "領完",
)

# 资格/门槛不满足（九社及同类游戏 bot 常见）：注册/登录、流水、首充、VIP
_JSDZ_BLOCKED = (
    "一键注册", "一鍵註冊", "请先注册", "請先註冊", "注册后", "註冊後",
    "请先登录", "請先登入", "需注册", "需註冊",
    "流水不足", "流水未", "暂不符合", "暫不符合", "不符合领取", "不符合領取",
    "条件不满足", "條件不滿足", "未达标", "未達標", "首充", "仅限", "僅限",
    "积分不足", "積分不足", "还差", "還差", "门槛", "門檻",
)

# 明确到账（不含裸「成功」，避免「注册成功」误判）
_JSDZ_SUCCESS = (
    "领取成功", "領取成功", "抢到了", "搶到了", "抢到", "搶到",
    "领到了", "領到了", "到账", "到帳", "已存入", "已发放", "已派发",
    "获得", "獲得", "恭喜", "奖励", "獎勵",
)

_PEER_CACHE_MAX = 512
_DEFAULT_TIMEOUT = 3.5  # 秒杀窗口内；bot 正常回执 1.1~2.2s，超时即判限流


class JsdzClaimer:
    """九社德州专属极速领取器：单次点击、短超时、专用判定、绝不重试。"""

    def __init__(self, client, timeout: float = _DEFAULT_TIMEOUT):
        self.client = client
        try:
            self.timeout = float(timeout)
        except (TypeError, ValueError):
            self.timeout = _DEFAULT_TIMEOUT
        if self.timeout <= 0 or self.timeout > 12:
            self.timeout = _DEFAULT_TIMEOUT
        self._peers: dict[int, object] = {}

    async def _input_peer(self, chat_id: int):
        """chat_id → InputPeer，命中实例缓存免去点击前的实体解析往返。"""
        peer = self._peers.get(chat_id)
        if peer is not None:
            return peer
        peer = await asyncio.wait_for(self.client.get_input_entity(chat_id), 5)
        if len(self._peers) > _PEER_CACHE_MAX:
            self._peers.clear()
        self._peers[chat_id] = peer
        return peer

    def prime_peer(self, chat_id: int, peer) -> None:
        """检测账号把 event.get_input_chat() 的结果回填缓存（0 解析复用）。"""
        if chat_id and peer is not None:
            if len(self._peers) > _PEER_CACHE_MAX:
                self._peers.clear()
            self._peers[chat_id] = peer

    async def claim(self, event, msg, data: bytes, tm: dict) -> ClaimResult:
        """检测账号本地领取：复用 event 的 input_chat（免解析 peer，最快）。"""
        tm["mode"] = "direct"  # 报告沿用 direct 的「响应·领取·共」模板
        chat_id = getattr(msg, "chat_id", 0)
        try:
            peer = await asyncio.wait_for(event.get_input_chat(), 5)
        except Exception as e:
            log.debug(f"九社德州 input_chat 解析失败，回退实体缓存: {e}")
            try:
                peer = await self._input_peer(chat_id)
            except Exception:
                return self._terminal(tm, "peer_resolve_failed", "无法解析群实体")
        self.prime_peer(chat_id, peer)
        return await self._click(peer, msg.id, data, tm)

    async def claim_fast(self, chat_id: int, msg_id: int, data: bytes,
                         tm: dict) -> ClaimResult:
        """跨账号快路径：仅凭 (chat_id, msg_id, data) 点击，不 re-fetch 群消息。"""
        tm["mode"] = "direct"
        try:
            peer = await self._input_peer(chat_id)
        except Exception as e:
            log.debug(f"九社德州 peer 解析失败(fast): {e}")
            return self._terminal(tm, "peer_resolve_failed", "无法解析群实体")
        return await self._click(peer, msg_id, data, tm)

    async def _click(self, peer, msg_id: int, data: bytes, tm: dict) -> ClaimResult:
        """单次 callback 点击；超时/异常一律终态，绝不重试。"""
        try:
            res = await asyncio.wait_for(
                self.client(functions.messages.GetBotCallbackAnswerRequest(
                    peer=peer, msg_id=msg_id, data=data)),
                self.timeout)
            tm["submit"] = time.time()
            text = getattr(res, "message", None) or ""
            url = getattr(res, "url", None) or ""
        except asyncio.TimeoutError:
            log.info(f"⏱️ 九社德州 callback 超时 {self.timeout}s（秒杀包，不重试）")
            tm["feedback"] = f"callback 超时 {self.timeout}s（秒杀包，不重试）"
            return self._terminal(tm, "timeout", tm["feedback"])
        except Exception as e:
            log.debug(f"九社德州 callback 异常: {type(e).__name__}: {e}")
            tm["feedback"] = f"callback 异常 {type(e).__name__}（不重试）"
            return self._terminal(tm, "callback_error", tm["feedback"])
        tm["feedback"] = text
        return self._judge(text, url, tm)

    def _judge(self, text: str, url: str, tm: dict) -> ClaimResult:
        """专用判定：只看九社德州及同类游戏 bot 的实测回执，不猜成功。"""
        amount = extract_amount(text)

        if is_fail_marked(text):
            log.info(f"❌ 九社德州明确失败: {text.strip()}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="blocked")
        if any(k in text for k in _JSDZ_EXHAUSTED):
            log.info(f"🈳 九社德州 {text.strip()}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="exhausted")
        if any(k in text for k in _JSDZ_BLOCKED):
            log.info(f"🚫 九社德州门槛未满足: {text.strip()}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="blocked")
        if amount:
            tm["amount"] = time.time()
            log.info(f"💰 九社德州到账 {text.strip()}")
            return ClaimResult(True, amount, "direct", retryable=False)
        if any(k in text for k in _JSDZ_SUCCESS):
            tm["amount"] = time.time()
            log.info(f"💰 九社德州到账 {text.strip()}")
            return ClaimResult(True, amount, "direct", retryable=False)

        # 有文字但无法判定：不乐观猜成功（避免「注册成功」误报），终态失败
        if text:
            log.info(f"❓ 九社德州回执无法判定（不重试）: {text.strip()}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="unknown_reply")
        # 空回执 + url：九社常见「一键注册/登录」，属平台门槛，非到账
        if url:
            tm["feedback"] = f"需打开网页（注册/登录）: {url}"
            log.info(f"🔗 九社德州返回网页: {url}")
            return ClaimResult(False, retryable=False, error_reason="blocked")
        # 全空回执：静默，秒杀包不做 1s 回查、不重试
        tm["feedback"] = "无回执（机器人未返回文字）"
        return ClaimResult(False, retryable=False, error_reason="no_feedback")

    @staticmethod
    def _terminal(tm: dict, reason: str, feedback: str) -> ClaimResult:
        """统一的终态失败（retryable=False）：秒杀包绝不占用账号做无效重试。"""
        tm.setdefault("feedback", feedback)
        return ClaimResult(False, retryable=False, error_reason=reason)
