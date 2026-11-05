"""模块6 VBiPay 红包：群内跳转链接 → 私聊 VbiPayBot → WebView 网页点「领取」。

@vbqb 在群里发的红包是 t.me/VbiPayBot?start=rpl_XXX 跳转链接，领取流程：
1. 给 @VbiPayBot 发 /start rpl_XXX，bot 回一条带 WebView 按钮（不可复制）的消息
2. RequestWebView 打开领取页，等页面刷新出「领取」按钮 / 红包图按钮
3. 点击「领取」，页面显示领取金额 → 成功；bot 私聊回执作兜底判定

无验证码、无需 AI/打码，纯浏览器点击。
"""
import asyncio
import logging
import re
import time

from telethon import events
from telethon.tl import functions, types

Message = types.Message

from core.browser import PAGE_SEMAPHORE
from core.buttons import btn_type, btn_url
from .base import EMPTY_KW, SUCCESS_KW, ClaimResult, derive_error_reason

log = logging.getLogger("core.vbipay")

# 页面/回执里的金额：数字 + 币种（U/USDT/CNY/TRX 等）
_AMOUNT_RE = re.compile(r"([\d]+\.?\d*)\s*(USDT|TRX|CNY|U|RMB|元)", re.IGNORECASE)
# 页面加载后「领取」入口可能出现的最长等待
_CLAIM_BTN_TIMEOUT = 12.0
# 点击后等结果的最长时间
_RESULT_TIMEOUT = 15.0


# 页面加载前注入 Telegram WebApp 桥接模拟：SPA 会检测 window.Telegram.WebApp，
# 裸浏览器没有该对象会降级渲染成官网首页。initData 从 URL hash 的 tgWebAppData 解析。
_TG_WEBAPP_EMULATE_JS = """() => {
  try {
    const m = window.location.hash.match(/tgWebAppData=([^&]*)/);
    const initData = m ? decodeURIComponent(m[1]) : '';
    const qs = new URLSearchParams(initData);
    let user = null;
    try { user = JSON.parse(qs.get('user') || 'null'); } catch (e) {}
    const vp = { setText(){}, show(){}, hide(){}, onClick(){}, offClick(){},
                 enable(){}, disable(){}, showProgress(){}, hideProgress(){} };
    window.Telegram = { WebApp: {
      initData: initData,
      initDataUnsafe: {
        query_id: qs.get('query_id'), user: user,
        auth_date: Number(qs.get('auth_date') || 0),
        signature: qs.get('signature') || '',
        hash: qs.get('hash') || '',
      },
      version: '9.6', platform: 'android', colorScheme: 'light',
      themeParams: {}, isExpanded: true, isActive: true,
      viewportHeight: window.innerHeight, viewportStableHeight: window.innerHeight,
      headerColor: '#ffffff', backgroundColor: '#ffffff',
      isClosingConfirmationEnabled: false,
      ready(){}, expand(){}, close(){}, confirm(){},
      enableClosingConfirmation(){}, disableClosingConfirmation(){},
      setHeaderColor(){}, setBackgroundColor(){},
      openLink(u){ window.open(u, '_blank'); },
      openTelegramLink(u){}, openInvoice(u, cb){ if (cb) cb({status: 'cancelled'}); },
      showPopup(){}, showAlert(m){ console.log('alert', m); }, showConfirm(m, cb){ if (cb) cb(true); },
      requestWriteAccess(cb){ if (cb) cb(true); },
      requestContact(cb){ if (cb) cb(false); },
      MainButton: vp, BackButton: { show(){}, hide(){}, onClick(){}, offClick(){} },
      SettingsButton: { show(){}, hide(){}, onClick(){}, offClick(){} },
      HapticFeedback: { impactOccurred(){}, notificationOccurred(){}, selectionChanged(){} },
      CloudStorage: { setItem(k,v,cb){ if (cb) cb(null,true); },
                      getItem(k,cb){ if (cb) cb(null,''); },
                      getItems(k,cb){ if (cb) cb(null,{}); },
                      removeItem(k,cb){ if (cb) cb(null,true); },
                      getKeys(cb){ if (cb) cb(null,[]); } },
    }};
    // 原生客户端桥接（telegram-web-app.js 会检测）
    window.TelegramWebviewProxy = { postEvent(){}, };
    // VBiPay App 内嵌 webview 桥接存根（页面环境检测 ze()||Le() 用）
    window.flutter_inappwebview = { callHandler(){ return Promise.resolve(null); } };
  } catch (e) { console.error('tg-emulate error', e); }
}"""


class VbipayClaimer:
    """VBiPay 网页领取器。browser 由调度方预启动并复用（与 webapp 共享实例）。"""

    def __init__(self, client, browser):
        self.client = client
        self.browser = browser
        # 同一账号串行：事件按 bot_id 过滤，但浏览器页/DM 回执仍可能串包
        self._claim_lock = asyncio.Lock()

    async def claim(self, start_param: str, tm: dict,
                    bot_username: str = "VbiPayBot") -> ClaimResult:
        async with self._claim_lock:
            return await self._claim_locked(start_param, tm, bot_username)

    async def _claim_locked(self, start_param: str, tm: dict,
                            bot_username: str) -> ClaimResult:
        tm["mode"] = "vbipay"
        try:
            bot_entity = await self.client.get_input_entity(bot_username)
            bot_full = await self.client.get_entity(bot_entity)
        except Exception as e:
            log.warning(f"解析 @{bot_username} 失败: {e}")
            tm["fail_reason"] = f"无法解析 bot @{bot_username}"
            return ClaimResult(False, retryable=False, error_reason="blocked")
        bot_id = bot_full.id

        loop = asyncio.get_running_loop()
        wv_fut = loop.create_future()
        res_fut = loop.create_future()

        async def _wv_handler(ev):
            mk = ev.message.reply_markup
            if not mk:
                return
            for row in mk.rows:
                for btn in row.buttons:
                    if btn_type(btn) == "webview" and not wv_fut.done():
                        url = btn_url(btn)
                        if url:
                            wv_fut.set_result(url)

        async def _res_handler(ev):
            t = ev.message.text or ""
            if not t:
                return
            # 失败优先（EMPTY 先于 SUCCESS，与 base 约定一致）
            if any(k in t for k in EMPTY_KW):
                if not res_fut.done():
                    res_fut.set_result(("fail", t))
            elif any(k in t for k in SUCCESS_KW) or "🎉" in t:
                if not res_fut.done():
                    res_fut.set_result(("ok", t))

        self.client.add_event_handler(_wv_handler, events.NewMessage(from_users=bot_id))
        self.client.add_event_handler(_res_handler, events.NewMessage(from_users=bot_id))
        try:
            await self.client.send_message(bot_entity, f"/start {start_param}")
            tm["start_sent"] = time.time()
            try:
                webview_url = await asyncio.wait_for(wv_fut, 8.0)
            except asyncio.TimeoutError:
                tm["step"] = "start"
                tm["fail_reason"] = "8秒内未收到领取页面按钮"
                log.debug("VBiPay 未回 WebView 按钮")
                return ClaimResult(False, retryable=True)
            tm["webview"] = time.time()
            log.info(f"VBiPay 按钮URL: {webview_url[:120]}")

            ok, page_text = await self._open_and_claim(bot_entity, webview_url, tm)
            if ok:
                amount = self._extract_amount(page_text)
                tm["step"] = "done"
                tm["amount"] = time.time()
                tm["output"] = (page_text or "")[:200]
                log.info(f"💰 VBiPay 领取成功: {amount or page_text[:60]}")
                return ClaimResult(True, amount, "vbipay", retryable=False)

            # 页面未出明确结果 → 等 bot 私聊回执兜底
            try:
                status, text = await asyncio.wait_for(res_fut, 6.0)
            except asyncio.TimeoutError:
                status, text = "timeout", ""
        finally:
            self.client.remove_event_handler(_wv_handler)
            self.client.remove_event_handler(_res_handler)

        if status == "ok":
            amount = self._extract_amount(text)
            tm["step"] = "done"
            tm["amount"] = time.time()
            tm["output"] = text.strip()
            log.info(f"💰 {text.strip()[:80]}")
            return ClaimResult(True, amount, "vbipay", retryable=False)
        if status == "fail" and text:
            tm["step"] = "done"
            tm["output"] = text.strip()
            tm["feedback"] = text
            tm["fail_reason"] = derive_error_reason(text) or "领取失败"
            log.info(f"🈳 {text.strip()[:80]}")
            return ClaimResult(False, self._extract_amount(text), "vbipay",
                               retryable=False, error_reason=derive_error_reason(text))
        # 页面点了但两边都没回执 → 视为已提交（不重试，避免重复领取）
        if tm.get("clicked"):
            tm["step"] = "submit"
            tm["output"] = "已点击领取，等待 bot 确认"
            log.info("✅ VBiPay 已点击领取，等待 bot 确认")
            return ClaimResult(True, None, "vbipay", retryable=False)
        tm["step"] = "webview"
        tm["fail_reason"] = tm.get("fail_reason") or "领取页未出结果"
        return ClaimResult(False, None, "vbipay", retryable=False)

    async def _open_and_claim(self, bot_entity, webview_url: str, tm: dict) -> tuple[bool, str]:
        """RequestWebView → 打开领取页 → 等「领取」按钮 → 点击 → 等金额结果。"""
        try:
            res = await self.client(functions.messages.RequestWebViewRequest(
                peer=bot_entity, bot=bot_entity, url=webview_url, platform="android"))
            url = res.url
            # @telegram-apps/sdk 环境检测要求 hash 里有完整启动参数
            if "#tgWebAppData=" in url:
                if "tgWebAppVersion=" not in url:
                    url += "&tgWebAppVersion=8.0&tgWebAppPlatform=android"
                if "tgWebAppThemeParams=" not in url:
                    url += ("&tgWebAppThemeParams=%7B%22bg_color%22%3A%22%23ffffff%22"
                            "%2C%22text_color%22%3A%22%23000000%22%7D")
            log.info(f"VBiPay WebView URL尾: ...{url[-90:]}")
        except Exception as e:
            log.error(f"VBiPay RequestWebView 失败: {e}")
            tm["fail_reason"] = "打开领取页失败"
            return False, ""

        # 全局并发槽：多个账号同时抢时排队，避免 Chromium 并发过多 CPU 排队变慢
        async with PAGE_SEMAPHORE:
            return await self._do_claim_page(bot_entity, webview_url, tm)

    async def _do_claim_page(self, bot_entity, webview_url: str, tm: dict) -> tuple[bool, str]:
        """真正的页面领取逻辑（在 semaphore 保护下运行）。"""
        # 模拟 Telegram Android 客户端内嵌浏览器：UA 不对时 SPA 会降级成官网首页
        ctx = await self.browser.new_context(
            viewport={"width": 420, "height": 780}, device_scale_factor=2,
            is_mobile=True, has_touch=True, locale="zh-CN",
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.6099.144 Mobile Safari/537.36 "
                        "Telegram-Android/11.4.2 (Pixel 7; Android 13; SDK 33; HIGH)"))
        page = await ctx.new_page()
        try:
            # 排查期：记录控制台报错和 API 响应，看 SPA 为何渲染成首页
            page.on("console", lambda m: log.info(f"页console[{m.type}]: {m.text[:150]}")
                    if m.type in ("error", "warning") else None)
            def _on_resp(r):
                if "/api" in r.url or r.status >= 400:
                    log.info(f"页响应 {r.status} {r.url[:110]}")
            page.on("response", _on_resp)
            page.on("framenavigated", lambda f: log.info(f"主帧导航: {f.url[:110]}")
                    if f.parent_frame is None else None)
            await page.add_init_script(_TG_WEBAPP_EMULATE_JS)
            # 提速 + 反检测拦截，一个路由全做：
            # - disable-devtool 反调试库：拦死，防误判跳官网
            # - 图片/媒体/字体：红包页大图和动画是加载大头，按钮是 DOM 文本不受影响
            async def _intercept(route):
                req = route.request
                if (req.resource_type in ("image", "media", "font")
                        or "disable-devtool" in req.url):
                    await route.abort()
                else:
                    await route.continue_()
            await page.route("**/*", _intercept)
            # commit = HTTP 首字节到了就往下走，不等浏览器解析完 DOM
            # 然后快速轮询按钮（150ms），按钮一渲染出来立刻点
            await page.goto(url, wait_until="commit", timeout=12000)
            log.info(f"VBiPay 页面落地URL: {page.url[:150]}")
            # 快速轮询开包按钮：红包页按钮是 JS 渲染出来的，不等整个 DOM ready
            btn = None
            deadline = time.monotonic() + _CLAIM_BTN_TIMEOUT
            _selectors = ("text=点击开启", "text=開", "text=领取")
            while time.monotonic() < deadline:
                for sel in _selectors:
                    try:
                        loc = page.locator(sel).first
                        count = await loc.count()
                        if count > 0:
                            try:
                                await loc.wait_for(state="visible", timeout=150)
                                btn = loc
                                break
                            except Exception:
                                pass
                    except Exception:
                        continue
                if btn:
                    break
                await asyncio.sleep(0.15)
            if btn is None:
                # 按钮可能是 canvas 绘制（DOM 无节点）：点红包图中央「開」金币兜底
                body = await self._body_text(page)
                if "点击开启" in body or "開" in body:
                    vp = page.viewport_size or {"width": 390, "height": 844}
                    await page.mouse.click(vp["width"] / 2, vp["height"] * 0.58)
                    btn = "coord"
            if btn is None:
                body = await self._body_text(page)
                log.info(f"VBiPay 领取页未出按钮: {body[:150]!r}")
                # 失败时截图存证，便于排查页面实际渲染
                try:
                    shot = f"/tmp/vbipay_fail_{int(time.time())}.png"
                    await page.screenshot(path=shot, full_page=True)
                    log.info(f"VBiPay 失败截图: {shot}")
                except Exception:
                    pass
                tm["fail_reason"] = "领取页未加载出按钮"
                return False, body
            tm["clicked"] = time.time()
            if btn != "coord":
                await btn.click(timeout=3000)
            # 等结果：页面出现领取金额 / 明确成功 / 失败文案
            # 注意不能用「恭喜」——红包页自带「恭喜发财」祝福语会误判
            try:
                await page.wait_for_function(
                    "() => { const t = document.body ? document.body.innerText : '';"
                    " return /[\\d]+\\.?\\d*\\s*(USDT|TRX|CNY|U|元)/i.test(t)"
                    " || t.includes('领取成功') || t.includes('已存入')"
                    " || t.includes('已领完') || t.includes('已过期') || t.includes('抢完'); }",
                    timeout=_RESULT_TIMEOUT * 1000)
            except Exception:
                pass
            click_ms = int((time.time() - tm["clicked"]) * 1000)
            body = await self._body_text(page)
            tm["page_text"] = body[:300]
            log.info(f"VBiPay 点击后页面({click_ms}ms): {body[:150]!r}")
            # 页面结果判定
            if any(k in body for k in EMPTY_KW):
                tm["feedback"] = body
                return False, body
            # 成功必须出现「领取成功/已存入」且能提出金额——
            # 已抢光红包的详情页获奖名单也带金额，单看金额会误报
            if ("领取成功" in body or "已存入" in body) and self._extract_amount(body):
                return True, body
            return False, body
        except Exception as e:
            log.error(f"VBiPay 浏览器异常: {e}")
            tm["fail_reason"] = "浏览器异常"
            return False, ""
        finally:
            try:
                await ctx.close()
            except Exception:
                pass

    @staticmethod
    async def _body_text(page) -> str:
        try:
            return await page.evaluate("() => document.body ? document.body.innerText : ''")
        except Exception:
            return ""

    @staticmethod
    def _extract_amount(text: str) -> str | None:
        m = _AMOUNT_RE.search(text or "")
        if not m:
            return None
        unit = m.group(2)
        return f"{m.group(1)} {'USDT' if unit.upper() == 'U' else unit.upper()}"
