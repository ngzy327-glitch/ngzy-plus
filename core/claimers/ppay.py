"""PPay 红包（@ppay / 6998002275）：三种验证方式，且可叠加。

1) 普通领取：群内 callback 按钮直接点 —— 由 DirectClaimer 处理，不进本模块。
2) 口令验证：红包按钮是 t.me/ppay?start=xxx 链接 → 进私聊 → bot 索要口令
   → 从**群消息文本**里提取口令 → 发送 → 等到账回执。
3) 人机验证：进私聊后 bot 发一个不可复制的 miniapp/webview 按钮 → 取签名 URL
   → 浏览器打开小程序 → 点「我是人类」→ 等到账回执。

验证可叠加：口令和人机可能先后出现在同一次领取里（口令→人机、人机→口令、
甚至人机两轮）。因此私聊处理是事件驱动的状态机，不是「一问一答」：
- 收到索要口令 → 发口令（最多 2 次，避免刷屏）；
- 收到小程序按钮 → 开页面点「我是人类」（最多 3 轮）；
- 两者可以在同一次领取中任意顺序发生，直到收到到账/失败回执或总超时。

设计约束（与其它 claimer 一致）：
- 口令提取不出来就不猜、不发送，直接按不可重试失败返回；
- bot 明确回「口令错误」→ 立即判失败，不重发；
- 页面里找不到「我是人类」也不乱点，只记录页面文本并截图留证；
- 所有等待都有超时，避免单笔领取把并发槽挂死。
"""
import asyncio
import logging
import re
import time
from urllib.parse import parse_qs, urlparse

from telethon import events
from telethon.tl import functions

from core.buttons import btn_text, btn_type, btn_url, iter_buttons
from .base import BLOCKED_KW, EMPTY_KW, SUCCESS_KW, ClaimResult, extract_amount

log = logging.getLogger("core.ppay")

# ── 口令提取 ────────────────────────────────────────────────────
# 实测两种写法：「口令：ABC123」（冒号）/「口令 ABC123」（空白分隔）。
# 按「冒号 → 空白 → 无分隔 → 换行」的顺序找，先严格后宽松。
_PASS_COLON_RE = re.compile(
    r"(?:红包)?口令\s*[:：]\s*([^\s，。,.！!？?、；;\n]{2,64})", re.IGNORECASE)
_PASS_SPACE_RE = re.compile(
    r"(?:红包)?口令[ \t\u3000]+([^\s，。,.！!？?、；;\n]{2,64})", re.IGNORECASE)
_PASS_GLUE_RE = re.compile(
    r"(?:红包)?口令\s*([^\s，。,.！!？?、；;\n]{2,64})", re.IGNORECASE)
# 兜底：单独的「口令」二字换行跟着内容
_PASS_LINE_RE = re.compile(r"口令[^\n]{0,8}\n\s*([^\s\n]{2,64})")

# 说明性文案（不是口令）：命中即丢弃该候选，继续找下一个
_PASS_NOT_WORDS = (
    "在下方", "在下面", "如下", "见下", "下方", "下面", "复制", "本条",
    "消息", "发给", "发送给", "机器人", "领取", "红包", "输入", "查看",
    "获取", "点击", "请",
)

# bot 索要口令的文案特征
_ASK_PASS_KW = ("口令", "请输入", "請輸入", "输入口令", "發送口令", "发送口令")
# bot 明确否定口令 → 立即失败，不重发（重发容易被风控）
_PASS_REJECT_KW = ("口令错误", "口令不正确", "口令无效", "口令已失效", "口令已过",
                   "口令錯誤", "口令不正確", "口令無效", "口令已失效",
                   "验证失败", "驗證失敗", "验证未通过", "驗證未通過",
                   "验证码错误", "驗證碼錯誤")

# 人机验证点击目标（页面内的可点文字）
_HUMAN_LABELS = ("我是人类", "我是人類", "I'm human", "I am human", "I’m human",
                 "我不是机器人", "我不是機器人", "点击验证", "點擊驗證",
                 "验证", "驗證")

# webview / miniapp 按钮类型（btn_type 的小写短名）
_WEBVIEW_TYPES = ("webview", "web_view", "simplewebview", "simple_web_view",
                  "web_app", "webapp", "botapp", "app", "bot_app")

_CLAIM_TOTAL_S = 70.0     # 叠加验证：口令 + 人机可能串行，给足时间
_PAGE_TOTAL_S = 32.0
_MAX_PASS_SENDS = 2
_MAX_WEBVIEW_ROUNDS = 3


def _looks_webview(btype: str | None) -> bool:
    """按钮是否为小程序 / webview 类（版本差异导致短名不统一，按包含判断）。"""
    t = (btype or "").lower()
    if not t:
        return False
    return t in _WEBVIEW_TYPES or "webview" in t or "web_view" in t \
        or "web_app" in t or "botapp" in t or "bot_app" in t


def _looks_like_passphrase(v: str) -> bool:
    """候选值是否像口令：排除说明性文案与空值。"""
    if not v or len(v) < 2 or "口令" in v:
        return False
    if any(w in v for w in _PASS_NOT_WORDS):
        return False
    return bool(re.search(r"[0-9A-Za-z\u4e00-\u9fff]", v))


def extract_passphrase(text: str | None) -> str | None:
    """从群消息文本提取口令；提取不到返回 None（不猜）。"""
    t = text or ""
    if not t:
        return None
    for rx in (_PASS_COLON_RE, _PASS_SPACE_RE, _PASS_GLUE_RE, _PASS_LINE_RE):
        for m in rx.finditer(t):
            v = (m.group(1) or "").strip().strip("`'\"“”‘’《》<>[]()（）")
            if _looks_like_passphrase(v):
                return v
    return None


def classify_bot_reply(text: str | None, buttons: list[tuple[str, str, str | None]]) -> tuple[str, object]:
    """判定 bot 私聊回复的类型，返回 (action, payload)。

    buttons: [(btn_type, btn_text, btn_url_or_data)]
    action:
      receipt    —— 已到账/已领完/被拒，payload=原始文本
      passphrase —— 索要口令
      pass_reject—— 明确否定口令/验证失败
      webview    —— 需要打开的小程序/网页按钮，payload=URL（可能为 None，需再签名）
      unknown    —— 无法归类
    """
    t = (text or "").strip()
    for btype, btext, bdata in buttons:
        if _looks_webview(btype):
            return "webview", bdata

    if any(k in t for k in _PASS_REJECT_KW):
        return "pass_reject", t

    amount = extract_amount(t)
    if amount or any(k in t for k in SUCCESS_KW):
        return "receipt", t
    if any(k in t for k in EMPTY_KW) or any(k in t for k in BLOCKED_KW):
        return "receipt", t
    if any(k in t for k in _ASK_PASS_KW):
        return "passphrase", t
    return "unknown", t


class PPayClaimer:
    """PPay 领取器：/start 进私聊 → 口令 / 小程序人机（可叠加）→ 等到账。"""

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
    _CLICK_JS = """(labels) => {
        const norm = (s) => (s || '').replace(/\\s+/g, '').trim().toLowerCase();
        const all = Array.from(document.querySelectorAll('button, a, div, span, p, input, label'));
        for (const el of all) {
            const txt = norm(el.innerText || el.value || el.getAttribute && el.getAttribute('aria-label') || '');
            if (!txt || txt.length > 24) continue;
            for (const label of labels) {
                const l = norm(label);
                if (txt === l || txt.includes(l)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) {
                        try { el.click(); } catch (e) { continue; }
                        return (el.innerText || '').trim();
                    }
                }
            }
        }
        return null;
    }"""

    async def _click_in_frames(self, page) -> str | None:
        """在主文档 + 所有 iframe 里找并点击验证文案（验证码组件常在 iframe 内）。"""
        frames = [page.main_frame] + [f for f in page.frames if f is not page.main_frame]
        for fr in frames:
            try:
                r = await asyncio.wait_for(
                    fr.evaluate(self._CLICK_JS, list(_HUMAN_LABELS)), 6)
            except Exception:
                continue
            if r:
                return r
        return None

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
        clicked_label = None
        try:
            page = await ctx.new_page()
            tm["page_start"] = time.time()
            await asyncio.wait_for(page.goto(url, wait_until="domcontentloaded", timeout=15000), 18)
            tm["page_loaded"] = time.time()
            await asyncio.sleep(1.2)

            deadline = time.time() + 14
            while time.time() < deadline and not clicked_label:
                clicked_label = await self._click_in_frames(page)
                if not clicked_label:
                    await asyncio.sleep(0.8)
            tm["human_clicked"] = time.time() if clicked_label else None
            if clicked_label:
                # 部分小程序点完「我是人类」还要再点一次「确认/继续」
                await asyncio.sleep(1.0)
                await self._click_in_frames(page)
            await asyncio.sleep(1.2)

            try:
                body = await page.evaluate("() => (document.body ? document.body.innerText : '')")
            except Exception:
                body = ""
            if not clicked_label:
                try:
                    shot = f"/tmp/ppay-nohuman-{int(time.time())}.png"
                    await asyncio.wait_for(page.screenshot(path=shot), 6)
                    log.info(f"PPay 人机页未命中，已截图 {shot}")
                except Exception:
                    pass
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
        done_fut: asyncio.Future = loop.create_future()
        wv_lock = asyncio.Lock()
        st = {
            "passphrase": passphrase or extract_passphrase(group_text),
            "pass_sent": 0,
            "webview_rounds": 0,
            "closed": False,
            "last": "",
        }

        def finish(kind: str, text: str):
            st["last"] = text
            if not done_fut.done():
                done_fut.set_result((kind, text))

        async def _do_webview(url: str | None, text: str):
            """打开小程序并点「我是人类」。可与口令流程交错、可多轮。"""
            async with wv_lock:
                if st["closed"] or st["webview_rounds"] >= _MAX_WEBVIEW_ROUNDS:
                    return
                st["webview_rounds"] += 1
                n = st["webview_rounds"]
                if not url:
                    url = await self._sign_webview(bot_entity, text, tm)
                elif "t.me/" in url:
                    # miniapp 按钮常给 t.me/<bot>/<app>?startapp=…，浏览器打不开，先换签名 URL
                    url = (await self._app_webview_url(bot_entity, url)
                           or await self._plain_webview_url(bot_entity, url)
                           or url)
                if not url:
                    log.warning(f"PPay 人机验证按钮取不到 URL（第{n}轮），跳过")
                    return
                if "t.me/" in url:
                    log.warning(f"PPay 人机验证拿到的仍是 t.me 链接（第{n}轮），浏览器无法打开：{url[:80]}")
                    return
                tm["webview"] = time.time()
                log.info(f"🧑‍⚖️ PPay 人机验证 第{n}轮: {url[:90]}")
                try:
                    ok, body = await asyncio.wait_for(self._click_human(url, tm), _PAGE_TOTAL_S)
                except Exception as e:
                    ok, body = False, f"{type(e).__name__}: {e}"
                tm["feedback"] = body
                log.info(f"🧑‍⚖️ PPay 点「我是人类」第{n}轮: "
                         f"{'命中' if ok else '未命中'} 页面={body[:60]!r}")
                # 点击后不直接判定成功，交给后续到账回执

        async def _on_bot(ev):
            if st["closed"]:
                return
            msg = ev.message
            text = getattr(msg, "text", None) or ""
            buttons = [(btn_type(b), btn_text(b), btn_url(b) or None) for b in iter_buttons(msg)]
            action, payload = classify_bot_reply(text, buttons)
            log.debug(f"PPay 私聊回复: action={action} text={text[:80]!r}")

            if action == "receipt":
                finish("receipt", text)
                return
            if action == "pass_reject":
                finish("pass_reject", text)
                return
            if action == "passphrase":
                pw = st["passphrase"]
                if not pw:
                    log.warning(f"PPay 索要口令，但群消息里没提取到口令: {text[:60]!r}")
                    finish("no_pass", text)
                    return
                if st["pass_sent"] >= _MAX_PASS_SENDS:
                    log.warning("PPay 已发过口令仍被索要，判定口令无效（不重复刷屏）")
                    finish("pass_reject", text)
                    return
                st["pass_sent"] += 1
                try:
                    await self.client.send_message(bot_entity, pw)
                    tm["pass_sent"] = time.time()
                    log.info(f"🔑 PPay 口令已发送(第{st['pass_sent']}次): {pw[:12]}…")
                except Exception as e:
                    log.debug(f"PPay 口令发送失败: {e}")
                return
            if action == "webview":
                await _do_webview(payload, text)
                return

        self.client.add_event_handler(_on_bot, events.NewMessage(from_users=bot_full.id))
        try:
            await self.client.send_message(bot_entity, f"/start {start_param}")
            tm["start_sent"] = time.time()

            status, text = "timeout", ""
            try:
                status, text = await asyncio.wait_for(done_fut, _CLAIM_TOTAL_S)
            except asyncio.TimeoutError:
                pass
            st["closed"] = True

            if status == "receipt":
                amount = extract_amount(text)
                if any(k in text for k in EMPTY_KW) or any(k in text for k in BLOCKED_KW):
                    tm["feedback"] = text
                    return ClaimResult(False, amount, retryable=False)
                log.info(f"💰 {text.strip()[:80]}")
                return ClaimResult(True, amount, "ppay", retryable=False)
            if status == "pass_reject":
                tm["feedback"] = text
                log.warning(f"PPay 口令/验证被拒: {text[:60]!r}")
                return ClaimResult(False, retryable=False)
            if status == "no_pass":
                tm["feedback"] = text
                return ClaimResult(False, retryable=False, error_reason="blocked")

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
                if any(k in tail for k in _PASS_REJECT_KW):
                    return ClaimResult(False, retryable=False)
            return ClaimResult(False, retryable=True)
        finally:
            st["closed"] = True
            try:
                self.client.remove_event_handler(_on_bot)
            except Exception:
                pass

    # ── 小程序 URL 签名 ─────────────────────────────────────
    async def _sign_webview(self, bot_entity, text: str, tm: dict) -> str | None:
        """webview 按钮没带 URL 时，逐级尝试签名取 URL。"""
        try:
            msgs = await self.client.get_messages(bot_entity, limit=4)
        except Exception:
            msgs = []
        saw_webview = False
        for m in msgs:
            for b in iter_buttons(m):
                bt = btn_type(b)
                url = btn_url(b)
                if not _looks_webview(bt) and not (url and "t.me/" in url):
                    continue
                saw_webview = True
                if url and url.startswith("http") and "t.me/" not in url:
                    return url
                got = await self._app_webview_url(bot_entity, url)
                if got:
                    return got
                got = await self._plain_webview_url(bot_entity, url)
                if got:
                    return got
        if saw_webview:
            # 最后兜底：bot 主菜单小程序（部分 PPay 文案只给「打开小程序」，不带 URL）
            return await self._main_webview_url(bot_entity)
        return None

    async def _app_webview_url(self, bot_entity, url: str | None) -> str | None:
        """t.me/<bot>/<shortname> 形态 → RequestAppWebView 换签名 URL。"""
        if not url or "t.me/" not in url:
            return None
        try:
            p = urlparse(url)
            parts = [x for x in p.path.strip("/").split("/") if x]
            if len(parts) < 2:
                return None
            short = parts[1]
            q = parse_qs(p.query)
            start = (q.get("startapp") or q.get("start") or [None])[0]
            from telethon.tl.types import InputBotAppShortName
            app = InputBotAppShortName(
                bot_id=await self.client.get_input_entity(bot_entity), short_name=short)
            res = await asyncio.wait_for(self.client(
                functions.messages.RequestAppWebViewRequest(
                    peer=bot_entity, app=app, platform="android", start_param=start)), 12)
            return getattr(res, "url", None)
        except Exception as e:
            log.debug(f"PPay RequestAppWebView 失败: {e}")
            return None

    async def _plain_webview_url(self, bot_entity, url: str | None) -> str | None:
        try:
            res = await asyncio.wait_for(self.client(
                functions.messages.RequestWebViewRequest(
                    peer=bot_entity, bot=bot_entity, platform="android",
                    from_bot_menu=True, url=url or "https://t.me/")), 12)
            return getattr(res, "url", None)
        except Exception as e:
            log.debug(f"PPay RequestWebView 失败: {e}")
            return None

    async def _main_webview_url(self, bot_entity) -> str | None:
        try:
            res = await asyncio.wait_for(self.client(
                functions.messages.RequestMainWebViewRequest(
                    peer=bot_entity, bot=bot_entity, platform="android")), 12)
            return getattr(res, "url", None)
        except Exception as e:
            log.debug(f"PPay RequestMainWebView 失败: {e}")
            return None
