"""7C(PC7C) 红包领取器：并入主红包系统，用在线账号自己的 client 领取。

链路（复用 core/claimers/kk7_lib 内已实盘验证的页面驱动内核）：

    @pc7c 频道红包消息（callback claim:<token> / URL startapp=<16位>）
    → messages.RequestMainWebViewRequest 拿该账号的手机环境 initData
    → 校验 user.is_premium（7C 硬门槛，非会员直接跳过）
    → 常驻 chromium 里加载 Mini App，页面自己跑 preview/entry/session/membership
    → 脚本代答音频验证码 → 点 Turnstile → 点 🧧 #open-button
    → 页面用自己的 session + captchaToken 发 /api/claim → 捕获金额

与旧的独立脚本区别：
  - 不再使用 tools/kk7_redpacket/shengxingzhi.session，改用主程序在线账号的
    TelegramClient（StringSession），不新建连接、不互踢
  - 浏览器 worker / whisper 模型进程级单例，所有账号共享，避免 6 份 chromium
  - 账号范围由 core/kk7_policy.py 控制：只 4 个指定 TG 会员号，其它账号全排除
"""
import asyncio
import functools
import logging
import threading
import time

from telethon import functions

from .base import ClaimResult
from .. import kk7_policy
from .kk7_lib import (KK7API, MiniAppRunner, get_initdata_cached,
                      make_bot_peers, warmup_audio)

log = logging.getLogger("core.claimers.kk7")

# 浏览器 worker 与 whisper 都是重资源：进程级单例，所有账号共享
_RUNNER = None
_RUNNER_KEY = None
_RUNNER_LOCK = threading.Lock()


def _get_runner(cfg):
    global _RUNNER, _RUNNER_KEY
    with _RUNNER_LOCK:
        if _RUNNER is not None:
            if _RUNNER_KEY != kk7_policy.runner_key():
                log.warning("7C 浏览器参数已变更，重启 hongbao.service 后生效")
            return _RUNNER
        r = MiniAppRunner(str(cfg["user_agent"]),
                          bool(cfg.get("headless", True)),
                          int(cfg.get("turnstile_workers", 2)))
        _RUNNER, _RUNNER_KEY = r, kk7_policy.runner_key()
        ok = [w[0] for w in r.prewarm]
        log.info("7C 浏览器 worker 就绪: %s", ok)
        return r


class KK7Claimer:
    """每个账号一个实例（grabber 持有），缓存自己的 bot peer。"""

    def __init__(self, client, run=None):
        self.client = client
        self.run = run
        self._ready = False
        self._bot_peer = None
        self._bot_input = None
        self._site_key = ""
        self._runner = None
        self._joined = None

    async def _ensure_channel(self, channel: str):
        """实时推送要求账号在频道内；缺失时自动加入（幂等、只加一次）。"""
        try:
            ent = await self.client.get_entity(channel)
        except Exception as e:
            log.warning("7C 频道 %s 解析失败: %s", channel, e)
            self._joined = False
            return
        try:
            await self.client(functions.channels.GetParticipantRequest(
                channel=ent, participant="me"))
            self._joined = True
        except Exception:
            self._joined = False
        if not self._joined:
            try:
                await self.client(functions.channels.JoinChannelRequest(ent))
                self._joined = True
                log.info("7C 账号已自动加入 @%s（实时事件前提）", channel)
            except Exception as e:
                log.warning("7C 加入 @%s 失败: %s", channel,
                            type(e).__name__)

    async def _ensure_ready(self, cfg):
        if self._ready:
            return
        t0 = time.perf_counter()

        async def _tg():
            self._bot_peer, self._bot_input = await make_bot_peers(
                self.client, cfg["bot"])
            if cfg.get("auto_join_channel", True):
                await self._ensure_channel(cfg["channel"])

        def _boot():
            _st, b = KK7API(cfg["device_id"]).bootstrap()
            return b or {}

        def _whisper():
            warmup_audio(cfg.get("whisper_model", "tiny"))

        def _browser():
            return _get_runner(cfg)

        res = await asyncio.gather(
            _tg(), asyncio.to_thread(_boot), asyncio.to_thread(_whisper),
            asyncio.to_thread(_browser), return_exceptions=True)
        for item in res:
            if isinstance(item, Exception):
                log.warning("7C 预热子任务异常: %s: %s",
                            type(item).__name__, str(item)[:140])
        if isinstance(res[1], dict):
            self._site_key = res[1].get("site_key", "")
            log.info("7C bootstrap: mode=%s claims_paused=%s captcha=%s",
                     res[1].get("mode"), res[1].get("claims_paused"),
                     res[1].get("captcha_required"))
        if isinstance(res[3], MiniAppRunner):
            self._runner = res[3]
        self._ready = True
        log.info("7C 预热完成 %.2fs (joined=%s)",
                 time.perf_counter() - t0, self._joined)

    async def claim(self, start_param: str, tm: dict | None = None) -> ClaimResult:
        tm = tm if isinstance(tm, dict) else {}
        cfg = kk7_policy.load_config()
        if not cfg.get("enabled", True):
            return ClaimResult(False, retryable=False, error_reason="kk7_disabled")
        if self.run is not None and not kk7_policy.account_allowed(self.run):
            return ClaimResult(False, retryable=False,
                               error_reason="kk7_account_not_allowed")
        if not start_param:
            return ClaimResult(False, retryable=False, error_reason="kk7_no_token")

        t0 = time.perf_counter()
        try:
            await self._ensure_ready(cfg)
        except Exception as e:
            log.warning("7C 预热失败: %s: %s", type(e).__name__, str(e)[:140])
            tm["feedback"] = f"7C 预热失败: {e}"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        if self._bot_peer is None or self._runner is None:
            tm["feedback"] = "7C bot peer / 浏览器不可用"
            return ClaimResult(False, retryable=False, error_reason="claim_error")

        try:
            init_data, user = await get_initdata_cached(
                self.client, self._bot_peer, self._bot_input, start_param,
                cfg.get("platform", "android"))
        except Exception as e:
            log.warning("7C initData 失败: %s: %s",
                        type(e).__name__, str(e)[:140])
            tm["feedback"] = f"7C initData 失败: {e}"
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        if not init_data:
            tm["feedback"] = "7C initData 为空"
            return ClaimResult(False, retryable=False, error_reason="claim_error")

        if cfg.get("require_premium", True) and not kk7_policy.premium_ok(user):
            who = (user or {}).get("username") or (user or {}).get("id") or "?"
            tm["feedback"] = f"账号 {who} 非 TG Premium 会员，7C 红包跳过"
            log.info("7C 跳过非会员账号 %s（account_id=%s）", who,
                     getattr(self.run, "account_id", 0))
            return ClaimResult(False, retryable=False, error_reason="premium")

        solve = functools.partial(
            self._runner.solve, init_data, start_param, self._site_key,
            token_timeout=int(cfg.get("token_timeout", 25)),
            page_timeout=int(cfg.get("page_timeout", 10)))
        try:
            result, dt, err = await asyncio.wait_for(
                asyncio.to_thread(solve),
                timeout=float(cfg.get("claim_timeout", 60)))
        except asyncio.TimeoutError:
            tm["feedback"] = "7C 页面流程超时"
            log.warning("7C 页面流程超时 %.1fs", time.perf_counter() - t0)
            return ClaimResult(False, retryable=False, error_reason="claim_error")
        except Exception as e:
            tm["feedback"] = f"7C 页面流程异常: {e}"
            log.warning("7C 页面流程异常: %s: %s",
                        type(e).__name__, str(e)[:140])
            return ClaimResult(False, retryable=False, error_reason="claim_error")

        result = result or {}
        claim = result.get("claim") or {}
        if claim and not claim.get("error"):
            amount = str(claim.get("amount") or "?")
            tm["feedback"] = (f"已点击 🧧 领取按钮 → {amount} USDT "
                              f"（页面 {dt:.2f}s / 全程 {time.perf_counter()-t0:.2f}s）")
            log.info("💰 7C 领取成功 %s USDT (account_id=%s, %.2fs)",
                     amount, getattr(self.run, "account_id", 0),
                     time.perf_counter() - t0)
            return ClaimResult(True, amount=amount, winner="kk7",
                               retryable=False)

        reason = err or str(claim.get("error") if isinstance(claim, dict) else claim) or "未领到"
        tm["feedback"] = f"7C 未领到: {reason[:180]}"
        log.info("7C 未领到 (account_id=%s, %.2fs): %s",
                 getattr(self.run, "account_id", 0),
                 time.perf_counter() - t0, reason[:160])
        if any(k in reason for k in ("已领完", "已结束", "暂时无法领取", "领取未完成")):
            return ClaimResult(False, retryable=False, error_reason="exhausted")
        if "需先加入" in reason or "membership" in reason:
            return ClaimResult(False, retryable=False, error_reason="blocked")
        return ClaimResult(False, retryable=False, error_reason="claim_error")
