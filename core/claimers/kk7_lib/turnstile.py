#!/usr/bin/env python3
"""7C Mini App 页面驱动领取（Playwright 真实浏览器，预热常驻极速版）。

真实链路（逆向自 kk7ch.top/static/app.js + verification.js）：
  页面加载 → start()/begin() 自动跑 preview/bootstrap/entry/session
    → session.token / session.challenge / session.requirements
  → runPacketGates：生物验证(UI 门) + 音频验证码（点播放→听 6 位数字→填表提交）
  → membership → turnstile.render('#captcha', {cData: session.challenge})
  → 验证通过 callback：captchaToken 赋值、#open-button 启用「验证通过 · 点击拆开」
  → ★ 点 #open-button（🧧 拆开红包）→ 页面用【自己的 session + captchaToken】
     发 POST /api/claim → renderClaim 显示金额

关键点：/api/claim 必须用「页面自己那份 session」发起。之前脚本另建一套
session 再直接调 API，captcha token 绑定的是页面 session.challenge，两者不匹配。
因此改为全部在同一个浏览器页面里驱动，脚本只负责代答音频验证码和点击按钮。

提速：chromium/context 常驻；whisper 模型常驻；所有等待事件驱动（100ms 轮询），
无写死 sleep；多个 worker 线程各持独立 playwright 实例，支持多红包并行。
"""
import json
import threading
import time
import urllib.parse as up
from concurrent.futures import ThreadPoolExecutor

from .audio import solve_audio_from_bytes

BASE = "https://kk7ch.top"

_INIT_JS = """(function(c){
  window.Telegram = window.Telegram || {};
  window.Telegram.WebApp = {
    initData: c.initData,
    initDataUnsafe: {
      user: c.user, start_param: c.startParam,
      auth_date: c.authDate, hash: c.hash
    },
    platform: 'android', colorScheme: 'light',
    ready: () => true, expand: () => true,
    setHeaderColor: () => true, setBackgroundColor: () => true,
    isVersionAtLeast: () => true,
    openTelegramLink: (u) => window.open(u, '_blank'),
    onEvent: () => {}, offEvent: () => {},
    // 生物验证只是页面 UI 门（verification.js 注释明确非服务端attestation），
    // 无头环境里伪造一个已通过的 BiometricManager，避免卡在人脸/指纹步骤。
    BiometricManager: {
      isInited: true, isBiometricAvailable: true,
      biometricType: 'face', isAccessGranted: true,
      init: (cb) => cb && cb(),
      requestAccess: (o, cb) => cb && cb(true),
      authenticate: (o, cb) => cb && cb(true)
    }
  };
})(%s)"""

_WAIT_TOKEN_JS = (
    "() => { const t = window.turnstile && window.turnstile.getResponse "
    "&& window.turnstile.getResponse(); "
    "if (t && t.length > 20) { window.__kk7_ts = t; return true; } "
    "return false; }"
)

# 页面状态机探针：返回当前所处阶段，驱动脚本按序推进
_UI_STATE_JS = """() => {
  const q = s => document.querySelector(s);
  const vis = e => e && !e.classList.contains('hidden');
  const t = (q('#entry-title')?.textContent || '') + ' ' +
            (q('#open-hint')?.textContent || '') + ' ' +
            (q('#message')?.textContent || '');
  if (q('#result') && !q('#result').classList.contains('hidden')) return 'claimed';
  if (/红包已领完|已结束|暂时无法领取|领取未完成|连接暂未完成/.test(t)) return 'ended';
  if (vis(q('#membership-panel'))) return 'membership';
  if (vis(q('#verification-panel'))) {
    if (vis(q('#verify-biometric'))) return 'biometric';
    if (vis(q('#verify-audio'))) return 'audio';
  }
  // Turnstile 通过后 iframe 不会移除，必须先判按钮是否已启用，否则会卡在 captcha
  const ob = q('#open-button');
  if (ob && !ob.disabled && vis(q('#envelope'))) return 'open';
  if (q('#captcha iframe')) return 'captcha';
  return '';
}"""


def _parse_fields(init_data: str) -> dict:
    fields = {}
    for kv in (init_data or "").split("&"):
        k, _, v = kv.partition("=")
        fields[k] = up.unquote(v)
    return fields


def build_init_js(init_data: str, packet_id: str) -> str:
    """页面级注入（每次 initData 不同，避免 context 级累积）。"""
    f = _parse_fields(init_data)
    try:
        user = json.loads(f.get("user") or "{}")
    except Exception:
        user = {}
    cfg = {
        "initData": init_data,
        "user": user,
        "startParam": f.get("start_param") or packet_id,
        "authDate": f.get("auth_date", ""),
        "hash": f.get("hash", ""),
    }
    return _INIT_JS % json.dumps(cfg, ensure_ascii=False)


def build_turnstile_url(init_data: str, packet_id: str) -> str:
    return (f"{BASE}/?tgWebAppStartParam={up.quote(packet_id)}"
            f"#tgWebAppData={up.quote(init_data)}&tgWebAppVersion=9.6"
            f"&tgWebAppPlatform=android&tgWebAppBotInline=1")


def _click(page, selector: str) -> None:
    """DOM click，比 page.click 快且不受遮挡/可见性影响（等价触发事件监听）。"""
    page.evaluate(
        "s => { const e = document.querySelector(s); if (e) e.click(); }",
        selector)


def _read_claim(page) -> dict:
    try:
        return {"amount": page.inner_text("#result-amount"), "status": "paid"}
    except Exception:
        return {}


def drive_miniapp(page, *, token_timeout=25, stop_after_captcha=False,
                  whisper_fn=None, max_wait=45, poll_ms=100):
    """在已加载 Mini App 的页面上驱动完整领取流程。

    返回 (result_dict|None, err)。result_dict 含 claim / captcha_token。
    whisper_fn 可注入以便离线测试。
    """
    whisper_fn = whisper_fn or solve_audio_from_bytes
    audio_done = False
    captcha_done = False
    tok = ""
    deadline = time.perf_counter() + max_wait

    while time.perf_counter() < deadline:
        try:
            state = page.wait_for_function(
                _UI_STATE_JS, timeout=6000, polling=poll_ms).json_value()
        except Exception:
            state = ""

        # token 已到手但页面仍显示 captcha（iframe 未移除）时，主动推进到点按钮
        if captcha_done and state in ("captcha", ""):
            try:
                if page.evaluate(
                        "() => { const b=document.getElementById('open-button');"
                        " return !!b && !b.disabled; }"):
                    state = "open"
            except Exception:
                pass

        if state == "ended":
            return None, "红包已领完或已结束"
        if state == "claimed":
            return {"claim": _read_claim(page), "captcha_token": tok}, ""
        if state == "membership":
            # 需要加入指定频道/群：页面会显示 join 链接，浏览器内无法代加，
            # 快速给出明确原因（服务端在 /api/claim 也会拦截）。
            return None, "需先加入指定频道/群（membership-panel）"
        if state == "biometric":
            _click(page, "#verify-biometric")
            continue
        if state == "audio" and not audio_done:
            try:
                with page.expect_response(
                        lambda r: "/api/verification/audio" in r.url,
                        timeout=15000) as ri:
                    _click(page, "#audio-play")
                audio_bytes = ri.value.body()
                answer = whisper_fn(
                    audio_bytes,
                    tmp=f"/tmp/kk7_audio_{threading.get_ident()}.mp3")
                if not answer:
                    return None, "音频验证码识别失败（未得到 6 位数字）"
                page.fill("#audio-answer", answer)
                page.evaluate(
                    "document.getElementById('audio-form')?.requestSubmit()")
                audio_done = True
            except Exception as e:
                return None, (f"音频代答失败: {type(e).__name__}: "
                              f"{str(e)[:120]}")
            continue
        if state == "captcha" and not captcha_done:
            try:
                frame = page.frame_locator(
                    "iframe[src*='challenges.cloudflare.com']").first
                frame.locator(
                    ".ctp-checkbox-label, .cb-c, input[type=checkbox], "
                    ".ctp-checkbox").click(timeout=5000)
            except Exception:
                pass  # 可能已自动通过
            try:
                page.wait_for_function(_WAIT_TOKEN_JS,
                                       timeout=token_timeout * 1000,
                                       polling=100)
                tok = page.evaluate("window.__kk7_ts") or ""
            except Exception as e:
                return None, f"Turnstile 未出 token: {str(e)[:100]}"
            if not tok:
                return None, "Turnstile token 为空"
            captcha_done = True
            if stop_after_captcha:
                return {"captcha_token": tok}, ""
            continue
        if state == "open":
            # ★ 用户强调的 🧧 领取按钮：必须点，页面才会发 /api/claim
            try:
                with page.expect_response(
                        lambda r: "/api/claim" in r.url,
                        timeout=30000) as ri:
                    _click(page, "#open-button")
                resp = ri.value
                try:
                    data = resp.json()
                except Exception:
                    data = {}
            except Exception as e:
                return None, (f"领取按钮点击/回执失败: {type(e).__name__}: "
                              f"{str(e)[:120]}")
            return {"claim": data.get("claim") or data, "raw": data,
                    "captcha_token": tok}, ""
        time.sleep(0.05)

    return None, f"Mini App 流程超时 {max_wait}s"


class _Worker:
    """单线程 + 常驻 chromium。所有 playwright 操作都在自己的线程里。"""

    def __init__(self, user_agent: str, headless: bool = True):
        self._pool = ThreadPoolExecutor(max_workers=1,
                                        thread_name_prefix="kk7-ts")
        self._ua = user_agent
        self._headless = headless
        self.prewarm = self._pool.submit(self._init).result(timeout=60)

    def _init(self):
        from playwright.sync_api import sync_playwright
        t0 = time.perf_counter()
        try:
            self.p = sync_playwright().start()
            self.browser = self.p.chromium.launch(
                headless=self._headless,
                args=["--disable-blink-features=AutomationControlled"])
            self.ctx = self.browser.new_context(
                user_agent=self._ua,
                viewport={"width": 390, "height": 844},
                locale="zh-CN")
            w = self.ctx.new_page()
            try:
                w.goto(BASE + "/", wait_until="domcontentloaded", timeout=6000)
            except Exception:
                pass
            finally:
                w.close()
            return True, time.perf_counter() - t0, ""
        except Exception as e:
            return False, time.perf_counter() - t0, f"{type(e).__name__}: {str(e)[:120]}"

    def solve(self, init_data, packet_id, *, token_timeout=25,
              page_timeout=10, stop_after_captcha=False):
        """返回 (result_dict|None, 耗时秒, 错误串)。"""
        if not self.prewarm[0]:
            return None, 0.0, "浏览器预热失败: " + self.prewarm[2]
        return self._pool.submit(
            self._solve, init_data, packet_id, token_timeout, page_timeout,
            stop_after_captcha
        ).result(timeout=token_timeout + page_timeout + 45)

    def _solve(self, init_data, packet_id, token_timeout, page_timeout,
               stop_after_captcha):
        t0 = time.perf_counter()
        page = self.ctx.new_page()
        err = ""
        result = None
        try:
            # 阻止真实 telegram-web-app.js 覆盖我们注入的 WebApp（含 BiometricManager）
            page.route("**/telegram-web-app.js*", lambda r: r.fulfill(
                status=200, content_type="application/javascript", body=""))
            page.add_init_script(script=build_init_js(init_data, packet_id))
            page.goto(build_turnstile_url(init_data, packet_id),
                      wait_until="domcontentloaded",
                      timeout=page_timeout * 1000)
            result, err = drive_miniapp(
                page, token_timeout=token_timeout,
                stop_after_captcha=stop_after_captcha,
                max_wait=token_timeout + page_timeout + 20)
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:140]}"
        finally:
            try:
                page.close()
            except Exception:
                pass
        return result, time.perf_counter() - t0, err

    def shutdown(self):
        try:
            self.browser.close()
            self.p.stop()
        except Exception:
            pass
        self._pool.shutdown(wait=False)


class TurnstileRunner:
    """N 个常驻 worker，round-robin 分配，支持多红包并行。"""

    def __init__(self, user_agent: str, headless: bool = True, workers: int = 2):
        self.workers = [_Worker(user_agent, headless)
                        for _ in range(max(1, workers))]
        self._i = 0
        self._lock = threading.Lock()

    @property
    def prewarm(self):
        return [w.prewarm for w in self.workers]

    def solve(self, init_data, packet_id, site_key="", *,
              token_timeout=25, page_timeout=10, stop_after_captcha=False):
        with self._lock:
            w = self.workers[self._i % len(self.workers)]
            self._i += 1
        return w.solve(init_data, packet_id, token_timeout=token_timeout,
                       page_timeout=page_timeout,
                       stop_after_captcha=stop_after_captcha)

    def shutdown(self):
        for w in self.workers:
            w.shutdown()


# 语义别名：现在驱动的是整个 Mini App，不只是 Turnstile
MiniAppRunner = TurnstileRunner


def solve_turnstile(init_data, packet_id, site_key, user_agent,
                    headless=True, timeout=60):
    """兼容旧签名（legacy/demo）：只取 captcha token，不点领取按钮。"""
    r = TurnstileRunner(user_agent, headless, workers=1)
    try:
        res, _dt, _err = r.solve(init_data, packet_id, site_key,
                                 token_timeout=min(timeout, 25),
                                 stop_after_captcha=True)
        return (res or {}).get("captcha_token")
    except Exception:
        return None
    finally:
        r.shutdown()
