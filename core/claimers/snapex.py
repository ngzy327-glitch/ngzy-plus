"""SnapEX 红包领取器：群内「抢红包」URL 按钮 → /start hb_... → bot 私聊回执。

真实回执（@snapex_game / bot id 8909006119）：
    /start hb_qzuwsggf_eratxw4d
    → "✅ 验证通过，正在抢……"                       （进行中，忽略，继续等）
    → "🧧 抢到了！ wudie 的红包：$1.15，已存入奖金余额。\\n\\n奖金可以直接玩…
       还差 $11.50，7 天内有效。… 你是第 1 个抢到的（共 5 个）。"

刻意不复用 dm_captcha 的通用判定，有两个真实坑：
1. 到账回执含「还差 $11.50」，会被通用 BLOCKED_KW（含「还差」）在到账
   之前判成失败；且「✅ 验证通过，正在抢……」会先进入 unknown 的 2.5s
   结算，抢在正式回执前判失败。
2. 通用 extract_amount 锚定 🎉/🧧 后第一个「数字+单位」，会误取后文的
   「10 倍」而不是 $1.15。

这里按真实文案定制：忽略进行中提示、否定词先于「抢到」判定、金额优先取 $X。
"""
import asyncio
import logging
import re
import time

from telethon import events

from .base import ClaimResult

log = logging.getLogger("core.snapex")

_SUCCESS_KW = ("抢到了", "抢到", "领到了", "領到了", "领取到了", "领取了",
               "領取了", "已存入", "到账", "到帳", "获得红包")
_PROGRESS_KW = ("验证通过", "驗證通過", "正在抢", "正在搶", "正在领取",
                "正在处理", "處理中", "处理中", "请稍候", "請稍候", "稍等",
                "正在验证")
_EMPTY_KW = ("未抢到", "沒搶到", "没抢到", "未搶到", "手慢", "已抢完",
             "已被抢完", "已被領完", "已被领完", "已领完", "已領完",
             "已過期", "已过期", "红包已结束", "紅包已結束", "来晚", "來晚")
_BLOCKED_KW = ("条件不满足", "條件不滿足", "流水不足", "需要注册", "请先注册",
               "請先註冊", "不在群组", "不在群組", "次数不足", "次數不足",
               "無權限", "无权限", "被限制", "未达标", "未達標", "未开通")
# 同一红包重复进入时 bot 回「你已经抢过这个红包了：$X」——不是本次到账，
# 也不能算未知回执（红包雨里多数账号会收到这条），单独归类。
_ALREADY_KW = ("已经抢过", "已抢过", "抢过了", "已經搶過", "已经领取",
               "已领取过", "已領取過", "你已领取", "已领取了该红包")
_CASH_RE = re.compile(r"[$￥¥]\s*([\d,]+(?:\.\d+)?)")
_NUM_UNIT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(USDT|CNY|TRX|U|元|币)", re.I)


def parse_amount(text: str) -> str | None:
    """到账回执 → 金额字符串。优先 $1.15，其次 1.15 USDT。"""
    if not text:
        return None
    m = _CASH_RE.search(text)
    if m:
        return "$" + m.group(1)
    m = _NUM_UNIT_RE.search(text)
    if m:
        return f"{m.group(1)} {m.group(2).upper()}"
    return None


class SnapexClaimer:
    """给 SnapEX bot 发 /start <红包参数>，监听私聊回执并判成功/失败。"""

    def __init__(self, client):
        self.client = client

    async def claim(self, bot_username: str, start_param: str,
                    tm: dict, timeout: float = 12.0) -> ClaimResult:
        tm["mode"] = "snapex"
        t0 = time.time()
        try:
            entity = await self.client.get_input_entity(bot_username)
            full = await self.client.get_entity(entity)
            bot_id = full.id
        except Exception as e:
            log.warning(f"SnapEX 机器人解析失败 [{bot_username}]: {e}")
            return ClaimResult(False, error_reason="invalid_bot", retryable=False)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()

        async def _on_dm(ev):
            text = (ev.message.text or "").strip()
            if not text or fut.done():
                return
            if any(k in text for k in _PROGRESS_KW):
                return      # 「正在抢……」不是结果，继续等正式回执
            el = time.time() - tm.get("start_sent", t0)
            log.info(f"📨 SnapEX 回执 +{el:.1f}s: {text[:120]!r}")
            fut.set_result(text)

        self.client.add_event_handler(_on_dm, events.NewMessage(from_users=bot_id))
        cmd = f"/start {start_param}" if start_param else "/start"
        try:
            await self.client.send_message(entity, cmd)
            tm["start_sent"] = time.time()
            try:
                text = await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                log.info(f"⏱️ SnapEX 回执超时 [{bot_username}] {timeout:.0f}s")
                return ClaimResult(False, retryable=True)
        except Exception as e:
            log.warning(f"SnapEX /start 发送失败 [{bot_username}]: {e}")
            return ClaimResult(False, retryable=True)
        finally:
            self.client.remove_event_handler(_on_dm)

        tm["feedback"] = text
        amount = parse_amount(text)
        # 否定/失败必须先判：「未抢到」含子串「抢到」，顺序反了会误报成功
        if any(k in text for k in _EMPTY_KW):
            log.info(f"🈳 SnapEX 红包已空: {text[:80]!r}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="exhausted")
        if any(k in text for k in _ALREADY_KW):
            log.info(f"↪ SnapEX 该账号已抢过: {text[:80]!r}")
            return ClaimResult(False, None, retryable=False,
                               error_reason="already_claimed")
        if any(k in text for k in _BLOCKED_KW):
            log.info(f"🚫 SnapEX 条件不足: {text[:80]!r}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="blocked")
        if any(k in text for k in _SUCCESS_KW) or ("🧧" in text and amount):
            tm["amount"] = time.time()
            log.info(f"💰 SnapEX 领取成功 {amount or ''}: {text[:80]!r}")
            return ClaimResult(True, amount, "snapex", retryable=False)
        # 有回复但无法归类：带原文收尾，便于排查新文案
        tm["submit"] = time.time()
        log.info(f"❓ SnapEX 回执未识别: {text[:100]!r}")
        return ClaimResult(False, amount, retryable=False,
                           error_reason="unknown_reply")
