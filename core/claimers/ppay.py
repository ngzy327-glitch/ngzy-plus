"""PPay 红包（@ppay / 6998002275）：三种验证方式。

1) 普通领取：群内 callback 按钮直接点 —— 由 DirectClaimer 处理，不进本模块。
2) 口令验证：红包按钮是 t.me/ppay?start=xxx 链接 → 进私聊 → bot 索要口令
   → 从**群消息文本**里提取口令 → 发送 → 等到账回执。
3) 人机验证：进私聊后 bot 发一个不可复制的 miniapp/webview 按钮 → 取签名 URL
   → 浏览器打开小程序 → 点「我是人类」→ 等到账回执。

设计约束（与其它 claimer 一致）：
- 口令提取不出来就不猜、不发送，直接按不可重试失败返回；
- 页面里找不到「我是人类」也不乱点，只记录最后观测到的页面文本；
- 所有等待都有超时，避免单笔领取把并发槽挂死。
"""
import asyncio
import logging
import re
import time

from telethon import events
from telethon.tl import functions

from core.buttons import btn_text, btn_type, btn_url, iter_buttons
from .base import BLOCKED_KW, EMPTY_KW, SUCCESS_KW, ClaimResult, extract_amount

log = logging.getLogger("core.ppay")

# ── 口令提取 ────────────────────────────────────────────────────
# 群消息里的口令通常写成「口令：ABC123」「红包口令 ABC123」「口令:http...」
_PASS_RE = re.compile(
    r"(?:红包)?口令\s*[:：=]?\s*([^\s，。,.！!？?、；;\n]{2,64})", re.IGNORECASE)
# 兜底：单独的「口令」二字换行跟着内容
_PASS_LINE_RE = re.compile(r"口令[^\n]{0,8}\n\s*([^\s\n]{2,64})")

# bot 索要口令的文案特征
_ASK_PASS_KW = ("口令", "请输入", "請輸入", "输入口令", "發送口令", "发送口令")
# 人机验证点击目标（页面内的可点文字）
_HUMAN_LABELS = ("我是人类", "我是人類", "I'm human", "I am human", "I’m human",
                 "我不是机器人", "我不是機器人", "验证", "驗證")

_CLAIM_TOTAL_S = 25.0
_PAGE_TOTAL_S = 30.0


def extract_passphrase(text: str | None) -> str | None:
    """从群消息文本提取口令；提取不到返回 None（不猜）。"""
    t = text or ""
    if not t:
        return None
    for rx in (_PASS_RE, _PASS_LINE_RE):
        m = rx.search(t)
        if m:
            v = (m.group(1) or "").strip().strip("`'\"“”‘’《》<>[]()（）")
            if v and "口令" not in v:
                return v
    return None


def classify_bot_reply(text: str | None, buttons: list[tuple[str, str, str | bytes | None]]) -> tuple[str, object]:
    """判定 bot 私聊回复的类型，返回 (action, payload)。

    buttons: [(btn_type, btn_text, btn_url_or_data)]
    action:
      receipt   —— 已到账/已领完/被拒，payload=原始文本
      passphrase—— 索要口令
      webview   —— 需要打开的小程序/网页按钮，payload=URL（可能为 None，需再签名）
      unknown   —— 无法归类
    """
    t = (text or "").strip()
    for btype, btext, bdata in buttons:
        if btype in ("webview", "simplewebview", "web_app", "simple_web_view"):
            return "webview", (bdata if btype != "callback" else None)

    amount = extract_amount(t)
    if amount or any(k in t for k in SUCCESS_KW):
        return "receipt", t
    if any(k in t for k in EMPTY_KW) or any(k in t for k in BLOCKED_KW):
        return "receipt", t
    if any(k in t for k in _ASK_PASS_KW):
        return "passphrase", t
    return "unknown", t


class PPayClaimer:
    """PPay 领取器：/start 进私聊 → 口令作答 / 小程序人机验证 → 等到账。"""

    def __init__(self, client, browser=None, chrome_path: str | None = None):
        self.client = client
        self.browser = browser
        self.chrome_path = chrome_path
        self._own_browser = None
        self._own_closer = None
        self._claim_lock = asyncio.Lock()

    # ── 浏览器 ──────────────────────────────────────────────
    async def _ensure_browser(self):
        if self.browser is not None and getattr(self.browser, "is_connected", lambda: True)():
            return self.browser
        if self._own_browser is not None and self._own_browser.is_connected():
            return self._own_browser
        from core.browser import launch_browser
        browser, closer = await asyncio.wait_for(launch_browser(self.chrome_path), 30)
        self._own_browser, self._own_closer = browser, closer
        return browser

    async def close(self):
        try:
            if self._own_closer:
                await self._own_closer()
        except Exception:
            pass
        self._own_browser = self._own_closer = None

    # ── 页面：点「我是人类」──────────────────────────────────
    async def _click_human(self, url: str, tm: dict) -> tuple[bool, str]:
        """打开小程序页并点击人机验证文字，返回 (是否点到, 页面摘要)。"""
        browser = await self._ensure_browser()
        ctx = await browser.new_context(
            viewport={"width": 412, "height": 915},
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"),
            locale="zh-CN", timezone_id="Asia/Shanghai",
        )
        page = None
        try:
            page = await ctx.new_page()
            tm["page_start"] = time.time()
            await asyncio.wait_for(page.goto(url, wait_until="domcontentloaded", timeout=15000), 18)
            tm["page_loaded"] = time.time()
            await asyncio.sleep(1.2)
            clicked_label = None
            deadline = time.time() + 12
            while time.time() < deadline and not clicked_label:
                clicked_label = await page.evaluate(
                    """(labels) => {
                        const norm = (s) => (s || '').replace(/\\s+/g, '').trim().toLowerCase();
                        const all = Array.from(document.querySelectorAll('button, a, div, span, p, input, label'));
                        for (const el of all) {
                            const txt = norm(el.innerText || el.value || '');
                            if (!txt || txt.length > 24) continue;
                            for (const label of labels) {
                                const l = norm(label);
                                if (txt === l || txt.includes(l)) {
                                    const r = el.getBoundingClientRect();
                                    if (r.width > 0 && r.height > 0) {
                                        el.click();
                                        return (el.innerText || '').trim();
                                    }
                                }
                            }
                        }
                        return null;
                    }""", list(_HUMAN_LABELS))
                if not clicked_label:
                    await asyncio.sleep(0.6)
            tm["human_clicked"] = time.time() if clicked_label else None
            await asyncio.sleep(1.0)
            try:
                body = await page.evaluate("() => (document.body ? document.body.innerText : '')")
            except Exception:
                body = ""
            return bool(clicked_label), (body or "")[:400]
        finally:
            try:
                await asyncio.wait_for(ctx.close(), 5)
            except Exception:
                pass

    # ── 主流程 ──────────────────────────────────────────────
    async def claim(self, start_param: str, tm: dict, bot_username: str = "ppay",
                    passphrase: str | None = None, group_text: str | None = None) -> ClaimResult:
        async with self._claim_lock:
            return await self._claim(start_param, tm, bot_username, passphrase, group_text)

    async def _claim(self, start_param: str, tm: dict, bot_username: str,
                     passphrase: str | None, group_text: str | None) -> ClaimResult:
        tm["mode"] = "ppay"
        try:
            bot_entity = await asyncio.wait_for(
                self.client.get_input_entity(bot_username), 10)
            bot_full = await asyncio.wait_for(self.client.get_entity(bot_entity), 10)
        except Exception as e:
            log.warning(f"PPay bot 解析失败 @{bot_username}: {e}")
            return ClaimResult(False, retryable=True)

        loop = asyncio.get_running_loop()
        reply_fut: asyncio.Future = loop.create_future()
        st = {"sent_pass": False, "webview_done": False,
              "passphrase": passphrase or extract_passphrase(group_text)}

        async def _on_bot(ev):
            msg = ev.message
            text = getattr(msg, "text", None) or ""
            buttons = [(btn_type(b), btn_text(b), btn_url(b) or None) for b in iter_buttons(msg)]
            action, payload = classify_bot_reply(text, buttons)
            log.debug(f"PPay 私聊回复: action={action} text={text[:80]!r}")

            if action == "receipt":
                if not reply_fut.done():
                    reply_fut.set_result(("receipt", text))
                return
            if action == "passphrase" and not st["sent_pass"]:
                pw = st["passphrase"]
                if not pw:
                    log.warning(f"PPay 索要口令，但群消息里没提取到口令: {text[:60]!r}")
                    if not reply_fut.done():
                        reply_fut.set_result(("no_pass", text))
                    return
                st["sent_pass"] = True
                try:
                    await self.client.send_message(bot_entity, pw)
                    tm["pass_sent"] = time.time()
                    log.info(f"🔑 PPay 口令已发送: {pw[:12]}…")
                except Exception as e:
                    log.debug(f"PPay 口令发送失败: {e}")
                return
            if action == "webview" and not st["webview_done"]:
                st["webview_done"] = True
                url = payload
                if not url:
                    url = await self._sign_webview(bot_entity, text, tm)
                if not url:
                    if not reply_fut.done():
                        reply_fut.set_result(("no_url", text))
                    return
                tm["webview"] = time.time()
                log.info(f"🧑‍⚖️ PPay 人机验证页: {url[:90]}")
                try:
                    ok_click, body = await asyncio.wait_for(
                        self._click_human(url, tm), timeout=_PAGE_TOTAL_S)
                except Exception as e:
                    log.warning(f"PPay 人机验证页异常: {type(e).__name__}: {e}")
                    ok_click, body = False, str(e)[:200]
                tm["feedback"] = body
                log.info(f"🧑‍⚖️ PPay 点「我是人类」: {'命中' if ok_click else '未命中'} 页面={body[:60]!r}")
                # 页面操作完成后交给后续到账回执，不在此直接判定成功

        self.client.add_event_handler(_on_bot, events.NewMessage(from_users=bot_full.id))
        try:
            await self.client.send_message(bot_entity, f"/start {start_param}")
            tm["start_sent"] = time.time()

            status, text = "timeout", ""
            try:
                status, text = await asyncio.wait_for(reply_fut, _CLAIM_TOTAL_S)
            except asyncio.TimeoutError:
                pass

            if status == "receipt":
                amount = extract_amount(text)
                if any(k in text for k in EMPTY_KW) or any(k in text for k in BLOCKED_KW):
                    return ClaimResult(False, amount, retryable=False)
                log.info(f"💰 {text.strip()[:80]}")
                return ClaimResult(True, amount, "ppay", retryable=False)
            if status == "no_pass":
                return ClaimResult(False, retryable=False, error_reason="blocked")
            if status == "no_url":
                return ClaimResult(False, retryable=True)

            # 超时/未知：主动回查 bot 最近消息，尽量给一个可归因的结论
            try:
                msgs = await self.client.get_messages(bot_entity, limit=8)
            except Exception:
                msgs = []
            tail = "\n".join((m.text or "") for m in msgs if (m.text or "")).strip()
            tm["feedback"] = tail or tm.get("feedback") or ""
            if tail:
                amount = extract_amount(tail)
                if any(k in tail for k in EMPTY_KW):
                    # 人机验证后常见「已领完/已过期」
                    return ClaimResult(False, amount, retryable=False)
                if amount or any(k in tail for k in SUCCESS_KW):
                    log.info(f"💰 {tail.strip()[:80]}")
                    return ClaimResult(True, amount, "ppay", retryable=False)
            return ClaimResult(False, retryable=True)
        finally:
            try:
                self.client.remove_event_handler(_on_bot)
            except Exception:
                pass

    async def _sign_webview(self, bot_entity, text: str, tm: dict) -> str | None:
        """webview 按钮没带 URL 时，用 bot 消息里的小程序按钮签名取 URL。"""
        try:
            msgs = await self.client.get_messages(bot_entity, limit=3)
        except Exception:
            return None
        for m in msgs:
            for b in iter_buttons(m):
                if btn_type(b) in ("webview", "simplewebview", "web_app"):
                    url = btn_url(b)
                    if url and url.startswith("http") and "t.me/" not in url:
                        return url
                    try:
                        res = await asyncio.wait_for(self.client(
                            functions.messages.RequestWebViewRequest(
                                peer=bot_entity, bot=bot_entity,
                                platform="android",
                                url=url or "https://t.me/", )), 10)
                        return res.url
                    except Exception as e:
                        log.debug(f"PPay RequestWebView 失败: {e}")
        return None
