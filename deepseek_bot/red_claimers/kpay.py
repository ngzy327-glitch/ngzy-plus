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
import re
import time
import unicodedata

from telethon.tl import functions
from telethon.tl.types import MessageEntityCustomEmoji

from deepseek_bot.red_buttons import btn_text, cb_data, iter_buttons
from deepseek_bot.red_charset import normalize_operand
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


# 算式：操作数可以是普通数字或单个 emoji（解码后替换成数字）


def _expr_text(msg, decoded: dict[int, str]) -> tuple[str, list[str]]:
    """把表达式行的 Custom Emoji 替换成解码出的数字，返回 (算式文本, 用到的字符)。
    兼容「两个 emoji」和「数字+emoji」两种出题方式（如 16-💫=?）。"""
    raw = getattr(msg, "raw_text", None) or ""
    line = _expr_line(raw)
    if not line:
        return "", []
    start = raw.rfind(line)
    if start < 0:
        return "", []

    # raw 每个 Python 字符的 UTF-16 起始偏移 → Python 索引
    offs: list[int] = []
    pos = 0
    for ch in raw:
        offs.append(pos)
        pos += 2 if ord(ch) > 0xFFFF else 1
    idx_of = {p: i for i, p in enumerate(offs)}

    chars = list(line)
    used: list[str] = []
    for e in (getattr(msg, "entities", None) or []):
        if not isinstance(e, MessageEntityCustomEmoji):
            continue
        i = idx_of.get(e.offset)
        if i is None or i < start or i >= start + len(line):
            continue
        ch = decoded.get(e.document_id)
        if ch:
            chars[i - start] = ch
            used.append(ch)
    return "".join(chars), used


def _solve(expr: str) -> int | None:
    """求解算式，支持多操作数连续运算（如 a+b+c+d+e）。"""
    s = unicodedata.normalize("NFKC", expr).replace(" ", "").replace("−", "-")
    s = s.split("=")[0].rstrip("?")
    # 提取所有数字和运算符，支持连续加减乘除
    tokens = re.findall(r"-?\d+|[+\-×xX*÷/]", s)
    if not tokens:
        return None
    # 第一个 token 必须是数字
    if not re.match(r"-?\d+", tokens[0]):
        return None
    result = int(tokens[0])
    i = 1
    while i < len(tokens) - 1:
        op = tokens[i]
        num = int(tokens[i + 1])
        if op == "+":
            result += num
        elif op == "-":
            result -= num
        elif op in "×xX*":
            result *= num
        elif op in "÷/":
            if num == 0:
                return None
            result = int(result / num)
        else:
            return None
        i += 2
    return result


class KpayClaimer:
    def __init__(self, client, run):
        self.client = client
        self.run = run

    # ── 解码 ──

    def _vision_cfg(self):
        vc = (getattr(self.run, "module_configs", None) or {}).get("captcha") or {}
        return vc if vc.get("vision_api_key") else None

    def _expr_doc_ids(self, msg) -> list[int]:
        """只取表达式行内的 custom emoji（标题/赔率/装饰 emoji 不解码，省时间也防干扰）。"""
        ents = [
            e for e in (getattr(msg, "entities", None) or [])
            if isinstance(e, MessageEntityCustomEmoji)
        ]
        raw = getattr(msg, "raw_text", None) or ""
        line = _expr_line(raw)
        if line and ents:
            start = raw.rfind(line)
            offsets: list[int] = []
            pos = 0
            for ch in raw:
                offsets.append(pos)
                pos += 2 if ord(ch) > 0xFFFF else 1
            s16 = offsets[start] if start < len(offsets) else pos
            e16 = offsets[start + len(line)] if start + len(line) < len(offsets) else pos
            picked = [e.document_id for e in ents if s16 <= e.offset < e16]
            if picked:
                return list(dict.fromkeys(picked))
        return list(dict.fromkeys(e.document_id for e in ents))

    async def _decode(self, msg) -> tuple[int | None, list[str]]:
        doc_ids = self._expr_doc_ids(msg)
        dec: dict[int, str] = {}
        if doc_ids:
            dec = await decode_custom_emoji(
                self.client, doc_ids, want_digit=True,
                vision_config=self._vision_cfg(),
            )
        expr, used = _expr_text(msg, dec)
        return _solve(expr), used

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
        # 只存槽位后缀（o0~o5），包ID 每题都变，存完整 data 无法跨包复用
        suffix = data.decode().rsplit("_", 1)[-1]
        slots = await self._load_slots()
        slots[str(answer)] = {"slot": suffix, "label": label}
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

    async def _latest_quiz(self, bot, timeout: float = 10.0):
        """取最新且未作答的验证题（必须还有 envelope_global_human_verify 按钮）。"""
        deadline = time.monotonic() + timeout
        while True:
            try:
                msgs = await self.client.get_messages(bot, limit=20)
            except Exception as e:
                log.debug(f"拉取 @kpay 消息失败: {e}")
                return None
            for m in msgs:  # 新 → 旧
                t = m.raw_text or ""
                if any(k in t for k in PASS_KW):
                    continue  # 已通过的题跳过
                if any(k in t for k in QUIZ_TITLE_KW):
                    # 必须还有验证选项按钮才算未作答
                    has_btn = False
                    for btn in iter_buttons(m):
                        d = cb_data(btn)
                        if d and d.startswith(VERIFY_PREFIX):
                            has_btn = True
                            break
                    if has_btn:
                        return m
                    # 有标题但无按钮 → 已作答过，继续找更旧的
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(1.0)

    async def _answer_quiz(self, bot, quiz, force_reidentify: bool = False,
                           forced_answer: int | None = None) -> str:
        """作答一道题。返回 'pass' / 'wrong' / ''（未知）。
        forced_answer 不为 None 时跳过 AI 解码，直接点该选项（暴力枚举用）。"""
        if forced_answer is not None:
            answer = forced_answer
            chars = [str(forced_answer)]
        else:
            if force_reidentify:
                doc_ids = self._expr_doc_ids(quiz)
                if doc_ids:
                    from deepseek_bot.red_emoji import reidentify_docs
                    await reidentify_docs(self.client, doc_ids, want_digit=True,
                                          vision_config=self._vision_cfg())
            answer, chars = await self._decode(quiz)
            if answer is None:
                log.warning(f"⚠️ @kpay 验证题解码失败: {chars}")
                return ""

        # 收集所有选项按钮，按 data 后缀索引（o0~o8 → 0~8）
        slot_buttons: dict[int, bytes] = {}
        for btn in iter_buttons(quiz):
            data = cb_data(btn)
            if not data or not data.startswith(VERIFY_PREFIX):
                continue
            suffix = data.decode().rsplit("_", 1)[-1]
            m = re.match(r"^o(\d+)$", suffix)
            if m:
                slot_buttons[int(m.group(1))] = data
        if not slot_buttons:
            log.warning("⚠️ @kpay 验证题无选项按钮")
            return ""
        n_slots = max(slot_buttons) + 1  # 选项数量（通常 9，索引 0~8）

        # 答案映射到选项范围：超出则取模（9 个选项 → 答案 mod 9）
        final = answer
        if final >= n_slots or final < 0:
            final = final % n_slots
            log.info(f"🧮 @kpay 验证题 → {answer}（超出 0~{n_slots-1}，取模 → {final}）")
        else:
            log.info(f"🧮 @kpay 验证题 → {answer}（选项 {final}/{n_slots}）")

        target_data = slot_buttons.get(final)
        if not target_data:
            log.warning(f"⚠️ 选项 {final} 不存在，可用: {sorted(slot_buttons)}")
            return ""

        try:
            res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=bot, msg_id=quiz.id, data=target_data))
            cb_text = (getattr(res, "message", None) or "").strip()
            if cb_text:
                log.info(f"📩 验证回执(callback): {cb_text[:80]}")
                if any(k in cb_text for k in PASS_KW):
                    return "pass"
                if any(k in cb_text for k in WRONG_KW):
                    return "wrong"
                # 私聊验证题场景下，callback 返回「请前往验证」= 答错/题已失效
                if any(k in cb_text for k in ASK_VERIFY_KW):
                    return "wrong"
        except Exception as e:
            log.debug(f"提交验证答案异常: {e}")
            return ""

        # 点击后快速检查题目消息是否被编辑（通过=✅验证已通过，答错=换题/按钮消失）
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.8)
            try:
                cur = await self.client.get_messages(bot, ids=quiz.id)
            except Exception:
                cur = None
            if cur:
                t = cur.raw_text or ""
                if any(k in t for k in PASS_KW):
                    return "pass"
                if any(k in t for k in WRONG_KW):
                    return "wrong"
                # 题目还在但按钮消失了 → 已作答（答错）
                if any(k in t for k in QUIZ_TITLE_KW):
                    still_has_btn = any(
                        cb_data(b) and cb_data(b).startswith(VERIFY_PREFIX)
                        for b in iter_buttons(cur)
                    )
                    if not still_has_btn:
                        return "wrong"
            # 检查是否有新消息（新题=上题答错）
            try:
                msgs = await self.client.get_messages(bot, limit=5)
            except Exception:
                continue
            for m in msgs:
                if m.id <= quiz.id:
                    continue
                t = m.raw_text or ""
                if any(k in t for k in PASS_KW):
                    return "pass"
                if any(k in t for k in QUIZ_TITLE_KW):
                    return "wrong"  # 直接换了新题 → 上一题答错
                if any(k in t for k in WRONG_KW):
                    return "wrong"
        return ""

    async def _ensure_unlocked(self, bot=None, max_tries: int = 9) -> bool:
        """拉最新的待答验证题并作答。
        策略：在同一道题上逐个点击 0~8，点到正确答案即通过。"""
        if bot is None:
            try:
                bot = await self.client.get_input_entity(KPAY_BOT)
            except Exception as e:
                log.debug(f"定位 @kpay 失败: {e}")
                return False

        quiz = await self._latest_quiz(bot)
        if quiz is None:
            log.info("⏳ 未取到 @kpay 验证题（可能已解锁）")
            return False

        # 收集选项按钮
        slot_buttons: dict[int, bytes] = {}
        for btn in iter_buttons(quiz):
            data = cb_data(btn)
            if data and data.startswith(VERIFY_PREFIX):
                m = re.match(r"^o(\d+)$", data.decode().rsplit("_", 1)[-1])
                if m:
                    slot_buttons[int(m.group(1))] = data
        if not slot_buttons:
            log.warning("⚠️ 验证题无选项按钮")
            return False

        # 先用 AI 算的答案排到前面，再依次试 0~8
        ai_answer = None
        try:
            ai_answer, _ = await self._decode(quiz)
        except Exception:
            pass
        order = []
        if ai_answer is not None and 0 <= ai_answer < len(slot_buttons):
            order.append(ai_answer)
        for i in range(len(slot_buttons)):
            if i not in order:
                order.append(i)

        qid = quiz.id
        for ans in order:
            target = slot_buttons.get(ans)
            if not target:
                continue
            # 每个选项最多点 2 次（防止被 bot 忽略导致空回调）
            for _ in range(2):
                passed = False
                try:
                    res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                        peer=bot, msg_id=qid, data=target))
                    cb_text = (getattr(res, "message", None) or "").strip()
                    if any(k in cb_text for k in PASS_KW):
                        passed = True
                    elif any(k in cb_text for k in ASK_VERIFY_KW):
                        break  # 明确答错，换下一个选项
                except Exception as e:
                    log.debug(f"点击验证选项 {ans} 异常: {e}")
                if not passed:
                    try:
                        cur = await self.client.get_messages(bot, ids=qid)
                        if cur and any(k in (cur.raw_text or "") for k in PASS_KW):
                            passed = True
                    except Exception:
                        pass
                if passed:
                    log.info(f"✅ KPay 验证通过（答案 {ans}，AI={'命中' if ans == ai_answer else '枚举'}）")
                    return True
                await asyncio.sleep(1.8)

        log.warning("❌ KPay 验证题 0~8 全部未通过")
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
        # 群红包 6 个槽位（o0~o5），答案超出范围取模
        if answer is not None and answer >= len(buttons):
            log.info(f"🧮 群红包答案 {answer} 超出槽位数({len(buttons)})，取模 → {answer % len(buttons)}")
            answer = answer % len(buttons)
        known = (slots.get(str(answer)) or {}).get("slot") if answer is not None else None

        order: list[tuple[str, bytes]] = []
        if known:
            for label, data in buttons:
                if data.decode().rsplit("_", 1)[-1] == known:
                    order.append((label, data))
                    break
        for item in buttons:
            if item not in order:
                order.append(item)

        peer = await self.client.get_input_entity(chat_id)
        unlocked_once = False
        log.info(f"🎯 KPay 领取开始 answer={answer} 已知槽位={known or '-'} "
                 f"顺序={[label for label, _ in order]}")

        for i, (label, data) in enumerate(order):
            try:
                res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                    peer=peer, msg_id=msg_id, data=data))
                text = (res.message or "").strip()
            except Exception as e:
                log.info(f"⚠️ 槽位 {label}({i+1}/{len(order)}) 点击异常: {e}")
                continue

            tm["feedback"] = text
            log.info(f"👆 槽位 {label}({i+1}/{len(order)}) 返回: {text[:80]}")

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
                except Exception as e:
                    log.info(f"⚠️ 解锁后重试槽位 {label} 异常: {e}")
                    return ClaimResult(False, retryable=True)
                tm["feedback"] = text
                log.info(f"👆 解锁后重试槽位 {label} 返回: {text[:80]}")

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

        log.info("⚠️ 所有槽位均未命中")
        return ClaimResult(False, retryable=False)
