"""KPay(@kpay) 红包：群内 6 固定槽位 + @kpay 私聊真人验证。

流程（2000 次实测 + 手册确认）：
1. 群内红包按钮 data = envelope_verify_<包ID>_oN，6 个固定槽位
   （RH / Rh / Rhq / Rhf / Rh4 / hR），每题不变，但槽位→数字需要积累映射。
2. 未做过真人验证的账号点任意槽位只返回「请前往 @kpay 进行真人验证」。
3. @kpay 私聊会出验证题（emoji 算式），答对返回「✅ 验证已通过」，账号级永久解锁。
4. 解锁后回群点「答案对应槽位」→「🎉 恭喜！你领取了 X USDT」。

槽位映射（答案数字 → 槽位 data）持久化在 Redis，并异步落 PG settings。
未命中映射时按 o0→o5 顺序穷举（点错只提示「答案错误」，不锁号）。
"""
import asyncio
import json
import logging
import time

from telethon.tl import functions
from telethon.tl.types import MessageEntityCustomEmoji

from deepseek_bot.red_buttons import btn_text, cb_data, iter_buttons
from deepseek_bot.red_emoji import decode_custom_emoji

from .base import (
    BLOCKED_KW,
    EMPTY_KW,
    SUCCESS_KW,
    ClaimResult,
    extract_amount,
)

log = logging.getLogger("core.kpay")

ENVELOPE_PREFIX = b"envelope_verify_"
VERIFY_PREFIX = b"envelope_global_human_verify_"
SLOT_MAP_KEY = "kpay:slot_map"
ASK_VERIFY_KW = "请前往"
WRONG_KW = ("答案错误", "答案錯誤", "请重试", "請重試")
PASS_KW = ("验证已通过", "驗證已通過")
QUIZ_TITLE_KW = ("请回答问题验证身份", "請回答問題驗證身份")
KPAY_BOT = "kpay"


def is_kpay_packet(msg) -> list[tuple[str, bytes]] | None:
    """群内 KPay 红包：存在 envelope_verify_ 前缀的 callback 按钮时返回 (label, data) 列表。"""
    out = []
    for btn in iter_buttons(msg):
        data = cb_data(btn)
        if data and data.startswith(ENVELOPE_PREFIX):
            out.append((btn_text(btn), data))
    return out or None


def _expr_line(raw: str) -> str | None:
    for line in reversed(raw.split("\n")):
        s = line.strip()
        if "=?" in s or "= ?" in s or "=？" in s:
            return s
    return None


def _expr_emoji_chars(msg, decoded: dict[int, str]) -> list[str]:
    """表达式行内的 custom emoji 字符（按出现顺序）。"""
    raw = getattr(msg, "raw_text", None) or ""
    line = _expr_line(raw)
    if not line:
        return []
    start = raw.rfind(line)
    if start < 0:
        return []
    end = start + len(line)
    pos = 0
    offsets: list[int] = []
    for ch in raw:
        offsets.append(pos)
        pos += 2 if ord(ch) > 0xFFFF else 1
    s16 = offsets[start] if start < len(offsets) else pos
    e16 = offsets[end] if end < len(offsets) else pos
    chars = []
    for e in (getattr(msg, "entities", None) or []):
        if isinstance(e, MessageEntityCustomEmoji) and s16 <= e.offset < e16:
            ch = decoded.get(e.document_id)
            if ch:
                chars.append(ch)
    return chars


def _solve(chars: list[str], line: str) -> int | None:
    if len(chars) < 2 or not chars[0].isdigit() or not chars[1].isdigit():
        return None
    a, b = int(chars[0]), int(chars[1])
    if "-" in line and "+" not in line:
        return a - b
    return a + b


class KpayClaimer:
    def __init__(self, client, run):
        self.client = client
        self.run = run

    # ── 解码 ──

    def _vision_cfg(self):
        vc = (getattr(self.run, "module_configs", None) or {}).get("captcha") or {}
        return vc if vc.get("vision_api_key") else None

    async def _decode(self, msg) -> tuple[int | None, list[str]]:
        ents = [
            e for e in (getattr(msg, "entities", None) or [])
            if isinstance(e, MessageEntityCustomEmoji)
        ]
        if len(ents) < 2:
            return None, []
        dec = await decode_custom_emoji(
            self.client, [e.document_id for e in ents], want_digit=True,
            vision_config=self._vision_cfg(),
        )
        chars = _expr_emoji_chars(msg, dec)
        line = _expr_line(getattr(msg, "raw_text", None) or "") or ""
        return _solve(chars, line), chars

    # ── 槽位映射持久化 ──

    async def _load_slots(self) -> dict[str, str]:
        from core import cache
        try:
            raw = await cache.get(SLOT_MAP_KEY)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        try:
            from backend.db import SessionLocal
            from backend.models import Setting
            from sqlalchemy import select
            async with SessionLocal() as s:
                row = (await s.execute(select(Setting).where(Setting.key == SLOT_MAP_KEY))).scalars().first()
                if row and row.value:
                    return json.loads(row.value)
        except Exception:
            pass
        return {}

    async def _save_slot(self, answer: int, data: bytes, label: str):
        slots = await self._load_slots()
        slots[str(answer)] = {"slot": data.decode(), "label": label}
        payload = json.dumps(slots, ensure_ascii=False)
        from core import cache
        try:
            await cache.set(SLOT_MAP_KEY, payload)
        except Exception:
            pass
        try:
            from backend.db import SessionLocal
            from backend.models import Setting
            from sqlalchemy import select
            async with SessionLocal() as s:
                row = (await s.execute(select(Setting).where(Setting.key == SLOT_MAP_KEY))).scalars().first()
                if row:
                    row.value = payload
                else:
                    s.add(Setting(key=SLOT_MAP_KEY, value=payload))
                await s.commit()
        except Exception as e:
            log.debug(f"槽位映射落库失败: {e}")
        log.info(f"🗺️ 槽位映射更新: 答案 {answer} → {label}({data.decode()})")

    # ── 私聊真人验证 ──

    async def _ensure_unlocked(self) -> bool:
        """拉 @kpay 最新验证题并作答，返回是否通过。"""
        try:
            bot = await self.client.get_entity(KPAY_BOT)
        except Exception as e:
            log.debug(f"定位 @kpay 失败: {e}")
            return False

        quiz = None
        try:
            for m in await self.client.get_messages(bot, limit=6):
                t = m.raw_text or ""
                if any(k in t for k in QUIZ_TITLE_KW):
                    quiz = m
                    break
        except Exception as e:
            log.debug(f"拉取 @kpay 消息失败: {e}")
            return False
        if quiz is None:
            log.info("⏳ 未取到 @kpay 验证题（可能已解锁或题目未刷新）")
            return False

        answer, chars = await self._decode(quiz)
        if answer is None:
            log.warning(f"⚠️ @kpay 验证题解码失败: {chars}")
            return False
        log.info(f"🧮 @kpay 验证题 → {answer}")

        target = None
        for btn in iter_buttons(quiz):
            data = cb_data(btn)
            if data and data.startswith(VERIFY_PREFIX) and btn_text(btn).strip() == str(answer):
                target = data
                break
        if target is None:
            log.warning(f"⚠️ @kpay 验证题无数字选项匹配答案 {answer}")
            return False

        try:
            await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=bot, msg_id=quiz.id, data=target))
        except Exception as e:
            log.debug(f"提交验证答案异常: {e}")
            return False

        await asyncio.sleep(2)
        try:
            for m in await self.client.get_messages(bot, limit=3):
                if any(k in (m.raw_text or "") for k in PASS_KW):
                    log.info("✅ KPay 真人验证已通过")
                    return True
        except Exception:
            pass
        return False

    # ── 领取 ──

    async def claim(self, chat_id: int, msg_id: int, msg, tm: dict) -> ClaimResult:
        tm["mode"] = "kpay"
        buttons = is_kpay_packet(msg) or []
        if not buttons:
            return ClaimResult(False, retryable=False)

        answer = None
        try:
            answer, chars = await self._decode(msg)
            tm["chars"] = chars
        except Exception as e:
            log.debug(f"KPay 题目解码异常: {e}")
        tm["answer"] = answer

        slots = await self._load_slots()
        known = (slots.get(str(answer)) or {}).get("slot") if answer is not None else None

        order: list[tuple[str, bytes]] = []
        if known:
            for label, data in buttons:
                if data.decode() == known:
                    order.append((label, data))
                    break
        for item in buttons:
            if item not in order:
                order.append(item)

        peer = await self.client.get_input_entity(chat_id)
        unlocked_once = False

        for label, data in order:
            try:
                res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                    peer=peer, msg_id=msg_id, data=data))
                text = (res.message or "").strip()
            except Exception as e:
                log.debug(f"KPay 点击异常: {e}")
                continue

            tm["feedback"] = text

            if any(k in text for k in ASK_VERIFY_KW):
                if unlocked_once:
                    return ClaimResult(False, retryable=False, error_reason="blocked")
                unlocked_once = True
                log.info("🔐 需先完成 @kpay 真人验证，开始自动解锁")
                if not await self._ensure_unlocked():
                    return ClaimResult(False, retryable=False, error_reason="blocked")
                # 解锁成功 → 重试同一槽位
                try:
                    res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                        peer=peer, msg_id=msg_id, data=data))
                    text = (res.message or "").strip()
                except Exception:
                    return ClaimResult(False, retryable=True)
                tm["feedback"] = text

            if any(k in text for k in WRONG_KW):
                log.info(f"❌ 槽位 {label} 答案错误，换下一个")
                continue

            if any(k in text for k in EMPTY_KW):
                log.info(f"🈳 {text}")
                return ClaimResult(False, retryable=False)

            if any(k in text for k in BLOCKED_KW):
                log.info(f"🚫 {text}")
                return ClaimResult(False, retryable=False)

            if any(k in text for k in SUCCESS_KW) or extract_amount(text):
                tm["amount"] = time.time()
                if answer is not None:
                    await self._save_slot(answer, data, label)
                amount = extract_amount(text)
                log.info(f"💰 {text}")
                return ClaimResult(True, amount, "kpay", retryable=False)

        return ClaimResult(False, retryable=False)
