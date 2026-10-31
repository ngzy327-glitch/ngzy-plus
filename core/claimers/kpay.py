"""KPay(@kpay) 红包：群内 6 固定槽位 + @kpay 私聊真人验证。

流程（2000 次实测 + 手册确认）：
1. 群内红包按钮 data = envelope_verify_<包ID>_oN，6 个固定槽位
   （RH / Rh / Rhq / Rhf / Rh4 / hR），每题不变，但槽位→数字需要积累映射。
2. 未做过真人验证的账号点任意槽位只返回「请前往 @kpay 进行真人验证」。
3. @kpay 私聊会出验证题（emoji 算式），答对返回「✅ 验证已通过」，账号级永久解锁。
4. 解锁后回群点「答案对应槽位」→「🎉 恭喜！你领取了 X USDT」。

两版题面都支持：
- 老版：按钮是无意义槽位名（RH/Rhq…），答案按数字 → oN 映射，命中后落 Redis/PG。
- 新版：按钮本身就是答案文本（S200 / S200w / 9200 …），答案由字母+数字拼接
  （如 S + 2 + 0 + 0 → S200），直接按文本匹配点击。

槽位映射（答案数字 → 槽位 data）持久化在 Redis，并异步落 PG settings。
未命中映射时按 o0→o5 顺序穷举（点错只提示「答案错误」，不锁号）。
"""
import asyncio
import base64
import io
import json
import logging
import re
import time
import unicodedata

import httpx
from telethon.tl import functions
from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest
from telethon.tl.types import MessageEntityCustomEmoji

from core.buttons import btn_text, cb_data, iter_buttons
from core.charset import ALPHA_TO_DIGIT, MATH_RE, normalize_operand, solve_expr_with_buttons
from core.config import config as app_config
from core.emoji_decoder import _download_thumb, decode_custom_emoji

from .base import (
    BLOCKED_KW,
    EMPTY_KW,
    SUCCESS_KW,
    ClaimResult,
    extract_amount,
    is_already_claimed,
    is_fail_marked,
)

log = logging.getLogger("core.kpay")

ENVELOPE_PREFIX = b"envelope_verify_"
RECEIVE_PREFIX = b"envelope_receive_"
VERIFY_PREFIX = b"envelope_global_human_verify_"
SLOT_MAP_KEY = "kpay:slot_map"
# 点击后要求先私聊验证的回执关键词（新版 KPay 文案多样，统一用包含匹配）
ASK_VERIFY_KW = ("请前往", "请先", "私聊", "机器人验证", "真人验证", "验证后领取", "完成验证")
WRONG_KW = ("答案错误", "答案錯誤", "请重试", "請重試")
PASS_KW = ("验证已通过", "驗證已通過")
QUIZ_TITLE_KW = ("请回答问题验证身份", "請回答問題驗證身份")
KPAY_BOT = "kpay"


def is_kpay_packet(msg) -> list[tuple[str, bytes]] | None:
    """群内 KPay 红包：存在 envelope_verify_ / envelope_receive_ 前缀的 callback
    按钮时返回 (label, data) 列表。

    两种形态：
    - envelope_verify_<包ID>_oN：先出题，点中答案；未验证时会要求先去私聊验证。
    - envelope_receive_<包ID>：只有「领取红包」一个按钮，点完直接要求私聊验证，
      验证后回群重点即到账（没有题目）。"""
    out = []
    for btn in iter_buttons(msg):
        data = cb_data(btn)
        if data and (data.startswith(ENVELOPE_PREFIX) or data.startswith(RECEIVE_PREFIX)):
            out.append((btn_text(btn), data))
    return out or None


def _norm(s: str) -> str:
    return normalize_operand(s or "").upper()


def _match_labels(answer: str, buttons: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """答案 → 候选选项按钮列表（按可信度排序）。

    KPay 选项常只差大小写（41wKP / 41WKP 同时存在），而归一化会丢掉大小写，
    无法判断哪个是唯一的正确答案。这里返回全部候选：先原始大小写精确匹配，
    再归一化匹配，最后去前导零匹配；调用方按顺序逐个尝试，点错只提示
    「答案错误」不锁号，直到命中或候选耗尽。"""
    if not answer:
        return []
    out: list[tuple[str, bytes]] = []
    a_raw = answer.strip()
    out.extend(b for b in buttons if (b[0] or "").strip() == a_raw)
    a = _norm(answer)
    out.extend(b for b in buttons if b not in out and b[0] and _norm(b[0]) == a)
    a0 = a.lstrip("0")
    if a0:
        out.extend(b for b in buttons
                   if b not in out and b[0] and _norm(b[0]).lstrip("0") == a0)
    return out


def _match_label(answer: str, buttons: list[tuple[str, bytes]]) -> tuple[str, bytes] | None:
    """答案 → 最可信的那个选项按钮（私聊验证题只点一次，用首选）。"""
    cands = _match_labels(answer, buttons)
    return cands[0] if cands else None


def _numeric_expr(expr: str) -> str:
    """字母按形近纠偏成数字（O→0 / I→1 / S→5 …），供老式纯数字题兜底求解。"""
    return "".join(ALPHA_TO_DIGIT.get(c, c) if c.isalpha() else c for c in expr)


def _pick_quiz_target(answer: str, buttons: list[tuple[str, bytes]]) -> tuple[str, bytes] | None:
    """私聊验证题答案 → 选项按钮：先按文本匹配（新版），再按 oN 槽位取模（老版）。"""
    hit = _match_label(answer, buttons)
    if hit:
        return hit
    slot_buttons: dict[int, tuple[str, bytes]] = {}
    for label, data in buttons:
        if not data or not data.startswith(VERIFY_PREFIX):
            continue
        m = re.match(r"^o(\d+)$", data.decode().rsplit("_", 1)[-1])
        if m:
            slot_buttons[int(m.group(1))] = (label, data)
    if not slot_buttons:
        return None
    digits = re.findall(r"\d+", answer or "")
    if not digits:
        return None
    val = int(digits[-1])
    n = max(slot_buttons) + 1
    final = val % n if (val >= n or val < 0) else val
    return slot_buttons.get(final)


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
    text = "".join(chars)
    # 去掉行首装饰（如「🔐 🎪=?」里的锁 emoji 与空格）：从第一个算式字符开始。
    # 这样装饰 emoji 解码不出也不会拖累整条算式解析。
    m = re.search(r"[0-9A-Za-z+\-*×÷/=]", text)
    if m:
        text = text[m.start():]
    return text, used


def _solve(expr: str) -> int | None:
    """求解算式，支持多操作数连续运算（如 a+b+c+d+e、10-x）。"""
    s = unicodedata.normalize("NFKC", expr).replace(" ", "").replace("−", "-")
    s = s.split("=")[0].rstrip("?")
    # 数字不带负号（避免 10-2 被解析成 [10, -2] 吞掉减号），开头负号单独处理
    tokens = re.findall(r"\d+|[+\-×xX*÷/]", s)
    if not tokens:
        return None
    # 开头负号："-5+3" → ["-5", "+", "3"]
    if tokens[0] == "-" and len(tokens) > 1 and tokens[1].isdigit():
        tokens[0] = "-" + tokens[1]
        tokens.pop(1)
    if not tokens or not re.match(r"-?\d+$", tokens[0]):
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

    async def _render_expr_image(self, msg) -> bytes | None:
        """把表达式行渲染成一张完整的算式图（emoji 图 + 运算符文字）。
        让视觉模型直接看整道题，比逐个 emoji 识别更有上下文、更准确。"""
        from PIL import Image, ImageDraw, ImageFont

        raw = getattr(msg, "raw_text", None) or ""
        line = _expr_line(raw)
        if not line:
            return None
        start = raw.rfind(line)
        if start < 0:
            return None

        # UTF-16 偏移 → Python 索引
        offs: list[int] = []
        pos = 0
        for ch in raw:
            offs.append(pos)
            pos += 2 if ord(ch) > 0xFFFF else 1
        idx_of = {p: i for i, p in enumerate(offs)}

        # 找表达式行内的 emoji 及其位置
        emoji_at_pos: dict[int, int] = {}
        for e in (getattr(msg, "entities", None) or []):
            if not isinstance(e, MessageEntityCustomEmoji):
                continue
            i = idx_of.get(e.offset)
            if i is None or i < start or i >= start + len(line):
                continue
            emoji_at_pos[i - start] = e.document_id
        if not emoji_at_pos:
            return None

        # 下载并渲染所有 emoji
        doc_ids = list(dict.fromkeys(emoji_at_pos.values()))
        try:
            docs = await self.client(GetCustomEmojiDocumentsRequest(document_id=doc_ids))
        except Exception:
            return None
        emoji_imgs: dict[int, Image.Image] = {}
        for doc in docs:
            _, _, b = await _download_thumb(self.client, doc)
            if b:
                try:
                    emoji_imgs[doc.id] = Image.open(io.BytesIO(b)).convert("RGBA")
                except Exception:
                    pass
        if not emoji_imgs:
            return None

        # 拼接元素：emoji 用渲染图，其他字符用文字
        EMOJI_SIZE = 160
        PAD = 12
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 96)
        except Exception:
            font = ImageFont.load_default()

        elements: list[tuple[str, object]] = []
        i = 0
        while i < len(line):
            if i in emoji_at_pos and emoji_at_pos[i] in emoji_imgs:
                elements.append(("e", emoji_at_pos[i]))
                i += 1
            else:
                j = i
                while j < len(line) and j not in emoji_at_pos:
                    j += 1
                text = line[i:j]
                if text.strip():
                    elements.append(("t", text))
                i = j

        # 计算总宽高
        total_w = PAD
        for typ, c in elements:
            if typ == "e":
                total_w += EMOJI_SIZE + PAD
            else:
                bb = font.getbbox(str(c))
                total_w += (bb[2] - bb[0]) + PAD
        canvas = Image.new("RGB", (total_w, EMOJI_SIZE + PAD * 2), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)

        x = PAD
        for typ, c in elements:
            if typ == "e":
                img = emoji_imgs[c].resize((EMOJI_SIZE, EMOJI_SIZE), Image.LANCZOS)
                canvas.paste(img, (x, PAD), img)
                x += EMOJI_SIZE + PAD
            else:
                bb = font.getbbox(str(c))
                y = (EMOJI_SIZE - (bb[3] - bb[1])) // 2 + PAD - bb[1]
                draw.text((x, y), str(c), fill=(0, 0, 0), font=font)
                x += (bb[2] - bb[0]) + PAD

        buf = io.BytesIO()
        canvas.save(buf, format="PNG")
        return buf.getvalue()

    async def _decode_by_image(self, msg, labels: list[str]) -> str | None:
        """整图识别：把算式渲染成图，让视觉模型直接计算答案。
        5 次投票：优先采纳「能命中选项」且≥2 票的结果，否则要求≥3 票一致，
        都不满足返回 None（放弃）。"""
        img_bytes = await self._render_expr_image(msg)
        if not img_bytes:
            return None
        vc = self._vision_cfg() or {}
        api_key = vc.get("vision_api_key") or app_config.vision_api_key
        base_url = vc.get("vision_base_url") or app_config.vision_base_url
        model = vc.get("vision_model") or app_config.vision_model
        if not api_key:
            return None

        prompt = ("这是一个算式，其中用 emoji 艺术字表示数字或字母。"
                  "行首的钥匙/锁等装饰 emoji 不属于算式，请忽略。"
                  "请先辨认每个 emoji 代表的字符，然后计算整个算式的结果。"
                  "若算式中含字母，结果由字母和数字按原顺序拼接"
                  "（例如 S + 2 + 0 + 0 的结果是 S200）。"
                  "只回答最终结果（纯数字或字母数字组合），不要任何解释。")
        b64 = base64.b64encode(img_bytes).decode()

        async def _one():
            try:
                async with httpx.AsyncClient(timeout=20) as http:
                    resp = await http.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json={
                            "model": model, "max_tokens": 30,
                            "messages": [{"role": "user", "content": [
                                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                                {"type": "text", "text": prompt},
                            ]}],
                        },
                    )
                    if resp.status_code == 200:
                        text = resp.json()["choices"][0]["message"]["content"].strip()
                        tokens = re.findall(r"[A-Za-z0-9]+", text)
                        # 优先取含数字的 token（答案几乎都含数字），避免把 "S200"
                        # 前面的英文单词误当结果
                        picks = [t.upper() for t in tokens]
                        with_digit = [t for t in picks if any(c.isdigit() for c in t)]
                        if with_digit:
                            return with_digit[-1]
                        if picks:
                            return picks[-1]
            except Exception:
                pass
            return None

        results = [r for r in await asyncio.gather(*[_one() for _ in range(5)]) if r is not None]
        if not results:
            return None
        from collections import Counter
        # 先看能否命中选项：AI 常把 E 读成 3 之类，只要给出的结果与某个选项
        # 完全一致，2 票即可采纳（5 次里出现 2 次已是强信号）
        norm_labels = {_norm(l) for l in labels if l}
        matching = [r for r in results if _norm(r) in norm_labels]
        if matching:
            best, n = Counter(matching).most_common(1)[0]
            if n >= 2:
                log.info(f"🖼️ 整图识别答案(命中选项): {best}（{n}/{len(results)}）")
                return best
        cnt = Counter(results)
        best, n = cnt.most_common(1)[0]
        if n >= 3:
            log.info(f"🖼️ 整图识别答案: {best}（{dict(cnt)}）")
            return best
        log.info(f"🖼️ 整图识别分歧放弃: {dict(cnt)}")
        return None

    async def _decode(self, msg) -> tuple[str | None, list[str]]:
        """解出题目答案（字符串：纯数字或「字母+数字」拼接，如 S200）。"""
        doc_ids = self._expr_doc_ids(msg)
        labels = [btn_text(b) for b in iter_buttons(msg)]
        dec: dict[int, str] = {}
        if doc_ids:
            # want_digit=None：新版 KPay 题面含字母 emoji（S / A…），强制按数字识别会读错
            dec = await decode_custom_emoji(
                self.client, doc_ids, want_digit=None,
                vision_config=self._vision_cfg(),
            )
        # 只要解出至少一个字形就试算（行首装饰 emoji 解不出不影响，
        # 已被 _expr_text 剔除）；全部解不出才走整图
        if dec:
            expr, used = _expr_text(msg, dec)
            # 行首装饰 emoji（🔑 等）解码后可能混进算式，先按算式正则取干净片段
            m = MATH_RE.search(expr)
            if m:
                expr = m.group(0)
            # 单字形题（如「🎪=?」）：没有运算符，MATH_RE 匹配不到，
            # 答案就是该字形本身（如 Z），大小写由候选顺序处理
            single = None if m else re.fullmatch(r"\s*([0-9A-Za-z])\s*=\s*[?？]\s*", expr)
            if single and _match_labels(single.group(1), [(l, b"") for l in labels if l]):
                log.info(f"🧮 {expr} → {single.group(1)}（单字形，匹配选项）")
                return single.group(1), used
            answer, _corr = solve_expr_with_buttons(expr, labels)
            if answer and _match_label(answer, [(l, b"") for l in labels if l]):
                log.info(f"🧮 {expr} → {answer}（匹配选项）")
                return answer, used
            # 新版（选项本身含数字，如 S200 / 9200）：答案必须命中选项，
            # 认错直接交给整图识别，绝不按数字乱猜
            labels_with_digit = any(
                any(c.isdigit() for c in _norm(l)) for l in labels if l)
            if not labels_with_digit:
                # 老版（选项是无意义槽位名 RH/Rhq…）：字母纠偏成数字后按数值求解
                num = _solve(_numeric_expr(expr))
                if num is not None:
                    log.info(f"🧮 {expr} → {num}（数字槽位）")
                    return str(num), used
            log.info(f"🧮 逐个识别结果 {answer or '?'} 未命中选项，切换整图识别")

        # 有 emoji 无法确定 → 用整图识别兜底（让 AI 看完整算式）
        log.info("🖼️ 整图识别兜底...")
        answer = await self._decode_by_image(msg, labels)
        if answer is not None:
            return answer, []
        # 整图也不行 → 放弃（不点按钮，绝不答错）
        log.warning("⚠️ @kpay 验证题解码失败（逐个+整图均无法确定），放弃作答")
        return None, []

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
        """取最新且未作答的验证题：带 callback 选项 + 算式/验证文案。

        新旧两版 @kpay 题面格式不同（老版固定标题 + envelope_global_human_verify
        按钮，新版选项直接是答案文本），这里统一按「有按钮 + 含验证特征」判定。"""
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
                has_btn = any(cb_data(b) for b in iter_buttons(m))
                if not has_btn:
                    continue
                if (any(k in t for k in QUIZ_TITLE_KW)
                        or MATH_RE.search(t) or "验证" in t):
                    return m
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(1.0)

    async def _answer_quiz(self, bot, quiz, label: str, data: bytes) -> str:
        """点击验证题的某个选项。返回 'pass' / 'wrong' / ''（未知）。"""
        try:
            res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=bot, msg_id=quiz.id, data=data))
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
                if any(k in t for k in QUIZ_TITLE_KW) or MATH_RE.search(t):
                    still_has_btn = any(cb_data(b) for b in iter_buttons(cur))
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

    async def _ensure_unlocked(self, bot=None, max_tries: int = 1) -> bool:
        """拉最新的待答验证题并作答（仅用 AI 答案，答错不重试——错一次会换题重来）。"""
        if bot is None:
            try:
                bot = await self.client.get_input_entity(KPAY_BOT)
            except Exception as e:
                log.debug(f"定位 @kpay 失败: {e}")
                return False

        for attempt in range(1, max_tries + 1):
            quiz = await self._latest_quiz(bot, timeout=5.0)
            if quiz is None:
                # 从未和 bot 私聊过时先发 /start 触发验证题
                try:
                    await self.client.send_message(bot, "/start")
                    log.info("📨 已向 @kpay 发送 /start，等待验证题")
                except Exception as e:
                    log.debug(f"发送 /start 失败: {e}")
                quiz = await self._latest_quiz(bot, timeout=8.0)
            if quiz is None:
                log.info("⏳ 未取到 @kpay 验证题（可能已解锁）")
                return False

            answer, chars = await self._decode(quiz)
            if answer is None:
                log.warning(f"⚠️ @kpay 验证题解码失败: {chars}")
                return False

            options = [(btn_text(b), cb_data(b)) for b in iter_buttons(quiz) if cb_data(b)]
            target = _pick_quiz_target(answer, options)
            if not target:
                log.warning(f"⚠️ @kpay 验证题无匹配选项（答案 {answer}，"
                            f"选项 {[l for l, _ in options]}）")
                return False
            label, data = target
            log.info(f"🧮 @kpay 验证题 → {answer}（选项 {label}）")

            verdict = await self._answer_quiz(bot, quiz, label, data)
            if verdict == "pass":
                log.info(f"✅ KPay 真人验证已通过（答案 {answer}）")
                return True
            log.warning(f"❌ KPay 验证题答错（第 {attempt}/{max_tries} 次）")

        log.warning("❌ KPay 真人验证失败")
        return False

    # ── 领取 ──

    async def _confirm_claimed(self, chat_id: int, msg_id: int,
                               before_remaining: int | None) -> tuple[bool, str]:
        """callback 无文本时，重新拉取红包消息判断是否静默到账。

        判定依据：剩余数量变少（如 1/1 → 0/1），或正文出现「红包已被抢完」。"""
        await asyncio.sleep(0.8)
        try:
            m = await self.client.get_messages(chat_id, ids=msg_id)
        except Exception:
            return False, ""
        raw = getattr(m, "raw_text", None) or ""
        hit = re.search(r"剩余[:：]?\s*(\d+)\s*/\s*(\d+)", raw)
        now = int(hit.group(1)) if hit else None
        decreased = (now is not None and before_remaining is not None
                     and now < before_remaining)
        return (decreased or "红包已被抢完" in raw), raw

    async def claim(self, chat_id: int, msg_id: int, msg, tm: dict) -> ClaimResult:
        tm["mode"] = "kpay"
        buttons = is_kpay_packet(msg) or []
        if not buttons:
            return ClaimResult(False, retryable=False)

        answer = None
        receive_only = all(data.startswith(RECEIVE_PREFIX) for _, data in buttons)
        if not receive_only:
            try:
                answer, chars = await self._decode(msg)
                tm["chars"] = chars
            except Exception as e:
                log.debug(f"KPay 题目解码异常: {e}")
        tm["answer"] = answer

        order: list[tuple[str, bytes]] = []
        known = None
        cands = _match_labels(answer, buttons) if answer else []
        if cands:
            # 新版：选项文本就是答案。大小写撞车时会有多个候选，
            # 按可信度逐个点，点错只提示「答案错误」，不锁号
            order.extend(cands)
        elif receive_only:
            # envelope_receive_ 形态：没有题目，只有「领取红包」一个按钮，
            # 未验证时回执会要求去私聊验证，解锁后重点同一按钮即到账
            order.extend(buttons)
        elif answer and answer.isdigit():
            # 老版：按钮是无意义槽位名，按「答案数字 → oN 槽位」映射
            slots = await self._load_slots()
            num = int(answer)
            if num >= len(buttons):
                log.info(f"🧮 群红包答案 {num} 超出槽位数({len(buttons)})，取模 → {num % len(buttons)}")
                num %= len(buttons)
            known = (slots.get(str(num)) or {}).get("slot")
            if known:
                for label, data in buttons:
                    if data.decode().rsplit("_", 1)[-1] == known:
                        order.append((label, data))
                        break
            for item in buttons:
                if item not in order:
                    order.append(item)

        if not order:
            log.warning(f"⚠️ KPay 答案 {answer} 无法匹配任何选项，放弃点击")
            return ClaimResult(False, retryable=False)

        peer = await self.client.get_input_entity(chat_id)
        # 领取前的剩余数：静默到账时靠它判断「剩余变少」
        raw0 = getattr(msg, "raw_text", None) or ""
        m_rem = re.search(r"剩余[:：]?\s*(\d+)\s*/\s*(\d+)", raw0)
        before_remaining = int(m_rem.group(1)) if m_rem else None
        unlocked_once = False
        log.info(f"🎯 KPay 领取开始 answer={answer} 已知槽位={known or '-'} "
                 f"顺序={[label for label, _ in order]}")

        def _success(raw_now: str) -> ClaimResult:
            tm["amount"] = time.time()
            amount = extract_amount(raw_now) or extract_amount(raw0)
            log.info("💰 静默到账（红包状态已更新）")
            return ClaimResult(True, amount, "kpay", retryable=False)

        async def click_retry(label: str, data: bytes) -> tuple[str, str | None]:
            """点击按钮；无文本时重试最多 3 次。

            答对但 bot 尚在冷却/验证刚生效时会返回空文本，直接判失败会漏领，
            所以无文本时先回查红包状态，未变则隔 1.5s 再点同一按钮。"""
            for attempt in range(3):
                try:
                    res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                        peer=peer, msg_id=msg_id, data=data))
                    text = (res.message or "").strip()
                except Exception as e:
                    log.info(f"⚠️ 槽位 {label} 点击异常: {e}")
                    text = ""
                if text:
                    return text, None
                ok, raw_now = await self._confirm_claimed(chat_id, msg_id, before_remaining)
                if ok:
                    return "", raw_now
                if attempt < 2:
                    log.info(f"↻ 槽位 {label} 无提示，2s 后重试")
                    await asyncio.sleep(2.0)
            return "", None

        for i, (label, data) in enumerate(order):
            text, claimed_raw = await click_retry(label, data)
            if claimed_raw is not None:
                return _success(claimed_raw)

            tm["feedback"] = text
            log.info(f"👆 槽位 {label}({i+1}/{len(order)}) 返回: {text[:80]}")

            if any(k in text for k in ASK_VERIFY_KW):
                if unlocked_once:
                    return ClaimResult(False, retryable=False, error_reason="blocked")
                unlocked_once = True
                log.info("🔐 需先完成 @kpay 真人验证，开始自动解锁")
                unlocked = await self._ensure_unlocked()
                # 验证通过后 bot 需要一点时间刷新账号状态，立刻点容易返回「答案错误」
                await asyncio.sleep(1.0)
                # 即使私聊验证未明确回传「已通过」，也回群重点一次
                # （验证可能已静默生效，重试是唯一准确的判定方式）
                text, claimed_raw = await click_retry(label, data)
                if claimed_raw is not None:
                    return _success(claimed_raw)
                tm["feedback"] = text
                log.info(f"👆 解锁后重试槽位 {label} 返回: {text[:80]}")
                if not unlocked and any(k in text for k in ASK_VERIFY_KW):
                    log.info("🚫 真人验证未完成，放弃本次领取")
                    return ClaimResult(False, retryable=False, error_reason="blocked")

            if not text:
                log.info("⚠️ 无提示且红包状态未变，换下一个候选")
                continue

            if any(k in text for k in WRONG_KW):
                log.info(f"❌ 槽位 {label} 答案错误，换下一个")
                continue

            if any(k in text for k in EMPTY_KW):
                log.info(f"🈳 {text}")
                return ClaimResult(False, retryable=False)

            # 整句只有「已领取」：红包已被领完/已领过
            if is_already_claimed(text):
                log.info(f"🈳 {text}")
                return ClaimResult(False, retryable=False, error_reason="exhausted")

            if any(k in text for k in BLOCKED_KW):
                log.info(f"🚫 {text}")
                return ClaimResult(False, retryable=False)

            # ❌/⛔/🚫 明确拒绝 → 不能落入乐观成功分支
            if is_fail_marked(text):
                log.info(f"❌ 明确失败提示: {text}")
                return ClaimResult(False, retryable=False, error_reason="blocked")

            if any(k in text for k in SUCCESS_KW) or extract_amount(text):
                tm["amount"] = time.time()
                if answer and answer.isdigit():
                    await self._save_slot(int(answer), data, label)
                amount = extract_amount(text)
                log.info(f"💰 {text}")
                return ClaimResult(True, amount, "kpay", retryable=False)

        log.info("⚠️ 所有槽位均未命中")
        return ClaimResult(False, retryable=False)
