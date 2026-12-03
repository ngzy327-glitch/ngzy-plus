"""UCG 幸运箱红包领取器（MainWebView + 页面驱动，确定性脚本，不调 AI）。

链路（用户模板 2026-12-02 + 实盘探查双重确认）：

    群消息「领取红包」卡片按钮
      t.me/ucgame?startapp=grab-redpacket_<红包ID>
    → 解析 start_param（绝不接受纯文本链接 / ?start=888「立即游戏」）
    → messages.RequestMainWebViewRequest(peer/bot=ucgame,
          start_param=grab-redpacket_<ID>, platform=android)
      返回 https://ucg.gaip.chk01.net/?tgWebAppStartParam=<ID>#tgWebAppData=<签名>
    → 共享 Chromium 打开该【完整签名 URL】（补全 TG WebApp SDK hash 参数）
    → 页面 302 到 /grab-redpacket，渲染「UCG 幸運紅包」幸运箱卡片
    → 自动点中央 .redpacket-card.clickable
      （页面自己 POST /api/bot/grabRedPacket，携带该账号 initData）
    → 判定：code=0 + data.amount → 成功「0.60 USDT」
      code!=0 的 msg（紅包不存在 / 已搶完 / 已經搶過 …）→ 分类归因

实盘关键事实（2026-12-02，ucgame bot id=8426390770）：
  - 页面是【繁体】「UCG 幸運紅包」「好運已到帳」，且「好運已到帳」是
    点击前就存在的常驻文案（.result-tip，金额 .packet-amount 为空）。
    **不能用「好运已到帐」判成功**，会 100% 误报；唯一可靠成功信号是
    grabRedPacket 的 code=0 / .packet-amount 出现数字 / .is-opened 状态。
  - 前端 GrabRedPacketView 组件：点卡片 → te() → bot/grabRedPacket；
    code!==0 抛 Error(msg)，错误文案落在 .error-text；
    ce() 把「已經搶過」→ claimed，「搶完/過期/不存在」→ final，其余可重试。
  - 红包接口实际域名 v2api.gaip.chk01.net/api/bot/*，页面域名 ucg.gaip.chk01.net。
  - 每个账号用自己的在线 client 签名（initData 绑定账号身份，不可跨号复用），
    不新建 Telegram 连接、不把 t.me 链接复制成普通网页打开。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlsplit

from telethon import functions
from telethon.tl.types import InputPeerUser, InputUser

from .base import ClaimResult

log = logging.getLogger("core.claimers.ucg")

UCG_BOT = "ucgame"
_START_KEY = "tgWebAppStartParam"

# 复用天子 TZ 的进程级 Chromium 单例：两个页面型策略共用一个浏览器，
# 不额外起 Chromium 进程（服务器已有 100+ 账号常驻，内存敏感）。
from .tz import _get_browser as get_shared_browser  # noqa: E402

# ── 错误文案分类（对齐前端 ce() 的正则，简繁/中英双覆盖）──────────────
_CLAIMED_KW = ("已经抢过", "已經搶過", "已抢过", "已搶過", "已领取", "已領取",
               "already claimed", "已领取过", "已領取過")
_FINAL_KW = ("抢完", "搶完", "fully claimed", "已领完", "已領完", "来晚了", "來晚了",
             "过期", "過期", "expired", "不存在", "does not exist", "活动已结束",
             "活動已結束", "已结束", "已結束", "out of stock", "too late", "ended")
_BUSY_KW = ("稍后", "稍後", "请重试", "請重試", "请稍后再试", "請稍後再試",
           "try again", "繁忙", "网络", "網絡", "network", "timeout", "超时", "超時",
           "系统忙", "系統忙", "服务不可用", "服務不可用")
_AMOUNT_NUM_RE = re.compile(r"\d")


def fmt_amount(value) -> str | None:
    """金额 → 「0.60 USDT」；已是带单位字符串则原样返回。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if "usdt" in s.lower():
        return s
    try:
        return f"{float(s):.2f} USDT"
    except (TypeError, ValueError):
        return f"{s} USDT" if _AMOUNT_NUM_RE.search(s) else None


def validate_ucg_url(url: str, start_param: str = "") -> bool:
    """签名 URL 是否保住【本次红包入口】+【账号签名】。

    RequestMainWebViewRequest 实盘返回：
      https://ucg.gaip.chk01.net/?tgWebAppStartParam=grab-redpacket_xxx
        #tgWebAppData=user%3D...&auth_date=...&hash=...
    query 里必须有 tgWebAppStartParam（且与本次红包一致，防串包），
    fragment 里必须有 tgWebAppData（否则页面拿不到账号身份）。
    """
    if not url or not url.startswith("http"):
        return False
    parts = urlsplit(url)
    q = parse_qs(parts.query)
    got = (q.get(_START_KEY) or [""])[0]
    if not got or not got.startswith("grab-redpacket_"):
        return False
    if start_param and got != start_param:
        return False
    frag = parts.fragment
    if "tgWebAppData=" not in frag:
        return False
    return True


def classify_error(msg: str) -> str:
    """grabRedPacket 的错误 msg → claimed / empty / busy / retryable。"""
    t = (msg or "").lower()
    if any(k.lower() in t for k in _CLAIMED_KW):
        return "claimed"
    if any(k.lower() in t for k in _FINAL_KW):
        return "empty"
    if any(k.lower() in t for k in _BUSY_KW):
        return "busy"
    return "retryable"


def _api_amount(api: dict):
    """从 grabRedPacket 响应里抽金额（data.amount / amount / data 裸值）。"""
    if not isinstance(api, dict):
        return None
    data = api.get("data")
    if isinstance(data, dict):
        return data.get("amount")
    if isinstance(data, (int, float, str)):
        return data
    return api.get("amount")


def judge_ucg(api: dict | None, dom: dict | None) -> tuple[str, str | None]:
    """判定领取结果 → (verdict, amount)。

    verdict ∈ success / claimed / empty / busy / retryable / none。
    纯函数，便于单测。api 为 /api/bot/grabRedPacket 响应 JSON；
    dom 为页面采集 {amount, error, opened}。
    """
    dom = dom or {}
    if isinstance(api, dict):
        code = api.get("code")
        amount = _api_amount(api)
        if code == 0 and amount is not None and str(amount) != "":
            return "success", fmt_amount(amount)
        if code == 0 and (dom.get("opened") or dom.get("amount")):
            a = dom.get("amount") or amount
            return "success", fmt_amount(a)
        if code not in (None, 0):
            return classify_error(str(api.get("msg") or "")), None

    # DOM 兜底：金额被填入 .packet-amount（前端 U.value = String(data?.amount)）
    a = dom.get("amount")
    if a and _AMOUNT_NUM_RE.search(str(a)):
        return "success", fmt_amount(a)
    err = dom.get("error")
    if err:
        return classify_error(str(err)), None
    if dom.get("opened"):
        return "success", None
    return "none", None


def build_autoclick_js() -> str:
    """确定性自动点击脚本：卡片一出现就点，无需 Python 往返（极速）。

    通过 window.__ucg 暴露 {steps, api, amount, error, opened} 给 Python 判定。

    安全红线（模板「已知错误做法」+ 实盘 DOM）：
      - 只点 .redpacket-card.clickable（中央 UCG 幸运箱），只点一次
      - 绝不点「立即游戏」.enter-game / 导航 / 充值 / 提现 / 其它按钮
      - 绝不把 t.me 链接当普通网页打开、绝不改写 initData
    """
    return r"""
(() => {
  if (window.__ucg) return;
  const S = { steps: [], api: null, apiRaw: '', amount: '', error: '',
              opened: false, clicked: false, done: false, t0: Date.now() };
  window.__ucg = S;
  const KEY = 'bot/grabRedPacket';

  const txt = (e) => ((e.innerText || e.textContent || '') || '').trim();
  const visible = (e) => {
    if (!e || !e.getBoundingClientRect) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const record = (raw) => {
    if (!raw) return;
    try { const j = JSON.parse(raw); if (j && typeof j === 'object') S.api = j; }
    catch (_) { S.apiRaw = String(raw).slice(0, 400); }
  };

  // 兜底捕获接口响应（Python 侧 page.on('response') 为主判据）
  if (typeof window.fetch === 'function') {
    const f = window.fetch;
    window.fetch = function (...a) {
      return f.apply(this, a).then(resp => {
        try {
          const u = (a[0] && (a[0].url || String(a[0]))) || '';
          if (u.indexOf(KEY) >= 0) resp.clone().text().then(record).catch(() => {});
        } catch (_) {}
        return resp;
      });
    };
  }
  if (typeof XMLHttpRequest === 'function') {
    const op = XMLHttpRequest.prototype.open;
    const sd = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function (m, u, ...r) {
      this.__ucgUrl = u; return op.call(this, m, u, ...r);
    };
    XMLHttpRequest.prototype.send = function (...r) {
      this.addEventListener('loadend', () => {
        try {
          if (String(this.__ucgUrl || '').indexOf(KEY) >= 0) record(this.responseText);
        } catch (_) {}
      });
      return sd.apply(this, r);
    };
  }

  function scan() {
    try {
      // ① 只点中央幸运箱卡片（页面自己发 grabRedPacket），只点一次
      if (!S.clicked) {
        const card = document.querySelector('.redpacket-card.clickable');
        if (card && visible(card)) {
          S.clicked = true;
          S.steps.push('click:lucky-box');
          card.click();
        }
      }
      // ② 采集结果：金额 / 错误文案 / opened 状态
      const av = document.querySelector('.amount-value.packet-amount');
      if (av) { const v = txt(av); if (v && /\d/.test(v)) S.amount = v; }
      if (document.querySelector('.redpacket-card.is-opened')) S.opened = true;
      const er = document.querySelector('.error-overlay .error-text, .error-text');
      if (er) { const v = txt(er); if (v) S.error = v; }
      if (S.amount || S.error || (S.api && S.api.code === 0)) S.done = true;
    } catch (_) { /* 页面重渲染时静默，下个 tick 再来 */ }
  }

  const mo = new MutationObserver(scan);
  const obs = () => {
    try { mo.observe(document.documentElement,
                     { childList: true, subtree: true, characterData: true }); }
    catch (_) {}
  };
  obs();
  setInterval(scan, 120);
  document.addEventListener('DOMContentLoaded', () => { obs(); scan(); });
  scan();
})();
"""


class UCGClaimer:
    """每账号一个实例（grabber 持有），用在线 client 签名、共享浏览器开页。"""

    def __init__(self, client, browser=None, timeout: float = 25.0):
        self.client = client
        self.browser = browser
        self.timeout = timeout
        self._peer = None          # 缓存 bot InputPeerUser
        self._bot_input = None     # 缓存 bot InputUser
        from core.browser import PAGE_SEMAPHORE
        self._sem = PAGE_SEMAPHORE

    async def _signed_url(self, start_param: str) -> str:
        """RequestMainWebViewRequest → 带账号签名的主小程序 URL。"""
        if self._peer is None or self._bot_input is None:
            e = await self.client.get_entity(UCG_BOT)
            self._peer = InputPeerUser(user_id=e.id, access_hash=e.access_hash)
            self._bot_input = InputUser(user_id=e.id, access_hash=e.access_hash)
        res = await asyncio.wait_for(self.client(
            functions.messages.RequestMainWebViewRequest(
                peer=self._peer, bot=self._bot_input,
                platform="android", start_param=start_param,
                theme_params=None)), 12)
        return getattr(res, "url", "") or ""

    def _tg_env(self, url: str) -> str:
        """补全 @telegram-apps/sdk 需要的 hash 启动参数（同 TZ / VBiPay）。"""
        if "#tgWebAppData=" not in url:
            return url
        if "tgWebAppVersion=" not in url:
            url += "&tgWebAppVersion=8.0&tgWebAppPlatform=android"
        if "tgWebAppThemeParams=" not in url:
            url += ("&tgWebAppThemeParams=%7B%22bg_color%22%3A%22%23ffffff%22"
                    "%2C%22text_color%22%3A%22%23000000%22%7D")
        return url

    async def claim(self, start_param: str, tm: dict | None = None,
                    chat_id=None, chat_title: str = "") -> ClaimResult:
        tm = tm if isinstance(tm, dict) else {}
        tm["mode"] = "ucg"
        t0 = time.perf_counter()
        if not start_param or not start_param.startswith("grab-redpacket_"):
            return ClaimResult(False, retryable=False, error_reason="ucg_no_param")

        # 1) 签名（每个账号自己的身份）
        try:
            signed = await self._signed_url(start_param)
        except Exception as e:
            log.warning("UCG MainWebView 失败: %s: %s", type(e).__name__, str(e)[:120])
            tm["feedback"] = f"UCG MainWebView 签名失败: {type(e).__name__}"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        # 2) 入口校验：丢 startapp / 丢账号签名就别白开浏览器
        if not validate_ucg_url(signed, start_param):
            log.warning("UCG 签名 URL 丢失红包入口或账号签名: %s", signed[:140])
            tm["feedback"] = "UCG 签名 URL 未保留 startapp 入口 / tgWebAppData"
            return ClaimResult(False, retryable=False, error_reason="ucg_entry_lost")
        tm["signed"] = time.time()
        url = self._tg_env(signed)

        # 3) 浏览器页面驱动（全局并发槽 + 总超时）
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=10)
        except asyncio.TimeoutError:
            tm["feedback"] = "UCG 页面并发槽耗尽"
            return ClaimResult(False, retryable=True, error_reason="busy")
        try:
            try:
                self.browser = await get_shared_browser()
            except Exception as e:
                log.warning("UCG 共享浏览器不可用: %s: %s", type(e).__name__, str(e)[:120])
                tm["feedback"] = "UCG 浏览器不可用"
                return ClaimResult(False, retryable=False, error_reason="claim_error")
            return await asyncio.wait_for(
                self._drive(url, tm, t0, chat_title), timeout=self.timeout)
        except asyncio.TimeoutError:
            tm["feedback"] = f"UCG 页面流程超时（最后阶段 {tm.get('step', '?')}）"
            log.warning("UCG 页面流程超时 %.1fs (chat=%s)",
                        time.perf_counter() - t0, chat_title)
            return ClaimResult(False, retryable=True, error_reason="ucg_no_result")
        except Exception as e:
            log.warning("UCG 页面流程异常: %s: %s", type(e).__name__, str(e)[:120])
            tm["feedback"] = f"UCG 页面异常: {type(e).__name__}"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        finally:
            self._sem.release()

    async def _drive(self, url: str, tm: dict, t0: float,
                     chat_title: str) -> ClaimResult:
        tm["step"] = "create_page"
        browser = self.browser
        if browser is None or not getattr(browser, "is_connected", lambda: False)():
            tm["feedback"] = "UCG 共享浏览器已断开"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        ctx = await asyncio.wait_for(browser.new_context(
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"),
            viewport={"width": 390, "height": 844}), 8)
        page = None
        api_hits: list[dict] = []

        async def on_resp(resp):
            if "bot/grabRedPacket" not in resp.url:
                return
            try:
                body = await resp.text()
                data = json.loads(body)
                if isinstance(data, dict):
                    api_hits.append(data)
            except Exception:
                pass

        try:
            page = await asyncio.wait_for(ctx.new_page(), 8)
            page.set_default_timeout(1500)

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
            # Python 侧为主判据，JS hook 为兜底
            try:
                page.on("response", lambda r: asyncio.create_task(on_resp(r)))
            except Exception:
                pass
            await asyncio.wait_for(page.add_init_script(build_autoclick_js()), 5)

            tm["step"] = "navigate"
            try:
                await asyncio.wait_for(page.goto(url, wait_until="commit", timeout=12000), 13)
            except Exception as e:
                log.warning("UCG goto 异常(继续判页面): %s", type(e).__name__)

            tm["step"] = "wait_result"
            deadline = time.perf_counter() + self.timeout - 2
            last = {}
            while time.perf_counter() < deadline:
                await asyncio.sleep(0.2)
                try:
                    st = await page.evaluate(
                        "() => window.__ucg ? {...window.__ucg} : null")
                except Exception:
                    continue
                if not st:
                    continue
                tm["steps"] = st.get("steps") or []
                api = api_hits[-1] if api_hits else st.get("api")
                dom = {"amount": st.get("amount") or "",
                       "error": st.get("error") or "",
                       "opened": bool(st.get("opened"))}
                last = {"api": api, "dom": dom}
                verdict, amount = judge_ucg(api, dom)
                if verdict != "none":
                    return await self._verdict(verdict, amount, tm, t0,
                                               chat_title, st)
            tm["feedback"] = (f"UCG 未等到领取结果（步骤={tm.get('steps')}, "
                              f"接口={json.dumps(last.get('api'), ensure_ascii=False)[:160] if last else '-'}, "
                              f"页面={json.dumps(last.get('dom'), ensure_ascii=False)[:160] if last else '-'}）")
            tm["step"] = "no_result"
            log.info("UCG 未出结果 (chat=%s, %.2fs, steps=%s)",
                     chat_title, time.perf_counter() - t0, tm.get("steps"))
            return ClaimResult(False, retryable=True, error_reason="ucg_no_result")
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

    async def _verdict(self, verdict: str, amount, tm: dict, t0: float,
                       chat_title: str, st: dict) -> ClaimResult:
        tm["step"] = verdict
        dt = time.perf_counter() - t0
        steps = st.get("steps") or []
        if verdict == "success":
            tm["feedback"] = (f"UCG 领取成功{f' {amount}' if amount else ''} "
                              f"（页面 {dt:.2f}s，步骤 {steps}）")
            log.info("💰 UCG 幸运箱领取成功 %s (chat=%s, %.2fs)",
                     amount or "?", chat_title, dt)
            return ClaimResult(True, amount=amount, winner="ucg", retryable=False)
        if verdict == "claimed":
            tm["feedback"] = "UCG 该账号已抢过这个红包"
            return ClaimResult(False, retryable=False, error_reason="exhausted")
        if verdict == "empty":
            tm["feedback"] = "UCG 红包已领完 / 已过期 / 不存在"
            return ClaimResult(False, retryable=False, error_reason="exhausted")
        if verdict == "busy":
            tm["feedback"] = "UCG 平台提示稍后重试（可重开）"
            return ClaimResult(False, retryable=True, error_reason="busy")
        tm["feedback"] = "UCG 领取失败（可重开）"
        return ClaimResult(False, retryable=True, error_reason="claim_error")
