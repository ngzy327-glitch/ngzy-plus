"""模块6 VBiPay 红包：群内跳转链接 → 私聊 VbiPayBot → WebView 网页点「领取」。

@vbqb 在群里发的红包是 t.me/VbiPayBot?start=rpl_XXX 跳转链接，领取流程：
1. 给 @VbiPayBot 发 /start rpl_XXX，bot 回一条带 WebView 按钮（不可复制）的消息
2. RequestWebView 打开领取页，关「最新版本」弹窗，点「点击开启」
3. 如出现阿里云滑块验证则自动求解（缺口检测 + 非线性映射反推 + 闭环微调）
4. 验证通过后页面自动完成领取，显示金额 → 成功；bot 私聊回执作兜底判定
"""
import asyncio
import base64
import logging
import math
import random
import re
import time

from telethon import events
from telethon.tl import functions, types

Message = types.Message

from core.browser import PAGE_SEMAPHORE
from core.buttons import btn_type, btn_url
from .base import EMPTY_KW, SUCCESS_KW, ClaimResult, derive_error_reason

log = logging.getLogger("core.vbipay")

# 热重载自愈：playwright transport 断开曾致并发槽被挂起任务永久泄漏、
# 全链路无声堵死（5 槽全漏后所有网页领取无日志无记录）。重载本模块时
# 若旧槽已满员且还有排队者，基本可判定泄漏，换新实例让链路立即恢复；
# 旧挂起任务留在旧对象上无害（永远不会返回，也不影响新槽）。
try:
    if PAGE_SEMAPHORE._value == 0 and getattr(PAGE_SEMAPHORE, "_waiters", None):
        import os as _os
        import core.browser as _cb
        _cb.PAGE_SEMAPHORE = asyncio.Semaphore(
            int(_os.environ.get("BROWSER_PAGE_CONCURRENCY", "5")))
        PAGE_SEMAPHORE = _cb.PAGE_SEMAPHORE
        log.warning("♻️ 页面并发槽已重置（旧槽疑似被挂起任务泄漏占满）")
except Exception:
    pass

# 页面/回执里的金额：数字 + 币种（U/USDT/CNY/TRX 等）
_AMOUNT_RE = re.compile(r"([\d]+\.?\d*)\s*(USDT|TRX|CNY|U|RMB|元)", re.IGNORECASE)
# 页面加载后「领取」入口可能出现的最长等待
_CLAIM_BTN_TIMEOUT = 12.0
# 点击后等结果的最长时间
_RESULT_TIMEOUT = 15.0


# 领取前置条件：页面要求先关注该频道，否则不发放红包
_VB_REQUIRED_CHANNEL = "vbqb_hub"
# 滑块通过后 SDK 是「隐藏」拼图元素而非移除，count()>0 会被残留元素骗到——必须按可见性判断
_SLIDER_VISIBLE_JS = ("() => [...document.querySelectorAll('#aliyunCaptcha-img')]"
                      ".some(e => { if (e.offsetWidth <= 0 || e.offsetHeight <= 0) return false;"
                      " const cs = getComputedStyle(e);"
                      " if (cs.visibility === 'hidden' || cs.display === 'none') return false;"
                      " return e.complete && e.naturalWidth > 0; })")


def _find_slider_gap(bg, piece):
    """阿里云拼图缺口检测（bg/piece 为已解码的 cv2 图像数组）。
    主：轮廓形状匹配 matchShapes（缺口外形=拼图块剪影，不受背景亮度影响，
    亮色天空背景也不会找错）；兜底：列亮度分段（暗背景图有效）。
    返回 (拼图块应移动的自然像素位移, 调试串)；失败 (None, 原因)。
    cv2/numpy 懒加载（仅滑块出现时才引入，省常驻内存）。"""
    import numpy as np
    import cv2
    if bg is None or piece is None:
        return None, "图片解码失败"
    a = piece[:, :, 3]
    amask = (a > 30).astype(np.uint8) * 255
    cnts, _ = cv2.findContours(amask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None, "拼图块无透明通道"
    pc = max(cnts, key=cv2.contourArea)
    px0, py0, pw, ph = cv2.boundingRect(pc)

    # 主：背景 Canny 边缘 → 找尺寸相近轮廓 → matchShapes 比形状
    gray = cv2.cvtColor(bg[:, :, :3], cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 40, 120)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    cnts2, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    bestc = None
    for c2 in cnts2:
        x, y, w, h = cv2.boundingRect(c2)
        if abs(w - pw) <= 14 and abs(h - ph) <= 14 and x > 30:
            d = cv2.matchShapes(pc, c2, cv2.CONTOURS_MATCH_I1, 0)
            if bestc is None or d < bestc[0]:
                bestc = (d, x, y, w, h)
    if bestc and bestc[0] < 0.2:
        d, gx, gy, gw, gh = bestc
        return float(gx - px0), f"形状匹配 d={d:.3f} gap=({gx},{gy},{gw},{gh})"

    # 兜底2：模板匹配——拼图块边缘在背景边缘图上滑动，找最相似位置。
    # 比 matchShapes 更鲁棒（不依赖完整轮廓提取），适合 Canny 把凹槽
    # 打碎成多段、形状匹配失败的场景。
    try:
        piece_gray = cv2.cvtColor(piece[:, :, :3], cv2.COLOR_BGR2GRAY)
        piece_edges = cv2.Canny(piece_gray, 40, 120)
        piece_edges[amask == 0] = 0  # 只保留拼图块区域边缘
        res = cv2.matchTemplate(edges, piece_edges, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if max_val > 0.25:
            return float(max_loc[0] - px0), f"模板匹配 val={max_val:.3f} x={max_loc[0]}"
    except Exception as _e:
        pass

    # 亮度法兜底已废弃：实测零胜率（亮段经常只是背景高光/缺口左半，
    # 中点公式系统性偏位，到位也被 SDK 拒）。匹配不上就换图，不瞎拖。
    return None, (f"形状分不足(best d={bestc[0]:.3f})" if bestc else "无轮廓候选")

    # 兜底：列亮度分段（缺口高亮在暗背景上显著）
    bh = bg.shape[0]
    ys, xs = np.where(a > 30)
    py1 = int(ys.max())
    g = gray.astype(np.float32)
    band = g[max(py0 - 6, 0):min(py1 + 6, bh), :]
    colmean = band.mean(0)
    thr = np.percentile(colmean, 88)
    cand = np.where(colmean > thr)[0]
    segs = []
    if len(cand):
        s = int(cand[0]); p = int(cand[0])
        for x in cand[1:]:
            x = int(x)
            if x - p > 4:
                segs.append((s, p)); s = x
            p = x
        segs.append((s, p))
    best = None
    for sgm in segs:
        w = sgm[1] - sgm[0]
        # 排除拼图起始位的伪缺口（自身遮挡亮带）：缺口一定在拼图初始位置右侧
        if sgm[0] < px0 + pw * 0.8:
            continue
        if best is None or abs(w - pw) < abs(best[1] - best[0] - pw):
            best = sgm
    if best is None:
        return None, (f"无缺口候选(形状分{bestc[0]:.3f})" if bestc else "无缺口候选")
    seg_w = best[1] - best[0]
    if seg_w < pw * 0.75:
        # 段宽远小于拼图宽 → 多半只照出缺口左半（右半阴影不亮），
        # 中点公式系统性偏左 → 改为拼图左缘对齐段左缘
        move_natural = best[0] - px0 + pw * 0.05
    else:
        move_natural = (best[0] + best[1]) / 2 - (px0 + pw) / 2
    dbg = f"亮度法 缺口段{segs} 选中{best} move_natural {move_natural:.1f}"
    return move_natural, dbg


def _fetch_img_bytes(src: str):
    """从 img.src 取图字节：data: 直接解码；http(s) 由服务端直连 CDN 拉取。
    （验证失败刷新后图片会变成跨域 URL，canvas 回读会被污染，须走网络取。）"""
    try:
        if src.startswith("data:"):
            return base64.b64decode(src.split(",", 1)[1])
        if src.startswith("http"):
            import urllib.request
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
            return urllib.request.urlopen(req, timeout=8).read()
    except Exception:
        return None
    return None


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
        # 关注状态缓存：已确认关注后不再每次领取都查一遍（省一次 API 往返）
        self._follow_ok = False

    async def claim(self, start_param: str, tm: dict,
                    bot_username: str = "VbiPayBot") -> ClaimResult:
        async with self._claim_lock:
            return await self._claim_locked(start_param, tm, bot_username)

    async def _claim_locked(self, start_param: str, tm: dict,
                            bot_username: str) -> ClaimResult:
        tm["mode"] = "vbipay"
        try:
            bot_entity = await asyncio.wait_for(
                self.client.get_input_entity(bot_username), timeout=15)
            bot_full = await asyncio.wait_for(
                self.client.get_entity(bot_entity), timeout=15)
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
            # startapp 卡片格式：红包按钮直接打开网页，无需私聊 /start。
            # 对构造的领取页 URL 直签 WebView（实测 RequestWebViewRequest 不依赖先发
            # /start，返回带 query_id 的完整签名 URL），省一次私聊往返 1-2s。
            if start_param.startswith(("rp_", "rpl_")):
                webview_url = (
                    "https://mobile.vbipay.com/activity/tg-red-packet/"
                    + ("detail?no=" + start_param[4:] if start_param.startswith("rpl_")
                       else "claim?no=" + start_param[3:]))
                tm["start_sent"] = time.time()
                tm["webview"] = time.time()
                log.info(f"VBiPay 直签URL(免私聊): {webview_url[:100]}")
            else:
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

            # 页面已明确「手慢了/已抢光/已领完」→ 直接判失败。
            # 不能因为 tm["clicked"] 就落到下方"已点击等待确认"的乐观分支（会误报成功）。
            if page_text and any(k in page_text for k in EMPTY_KW):
                tm["step"] = "done"
                tm["output"] = page_text.strip()[:200]
                tm["feedback"] = page_text
                tm["fail_reason"] = derive_error_reason(page_text) or "红包已抢光"
                log.info(f"🈳 {page_text.strip()[:80]}")
                return ClaimResult(False, None, "vbipay", retryable=False,
                                   error_reason=derive_error_reason(page_text))

            # 已明确滑块失败 → 不必再等 bot 回执 6s，直接如实返回
            if tm.get("slider_debug"):
                tm["step"] = "captcha"
                tm["fail_reason"] = "需滑块人机验证"
                tm["output"] = "页面要求拖动滑块完成拼图"
                log.info("🧩 VBiPay 需滑块人机验证，本次未领取")
                return ClaimResult(False, None, "vbipay", retryable=False,
                                   error_reason="需滑块人机验证")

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
        # 出现滑块验证但未通过 → 如实上报（此前会误判为已领取）
        if tm.get("slider_debug"):
            tm["step"] = "captcha"
            tm["fail_reason"] = "需滑块人机验证"
            tm["output"] = "页面要求拖动滑块完成拼图"
            log.info("🧩 VBiPay 需滑块人机验证，本次未领取")
            return ClaimResult(False, None, "vbipay", retryable=False,
                               error_reason="需滑块人机验证")
        # 页面点了但两边都没回执 → 视为已提交（不重试，避免重复领取）
        if tm.get("clicked"):
            tm["step"] = "submit"
            tm["output"] = "已点击领取，等待 bot 确认"
            log.info("✅ VBiPay 已点击领取，等待 bot 确认")
            return ClaimResult(True, None, "vbipay", retryable=False)
        tm["step"] = "webview"
        tm["fail_reason"] = tm.get("fail_reason") or "领取页未出结果"
        return ClaimResult(False, None, "vbipay", retryable=False)

    async def _ensure_follow(self) -> None:
        """确保账号已关注 @vbqb_hub：未关注则加入（页面明确要求关注后才发放）。"""
        if self._follow_ok:
            return
        try:
            ent = await asyncio.wait_for(
                self.client.get_entity(_VB_REQUIRED_CHANNEL), timeout=15)
        except Exception as e:
            log.warning(f"VBiPay 解析频道 @{_VB_REQUIRED_CHANNEL} 失败: {e}")
            return
        try:
            await asyncio.wait_for(self.client(functions.channels.GetParticipantRequest(
                channel=ent, participant="me")), timeout=15)
            self._follow_ok = True
            return  # 已关注
        except Exception:
            pass
        try:
            await asyncio.wait_for(self.client(
                functions.channels.JoinChannelRequest(channel=ent)), timeout=15)
            self._follow_ok = True
            log.info(f"VBiPay 已关注 @{_VB_REQUIRED_CHANNEL}（领取前置条件）")
        except Exception as e:
            log.warning(f"VBiPay 关注 @{_VB_REQUIRED_CHANNEL} 失败: {e}")

    async def _open_and_claim(self, bot_entity, webview_url: str, tm: dict) -> tuple[bool, str]:
        """关注前置 → RequestWebView → 打开领取页 → 等「领取」按钮 → 点击 → 等金额结果。"""
        await self._ensure_follow()
        try:
            res = await asyncio.wait_for(self.client(
                functions.messages.RequestWebViewRequest(
                    peer=bot_entity, bot=bot_entity, url=webview_url, platform="android")),
                timeout=20)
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
        # 拿槽带超时 + 临界区总超时：playwright transport 断开会让调用永久挂起，
        # 槽位泄漏后全链路无声堵死；超时 cancel 确保槽位释放、有日志可查。
        try:
            await asyncio.wait_for(PAGE_SEMAPHORE.acquire(), timeout=150)
        except asyncio.TimeoutError:
            log.error("VBiPay 页面并发槽 150s 未释放（疑似泄漏），本次放弃")
            return False, "页面并发槽耗尽"
        try:
            return await asyncio.wait_for(
                self._do_claim_page(bot_entity, url, tm), timeout=120)
        except asyncio.TimeoutError:
            log.error("VBiPay 页面操作总超时(120s)，已强制释放并发槽")
            return False, "页面操作总超时"
        finally:
            PAGE_SEMAPHORE.release()

    async def _do_claim_page(self, bot_entity, webview_url: str, tm: dict) -> tuple[bool, str]:
        """真正的页面领取逻辑（在 semaphore 保护下运行）。"""
        # 模拟 Telegram Android 客户端内嵌浏览器：UA 不对时 SPA 会降级成官网首页
        if not self.browser.is_connected():
            raise RuntimeError("浏览器已断开（等待调度侧重启）")
        ctx = await asyncio.wait_for(self.browser.new_context(
            viewport={"width": 420, "height": 780}, device_scale_factor=2,
            is_mobile=True, has_touch=True, locale="zh-CN",
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.6099.144 Mobile Safari/537.36 "
                        "Telegram-Android/11.4.2 (Pixel 7; Android 13; SDK 33; HIGH)")),
            timeout=25)
        page = await ctx.new_page()
        try:
            # 排查期：记录控制台报错和 API 响应，看 SPA 为何渲染成首页
            page.on("console", lambda m: log.info(f"页console[{m.type}]: {m.text[:150]}")
                    if m.type in ("error", "warning") else None)
            def _on_resp(r):
                if "/api" in r.url or r.status >= 400 or "captcha" in r.url.lower() \
                        or "aliyun" in r.url.lower():
                    log.info(f"页响应 {r.status} {r.url[:130]}")
            page.on("response", _on_resp)
            page.on("framenavigated", lambda f: log.info(f"主帧导航: {f.url[:110]}")
                    if f.parent_frame is None else None)
            await page.add_init_script(_TG_WEBAPP_EMULATE_JS)
            # 提速 + 反检测拦截，一个路由全做：
            # - disable-devtool 反调试库：拦死，防误判跳官网
            # - 图片/媒体/字体：红包页大图和动画是加载大头，按钮是 DOM 文本不受影响
            # - 无关业务 API：IM 登录/联系人/banner/提现列表等钱包 App 初始化请求，
            #   与领取无关，拦掉省 1-2s 页面就绪时间
            _BLOCK_API = ("/api/im/", "/api/basic/v2/bannerList",
                          "/api/asset/v2/withdrawal/", "/api/basic/v2/h5Link")
            async def _intercept(route):
                req = route.request
                u = req.url
                # 图片不拦：回点「点击开启」后第二题的资源一旦被截，SDK 初始化直接崩
                if ("disable-devtool" in u
                        or any(k in u for k in _BLOCK_API)
                        or req.resource_type in ("media", "font")):
                    await route.abort()
                else:
                    await route.continue_()
            await page.route("**/*", _intercept)
            # commit = HTTP 首字节到了就往下走，不等浏览器解析完 DOM
            # 然后快速轮询按钮（150ms），按钮一渲染出来立刻点
            await page.goto(webview_url, wait_until="commit", timeout=12000)
            log.info(f"VBiPay 页面落地URL: {page.url[:150]}")
            # 弹窗与按钮并行等待：弹窗会遮挡开包按钮，且弹窗渲染晚于 DOM ready。
            # 原实现先关弹窗（那时 DOM 还没出来→秒退），随后弹窗才出现 → 按钮
            # 一直点不到，白等 8~9s。改为同一个循环里并行检查，发现弹窗立刻关。
            btn = None
            deadline = time.monotonic() + _CLAIM_BTN_TIMEOUT
            _selectors = ("text=点击开启", "text=開", "text=领取")
            last_popup_chk = 0.0
            while time.monotonic() < deadline:
                for sel in _selectors:
                    try:
                        loc = page.locator(sel).first
                        if await loc.count() > 0 and await loc.is_visible():
                            btn = loc
                            break
                    except Exception:
                        continue
                if btn:
                    break
                now = time.monotonic()
                if now - last_popup_chk > 0.3:
                    last_popup_chk = now
                    try:
                        txt = await page.evaluate(
                            "() => document.body ? document.body.innerText : ''")
                        # 结果页早退：已抢光/已领完时按钮永不出现，
                        # 命中即判失败，不再白等满 _CLAIM_BTN_TIMEOUT(12s)
                        if (any(k in txt for k in EMPTY_KW)
                                or "手气最佳" in txt or "被抢光" in txt):
                            log.info(
                                f"VBiPay 结果页提前判定(免等按钮超时): {txt[:80]!r}")
                            tm["fail_reason"] = "红包已抢光(结果页提前判定)"
                            return False, txt
                        if "最新版本" in txt or "新版本" in txt:
                            await self._close_version_popup(page)
                    except Exception:
                        pass
                await asyncio.sleep(0.08)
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
                try:
                    await btn.click(timeout=1200)
                except Exception:
                    # 弹窗晚渲染遮住按钮 → 关弹窗后立即重点
                    await self._close_version_popup(page)
                    try:
                        await btn.click(timeout=1200)
                    except Exception:
                        pass
            # —— 滑块验证：出现则自动求解（阿里云2.0拼图），不过则如实上报；
            # 通过后风控可能再弹一个（高风控 IP 双重验证），续解最多 3 轮 ——
            for _round in range(5):
                log.info(f"🧩 轮次 {_round + 1}/5 开始")
                slider_state = await self._solve_slider(page, tm)
                log.info(f"🧩 轮次 {_round + 1}/5 _solve_slider 返回 {slider_state}")
                if slider_state is False:
                    body = await self._body_text(page)
                    tm["page_text"] = body[:300]
                    return False, body
                # 等结果文案；期间若又弹滑块则回炉再解
                again = False
                reclicked = False
                t_end = time.monotonic() + _RESULT_TIMEOUT
                while time.monotonic() < t_end:
                    await asyncio.sleep(0.15)
                    txt = await self._body_text(page)
                    # 先处理「点击开启」：滑块刚通过时旧验证 DOM 还有残影，
                    # 若先判滑块会被误判成「新滑块」，跳过点击后下一轮找不到元素，
                    # 最终误报未抢到（红包其实还在）。
                    if not reclicked and ("点击开启" in txt or "開" in txt):
                        try:
                            await page.locator("text=点击开启").first.click(timeout=1500)
                            reclicked = True
                            log.info("🧩 滑块已通过，回点「点击开启」提交领取")
                        except Exception:
                            pass
                        await asyncio.sleep(0.2)
                        continue
                    try:
                        if await page.evaluate(_SLIDER_VISIBLE_JS):
                            await asyncio.sleep(0.45)  # 排除通过瞬间的旧UI残影
                            if await page.evaluate(_SLIDER_VISIBLE_JS):
                                again = True
                                log.info("🧩 结果等待: 检测到新滑块，回炉再解")
                                break
                    except Exception:
                        pass
                    if "最新版本" in txt or "新版本" in txt:
                        # 同上：弹窗文案会污染关键词判定
                        await self._close_version_popup(page)
                        await asyncio.sleep(0.2)
                        continue
                    if (("领取成功" in txt or "已存入" in txt)
                            and self._extract_amount(txt)):
                        log.info("🧩 结果等待: 命中成功关键词")
                        break
                    if any(k in txt for k in EMPTY_KW):
                        hit = next((k for k in EMPTY_KW if k in txt), "?")
                        log.info(f"🧩 结果等待: 命中EMPTY[{hit}] txt={txt[:100]!r}")
                        break
                if not again:
                    log.info("🧩 结果等待: 超时退出循环")
                    break
            # 轮数耗尽仍停在滑块上 → 如实报滑块未过，不走乐观成功
            try:
                if await page.evaluate(_SLIDER_VISIBLE_JS):
                    tm["slider_debug"] = True
                    body = await self._body_text(page)
                    tm["page_text"] = body[:300]
                    log.info("🧩 连续多轮滑块未放行（风控加码），放弃本次")
                    return False, body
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
                # transport 断开时 close 会挂起，5s 超时防占满临界区
                await asyncio.wait_for(ctx.close(), timeout=5)
            except Exception:
                pass

    async def _close_version_popup(self, page):
        """「当前网页有最新版本」弹窗：点 ❌ 关闭（不关会遮挡开包按钮）。无弹窗则秒退。"""
        for _ in range(5):
            txt = await self._body_text(page)
            if "最新版本" not in txt and "新版本" not in txt:
                return
            log.info("VBiPay 检测到版本提示弹窗，尝试关闭")
            closed = False
            for sel in (".van-popup__close-icon", "[class*=close]", "text=✕", "text=×"):
                loc = page.locator(sel)
                for i in range(await loc.count()):
                    try:
                        if await loc.nth(i).is_visible():
                            await loc.nth(i).click(timeout=800)
                            closed = True
                            break
                    except Exception:
                        pass
                if closed:
                    break
            if not closed:
                return
            await asyncio.sleep(0.25)

    # —— 滑块求解（阿里云验证码2.0 拼图）——
    # 实测标定：拼图位移是手柄位移的确定非线性映射 piece = A*x² + B*x
    #（驻留 2s 读数不漂移，排除动画瞬态；x∈[0,260]，piece(260)=260）。
    # 求解 = 反解映射得到手柄目标 + 闭环微调（读真实 piece_left 校正到 ±2px）。
    _SLIDER_A = 0.00355
    _SLIDER_B = 0.077

    @classmethod
    def _slider_inv(cls, p: float) -> float:
        d = cls._SLIDER_B ** 2 + 4 * cls._SLIDER_A * max(p, 0.0)
        return (-cls._SLIDER_B + math.sqrt(d)) / (2 * cls._SLIDER_A)

    @classmethod
    def _slider_deriv(cls, x: float) -> float:
        return 2 * cls._SLIDER_A * x + cls._SLIDER_B

    @staticmethod
    async def _read_piece_left(page) -> float:
        # 用位置矩形差值读拼图实际视觉位移：SDK 有的实例走 style.left、
        # 有的走 transform（实测 style.left 恒为 0 但拼图确实在动）——rect 两者通吃
        try:
            return await page.evaluate(
                "() => { const vis = e => { if (!e || e.offsetWidth <= 0"
                " || e.offsetHeight <= 0) return false;"
                " const cs = getComputedStyle(e);"
                " return cs.visibility !== 'hidden' && cs.display !== 'none'; };"
                " let pz = null, bg = null;"
                " for (const e of document.querySelectorAll('#aliyunCaptcha-puzzle'))"
                "   if (vis(e)) { pz = e; break; }"
                " for (const e of document.querySelectorAll('#aliyunCaptcha-img'))"
                "   if (vis(e)) { bg = e; break; }"
                " if (!pz || !bg) return 0;"
                " return pz.getBoundingClientRect().x - bg.getBoundingClientRect().x; }")
        except Exception:
            return 0.0

    @staticmethod
    async def _slider_move(page, hx, hy, from_x, to_x):
        """分段平滑移动（ease-out + 纵向微抖），拟人手。"""
        dist = to_x - from_x
        steps = max(3, min(18, int(abs(dist) / 6)))
        for i in range(1, steps + 1):
            t = i / steps
            cur = from_x + dist * (1 - (1 - t) ** 2)
            await page.mouse.move(hx + cur, hy + random.uniform(-1.2, 1.2))
            await asyncio.sleep(random.uniform(0.006, 0.02))

    @staticmethod
    async def _human_drag(page, hx, hy, target_x):
        """拟人主拖动：smoothstep 速度曲线 + 按时间轴 pacing + Y 缓弧噪声 +
        末端过冲回拉，总时长 0.9~1.4s。
        （实测纯快速合成拖动即使位置精准也会被行为分析拒绝。）"""
        overshoot = random.uniform(1.5, 3.5)
        total = target_x + overshoot
        steps = random.randint(28, 36)
        duration = random.uniform(0.55, 0.85)
        pts = []
        for i in range(1, steps + 1):
            t = i / steps
            pts.append(total * (t * t * (3 - 2 * t)) + random.uniform(-0.6, 0.6))
        pts.append(target_x)
        t0 = time.monotonic()
        n = len(pts)
        for i, wx in enumerate(pts):
            yoff = (math.sin(i / n * math.pi) * random.uniform(0.6, 1.8)
                    + random.uniform(-0.7, 0.7))
            await page.mouse.move(hx + wx, hy + yoff)
            want = t0 + duration * (i + 1) / n
            dt = want - time.monotonic()
            if dt > 0:
                await asyncio.sleep(dt)

    async def _solve_slider(self, page, tm: dict):
        """滑块出现则求解。True=通过 / False=出现但失败 / None=未出现（直接出结果）。"""
        seen = False
        t0 = time.time()
        reclicks = 0
        log.info("🧩 进入滑块检测循环")
        while time.time() - t0 < 5:
            try:
                if await page.evaluate(_SLIDER_VISIBLE_JS):
                    seen = True
                    break
                txt = await self._body_text(page)
                if "最新版本" in txt or "新版本" in txt:
                    # 弹窗文案带「已过期」字样，会骗过下方所有关键词判定——先关再继续
                    await self._close_version_popup(page)
                    await asyncio.sleep(0.2)
                    continue
                if any(k in txt for k in ("领取成功", "已存入", "已领完", "已过期",
                                          "抢完", "来晚了")):
                    hit = next((k for k in ("领取成功", "已存入", "已领完", "已过期",
                                            "抢完", "来晚了") if k in txt), "?")
                    log.info(f"🧩 检测循环命中结果词[{hit}]，按无滑块返回 txt={txt[:100]!r}")
                    return None
                # SDK 初始化有竞态（报 element参数不合法 后题目不渲染）：
                # 滑块迟迟不出现且开启按钮还在时，补点一次重新触发初始化
                if (reclicks < 2 and time.time() - t0 > 2 * (reclicks + 1)
                        and "点击开启" in txt):
                    try:
                        await page.locator("text=点击开启").first.click(timeout=1000)
                        reclicks += 1
                        log.info("🧩 滑块未渲染，补点「点击开启」重试")
                    except Exception:
                        pass
            except Exception:
                pass
            await asyncio.sleep(0.12)
        if not seen:
            log.info("🧩 检测循环超时未见滑块，返回None")
            return None
        log.info("🧩 VBiPay 出现滑块验证，尝试自动求解")
        await self._close_version_popup(page)  # 弹窗可能拖到现在才渲染出来
        # 等 SDK 渲染图片：轮询就绪即走（固定 0.8s 纯浪费）
        for _ in range(16):
            try:
                if await page.evaluate(
                        "() => { const vis = e => e && e.offsetWidth > 0"
                        " && e.offsetHeight > 0;"
                        " const bg = [...document.querySelectorAll('#aliyunCaptcha-img')]"
                        "   .find(vis);"
                        " const pz = [...document.querySelectorAll('#aliyunCaptcha-puzzle')]"
                        "   .find(vis);"
                        " return !!(bg && pz && bg.complete && bg.naturalWidth"
                        "   && pz.complete && pz.naturalWidth); }"):
                    break
            except Exception:
                pass
            await asyncio.sleep(0.1)

        need_refresh = False
        for attempt in range(3):
            if need_refresh:
                # 仅在题目渲染完整但检测/验证失败时才刷新换题；
                # 元素未就绪时不点（点击会重置图片加载，越点越慢，越刷越不就绪）
                try:
                    old_src = await page.evaluate(
                        "() => (document.querySelector('#aliyunCaptcha-img')||{}).src || ''")
                    await page.click("#aliyunCaptcha-btn-refresh", timeout=2000)
                    for _ in range(16):
                        await asyncio.sleep(0.2)
                        cur = await page.evaluate(
                            "() => (document.querySelector('#aliyunCaptcha-img')||{}).src || ''")
                        if cur and cur != old_src:
                            break
                except Exception:
                    pass

            geom = None
            for _ in range(12):  # 最多等 2.4s：SDK 正常 <1s 渲染，慢等只会白耗
                try:
                    geom = await page.evaluate("""() => {
                      const pick = sel => [...document.querySelectorAll(sel)]
                        .find(e => { if (e.offsetWidth <= 0 || e.offsetHeight <= 0) return false;
                          const cs = getComputedStyle(e);
                          return cs.visibility !== 'hidden' && cs.display !== 'none'; });
                      const bg = pick('#aliyunCaptcha-img');
                      const pz = pick('#aliyunCaptcha-puzzle');
                      const sl = pick('#aliyunCaptcha-sliding-slider');
                      if (!bg || !pz || !sl) return null;
                      if (!bg.complete || !bg.naturalWidth
                          || !pz.complete || !pz.naturalWidth) return null;
                      const r = el => { const q = el.getBoundingClientRect();
                        return {x: q.x, y: q.y, w: q.width, h: q.height}; };
                      const bgR = r(bg), slR = r(sl);
                      if (bgR.w < 50 || bgR.h < 30 || slR.w < 10) return null;
                      return {pzSrc: pz.src, bgRect: bgR, slRect: slR};
                    }""")
                except Exception:
                    geom = None
                if geom:
                    break
                await asyncio.sleep(0.2)
            if not geom:
                try:
                    diag = await page.evaluate(
                        """() => { const o = {};
                          for (const s of ['#aliyunCaptcha-img','#aliyunCaptcha-puzzle',
                                           '#aliyunCaptcha-sliding-slider']) {
                            const e = [...document.querySelectorAll(s)]
                              .find(x => x.offsetWidth > 0 && x.offsetHeight > 0);
                            o[s.slice(1)] = e ? (e.complete === false ? '加载中' : 'OK') : '无可见元素';
                          } return JSON.stringify(o); }""")
                except Exception:
                    diag = "eval失败"
                log.info(f"🧩 滑块元素未就绪: {diag}")
                if attempt == 2:  # 最后一次仍不就绪：取证（DOM 全貌 + 截图），便于定位
                    try:
                        raw = await page.evaluate("""() => {
                          const cnt = document.querySelectorAll('#aliyunCaptcha-img').length;
                          const frames = [...document.querySelectorAll('iframe')]
                            .map(f => (f.src || '').slice(0, 80));
                          const root = document.querySelector('#aliyun-captcha-element');
                          const txt = (document.body ? document.body.innerText : '').slice(0, 120);
                          return {imgCount: cnt, frames, hasRoot: !!root,
                                  rootVis: root ? root.offsetWidth > 0 : null, txt};
                        }""")
                        ts = int(time.time())
                        await page.screenshot(path=f"/tmp/vb_notready_{ts}.png")
                        log.info(f"🧩 未就绪取证: {raw} 截图=/tmp/vb_notready_{ts}.png")
                    except Exception:
                        pass
                    # 最后一次仍无滑块：若页面已是红包页，说明刚才只是残影，按无滑块放行
                    try:
                        _t = await self._body_text(page)
                        if any(k in _t for k in ("点击开启", "恭喜发财",
                                                 "领取成功", "已存入", "领取")):
                            log.info("🧩 未见滑块但页面已在红包页，按无滑块放行")
                            return True
                    except Exception:
                        pass
                continue

            import numpy as np
            import cv2
            # 背景用截图（合成器输出，含缺口覆盖层，免疫跨域 canvas 污染）；
            # 拼图用 src 直取（保留 alpha，data:/URL 均可）
            clip = geom["bgRect"]
            try:
                shot = await page.screenshot(
                    clip={"x": clip["x"], "y": clip["y"],
                          "width": clip["w"], "height": clip["h"]})
            except Exception as e:
                log.info(f"🧩 滑块背景截图失败: {e}")
                continue
            bg = cv2.imdecode(np.frombuffer(shot, np.uint8), cv2.IMREAD_UNCHANGED)
            bg = cv2.resize(bg, (296, 200), interpolation=cv2.INTER_AREA)
            piece_bytes = _fetch_img_bytes(geom["pzSrc"])
            piece = (cv2.imdecode(np.frombuffer(piece_bytes, np.uint8),
                                  cv2.IMREAD_UNCHANGED) if piece_bytes else None)

            move_natural, dbg = _find_slider_gap(bg, piece)
            log.info(f"🧩 缺口检测: {dbg}")
            if move_natural is None:
                need_refresh = True
                continue
            target_piece = (move_natural * (geom["bgRect"]["w"] / 296.0)
                            + random.uniform(-2.5, 2.5))  # 故意的人类误差
            hx = geom["slRect"]["x"] + geom["slRect"]["w"] / 2
            hy = geom["slRect"]["y"] + geom["slRect"]["h"] / 2

            # 直接按下开拖：加速曲线下起步 12px 拼图只动 ~1px，任何"跟手自检"都会误报，
            # 而松手会触发 SDK 验证失败并刷新题目——绝不在中途松手。
            await page.mouse.move(hx + random.uniform(-1, 1),
                                  hy + random.uniform(-1, 1))
            await page.mouse.down()
            await asyncio.sleep(random.uniform(0.18, 0.35))  # 握住停顿
            # 等 SDK 拖拽监听器就绪：挂载晚于图片渲染，按早了拼图是死的。
            # 按住不放试动 +10px，手柄实际位置跟上才算活；最多等 ~2.4s。
            sl_x0 = geom["slRect"]["x"]
            alive = False
            for _w in range(8):
                await page.mouse.move(hx + 10, hy + random.uniform(-1, 1), steps=2)
                await asyncio.sleep(0.18)
                try:
                    sl_x = await page.evaluate(
                        "() => { const vis = e => { if (!e || e.offsetWidth <= 0"
                        " || e.offsetHeight <= 0) return false;"
                        " const cs = getComputedStyle(e);"
                        " return cs.visibility !== 'hidden' && cs.display !== 'none'; };"
                        " for (const e of document.querySelectorAll('#aliyunCaptcha-sliding-slider'))"
                        "   if (vis(e)) return e.getBoundingClientRect().x; return -1; }")
                except Exception:
                    sl_x = -1
                if sl_x >= 0 and sl_x - sl_x0 >= 6:
                    alive = True
                    break
            if not alive:
                log.info("🧩 拖拽监听器未就绪（手柄不跟手），放弃本题刷新换图")
                try:
                    await page.mouse.up()
                except Exception:
                    pass
                need_refresh = True
                continue
            # 模型一击 + 闭环微调：手柄→拼图是加速曲线，实测拟合 拼图≈0.0113×手柄^1.8
            # （40→8.8 / 80→28.9 / 160→103.2 / 248.7→237.4 全中）。先按模型反解一击到位，
            # 模型若有偏差由闭环微调兜底，兼顾速度与精度。
            def _piece2handle(piece: float) -> float:
                return (max(piece, 1.0) / 0.01135) ** (1 / 1.8)

            cur = 10.0
            p = await self._read_piece_left(page)
            popup_retried = False
            for _step in range(8):
                d = target_piece - p
                tol = 2.5 if cur < 250 else 5.0  # 近轨道末端映射陡，放宽
                log.info(f"🧩 闭环 step{_step}: 手柄={cur:.1f} 拼图={p:.1f} 差={d:.1f}")
                if abs(d) <= tol:
                    break
                if _step == 0:
                    nxt = min(260.0, _piece2handle(target_piece))
                else:
                    # 修正步要除以局部斜率：曲线越靠右越陡（250 处斜率≈1.7），
                    # 直接把拼图差当手柄位移会在远端缺口来回过冲
                    slope = max(0.5, 0.01135 * 1.8 * max(cur, 1.0) ** 0.8)
                    nxt = max(0.0, min(260.0, cur + max(-60.0, min(60.0, d / slope))))
                await self._slider_move(page, hx, hy, cur, nxt)
                cur = nxt
                await asyncio.sleep(random.uniform(0.07, 0.12))
                p = await self._read_piece_left(page)
                # 手柄动了拼图纹丝不动 → 多半被版本弹窗遮罩吃了事件，补关一次
                if cur > 60 and p < 1 and not popup_retried:
                    popup_retried = True
                    log.info("🧩 拼图未跟随，检查是否有版本弹窗遮挡")
                    await self._close_version_popup(page)
                    p = await self._read_piece_left(page)
                    if p < 1:
                        diag = await page.evaluate(
                            "() => [...document.querySelectorAll('#aliyunCaptcha-puzzle')]"
                            ".map(e => ({v: e.offsetWidth > 0, l: e.style.left,"
                            " vis: getComputedStyle(e).visibility}))")
                        log.info(f"🧩 拼图元素诊断: {diag}")
            else:
                log.info(f"🧩 闭环未收敛: 拼图={p:.1f} 目标={target_piece:.1f}")
            log.info(f"🧩 释放: 手柄x={cur:.1f} 拼图={p:.1f} 目标={target_piece:.1f} 步数={_step + 1}")
            await asyncio.sleep(random.uniform(0.25, 0.5))
            await page.mouse.up()

            verdict = None
            for _ in range(15):
                await asyncio.sleep(0.4)
                try:
                    if not await page.evaluate(_SLIDER_VISIBLE_JS):
                        verdict = "pass"  # 滑块 UI 消失或隐藏（通过后 SDK 只隐藏不移除）
                        break
                except Exception:
                    pass
                txt = await self._body_text(page)
                if "验证失败" in txt or "请重试" in txt:
                    verdict = "fail"
                    try:
                        ts = int(time.time())
                        await page.screenshot(
                            path=f"/tmp/vb_fail_{ts}.png",
                            clip={"x": geom["bgRect"]["x"], "y": geom["bgRect"]["y"],
                                  "width": geom["bgRect"]["w"], "height": geom["bgRect"]["h"] + 60})
                    except Exception:
                        pass
                    break
                if "验证通过" in txt or "验证成功" in txt:
                    verdict = "pass"
                    break
            log.info(f"🧩 第 {attempt + 1} 次滑块结果: {verdict}")
            if verdict == "pass":
                return True
            need_refresh = True
        tm["slider_debug"] = True
        return False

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
