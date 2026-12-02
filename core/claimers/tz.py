"""天子娱乐 0597 TZ Mini App 红包领取器（页面驱动，确定性脚本，不调 AI）。

链路（用户模板 + 实盘 DOM 探测双重确认）：
    t.me/TZ0597HBbot/tzfl?startapp=<base64(issueNumber,bot_id)> 蓝色文字超链
    → Telethon RequestWebViewRequest(url=完整链接) 拿带账号签名的 WebView URL
       （返回 URL 必须含 tgWebAppStartParam，否则红包入口丢失 → 直接失败）
    → 共享 Chromium 打开该 URL（补全 TG WebApp SDK 环境参数）
    → 注入确定性 MutationObserver 自动点击脚本：
         ① 关「温馨提示」→ 不再提醒 / Don't Remind Again（close-btn）
         ② 关「请及时设置登录密码」→ 暂不设置 / Not Now / Later / Skip
         ③ 绝不点 设置密码 / Set Up Now / 彩票 / 我的彩票 / 安全中心
         ④ 点首页右侧悬浮倒计时红包 .floatingEffect（外层 .stepOne）→ 弹「天降红包」
         ⑤ 点红包中间的「开」/ Open / .openBtn
    → 判定：成功（金额/领取成功/已存入/到账）/ 需加群 / 平台暂时不可用 / 失败

关键点（模板「已知错误做法」，实盘验证）：
  - 必须传【完整链接】给 RequestWebViewRequest.url；改 start_param= 或
    RequestMainWebView 都会丢掉 startapp 入口（只开首页，红包不出现）。
  - 弹窗没出现时不能直接判「账号不可领取」，只能判本次未解出。
  - 页面实盘是英文（Tips / Don't Remind Again / Set Up Now / Open），
    模板是中文，故全部文案与选择器做中英双语兼容。
  - 每个账号用自己的在线 client 签名（initData 绑定账号身份，不可跨号复用），
    不新建 Telegram 连接、不占用 tdata。
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from telethon import functions

from .base import ClaimResult

log = logging.getLogger("core.claimers.tz")

TZ_BOT = "TZ0597HBbot"

# 浏览器是重资源：进程级单例，所有账号共享同一 Chromium，各自 new_context
# 隔离指纹/缓存。避免 125 个账号各起一个进程把服务器内存打爆。
_TZ_BROWSER = None
_TZ_BROWSER_LOCK = threading.Lock()
# 事件循环内串行化首次创建（asyncio.Lock 懒建，避免跨 loop 绑定）
_TZ_ASYNC_LOCK: asyncio.Lock | None = None


def _get_async_lock() -> asyncio.Lock:
    global _TZ_ASYNC_LOCK
    if _TZ_ASYNC_LOCK is None:
        _TZ_ASYNC_LOCK = asyncio.Lock()
    return _TZ_ASYNC_LOCK


async def _get_browser():
    """取进程级共享 Chromium（首次创建，掉线自动重建一次）。"""
    global _TZ_BROWSER
    async with _get_async_lock():
        b = _TZ_BROWSER
        if b is not None and getattr(b, "is_connected", lambda: False)():
            return b
        from core.browser import launch_browser
        b, _closer = await asyncio.wait_for(launch_browser(), 20)
        _TZ_BROWSER = b
        log.info("TZ 共享浏览器就绪")
        return b
# 首页/WebApp 域名（仅用于日志与入口校验，不强依赖具体域名）
_SIGN_START_KEY = "tgWebAppStartParam"

# ── 结果判定文案（中英双语；只认「点开之后」新增的文本，避开首页常驻的
#    Lottery/彩票/余额 等噪音）──────────────────────────────────────
_SUCCESS_KW = ("领取成功", "已存入", "存入余额", "到账", "已到账", "恭喜获得",
               "成功领取", "领取完成", "获得红包", "红包金额",
               "Congratulations", "Received", "Credited", "Successfully",
               "claimed", "You got", "You received")
_NEED_GROUP_KW = ("请先加入", "加入红包指定", "指定的TG群", "指定群",
                  "加入指定群", "加群后", "Join the group", "Join group",
                  "join our group", "请先关注", "先加入")
_BUSY_KW = ("群成员验证暂时不可用", "暂时不可用", "请稍后重试", "验证暂时",
            "temporarily unavailable", "try again later", "service unavailable",
            "verification unavailable", "please try again")
_EMPTY_KW = ("已领完", "已領完", "已抢完", "已搶完", "红包已领完", "来晚了",
             "活动已结束", "活動已結束", "已结束", "已過期", "已过期",
             "expired", "out of stock", "already claimed", "too late", "ended")
# 明确金额：数字 + 可选币种（成功文案里通常紧跟）
_AMOUNT_RE = re.compile(r"([\d]+(?:\.\d+)?)\s*(USDT|U|TRX|CNY|RMB|元|余额|Balance)?",
                        re.IGNORECASE)


def validate_signed_url(url: str) -> bool:
    """签名 URL 是否保住了本次红包入口（tgWebAppStartParam）。

    实盘：传完整链接 → .../index?tgWebAppStartParam=<base64>#tgWebAppData=...
          传 start_param= / RequestMainWebView → 只有 /index#tgWebAppData（丢入口）。
    """
    if not url or not url.startswith("http"):
        return False
    q = parse_qs(urlsplit(url).query)
    return _SIGN_START_KEY in q and bool(q[_SIGN_START_KEY][0])


def extract_amount(text: str) -> str | None:
    """从成功文案里抽金额；抽不到返回 None（成功仍成立，只是无金额）。"""
    if not text:
        return None
    m = _AMOUNT_RE.search(text)
    if not m:
        return None
    val = m.group(1)
    unit = (m.group(2) or "").upper()
    return f"{val} {unit}".strip() if unit else val


def judge_tz(new_text: str) -> tuple[str, str | None]:
    """判定「点开之后」新增页面文本 → (verdict, amount)。

    verdict ∈ success / need_group / busy / empty / none。
    纯函数，便于单测；调用方保证传入的是点开后的增量文本，不含首页常驻文案。
    """
    if not new_text:
        return "none", None
    t = new_text.strip()
    # 门槛/失败类优先于「成功」（避免「领取成功前请先加入…」误判）
    if any(k.lower() in t.lower() for k in _NEED_GROUP_KW):
        return "need_group", None
    if any(k.lower() in t.lower() for k in _BUSY_KW):
        return "busy", None
    if any(k.lower() in t.lower() for k in _EMPTY_KW):
        return "empty", None
    if any(k.lower() in t.lower() for k in _SUCCESS_KW):
        return "success", extract_amount(t)
    return "none", None


def build_autoclick_js() -> str:
    """确定性自动点击脚本：Element 一出现就点，无需 Python 往返（极速）。

    通过 window.__tz 暴露状态给 Python 判定：
      state.steps   已完成的点击步骤
      state.base    页面稳定后的正文快照
      state.newText 点「开」之后相对 base 的新增文本（结果判定输入）
      state.done    是否已点过「开」
    安全红线：白名单外的元素一律不点，尤其 Set Up Now / 彩票 / 我的彩票。
    """
    return r"""
(() => {
  if (window.__tz) return;
  const S = { steps: [], base: '', newText: '', done: false, t0: Date.now() };
  window.__tz = S;

  const CLOSE_KW = ['不再提醒', "Don't Remind Again", "Don't remind again",
                    '暂不设置', 'Not Now', 'Later', 'Skip', '关闭', 'Cancel', '知道了'];
  // 绝不点击：设置密码 / 彩票 / 我的彩票 / 安全中心（模板明确列为错误做法）
  const FORBID_KW = ['设置密码', 'Set Up Now', 'Set up now', 'Set Password',
                     '彩票', '我的彩票', 'Lottery', 'My Lottery', 'My Bet',
                     '安全中心', 'Security Center', 'App Download', '下载'];
  const OPEN_KW = ['开', 'Open', 'OPEN', '立即领取', '领取红包', '拆红包'];

  const txt = (e) => ((e.innerText || e.textContent || '') || '').trim();
  const hit = (t, arr) => arr.some(k => t === k || (k.length >= 2 && t.includes(k)));
  const forbidden = (t) => hit(t, FORBID_KW);
  const visible = (e) => {
    if (!e || !e.getBoundingClientRect) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const click = (e, tag) => {
    try { e.click(); S.steps.push(tag + ':' + (txt(e) || e.className || '').slice(0, 24)); return true; }
    catch (_) { return false; }
  };

  let baseReady = false;
  function scan() {
    try {
      const body = document.body ? txt(document.body) : '';
      // 页面稳定（有内容且出现过悬浮红包或倒计时）后记录基线
      if (!S.base && body.length > 40) S.base = body;

      // ① 关提示层：只点 CLOSE_KW 且不在 FORBID 的可点击元素
      const clickables = document.querySelectorAll(
        'button, [class*="btn"], [class*="Btn"], [onclick], [role="button"], a, div, span');
      for (const e of clickables) {
        const t = txt(e);
        if (!t || t.length > 24 || !visible(e)) continue;
        const isClose = CLOSE_KW.some(k => t === k || (k.length >= 4 && t.includes(k)));
        if (!isClose || forbidden(t)) continue;
        // 已点过同类则跳过，避免 MutationObserver 反复点
        if (S.steps.some(s => s.startsWith('close:') && s.includes(t.slice(0, 8)))) continue;
        click(e, 'close');
      }

      // ② 点悬浮红包 .floatingEffect（只一次）——本次红包的真正入口
      if (!S.steps.some(s => s.startsWith('float:'))) {
        let f = document.querySelector('.floatingEffect');
        if (!f) f = document.querySelector('[class*="floating"]');
        if (!f && S.steps.length === 0) {
          // .stepOne 外层背景图兜底（模板提到外层可能是 stepOne）
          f = document.querySelector('.stepOne');
        }
        if (f && visible(f)) click(f, 'float');
      }

      // ③ 点「开」/ Open / .openBtn（弹窗出现后，只一次）
      if (!S.done && S.steps.some(s => s.startsWith('float:'))) {
        let o = document.querySelector('.openBtn, [class*="openBtn"], [class*="open-btn"]');
        if (!o) {
          for (const e of clickables) {
            const t = txt(e);
            if (!t || t.length > 8 || !visible(e) || forbidden(t)) continue;
            if (OPEN_KW.some(k => t === k)) { o = e; break; }
          }
        }
        if (o && visible(o)) {
          if (click(o, 'open')) {
            S.done = true;
            S.base = S.base || body;   // 固定基线：只认点开后新增文本
          }
        }
      }

      // ④ 点开后：计算相对基线的新增文本，供 Python 判定
      if (S.done) {
        const cur = body;
        if (S.base && cur !== S.base) {
          const baseLines = S.base.split(/\n+/).map(x => x.trim()).filter(Boolean);
          const added = cur.split(/\n+/).map(x => x.trim()).filter(Boolean)
                           .filter(x => !baseLines.includes(x));
          S.newText = added.join('\n').slice(0, 2000);
        } else if (!S.base) {
          S.base = body;
        }
      }
    } catch (e) { /* 页面跳转/重渲染时静默，下个 tick 再来 */ }
  }

  const mo = new MutationObserver(scan);
  try { mo.observe(document.documentElement, { childList: true, subtree: true, characterData: true }); }
  catch (_) {}
  setInterval(scan, 120);
  document.addEventListener('DOMContentLoaded', scan);
  scan();
})();
"""


class TZClaimer:
    """每账号一个实例（grabber 持有），用在线 client 签名、共享浏览器开页。"""

    def __init__(self, client, browser=None, timeout: float = 30.0):
        self.client = client
        self.browser = browser          # 可注入；为 None 时用进程级共享单例
        self.timeout = timeout
        self._bot_input = None         # 缓存 bot peer，省一次 get_input_entity
        from core.browser import PAGE_SEMAPHORE
        self._sem = PAGE_SEMAPHORE     # 全局并发槽，避免多账号同时开页 OOM

    async def _signed_url(self, full_url: str) -> str:
        """RequestWebViewRequest(url=完整链接) → 带账号签名的 WebView URL。"""
        if self._bot_input is None:
            self._bot_input = await self.client.get_input_entity(TZ_BOT)
        res = await asyncio.wait_for(self.client(
            functions.messages.RequestWebViewRequest(
                peer=self._bot_input, bot=self._bot_input,
                url=full_url, platform="android")), 12)
        return getattr(res, "url", "") or ""

    def _tg_env(self, url: str) -> str:
        """补全 @telegram-apps/sdk 需要的 hash 启动参数（同 VBiPay）。"""
        if "#tgWebAppData=" not in url:
            return url
        if "tgWebAppVersion=" not in url:
            url += "&tgWebAppVersion=8.0&tgWebAppPlatform=android"
        if "tgWebAppThemeParams=" not in url:
            url += ("&tgWebAppThemeParams=%7B%22bg_color%22%3A%22%23ffffff%22"
                    "%2C%22text_color%22%3A%22%23000000%22%7D")
        return url

    async def claim(self, webview_url: str, tm: dict | None = None,
                    chat_id=None, chat_title: str = "") -> ClaimResult:
        tm = tm if isinstance(tm, dict) else {}
        tm["mode"] = "tz"
        t0 = time.perf_counter()
        if not webview_url:
            return ClaimResult(False, retryable=False, error_reason="tz_no_url")

        # 1) 签名（每个账号自己的身份）
        try:
            signed = await self._signed_url(webview_url)
        except Exception as e:
            log.warning("TZ RequestWebView 失败: %s: %s", type(e).__name__, str(e)[:120])
            tm["feedback"] = f"TZ WebView 签名失败: {type(e).__name__}"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        # 入口校验：丢 startapp 就别白开浏览器（模板「只打开首页」错误做法）
        if not validate_signed_url(signed):
            log.warning("TZ 签名 URL 丢失红包入口(startapp): %s", signed[:120])
            tm["feedback"] = "TZ 签名 URL 未保留 startapp 入口（疑似只开首页）"
            return ClaimResult(False, retryable=False, error_reason="tz_entry_lost")
        tm["signed"] = time.time()
        url = self._tg_env(signed)

        # 2) 浏览器页面驱动（带全局并发槽 + 总超时）
        #    共享单例 Chromium 按需创建：没抢到 TZ 红包的账号不占用浏览器资源。
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=10)
        except asyncio.TimeoutError:
            tm["feedback"] = "TZ 页面并发槽耗尽"
            return ClaimResult(False, retryable=True, error_reason="busy")
        try:
            try:
                self.browser = await _get_browser()
            except Exception as e:
                log.warning("TZ 共享浏览器不可用: %s: %s", type(e).__name__, str(e)[:120])
                tm["feedback"] = "TZ 浏览器不可用"
                return ClaimResult(False, retryable=False, error_reason="claim_error")
            return await asyncio.wait_for(
                self._drive(url, tm, t0, chat_id, chat_title),
                timeout=self.timeout)
        except asyncio.TimeoutError:
            tm["feedback"] = f"TZ 页面流程超时（最后阶段 {tm.get('step', '?')}）"
            log.warning("TZ 页面流程超时 %.1fs (chat=%s)", time.perf_counter() - t0, chat_title)
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        except Exception as e:
            log.warning("TZ 页面流程异常: %s: %s", type(e).__name__, str(e)[:120])
            tm["feedback"] = f"TZ 页面异常: {type(e).__name__}"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        finally:
            self._sem.release()

    async def _drive(self, url: str, tm: dict, t0: float,
                     chat_id, chat_title: str) -> ClaimResult:
        tm["step"] = "create_page"
        browser = self.browser
        if browser is None or not getattr(browser, "is_connected", lambda: False)():
            tm["feedback"] = "TZ 共享浏览器已断开"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        ctx = await asyncio.wait_for(browser.new_context(
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"),
            viewport={"width": 390, "height": 844}), 8)
        page = None
        try:
            page = await asyncio.wait_for(ctx.new_page(), 8)
            page.set_default_timeout(1500)
            # 字体/媒体/统计噪音拦截，省下载（保留图片/脚本/XHR）
            async def _block(route):
                try:
                    if route.request.resource_type in ("font", "media"):
                        return await route.abort()
                    u = route.request.url
                    if any(k in u for k in ("umeng", "cnzz", "google-analytics",
                                            "googletagmanager", "/log.gif", "beacon")):
                        return await route.abort()
                except Exception:
                    pass
                return await route.fallback()
            try:
                await asyncio.wait_for(page.route("**/*", _block), 3)
            except Exception:
                pass
            await asyncio.wait_for(page.add_init_script(build_autoclick_js()), 5)

            tm["step"] = "navigate"
            try:
                await asyncio.wait_for(page.goto(url, wait_until="commit", timeout=12000), 13)
            except Exception as e:
                log.warning("TZ goto 异常(继续判页面): %s", type(e).__name__)

            # 轮询 window.__tz：点开 → 新增文本判定
            tm["step"] = "wait_result"
            deadline = time.perf_counter() + self.timeout - 2
            last_new = ""
            while time.perf_counter() < deadline:
                await asyncio.sleep(0.25)
                try:
                    st = await page.evaluate("() => window.__tz ? {...window.__tz} : null")
                except Exception:
                    continue
                if not st:
                    continue
                tm["steps"] = st.get("steps") or []
                new_text = st.get("newText") or ""
                if new_text:
                    last_new = new_text
                verdict, amount = judge_tz(new_text)
                if verdict != "none":
                    return await self._verdict(verdict, amount, st, tm, t0,
                                              page, chat_id, chat_title)
                # 兜底：脚本未捕获增量时，直接读一次 body（弹窗整体替换场景）
                if st.get("done") and not new_text:
                    try:
                        body = await page.evaluate(
                            "() => (document.body ? document.body.innerText : '') || ''")
                    except Exception:
                        body = ""
                    verdict, amount = judge_tz(body)
                    if verdict != "none":
                        return await self._verdict(verdict, amount, st, tm, t0,
                                                  page, chat_id, chat_title)
            # 超时：弹窗/结果都没出现 —— 模板明确「不能直接判账号不可领取」
            tm["feedback"] = (f"TZ 未等到领取结果（步骤={tm.get('steps')}, "
                              f"新增文本={last_new[:120]!r}）")
            tm["step"] = "no_result"
            log.info("TZ 未出结果 (chat=%s, %.2fs, steps=%s)",
                     chat_title, time.perf_counter() - t0, tm.get("steps"))
            return ClaimResult(False, retryable=True, error_reason="tz_no_popup")
        finally:
            if page is not None:
                try:
                    await asyncio.wait_for(page.close(), 3)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(ctx.close(), 3)
            except Exception:
                pass

    async def _verdict(self, verdict: str, amount, st: dict, tm: dict,
                       t0: float, page, chat_id, chat_title) -> ClaimResult:
        """把判定结果翻译成 ClaimResult；需加群/平台不可用做专门归因。"""
        tm["step"] = verdict
        dt = time.perf_counter() - t0
        steps = st.get("steps") or []
        if verdict == "success":
            tm["feedback"] = (f"TZ 领取成功{f' {amount}' if amount else ''} "
                              f"（页面 {dt:.2f}s，步骤 {steps}）")
            log.info("💰 天子 TZ 领取成功 %s (chat=%s, %.2fs)",
                     amount or "?", chat_title, dt)
            return ClaimResult(True, amount=amount, winner="tz", retryable=False)
        if verdict == "need_group":
            # 尽量从页面里找「指定群」的 t.me 链接自动加入，然后由上层重开红包
            joined = await self._try_join_group(page, chat_id)
            tm["feedback"] = ("TZ 需先加入指定 TG 群" +
                              ("（已自动加群，可重开）" if joined else "（页面未给出群链接）"))
            log.info("TZ 需加群 (chat=%s, auto_join=%s)", chat_title, bool(joined))
            return ClaimResult(False, retryable=bool(joined),
                               error_reason="need_join_group")
        if verdict == "busy":
            tm["feedback"] = "TZ 平台提示：TG群成员验证暂时不可用，请稍后重试"
            log.info("TZ 平台暂时不可用 (chat=%s)", chat_title)
            return ClaimResult(False, retryable=True, error_reason="busy")
        # empty / 其它失败
        tm["feedback"] = f"TZ 红包{verdict}（步骤 {steps}）"
        return ClaimResult(False, retryable=False, error_reason="exhausted"
                           if verdict == "empty" else "claim_error")

    async def _try_join_group(self, page, chat_id) -> bool:
        """需加群时尽力从页面提取 t.me 群链接并加入；拿不到返回 False。

        不做盲猜：只认页面 DOM 里真实存在的 t.me 邀请链接 / 加群按钮。
        """
        links = []
        try:
            links = await page.evaluate("""() => Array.from(
                document.querySelectorAll('a[href]'))
                .map(a => a.href).filter(h => h && h.indexOf('t.me/') >= 0)
                .slice(0, 10)""")
        except Exception:
            pass
        for lk in links:
            if "/tzfl" in lk or "startapp" in lk or TZ_BOT.lower() in lk.lower():
                continue
            try:
                from telethon.tl.functions.messages import ImportChatInviteRequest
                from telethon.tl.functions.channels import JoinChannelRequest
                m = re.search(r"t\.me/\+([A-Za-z0-9_-]+)", lk)
                if m:
                    await self.client(ImportChatInviteRequest(m.group(1)))
                else:
                    ent = await self.client.get_entity(lk)
                    await self.client(JoinChannelRequest(ent))
                log.info("TZ 已自动加入指定群: %s", lk[:80])
                return True
            except Exception as e:
                log.debug("TZ 加群失败 %s: %s", lk[:60], type(e).__name__)
        return False
