"""监听调度：检测红包 → 分流到 direct / webapp 模块 → 去重重试 → 回发报表。

去重与重试：
- _done     已抢到/已被领完 → 不再尝试
- _inflight 正在抢 → 防编辑事件并发堆叠
- _attempts 每个红包尝试次数 → 限定上限
不追踪锁定状态——每次只看当前按钮，能领就领。
"""
import asyncio
import logging
import os
import re
import time
from collections import deque

from telethon import TelegramClient, events, functions, types
from telethon.errors import ChannelPrivateError, FloodWaitError, UserNotParticipantError
from telethon.sessions import StringSession

from .browser import launch_browser
from .claimers.base import BLOCKED_KW, ClaimResult, derive_error_reason
from .claimers.captcha import CaptchaClaimer
from .claimers.direct import DirectClaimer
from .claimers.kpay import KpayClaimer
from .claimers.dm_captcha import DmCaptchaClaimer
from .claimers.fulilai import FulilaiClaimer
from .claimers.webapp import WebappClaimer
from .claimers.vbipay import VbipayClaimer
from .claimers.ppay import PPayClaimer
from .claimers.snapex import SnapexClaimer
from .claimers.kk7 import KK7Claimer
from .claimers.link_verify import LinkVerifyClaimer
from .claimers.jsdz import JsdzClaimer
from .claimers.tz import TZClaimer
from .claimers.ucg import UCGClaimer
from . import kk7_policy
from . import admin_scope
from .config import RunConfig
from .detector import KIND_LABELS, claim_link, classify, detect_state, is_red_packet
from .emoji_decoder import decode_custom_emoji, extract_custom_emoji_ids
from .filters import check_filters
from .notifier import Notifier
from core.dispatcher import dispatch_captcha
from core.ai_solver import execute_ai_decision
from .reporter import build_report
from .vision.solver import CaptchaSolver


# 红包正文特征：任一命中即认为有红包内容，允许进入检测链路
# 金额特征：数字 + 常见币种/单位，bot 活动页一般没有
_REDPACKET_AMOUNT_RE = re.compile(r"\d+[\s,]*\s*(USDT|USDC|TRX|CNY|BTC|ETH|SOL|BNB|DOGE|USDT|U|元|份|倍|币|GB|流量)", re.I)
_REDPACKET_SHARE_RE = re.compile(r"\d+\s*/\s*\d+")  # 100/200 份 形式


class _PollEvent:
    """合成事件：让轮询到的消息复用 _handle_message 的全链路判定。

    非成员账号收不到 NewMessage 推送，只能靠 getHistory 轮询；拿到的 Message
    没有 Event 包装，这里补最小接口（.message / .chat / get_input_chat）。"""

    __slots__ = ("message", "chat", "is_private", "chat_id")

    def __init__(self, message, chat):
        self.message = message
        self.chat = chat
        self.chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        self.is_private = False

    async def get_input_chat(self):
        return self.chat


def _text_has_redpacket_feature(text: str, _direct_keywords) -> bool:
    """严格门控：正文必须有红包特征才能进入 classify 链路。

    判断依据（任一命中即放行）：
    1. 命中红包关键词（🧧、红包、发红包、总金额等）
    2. 有金额格式（数字+USDT/TRX/CNY/份/倍 等）
    3. 有份数格式（100/200）
    4. 有算式验证码（X+Y=? / X-Y=?）
    5. 有验证码/答案/请选择 等通用词

    bot 活动页（签到成功/去邀请/去注册/游戏介绍）正文不含以上特征，
    即使按钮有「领取」也会被挡在门控外，不进入检测链路、不产生日志。"""
    from .config import config as _cfg
    t = (text or "")
    # 最高规格：陷阱词（测挂/真人勿抢）无条件判定非红包，凌驾所有规则
    from .detector import is_trap
    if is_trap(t):
        return False
    # 验证类消息（进群验证/人机验证/作答等）不是红包，直接跳过
    from .detector import _is_verification
    if _is_verification(t):
        return False
    # 1) 红包关键词
    if any(kw in t for kw in _cfg.red_packet_keywords):
        return True
    # 2) 金额格式
    if _REDPACKET_AMOUNT_RE.search(t):
        return True
    # 3) 份数格式 (100/200)
    if _REDPACKET_SHARE_RE.search(t):
        return True
    # 4) 算式验证码（is_red_packet 里的 _MATH_RE）
    if is_red_packet(t):
        return True
    # 5) 验证码通用词（直接判定为红包相关）
    if any(kw in t for kw in ("验证码", "答案", "请选择", "选择")):
        return True
    return False


def _has_claim_carrier(msg, direct_keywords) -> bool:
    """消息是否真的带领取载体（领取关键词按钮 / 验证码选项按钮）。

    bot 频道导航消息（「USDT交易」「存取款」「私聊机器人下注」「官方频道」
    「做托得彩金」这类功能按钮）正文虽带「未解锁」，但没有领取入口，
    不应作为红包播报——否则同一群每十秒一条「检测到未解锁红包」，纯属刷屏。

    载体的三个判据：
    1. 按钮文字命中领取关键词（领取/领取红包…）
    2. callback 按钮是验证码选项形态（数字/短字母/emoji）
    3. callback data 命中领取前缀（如「🧧 抢红包」的 GRAB_Grp*，文案不含「领取」）"""
    from .buttons import btn_type, btn_text, cb_data, iter_buttons
    from core.detector import CLAIM_DATA_PREFIXES, _looks_like_option
    kws = direct_keywords or ["领取"]
    for btn in iter_buttons(msg):
        label = btn_text(btn) or ""
        if any(k in label for k in kws):
            return True
        if btn_type(btn) == "callback":
            if _looks_like_option(label):
                return True
            data = cb_data(btn)
            if data and data.decode("utf-8", "ignore").lower().startswith(CLAIM_DATA_PREFIXES):
                return True
    return False


log = logging.getLogger("core.grabber")

_KIND_LABEL = KIND_LABELS  # 唯一文案来源在 detector.KIND_LABELS

# 重试间隔：抢红包要快，仅留极小退避避免空转（不做无谓延迟）
_RETRY_DELAY = 0.003

# 本地去重集合容量上限：Redis 已按 TTL 全局去重，本地仅兜底，超阈值清空防长跑内存增长
_DEDUP_CAP = 4000

# 诊断群：对这些群把红包原文与全部按钮（含 callback data）打进日志，便于定位识别/答题类红包
# 配置：DIAG_CHAT_IDS=-1003180174047,-100xxxx（逗号分隔）
_DIAG_CHAT_IDS = {
    int(x) for x in (os.getenv("DIAG_CHAT_IDS") or "").split(",")
    if x.strip().lstrip("-").isdigit()
}


def _diag_dump(msg, chat_title: str, tag: str) -> None:
    """把红包消息的完整正文与全部按钮写入日志（仅对 _DIAG_CHAT_IDS 生效）。"""
    if getattr(msg, "chat_id", None) not in _DIAG_CHAT_IDS:
        return
    from .buttons import btn_text, btn_type, cb_data
    rows = []
    for i, row in enumerate(getattr(getattr(msg, "reply_markup", None), "rows", None) or []):
        cells = []
        for b in (getattr(row, "buttons", None) or []):
            d = cb_data(b)
            cells.append(f"[{btn_type(b)}]{btn_text(b)!r} data={repr(d)[:80] if d else None}")
        rows.append(f"r{i}: " + " | ".join(cells))
    log.info(
        f"🩺 诊断 {tag} [{chat_title}] chat_id={msg.chat_id} msg_id={msg.id} "
        f"文本={(msg.text or '')[:1500]!r} 按钮={rows}"
    )


def _parse_proxy(url: str | None):
    """'socks5://user:pass@host:port' → python-socks 元组（Telethon proxy 参数）。

    返回 (scheme, host, port) 或带认证的 (scheme, host, port, True, user, pass)；
    无配置/解析失败返回 None（直连）。需要 python-socks（见 requirements）。
    """
    if not url or not url.strip():
        return None
    from urllib.parse import urlparse
    try:
        p = urlparse(url.strip())
        scheme = (p.scheme or "socks5").lower()
        if scheme == "socks5h":
            scheme = "socks5"
        if scheme not in ("socks5", "socks4", "http"):
            return None
        if not p.hostname or not p.port:
            return None
        if p.username or p.password:
            return (scheme, p.hostname, p.port, True, p.username or "", p.password or "")
        return (scheme, p.hostname, p.port)
    except Exception:
        return None


class OKPayGrabber:
    async def _try_ai_fallback(self, chat_id, msg_id, rp, key, chat_title) -> bool:
        """red captcha claimer 解不出时 → fasi AI 思考 → 产出 decision → 执行。
        返回 True=AI 路径成功点到按钮，False=AI 也没辙。"""
        try:
            if not getattr(self.run, "ai_enabled", True):
                return False
            decision = await dispatch_captcha(
                run=self.run, chat_id=chat_id, msg_id=msg_id,
                expr=getattr(rp, "captcha_expr", "") or "",
                buttons=getattr(rp, "captcha_buttons", []) or [],
                msg_text=getattr(rp, "text", "") or "",
                account_name=(self.me.first_name if self.me else "?"),
            )
            if not decision:
                return False
            ok = await execute_ai_decision(
                self.client, chat_id, msg_id, rp.captcha_buttons, decision)
            if ok:
                self._done.add(key)
                self.stats["success"] += 1
                log.info(f"🤖 AI 路径成功 [{chat_title}] → button[{decision['button_index']}]")
            return ok
        except Exception as e:
            log.warning(f"🤖 AI 路径异常: {e}")
            return False

    def __init__(self, run: RunConfig | None = None, on_record=None, on_ready=None,
                 on_redpacket=None, on_webapp_log=None):
        self.run = run or RunConfig.from_config()
        self.on_record = on_record
        self.on_ready = on_ready  # async callback(grabber) 连接就绪后调用
        # async callback(chat_id, msg_id, rp, chat_title, msg)：检测到红包交给 Runner 统一调度
        self.on_redpacket = on_redpacket
        # async callback(record)：webapp 领取关键节点日志（点击网页/执行操作/结果/金额）
        self.on_webapp_log = on_webapp_log
        if not self.run.session:
            raise ValueError("缺少账号 StringSession：请先通过 Web 端登录再启动监听")
        proxy = _parse_proxy(self.run.proxy)
        if self.run.proxy and not proxy:
            log.warning(f"代理格式无法解析，将直连: {self.run.proxy}")

        self.client = TelegramClient(
            StringSession(self.run.session), self.run.api_id, self.run.api_hash,
            proxy=proxy)
        # FloodWait 自动退避阈值（秒）：Telethon 内部碰到 FloodWait 会 sleep 到这个值
        # 设 15s 是因为大阈值（60/120s）会静默卡死整个事件循环
        self.client.flood_sleep_threshold = 15
        self.solver = CaptchaSolver(
            self.run.vision_api_key, self.run.vision_base_url, self.run.vision_model)
        self.notifier = Notifier(self.run.notify_bot_token)
        # 监控通知机器人：独立于领取通知；未配置时复用 notify_bot_token
        self.monitor_notifier = Notifier(self.run.monitor_bot_token or self.run.notify_bot_token)
        self.me = None
        self.groups_count = 0  # 监听的群组/频道数（窗口数）
        self.groups: list[dict] = []  # 群组列表 [{chat_id, title, username, members_count}]
        self.stats = {"detected": 0, "success": 0, "failed": 0}
        self.history: deque = deque(maxlen=100)

        self._browser = None
        self._browser_close = None
        self._direct: DirectClaimer | None = None
        self._captcha: CaptchaClaimer | None = None
        self._kpay: KpayClaimer | None = None
        self._dm_captcha: DmCaptchaClaimer | None = None
        self._webapp: WebappClaimer | None = None
        self._vbipay: VbipayClaimer | None = None
        self._kk7: KK7Claimer | None = None   # 7C 红包（页面驱动，仅管理员账号用）
        self._jsdz: JsdzClaimer | None = None  # 九社德州专属极速链路（单次点击不重试）
        self._tz: TZClaimer | None = None      # 天子娱乐 0597 TZ Mini App（页面驱动两步点击）
        self._ucg: UCGClaimer | None = None    # UCG 幸运箱（MainWebView → 点中央幸运箱）
        self._browser_lock = asyncio.Lock()
        self._fulilai: FulilaiClaimer | None = None

        self._done: set = set()
        self._inflight: set = set()
        self._attempts: dict = {}
        self._chat_blocked: dict = {}  # chat_id -> 截止时间
        self._bg_tasks: set = set()  # 后台报告任务（不阻塞点击链路）
        self._member_cache: dict = {}  # chat_id -> (是否成员, 过期时间戳)
        self._monitor_extra: set = set()  # 群内命令动态添加的监控 username（Redis 持久化）

    def _bg(self, coro):
        """点击完成后的报告（落库/推送/通知）放后台执行。

        领取结果已在 ClaimResult 里返回，报告不参与判定；后台化可避免
        一批红包连发时，事件处理被 DB 写入/通知网络请求阻塞。"""
        task = asyncio.create_task(self._safe_report(coro))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _safe_report(self, coro):
        try:
            await coro
        except Exception as e:
            log.debug(f"报告写入失败: {e}")

    def _bg_claim(self, coro):
        """红包领取调度放后台执行，不阻塞事件循环。

        on_redpacket 内部会 gather 所有账号的领取，若同步 await 会阻塞
        事件循环，导致后续红包消息的「响应」时间（detect - msg_date）飙高
        （可达数十秒）。早期 Redis 去重已完成，后台调度不会重复领取。"""
        task = asyncio.create_task(self._safe_claim(coro))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _safe_claim(self, coro):
        try:
            await coro
        except Exception as e:
            log.error(f"后台领取调度异常: {e}")

    # ---- 成员判断 ----
    _MEMBER_TTL = 6 * 3600  # 成员身份缓存 6 小时：入群/退群变化无需秒级同步

    async def is_member(self, chat_id) -> bool:
        """当前账号是否是群/频道成员（带 TTL 缓存）。

        群内按钮只有成员点得动，非成员账号收不到推送、点了也只会空回执并刷失败记录。
        webapp/dm_captcha/fulilai 走 bot /start，不需要成员身份，调用方按类型跳过判断。"""
        if not chat_id or chat_id > 0:
            return True  # 私聊/用户，不适用
        now = time.time()
        cached = self._member_cache.get(chat_id)
        if cached and cached[1] > now:
            return cached[0]
        try:
            peer = await self.client.get_input_entity(chat_id)
            await self.client(functions.channels.GetParticipantRequest(
                channel=peer, participant="me"))
            member = True
        except (UserNotParticipantError, ChannelPrivateError):
            member = False
        except Exception as e:
            # 普通群（非频道）/ 实体解析失败：无法判断，保守放行且不缓存
            log.debug(f"成员判断失败 {chat_id}: {e}")
            return True
        if len(self._member_cache) > 2048:
            self._member_cache.clear()
        self._member_cache[chat_id] = (member, now + self._MEMBER_TTL)
        return member

    def forget_claim(self, chat_id, msg_id):
        """人工重领：清掉本地去重/尝试计数，让同一红包可以再次参与。"""
        key = (chat_id, msg_id)
        self._done.discard(key)
        self._inflight.discard(key)
        self._attempts.pop(key, None)

    # ---- 生命周期 ----
    async def start(self):
        await self.client.connect()
        if not await self.client.is_user_authorized():
            log.error("session 失效，请在 Web 端重新登录该账号")
            return

        me = await self.client.get_me()
        self.me = me
        log.info(f"已登录: {me.first_name} (ID:{me.id})")

        # 先注册事件处理器，再做耗时初始化（确保红包不漏）
        self.client.add_event_handler(self._on_message, events.NewMessage())
        self.client.add_event_handler(self._on_message, events.MessageEdited())
        self._direct = DirectClaimer(self.client)
        self._captcha = CaptchaClaimer(self.client)
        self._kpay = KpayClaimer(self.client, self.run)
        self._dm_captcha = DmCaptchaClaimer(self.client)
        self._snapex = SnapexClaimer(self.client)
        self._link_verify = LinkVerifyClaimer(self.client)
        # 九社德州专属极速链路：短超时可在 module_configs.jsdz.timeout 覆盖
        _jsdz_cfg = (getattr(self.run, "module_configs", None) or {}).get("jsdz", {}) or {}
        if not isinstance(_jsdz_cfg, dict):
            _jsdz_cfg = {}
        self._jsdz = JsdzClaimer(self.client, timeout=_jsdz_cfg.get("timeout", 3.5))
        self._ppay = PPayClaimer(self.client, chrome_path=self.run.chrome_path)
        if self.run.capmonster_key:
            fulilai_cfg = self.run.module_configs.get("fulilai", {})
            pool_size = max(1, int(fulilai_cfg.get("pool_size") or "1"))
            pool_enabled = fulilai_cfg.get("pool_enabled", "1") != "0"
            provider = fulilai_cfg.get("provider") or ""
            self._fulilai = FulilaiClaimer(self.client, self.run.capmonster_key,
                                           pool_size=pool_size, provider=provider)
            if pool_enabled:
                asyncio.create_task(self._fulilai.start())

        # 耗时操作放后面，不阻塞红包监听
        asyncio.create_task(self._async_init())
        # 7C 红包：账号启动时确保在 @pc7c 频道内（否则收不到频道 NewMessage，
        # 永远不会有红包来触发预热）。只对允许的账号做，后台错峰执行。
        if (kk7_policy.is_enabled()
                and kk7_policy.account_allowed(self.run)):
            asyncio.create_task(self._ensure_kk7_channel())
        # 游牧群轮询（未加入的公开群收不到推送，只能主动拉）
        if self.run.poll_groups:
            asyncio.create_task(self._poll_loop())

        await self.client.run_until_disconnected()

    async def _ensure_kk7_channel(self):
        """启动后确保账号在 7C 频道内（幂等），失败不影响其它红包监控。"""
        aid = int(getattr(self.run, "account_id", 0) or 0)
        try:
            # 错峰：多账号同时重启时避免 JoinChannel 撞上 FloodWait
            await asyncio.sleep(3 + (aid % 6) * 1.5)
            cfg = kk7_policy.load_config()
            if not cfg.get("auto_join_channel", True):
                return
            if self._kk7 is None:
                self._kk7 = KK7Claimer(self.client, self.run)
            await self._kk7._ensure_channel(cfg["channel"])
            log.info("7C 频道检查完成 account_id=%s joined=%s",
                     aid, self._kk7._joined)
        except Exception as e:
            log.warning("7C 频道检查失败 account_id=%s: %s", aid, e)

    async def _async_init(self):
        """Initialize browser first; optional notification RPCs must not gate claiming."""
        await asyncio.wait_for(self._ensure_browser(), 40)
        try:
            await asyncio.wait_for(self.notifier.bind(self.client, self.me), 12)
        except Exception as e:
            log.debug(f"通知绑定失败: {e}")
        # 连接 + 通知绑定完成 → 交给 Runner 汇总启动结果（不再逐号推送启动通知）
        if self.on_ready:
            try:
                await asyncio.wait_for(self.on_ready(self), 10)
            except Exception:
                pass
        # 监控通知机器人绑定（独立 token 时单独绑定；复用同一 bot 则幂等）
        if self.monitor_notifier.token != self.notifier.token:
            try:
                await asyncio.wait_for(self.monitor_notifier.bind(self.client, self.me), 12)
            except Exception as e:
                log.debug(f"监控通知绑定失败: {e}")
        # 加载群内命令动态添加的监控名单（Redis 持久化）
        try:
            from . import cache
            extra = await cache.hgetall("monitor:users")
            self._monitor_extra = set(extra.keys())
            if self._monitor_extra:
                log.info(f"👀 已加载动态监控名单: {sorted(self._monitor_extra)}")
        except Exception as e:
            log.debug(f"动态监控名单加载失败: {e}")
        await self._list_groups()

    async def _ensure_browser(self) -> bool:
        """Lazily initialize/recover page claimers, independently of notifications."""
        modules = self.run.modules or {}
        use_webapp = modules.get("webapp", False)
        use_vbipay = modules.get("vbipay", False) and (
            not self.run.vbipay_accounts or self.run.account_id in self.run.vbipay_accounts)
        if not (use_webapp or use_vbipay):
            return True
        try:
            async with asyncio.timeout(38):
                async with self._browser_lock:
                    browser = getattr(self, "_browser", None)
                    if browser is None or not browser.is_connected():
                        closer = getattr(self, "_browser_close", None)
                        if closer:
                            try:
                                await asyncio.wait_for(closer(), 5)
                            except Exception:
                                pass
                        self._browser, self._browser_close = await asyncio.wait_for(
                            launch_browser(self.run.chrome_path), 30)
                    if use_webapp:
                        if self._webapp is None:
                            self._webapp = WebappClaimer(self.client, self.solver, self._browser,
                                models=self.run.vision_models, providers=self.run.vision_providers)
                        else:
                            self._webapp.browser = self._browser
                    if use_vbipay:
                        if self._vbipay is None:
                            self._vbipay = VbipayClaimer(self.client, self._browser)
                        else:
                            self._vbipay.browser = self._browser
                    return True
        except Exception as exc:
            log.warning("网页领取器初始化失败 account_id=%s type=%s",
                        self.run.account_id, type(exc).__name__)
            return False

    async def stop(self):
        try:
            await self.notifier.close()
            await self.monitor_notifier.close()
            if self._browser_close:
                await asyncio.wait_for(self._browser_close(), timeout=5)
        except Exception:
            pass
        finally:
            if self.client.is_connected():
                await self.client.disconnect()

    async def _list_groups(self):
        """预热：拉取账号的 dialog 列表并缓存。

        用 iter_dialogs（Telethon 批量 API，一次拿全部对话），比逐个 get_entity 省配额。
        加 FloodWait 指数退避重试（2→4→8→16s），避免首次启动被限流直接报废。
        """
        from telethon.errors import FloodWaitError
        import asyncio as _aio
        backoff = 2
        for attempt in range(5):
            try:
                groups: list[dict] = []
                async for d in self.client.iter_dialogs():
                    if d.is_group or d.is_channel:
                        ent = d.entity
                        chat_type = "channel" if (d.is_channel and not d.is_group) else "group"
                        groups.append({
                            "chat_id": d.id,
                            "title": getattr(ent, "title", None) or d.name or "",
                            "username": getattr(ent, "username", None) or "",
                            "members_count": getattr(ent, "participants_count", None),
                            "chat_type": chat_type,
                        })
                self.groups = groups
                self.groups_count = len(groups)
                if attempt > 0:
                    log.info(f"📋 预热成功（重试 {attempt} 次）：{len(groups)} 个群组/频道")
                else:
                    log.debug(f"📋 预热完成：{len(groups)} 个群组/频道")
                return
            except FloodWaitError as e:
                wait = int(getattr(e, "seconds", backoff))
                wait = min(max(wait, backoff), 60)  # 截断到 2~60s
                log.warning(f"FloodWait: dialogs 预热被限，等待 {wait}s（第 {attempt+1} 次）")
                await _aio.sleep(wait)
                backoff *= 2
            except Exception as e:
                log.debug(f"列群失败: {e}")
                return
        log.error("dialogs 预热连续 5 次 FloodWait 失败，跳过（事件仍正常监听）")

    async def scan_groups(self) -> list[dict]:
        """实时扫描当前账号的群组/频道列表（供 Web 端汇总）。"""
        await self._list_groups()
        return self.groups

    # ---- 游牧群轮询（未加入的公开群）----
    _POLL_LIMIT = 10

    async def _poll_loop(self):
        """轮询配置的公开群：非成员收不到 NewMessage 推送，只能主动拉历史。

        用 getHistory 拿最近 N 条，比对 msg_id 增量为新消息，再交给
        _handle_message 走与推送完全相同的检测/领取链路。"""
        specs = [dict(s) for s in (self.run.poll_groups or []) if s.get("username")]
        if not specs:
            return
        log.info("👀 游牧群轮询启动: " + ", ".join(
            f"{s['username']}({s['interval']}s)" for s in specs))
        # 相位错开：同群的 N 个账号起始时间按 account_id 均匀分摊，
        # 等效全局均匀采样（每秒 N/interval 次），避免所有号同一秒一起拉被限流
        slot = int(getattr(self.run, "account_id", 0) or 0) % 64
        start_ts = time.time()
        last: dict[str, int] = {s["username"]: 0 for s in specs}
        next_ts: dict[str, float] = {
            s["username"]: start_ts + slot * s["interval"] / 64.0 for s in specs
        }
        ents: dict[str, object] = {}
        while True:
            now = time.time()
            for spec in specs:
                name = spec["username"]
                if now < next_ts.get(name, 0.0):
                    continue
                next_ts[name] = time.time() + spec["interval"]
                try:
                    await self._poll_once(spec, last, ents)
                except FloodWaitError as e:
                    wait = min(int(getattr(e, "seconds", 10) or 10), 120)
                    log.warning(f"⏳ 游牧群 {name} 被限流，暂停 {wait}s")
                    next_ts[name] = time.time() + wait
                except Exception as e:
                    log.debug(f"游牧群 {name} 轮询失败: {e}")
            await asyncio.sleep(1.0)

    async def _poll_once(self, spec, last, ents):
        name = spec["username"]
        ent = ents.get(name)
        if ent is None:
            res = await self.client(
                functions.contacts.ResolveUsernameRequest(username=name))
            chats = [c for c in (res.chats or []) if getattr(c, "title", None)]
            if not chats:
                log.debug(f"游牧群 {name} 解析失败（可能不是公开群）")
                return
            ent = chats[0]
            ents[name] = ent
        hist = await self.client(functions.messages.GetHistoryRequest(
            peer=ent, offset_id=0, offset_date=None, add_offset=0,
            limit=self._POLL_LIMIT, max_id=0, min_id=0, hash=0))
        msgs = [m for m in (hist.messages or []) if isinstance(m, types.Message)]
        if not msgs:
            return
        base = last.get(name, 0)
        if base == 0:
            # 首次只记基线，不回补历史红包（避免启动瞬间冲一堆过期红包）
            last[name] = max(m.id for m in msgs)
            log.info(f"👀 游牧群 {name} 基线 msg_id={last[name]}")
            return
        fresh = sorted((m for m in msgs if m.id > base), key=lambda m: m.id)
        if not fresh:
            return
        last[name] = max(m.id for m in fresh)
        for m in fresh:
            await self._handle_message(_PollEvent(m, ent))

    # ---- 调度 ----
    def _chat_allowed(self, chat_id: int) -> bool:
        # 每群独立开关：默认开启，只有显式关闭的群才忽略
        return chat_id not in self.run.disabled_chat_ids

    _CHAT_BLOCK_CAP = 2000  # 超过此阈值时清理已过期条目，防止字典无限增长

    def _is_chat_blocked(self, chat_id: int) -> bool:
        """检查群是否被临时屏蔽；若已过期则顺手移除该条目。"""
        deadline = self._chat_blocked.get(chat_id, 0)
        if time.time() >= deadline:
            self._chat_blocked.pop(chat_id, None)
            return False
        return True

    def _block_chat(self, chat_id: int, seconds: int = 60):
        """临时屏蔽群 N 秒；超过容量阈值时清理全部已过期条目。"""
        self._chat_blocked[chat_id] = time.time() + seconds
        if len(self._chat_blocked) > self._CHAT_BLOCK_CAP:
            now = time.time()
            self._chat_blocked = {k: v for k, v in self._chat_blocked.items() if v > now}

    def _blocked(self, event, msg) -> str | None:
        """屏蔽规则命中检测（群/频道/用户/机器人）。

        blocklist 入库前已将 @username 解析为数字 ID（target_id BigInteger），
        因此这里只做数字 ID 匹配，无需再处理用户名。
        注：私信屏蔽（block_private）已在 _handle_message 入口处处理。"""
        run = self.run

        # 1. 检查群/频道 ID
        cid = getattr(msg, "chat_id", None)
        if cid is not None and cid in run.blocked_chat_ids:
            return f"群/频道 {cid}"

        # 2. 检查屏蔽发送者（数字 ID，已在入库时由 @username 解析而来）
        if run.blocked_sender_ids:
            # 2.1 通过机器人发送的消息 (via_bot)
            via = getattr(msg, "via_bot", None)
            if via:
                via_id = getattr(via, "id", None)
                if via_id and via_id in run.blocked_sender_ids:
                    return f"机器人 ID {via_id}"

            # 2.2 普通发送者 (sender)
            sender = getattr(msg, "sender", None)
            if sender:
                sender_id = getattr(sender, "id", None)
                if sender_id and sender_id in run.blocked_sender_ids:
                    return f"用户 ID {sender_id}"

        return None

    async def _decode_emoji_expr(self, msg, buttons=None) -> str | None:
        """只解码表达式行的 Custom Emoji，忽略装饰 emoji。
        buttons 用于推断答案类型（数字/字母），传给 AI 提升识别准确率。"""
        raw = getattr(msg, "raw_text", None) or ""

        # 算式级缓存：同一红包的 emoji 解码结果共享，避免多账号重复解码
        # （含下载缩略图/AI 识别/轮询等待，单账号可达数秒）。
        from . import cache
        expr_cache_key = f"emoji:expr:{msg.chat_id}:{msg.id}"
        try:
            cached = await cache.get(expr_cache_key)
            if cached:
                return cached
        except Exception:
            pass

        # 定位表达式行：优先 💡 之后；无 💡 时取最后一个含「= ?」的行
        #（各钱包行首标记不同：💡 / 🔐 等，硬编码 💡 会漏解码）
        marker = raw.rfind("💡")
        if marker < 0:
            expr_line = None
            for line in reversed(raw.split("\n")):
                if "= ?" in line or "= ？" in line or "=?" in line:
                    expr_line = line
                    break
            if expr_line is None:
                return None
            marker = raw.rfind(expr_line)
            if marker < 0:
                return None
        expr_area = raw[marker:]

        # 构建 UTF-16 offset → Python 索引映射（Telegram entity 用 UTF-16）
        utf16_to_py: list[int] = []
        for i, ch in enumerate(raw):
            utf16_to_py.append(i)
            if ord(ch) > 0xFFFF:
                utf16_to_py.append(i)

        # UTF-16 起始偏移
        marker_utf16 = 0
        for ch in raw[:marker]:
            marker_utf16 += 2 if ord(ch) > 0xFFFF else 1

        # 只取表达式区域内的 custom emoji
        emoji_entities = extract_custom_emoji_ids(msg)
        expr_entities = [(o, l, d) for o, l, d in emoji_entities if o >= marker_utf16]
        if not expr_entities:
            return None

        doc_ids = list({d for _, _, d in expr_entities})
        # 用按钮类型推断期望字符类型（数字/字母），约束 AI 输出
        want_digit = None
        if buttons:
            from .claimers.captcha import _buttons_are_digit
            want_digit = _buttons_are_digit([l for l, _ in buttons])
        captcha_vc = self.run.module_configs.get("captcha") or {}
        mapping = await decode_custom_emoji(self.client, doc_ids, want_digit,
                                            vision_config=captcha_vc if captcha_vc.get("vision_api_key") else None)
        if not mapping:
            log.debug("表达式 Custom Emoji 解码失败（无映射）")
            return None

        # 保存 doc_id→char 映射供纠错用
        self._last_emoji_mapping = mapping.copy()

        # 替换
        result = list(raw)
        for offset, length, doc_id in sorted(expr_entities, key=lambda x: x[0], reverse=True):
            ch = mapping.get(doc_id)
            if not ch:
                continue
            py_start = utf16_to_py[offset] if offset < len(utf16_to_py) else len(raw)
            py_end_off = offset + length
            py_end = utf16_to_py[py_end_off] if py_end_off < len(utf16_to_py) else len(raw)
            result[py_start:py_end] = list(ch)

        decoded = "".join(result)
        log.info(f"🔤 表达式解码: {expr_area.strip()!r} → {decoded[marker:].strip()!r}")

        # 写入缓存供其他账号复用（TTL 覆盖红包生命周期）
        try:
            await cache.set(expr_cache_key, decoded, ex=300)
        except Exception:
            pass

        return decoded

    async def _handle_bot_command(self, event, msg):
        """群内 @监控机器人 命令：
        - 「监控 @xxx」→ 添加监控（Redis 持久化）
        - 「查看监听」→ 列出当前监控名单与监听窗口数

        仅首要通知账号（管理员）可操作；命令回复用监控 bot 发到当前群。
        """
        text = getattr(msg, "text", None) or getattr(msg, "raw_text", None) or ""
        bot_user = (getattr(self.monitor_notifier, "bot_username", None)
                    or getattr(self.notifier, "bot_username", None) or "").lower()
        if not bot_user or f"@{bot_user}" not in text.lower():
            return
        sender = getattr(msg, "sender", None)
        uid = getattr(sender, "id", 0)
        admin = self.run.notify_primary_id
        if admin and uid != admin:
            log.info(f"⛔ 非管理员({uid})的机器人命令被忽略")
            return
        is_list = "查看监听" in text or "监听列表" in text
        m = re.search(r"监控\s*@?([A-Za-z][A-Za-z0-9_]{3,31})", text)
        if not is_list and not m:
            return
        from . import cache
        # 全局去重：同一条命令被 N 个账号同时收到，只处理/回复一次
        try:
            first = await cache.setnx(f"cmd:monitor:{msg.chat_id}:{msg.id}", "1", ex=300)
        except Exception:
            first = True
        if not first:
            return
        target_chat = getattr(msg, "chat_id", 0) or self.run.monitor_chat_id
        if is_list:
            names = sorted(set(self.run.monitor_usernames or ()) | self._monitor_extra)
            if names:
                body = "\n".join(f"• @{n}" for n in names)
                reply = f"👀 当前监控名单（{len(names)}）\n{body}"
            else:
                reply = "👀 当前没有监控对象，发送「监控 @xxx」添加"
            reply += f"\n\n📡 监听窗口：{self.groups_count} 个"
        else:
            target = m.group(1).lower()
            try:
                await cache.hset("monitor:users", target, "1")
            except Exception:
                pass
            self._monitor_extra.add(target)
            log.info(f"➕ 添加监控 @{target}（操作者 {uid}）")
            reply = f"✅ 已添加监控 @{target}"
        try:
            await self.monitor_notifier.send(reply, user_id=target_chat)
        except Exception as e:
            log.debug(f"命令回复失败: {e}")

    async def _check_monitor_notify(self, event):
        """监控通知：指定用户/机器人发消息时推送提醒。

        匹配来源（任一命中即推送）：
        - msg.sender.username  （普通发送者 / 机器人直发）
        - msg.via_bot.username （inline bot 发送）
        冷却：同一 (sender_id, chat_id) 10 秒内只推一次，避免连发刷屏。
        """
        targets = set(self.run.monitor_usernames or ()) | self._monitor_extra
        if not targets:
            return
        msg = getattr(event, "message", None)
        if msg is None:
            return
        # 只监控群消息，排除私聊
        if getattr(event, "is_private", False):
            return
        # 取发送者：优先 via_bot（inline），否则 sender
        via = getattr(msg, "via_bot", None)
        sender = via or getattr(msg, "sender", None)
        if sender is None:
            return
        username = (getattr(sender, "username", None) or "").lower()
        if not username or username not in targets:
            return
        sender_id = getattr(sender, "id", 0)
        chat_id = getattr(msg, "chat_id", 0)
        msg_id = getattr(msg, "id", 0)

        # 全局去重（Redis 跨账号共享）：同一个红包消息只推一次。
        # 不区分领取状态：红包被领取后 bot 会反复编辑原消息（剩余数/已抢完），
        # 按状态分 key 会导致同一红包持续重复推送。TTL 覆盖红包完整生命周期。
        try:
            rp = classify(msg, self.run.direct_keywords,
                          wallet_whitelist=getattr(self.run, "wallet_whitelist", None))
        except Exception:
            rp = None
        from . import cache
        monitor_key = f"rp:monitor:{sender_id}:{chat_id}:{msg_id}"
        try:
            first = await cache.setnx(monitor_key, "1", ex=86400)
        except Exception:
            first = True
        if not first:
            return
        # 同一个红包被 bot 删除重发 / 换消息 ID 时，按红包指纹再兜底去重一次
        fp = None
        if rp is not None:
            for attr in ("fulilai_hash", "start_param", "webview_url", "direct_data"):
                val = getattr(rp, attr, None)
                if val:
                    fp = f"{rp.kind}:{attr}:{val if isinstance(val, str) else bytes(val).hex()}"
                    break
        if fp:
            try:
                if not await cache.setnx(f"rp:monitor:pkt:{sender_id}:{chat_id}:{fp}", "1", ex=1800):
                    return
            except Exception:
                pass

        # 网页红包：领取按钮可解析出直连链接；普通按钮红包没有链接，仅带消息链接
        packet_link = claim_link(msg, rp, self.run.direct_keywords)

        # 组装通知内容
        chat = getattr(event, "chat", None)
        chat_title = (getattr(chat, "title", None)
                      or getattr(chat, "first_name", None) or "私聊")
        text = getattr(msg, "text", None) or getattr(msg, "raw_text", None) or ""
        # 图片/文件等无文本时给个占位
        if not text:
            if getattr(msg, "photo", None):
                text = "[图片]"
            elif getattr(msg, "video", None):
                text = "[视频]"
            elif getattr(msg, "document", None):
                text = "[文件]"
            elif getattr(msg, "sticker", None):
                text = "[贴纸]"
            else:
                text = "[媒体消息]"
        text = text[:300]  # 截断防刷屏
        # 内容指纹去重：广告 bot 删了重发/换消息 ID 时 msg_id 去重失效，
        # 按「发送者+群+文本指纹」30 分钟内只推一次（数字归一化，抵消份数/计数变化）
        import hashlib
        norm = re.sub(r"\d+", "", " ".join(text.split()))[:120]
        if norm:
            try:
                if not await cache.setnx(
                        f"rp:monitor:txt:{sender_id}:{chat_id}:{hashlib.md5(norm.encode()).hexdigest()}",
                        "1", ex=1800):
                    return
            except Exception:
                pass
        from datetime import datetime
        from .notifier import message_link
        link = message_link(chat_id, getattr(msg, "id", 0))
        ts = datetime.now().strftime("%H:%M:%S")
        notify_text = (
            f"🔔 监控通知\n"
            f"👤 @{username}\n"
            f"💬 {chat_title}\n"
            f"🕐 {ts}\n"
            f"━━━━━━━━━━\n"
            f"{text}"
        )
        if link:
            notify_text += f"\n\n🔗 消息链接: {link}"
        if packet_link:
            notify_text += f"\n🧧 红包链接: {packet_link}"
        buttons = []
        if link and link.startswith("http"):
            buttons.append({"text": "🔗 打开消息", "url": link})
        if packet_link:
            buttons.append({"text": "🧧 领取红包", "url": packet_link})
        # 推送目标：优先指定的通知群（负数群 ID），否则私聊首要通知账号
        target = self.run.monitor_chat_id or self.run.notify_primary_id
        try:
            await self.monitor_notifier.send(notify_text, user_id=target,
                                             buttons=buttons or None)
            log.debug(f"📢 监控通知已推送: @{username} in {chat_title}")
        except Exception as e:
            log.debug(f"监控通知推送失败: {e}")

    async def _on_message(self, event):
        try:
            await self._handle_message(event)
        except Exception as e:
            log.error(f"消息处理异常（不影响监听）: {e}")

    async def _handle_message(self, event):
        # 旧消息的编辑事件直接忽略：红包 bot 会持续编辑历史消息（剩余数/已抢完），
        # 服务重启后内存去重丢失，会把昨天领过的红包当成新红包再处理一遍。
        _m = getattr(event, "message", None)
        if _m is not None and getattr(_m, "edit_date", None) is not None:
            try:
                age = time.time() - (_m.date.timestamp() if _m.date else time.time())
            except Exception:
                age = 0
            if age > 3600:
                return
        # 群内 @监控机器人 命令：「监控 @xxx」添加监控（独立于红包监控开关）
        _cmd_msg = getattr(event, "message", None)
        if _cmd_msg is not None:
            await self._handle_bot_command(event, _cmd_msg)
        # 独立监控通知（监控频道转发）—— 但屏蔽规则优先：
        # 被 block_rules 屏蔽的用户/机器人，独立监控也不推
        _msg_for_block = getattr(event, "message", None)
        if self._blocked(event, _msg_for_block) is None:
            await self._check_monitor_notify(event)

        # 诊断：贴出来的 VBiPay 链接（startapp 纯文本）先留一条痕迹，
        # 便于确认是「没收到」还是「收到了没识别」
        _dtext = (getattr(getattr(event, "message", None), "text", None) or "")
        if "startapp" in _dtext or "VbiPay" in _dtext or "vbqb" in _dtext:
            log.info(f"🔗 链接消息 chat={getattr(event, 'chat_id', None)} "
                     f"private={getattr(event, 'is_private', False)} 文本={_dtext[:130]}")

        if not self.run.monitor_enabled:
            return

        # 私聊消息一律不做主流程处理：
        # - 真正的红包都在群/频道里（via_bot 发送）
        # - bot 私聊中的领取回执（dm_captcha/webapp）由各 claimer 内部的
        #   临时 events.NewMessage(from_users=bot_id) 处理器负责，领取完即移除
        # - bot 功能菜单（如 okpay 的「红包」子菜单）含「红包」关键词但不是真红包，
        #   主流程若处理会循环点击菜单按钮，导致误操作
        if getattr(event, "is_private", False):
            if self.run.block_private:
                log.debug("⛔ 屏蔽命中（私信），忽略消息")
            return

        msg = event.message
        text = getattr(msg, "text", None) or getattr(msg, "raw_text", None) or ""

        # 来源 bot 金额策略：先把首发消息里的「总金额：X」记进缓存。
        # 红包雨 bot 常把带金额的首发消息编辑成「点击抢红包 / 验证码」形态，
        # 编辑后的消息不含金额行；首发消息本身也可能 rp=None 在过滤链前 return。
        # 这里在 classify 之前无条件记忆，后续消息即可沿用该总金额判定。
        from .bot_limits import remember_amount
        remember_amount(getattr(msg, "chat_id", None), getattr(msg, "id", None), text)

        # 最高规格：陷阱词（测挂/真人勿抢）无条件忽略，凌驾所有规则，
        # 不领取/不通知/不广播/不打日志（连 debug 都不打，避免刷屏）
        from .detector import is_trap
        if is_trap(text):
            return

        chat = event.chat
        chat_title = (getattr(chat, "title", None)
                      or getattr(chat, "first_name", None) or "私聊")

        # 屏蔽规则：私信/群/频道/用户/机器人 命中即忽略（不检测/不领取/不通知/不广播）
        block_reason = self._blocked(event, msg)
        if block_reason:
            log.debug(f"⛔ 屏蔽命中（{block_reason}），忽略消息")
            return

        # 有界去重：超阈值清空本地集合（Redis TTL 去重为主，本地仅兜底）
        if len(self._done) > _DEDUP_CAP:
            self._done.clear()
        if len(self._attempts) > _DEDUP_CAP:
            self._attempts.clear()

        rp = classify(msg, self.run.direct_keywords,
                     wallet_whitelist=getattr(self.run, "wallet_whitelist", None))

        # 严格门控：正文必须有红包特征才能进检测链路，bot 活动页（签到/邀请/注册等）
        # 虽然按钮含「领取」但正文无红包特征 → 直接跳过，不进 classify/不打日志/不广播。
        # 这是消除「bot 活动按钮一直触发但领不到」日志轰炸的关键。
        if rp is None and not _text_has_redpacket_feature(text, self.run.direct_keywords):
            return

        # 未解锁红包：只广播通知，不分发领取（等解锁后的编辑事件再领）
        # 已领完（exhausted）的编辑事件不再播报「未解锁」，避免误报刷屏
        if (rp and rp.kind == "locked") or (
                not rp and is_red_packet(text) and getattr(msg, "reply_markup", None)
                and detect_state(msg) != "exhausted"):
            # 无领取载体的纯菜单消息（「USDT交易」「存取款」「私聊机器人下注」等
            # 频道导航按钮）不当红包播报，避免每 10 秒一条的刷屏
            if not _has_claim_carrier(msg, self.run.direct_keywords):
                return
            if self._chat_allowed(msg.chat_id):
                await self._broadcast_locked(msg, rp, chat_title)
            return

        if not rp:
            # 诊断日志：仅对「疑似红包但没接住」的消息打印（门控已过但无领取载体），
            # bot 余额通知等日常消息（门控未过）不打印，避免刷屏。
            if getattr(msg, "reply_markup", None):
                from .config import config as _cfg
                from .detector import (detect_wallet, has_direct_keyword_button,
                                       is_red_packet as _is_rp)
                from .buttons import btn_text as _btn_text, btn_type as _btn_type
                from .detector import clean as _clean
                kw_hit = any(kw in text for kw in _cfg.red_packet_keywords)
                btn_kw_hit = has_direct_keyword_button(msg, self.run.direct_keywords)
                if not (_is_rp(text) or btn_kw_hit):
                    return  # 门控未过（非红包）→ 不打日志
                wallet = detect_wallet(msg, getattr(self.run, "wallet_whitelist", None))
                # 收集所有按钮（类型+文字，兼容层统一新旧 telethon），最多展示 3 个
                btn_texts = []
                for row in (getattr(getattr(msg, "reply_markup", None), "rows", None) or []):
                    for btn in row.buttons:
                        label = _clean(_btn_text(btn))
                        btn_texts.append(f"{_btn_type(btn)}:{label or '∅'}")
                        if len(btn_texts) >= 3:
                            break
                    if len(btn_texts) >= 3:
                        break
                # 头部+尾部各截一段：钱包 bot 常把固定尾注（如「赌博只是娱乐…」）
                # 放在消息末尾，只存头部会截掉，导致无法按尾注文本搜索日志
                head = text[:80]
                tail = text[-60:] if len(text) > 140 else ""
                log.info(f"🔍 未识别红包 [{chat_title}] chat_id={msg.chat_id} "
                         f"wallet={wallet} 正文关键词={kw_hit} 按钮关键词={btn_kw_hit} "
                         f"buttons={btn_texts} 文本={head!r} 尾部={tail!r}")
                _diag_dump(msg, chat_title, "未识别")
            return

        if not self._chat_allowed(msg.chat_id):
            return
        if not self.run.modules.get(rp.kind, True):
            return

        _diag_dump(msg, chat_title, f"已识别({rp.kind})")

        # 领取策略过滤（来源 bot 金额 / 群金额 / 关键词/币种/金额/条件）：
        # 命中即跳过——不广播、不消耗领取次数
        from .group_limits import check_group_limit
        from .bot_limits import check_bot_limit
        skip = (check_group_limit(msg.chat_id, rp, self.run)
                or check_bot_limit(msg, rp, self.run, text)
                or check_filters(rp, text, self.run))
        if skip:
            log.info(f"⏭️ 跳过红包({_KIND_LABEL.get(rp.kind, rp.kind)}) [{chat_title}]：{skip}")
            return

        log.info(f"🧧 捕获红包({_KIND_LABEL.get(rp.kind, rp.kind)}) [{chat_title}]"
                 + ("（含表情验证码，解码中…）" if rp.needs_emoji_decode else ""))

        if rp.needs_emoji_decode:
            decoded = await self._decode_emoji_expr(msg, rp.captcha_buttons)
            if decoded:
                rp2 = classify(msg, self.run.direct_keywords, decoded_text=decoded,
                               wallet_whitelist=getattr(self.run, "wallet_whitelist", None))
                if rp2 and rp2.captcha_expr:
                    rp = rp2
                else:
                    log.warning("Custom Emoji 解码后仍无法解析")
                    return
            else:
                log.warning("Custom Emoji 解码失败")
                return

        # 检测广播（全局去重只广播一次；不含 kind，避免解锁前后 kind 变化导致重复推送）
        from . import cache
        bc_key = f"rp:broadcast:{msg.chat_id}:{msg.id}"
        try:
            first_bc = await cache.setnx(bc_key, "1", ex=86400)
        except Exception:
            first_bc = True
        if first_bc:
            from .config import config as app_config
            from .notifier import broadcast_channel
            from .reporter import build_detect_report
            cid_str = str(msg.chat_id).replace("-100", "") if msg.chat_id < 0 else str(msg.chat_id)
            link = f"https://t.me/c/{cid_str}/{msg.id}"
            packet_link = claim_link(msg, rp, self.run.direct_keywords)
            text = build_detect_report(rp, chat_title, None)
            bc_buttons = [{"text": f"直达「{chat_title}」", "url": link}]
            if packet_link:
                text += f"\n🧧 红包链接: {packet_link}"
                bc_buttons.append({"text": "🧧 领取红包", "url": packet_link})
            if app_config.redpacket_broadcast_channel:
                asyncio.create_task(
                    broadcast_channel(app_config.monitor_bot_token or app_config.notify_bot_token,
                                      app_config.redpacket_broadcast_channel,
                                      text,
                                      bc_buttons))

        # 每个账号只抢自己所在群的红包，不跟随任何其他账号
        self._bg_claim(self.claim_remote(msg.chat_id, msg.id, rp, chat_title, msg))

    async def _broadcast_locked(self, msg, rp, chat_title):
        """未解锁红包 → 频道结构化广播（去重，只通知不领取）。"""
        from . import cache
        lock_key = f"rp:locked:{msg.chat_id}:{msg.id}"
        try:
            first = await cache.setnx(lock_key, "1", ex=86400)
        except Exception:
            first = True
        if not first:
            return
        # rp 可能为 None（未知结构）→ 现场解析出锁定红包上下文
        if rp is None:
            from .detector import (RedPacket, detect_wallet, parse_conditions,
                                   parse_metadata)
            meta = parse_metadata(msg)
            rp = RedPacket("locked", state="locked",
                           wallet=detect_wallet(msg, getattr(self.run, "wallet_whitelist", None)),
                           conditions=parse_conditions(msg),
                           amount_text=meta["amount_text"], remaining=meta["remaining"],
                           sender_name=meta["sender_name"])
        # 领取策略过滤：被过滤的红包连「未解锁」广播也不发，避免刷屏
        from .group_limits import check_group_limit
        from .bot_limits import check_bot_limit
        raw_text = getattr(msg, "raw_text", None) or ""
        skip = (check_group_limit(msg.chat_id, rp, self.run)
                or check_bot_limit(msg, rp, self.run, raw_text)
                or check_filters(rp, raw_text, self.run))
        if skip:
            log.info(f"⏭️ 忽略未解锁红包 [{chat_title}]：{skip}")
            return
        # 诊断：按钮文字 + data 前缀 + 钱包/bot 来源，便于排查误判和识别新钱包
        from .detector import (btn_text, btn_type, clean, detect_bot_username,
                               detect_wallet)
        from .buttons import cb_data as _cb
        btn_info = []
        for row in (getattr(getattr(msg, "reply_markup", None), "rows", None) or []):
            for btn in row.buttons:
                data = _cb(btn)
                data_head = (data[:24].decode("utf-8", "replace") + "…") if data else ""
                btn_info.append(f"{btn_type(btn)}:{clean(btn_text(btn)) or '∅'}"
                                + (f"|{data_head}" if data_head else ""))
                if len(btn_info) >= 3:
                    break
            if len(btn_info) >= 3:
                break
        log.info(f"🔒 检测到未解锁红包 [{chat_title}] "
                 f"wallet={detect_wallet(msg, getattr(self.run, 'wallet_whitelist', None))} "
                 f"bot={detect_bot_username(msg)} buttons={btn_info}")
        from .config import config as app_config
        from .notifier import broadcast_channel
        from .reporter import build_locked_report
        text = build_locked_report(rp, chat_title)
        packet_link = claim_link(msg, rp, self.run.direct_keywords)
        bc_buttons = [{"text": f"直达「{chat_title}」", "url": self._msg_link(msg)}]
        if packet_link:
            text += f"\n🧧 红包链接: {packet_link}"
            bc_buttons.append({"text": "🧧 领取红包", "url": packet_link})
        if app_config.redpacket_broadcast_channel:
            asyncio.create_task(broadcast_channel(
                app_config.monitor_bot_token or app_config.notify_bot_token,
                app_config.redpacket_broadcast_channel, text, bc_buttons))

    async def claim_remote(self, chat_id, msg_id, rp, chat_title, preloaded_msg=None):
        """跨账号领取。
        webapp/dm_captcha：发 /start 码给 bot（码公用，不在群里也能领）。
        fulilai：纯 HTTP。
        tz（天子 0597）：RequestWebView(完整链接) → 页面悬浮红包 → 点「开」。
        jsdz（九社德州，wallet=jsdz 的 direct）：专属极速链路，单次点击不重试。
        direct/captcha：检测账号用本地 msg 走完整流程（含 emoji 重识别）；
          其他账号走快路径，仅凭 (chat_id, msg_id, callback data) 点击，免 re-fetch 群消息。

        返回本账号的 ClaimResult（供 runner 汇总）；未参与/被去重时返回 None。
        """
        if not self.run.claim_enabled:
            return None
        key = (chat_id, msg_id)
        if key in self._done or key in self._inflight:
            return None
        if self._attempts.get(key, 0) >= self.run.max_attempts:
            return None
        # 跨重启的终态去重：已成功/已判定不可再领的红包不再重复尝试
        from . import cache
        acct_id = getattr(self.me, "id", 0)
        try:
            if await cache.get(f"rp:claimdone:{acct_id}:{chat_id}:{msg_id}"):
                self._done.add(key)
                return None
        except Exception:
            pass

        # 九社德州（@JSDZgameBot，bot_id=9052688263）专属极速链路。
        # 这些是 38 份 ~5s 抢光的秒杀包，通用 direct 链路在 callback 超时后会
        # 走 while 重试（12s×N）+ 1s 静默到账回查（实测共 24s），期间红包早被
        # 抢光，纯属无效等待还占账号。这里在通用 direct 之前截流：单次点击、
        # 3.5s 短超时、专用判定、绝不重试/静默确认/私聊探测。
        # 保持 kind=direct → 复用 Redis 去重、成员判断、过滤、报告、模块开关。
        if (rp.kind == "direct" and rp.direct_data
                and getattr(rp, "wallet", "") == "jsdz"):
            self._inflight.add(key)
            try:
                return await self._run_jsdz_direct(rp, key, chat_id, msg_id,
                                                   chat_title, preloaded_msg)
            finally:
                self._inflight.discard(key)

        # 天子娱乐 0597 TZ Mini App：蓝色文字超链 → RequestWebView(完整链接)
        # → 页面悬浮红包 .floatingEffect → 点「开」。专属页面驱动快路径。
        # 只给管理员账户开放：子账户/其它号直接跳过，不启动页面、不占浏览器。
        if rp.kind == "tz" and rp.webview_url:
            if not self.run.modules.get("tz", True):
                return None
            if not admin_scope.account_allowed(self.run, "tz"):
                return None
            self._inflight.add(key)
            try:
                return await self._run_tz_direct(rp, key, chat_id, chat_title)
            finally:
                self._inflight.discard(key)

        # UCG 幸运箱：群消息「领取红包」卡片按钮 → RequestMainWebView(start_param)
        # → 主小程序点中央幸运箱 → /api/bot/grabRedPacket。页面驱动快路径。
        if rp.kind == "ucg" and rp.start_param:
            if not self.run.modules.get("ucg", True):
                return None
            if not admin_scope.account_allowed(self.run, "ucg"):
                return None
            self._inflight.add(key)
            try:
                return await self._run_ucg_direct(rp, key, chat_id, chat_title)
            finally:
                self._inflight.discard(key)

        # 7C(PC7C) 红包：RequestMainWebView → 页面驱动领取（仅 4 个指定会员号）
        if rp.kind == "kk7" and rp.start_param:
            if not self.run.modules.get("kk7", True):
                return None
            if not kk7_policy.account_allowed(self.run):
                return None
            self._inflight.add(key)
            try:
                return await self._run_kk7_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # 超链验证红包：文字超链 → bot 私聊数字验证码按钮题。
        # 白名单（控制台填的 bot 数字 ID）在领取器里硬校验，未命中绝不发 /start。
        if rp.kind == "link_verify" and rp.start_param and rp.webapp_bot:
            self._inflight.add(key)
            try:
                return await self._run_link_verify_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # SnapEX「抢红包」：/start hb_xxx → bot 私聊「抢到了…$X」，
        # 到账文案含「还差」会被通用 dm_captcha 误判成 BLOCKED，故走专用领取器
        if (rp.kind == "dm_captcha" and getattr(rp, "wallet", "") == "snapex"
                and rp.start_param and rp.webapp_bot):
            self._inflight.add(key)
            try:
                return await self._run_snapex_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # dm_captcha 快路径：不需要群消息对象，直接走 /start → 私聊解题
        if rp.kind == "dm_captcha" and rp.start_param and rp.webapp_bot:
            self._inflight.add(key)
            try:
                return await self._run_dm_captcha_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # webapp 快路径：不需要定位消息，直接走 /start 或 WebView 直连（万能领取）
        if rp.kind == "webapp" and rp.webapp_bot and (rp.start_param or rp.webview_url):
            self._inflight.add(key)
            try:
                return await self._run_webapp_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # vbipay 快路径：/start rpl_XXX → WebView 网页点「领取」，无需群消息对象
        if rp.kind == "vbipay" and rp.start_param:
            if not self.run.modules.get("vbipay", False):
                return None
            if self.run.vbipay_accounts and self.run.account_id not in self.run.vbipay_accounts:
                return None
            self._inflight.add(key)
            try:
                return await self._run_vbipay_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # ppay 快路径：/start → 私聊口令 / 小程序人机验证（不需要群消息对象）
        if rp.kind == "ppay" and rp.start_param and rp.webapp_bot:
            self._inflight.add(key)
            try:
                return await self._run_ppay_direct(rp, key, chat_title)
            finally:
                self._inflight.discard(key)

        # fulilai 快路径：不需要消息对象，纯 HTTP
        if rp.kind == "fulilai" and rp.fulilai_hash:
            if not self._fulilai:
                return None
            self._inflight.add(key)
            try:
                tm = {"detect": time.time(), "msg_date": time.time()}
                self._attempts[key] = self._attempts.get(key, 0) + 1
                self.stats["detected"] += 1
                try:
                    r = await self._fulilai.claim(None, rp.fulilai_hash, tm, startapp=rp.fulilai_startapp)
                except Exception as e:
                    # httpx 超时 / RPC 错误若直接抛出，会被 runner 的 gather 静默吞掉：
                    # 无日志、无通知、无记录。这里兜成失败结果，保证链路有反馈。
                    log.warning(f"福利来领取异常 [{chat_title}]: {e}")
                    tm["feedback"] = f"领取异常: {e}"
                    r = ClaimResult(False, retryable=False)
                tm["done"] = time.time()
                if r.ok:
                    self._done.add(key)
                    self.stats["success"] += 1
                elif not r.retryable:
                    self._done.add(key)
                else:
                    self.stats["failed"] += 1
                r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
                self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=chat_id, msg_id=msg_id))
                return r
            finally:
                self._inflight.discard(key)

        # direct / captcha 快路径：非检测账号（无本地 msg）仅凭 callback data 点击
        if rp.kind in ("direct", "captcha") and preloaded_msg is None:
            self._inflight.add(key)
            try:
                return await self._run_callback_fast(rp, key, chat_id, msg_id, chat_title)
            finally:
                self._inflight.discard(key)

        # 检测账号：用本地 msg 走完整流程（含验证码 emoji 重识别）
        msg = preloaded_msg
        if msg is None:
            try:
                msg = await self.client.get_messages(chat_id, ids=msg_id)
            except Exception as e:
                log.debug(f"定位消息失败 [{chat_title}]: {e}")
                return None
        if not msg:
            return None

        if self._is_chat_blocked(chat_id):
            return None

        self._inflight.add(key)
        try:
            return await self._run(msg, msg, rp, key, chat_title)
        finally:
            self._inflight.discard(key)

    async def _run_webapp_direct(self, rp, key, chat_title):
        """webapp 快路径：直接用 start_param 发给 bot，或 WebView 直连 URL（万能领取）。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        mode = "WebView直连" if rp.webview_url else "start"
        log.info(f"🧧 检测到红包({_KIND_LABEL['webapp']}·{mode}) [{chat_title}]")

        if not self._webapp:
            log.debug("webapp 模块未就绪，跳过")
            return None

        if not await self._ensure_browser():
            tm["feedback"] = "浏览器不可用"
            r = ClaimResult(False, retryable=False)
        else:
            r = await self._webapp.claim(None, rp.start_param, tm, bot_username=rp.webapp_bot,
                                         direct_url=rp.webview_url)
        tm["done"] = time.time()

        await self._emit_webapp_log(chat_title, rp, r, tm)

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1

        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=key[0], msg_id=key[1]))
        return r

    async def _emit_webapp_log(self, chat_title, rp, r, tm):
        """把一次 webapp 领取的关键节点（点击网页/执行操作/结果/金额）发给控制台日志模块。"""
        if not self.on_webapp_log:
            return
        t_start = tm.get("start_sent")
        t_wv = tm.get("webview")
        t_submit = tm.get("submit")
        t_end = tm.get("amount") or tm.get("done")

        def _ms(a, b):
            return int((a - b) * 1000) if a is not None and b is not None else None

        import json
        record = {
            "account_name": self.me.first_name if self.me else None,
            "chat": chat_title,
            "bot": f"@{rp.webapp_bot}" if rp.webapp_bot else "",
            "step": tm.get("step") or "start",
            "ok": bool(r.ok),
            "fail_reason": tm.get("fail_reason"),
            "amount": r.amount,
            "winner": r.winner,
            "output": tm.get("output"),
            "ms_webview": _ms(t_wv, t_start),
            "ms_submit": _ms(t_submit, t_wv),
            "ms_result": _ms(t_end, t_submit),
            "total_ms": _ms(t_end, t_start),
            "detail": json.dumps(tm.get("lines") or [
                {"tag": item["stage"], "output": f'{item["elapsed_ms"]}ms'}
                for item in tm.get("trace", [])], ensure_ascii=False),
        }
        try:
            await self.on_webapp_log(record)
        except Exception as e:
            log.debug(f"webapp 日志持久化失败: {e}")

    async def _run_ppay_direct(self, rp, key, chat_title):
        """ppay 快路径：/start → 口令作答 / 小程序人机验证 → 等到账回执。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包({_KIND_LABEL.get('ppay', 'PPay')}) [{chat_title}]")

        claimer = getattr(self, "_ppay", None)
        if claimer is None:
            claimer = PPayClaimer(self.client, getattr(self, "_browser", None),
                                  chrome_path=self.run.chrome_path)
            self._ppay = claimer
        try:
            r = await claimer.claim(
                rp.start_param, tm, bot_username=rp.webapp_bot,
                passphrase=getattr(rp, "passphrase", None),
                group_text=getattr(rp, "group_text", None))
        except Exception as e:
            # 任何异常都兜成失败结果，避免 runner 的 gather 静默吞掉
            log.warning(f"PPay 领取异常 [{chat_title}]: {type(e).__name__}: {e}")
            tm["feedback"] = f"领取异常: {e}"
            r = ClaimResult(False, retryable=False)
        tm["done"] = time.time()

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1
        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_tz_direct(self, rp, key, chat_id, chat_title):
        """天子 TZ 快路径：RequestWebView(完整链接) → 悬浮红包 → 点「开」 → 判定。

        保持 kind=tz 走独立分发：复用 Redis 去重 / 过滤 / 报告 / 模块开关。
        需加群时 TZClaimer 会自动加群并置 retryable=True，由这一层重开一次。
        """
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包({_KIND_LABEL.get('tz', '天子红包')}) [{chat_title}]")

        if self._tz is None:
            _tz_cfg = (getattr(self.run, "module_configs", None) or {}).get("tz", {}) or {}
            if not isinstance(_tz_cfg, dict):
                _tz_cfg = {}
            try:
                timeout = float(_tz_cfg.get("timeout", 30))
            except (TypeError, ValueError):
                timeout = 30.0
            self._tz = TZClaimer(self.client, timeout=timeout)

        r = None
        # 最多 2 轮：加群成功 / 平台暂时不可用 → 短暂等待后重开红包
        for _round in range(2):
            try:
                r = await self._tz.claim(rp.webview_url, tm,
                                         chat_id=chat_id, chat_title=chat_title)
            except Exception as e:
                log.warning(f"天子 TZ 领取异常 [{chat_title}]: {type(e).__name__}: {e}")
                tm["feedback"] = f"TZ 领取异常: {type(e).__name__}"
                r = ClaimResult(False, retryable=False, error_reason="claim_error")
            if not (r.retryable and r.error_reason in ("need_join_group", "busy")):
                break
            if _round == 0:
                log.info(f"🔁 天子 TZ 重开红包（{r.error_reason}）[{chat_title}]")
                await asyncio.sleep(1.0)
        tm["done"] = time.time()

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1
        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm,
                                     chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_ucg_direct(self, rp, key, chat_id, chat_title):
        """UCG 幸运箱快路径：MainWebView 签名 → 点中央幸运箱 → 判定到账。

        保持 kind=ucg 走独立分发：复用 Redis 去重 / 过滤 / 报告 / 模块开关。
        平台「稍后重试」类失败 retryable=True，由这一层重开一次。
        """
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包({_KIND_LABEL.get('ucg', 'UCG幸运箱')}) [{chat_title}]")

        if self._ucg is None:
            _ucg_cfg = (getattr(self.run, "module_configs", None) or {}).get("ucg", {}) or {}
            if not isinstance(_ucg_cfg, dict):
                _ucg_cfg = {}
            try:
                timeout = float(_ucg_cfg.get("timeout", 25))
            except (TypeError, ValueError):
                timeout = 25.0
            self._ucg = UCGClaimer(self.client, timeout=timeout)

        r = None
        for _round in range(2):
            try:
                r = await self._ucg.claim(rp.start_param, tm,
                                          chat_id=chat_id, chat_title=chat_title)
            except Exception as e:
                log.warning(f"UCG 领取异常 [{chat_title}]: {type(e).__name__}: {e}")
                tm["feedback"] = f"UCG 领取异常: {type(e).__name__}"
                r = ClaimResult(False, retryable=False, error_reason="claim_error")
            if not (r.retryable and r.error_reason in ("busy", "claim_error",
                                                       "ucg_no_result")):
                break
            if _round == 0:
                log.info(f"🔁 UCG 重开红包（{r.error_reason}）[{chat_title}]")
                await asyncio.sleep(0.6)
        tm["done"] = time.time()

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1
        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm,
                                     chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_kk7_direct(self, rp, key, chat_title):
        """7C 快路径：RequestMainWebView → 页面驱动 → 点 🧧 领取按钮 → 金额。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包(7C红包) [{chat_title}]")
        claimer = self._kk7
        if claimer is None:
            claimer = KK7Claimer(self.client, self.run)
            self._kk7 = claimer
        try:
            r = await claimer.claim(rp.start_param, tm)
        except Exception as e:
            log.warning(f"7C 领取异常 [{chat_title}]: {e}")
            tm["feedback"] = f"领取异常: {e}"
            r = ClaimResult(False, retryable=False, error_reason="claim_error")
        tm["done"] = time.time()
        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1
        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm,
                                     chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_snapex_direct(self, rp, key, chat_title):
        """SnapEX 快路径：/start hb_xxx → 私聊回执「🧧 抢到了…$X」。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包(SnapEX红包) [{chat_title}]")
        claimer = getattr(self, "_snapex", None)
        if claimer is None:
            claimer = SnapexClaimer(self.client)
            self._snapex = claimer
        try:
            r = await claimer.claim(rp.webapp_bot, rp.start_param, tm)
        except Exception as e:
            # 异常不能静默吞掉（runner 的 gather 会吞），兜成有反馈的失败结果
            log.warning(f"SnapEX 领取异常 [{chat_title}]: {e}")
            tm["feedback"] = f"领取异常: {e}"
            r = ClaimResult(False, retryable=False, error_reason="claim_error")
        tm["done"] = time.time()
        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1
        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_jsdz_direct(self, rp, key, chat_id, msg_id, chat_title,
                               preloaded_msg=None):
        """九社德州专属极速快路径：单次点击、短超时、专用判定、绝不重试。

        检测账号带 preloaded_msg 时把 event 的 input_chat 回填 peer 缓存，
        免一次 get_input_entity 往返；其他账号走 claim_fast 的缓存 peer。
        无论成功失败结果一律终态（不进入通用 while 重试循环）。
        """
        if self._jsdz is None:
            self._jsdz = JsdzClaimer(self.client)
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"⚡ 九社德州·极速 [{chat_title}] 单次点击（不重试）")

        # 检测账号有本地 msg：Telethon Message 自带 input_chat（InputPeer），
        # 直接回填缓存可省掉一次 get_input_entity 往返。其余账号靠实例缓存。
        if preloaded_msg is not None:
            peer = getattr(preloaded_msg, "input_chat", None)
            if peer is None:
                try:
                    peer = await asyncio.wait_for(
                        self.client.get_input_entity(chat_id), 5)
                except Exception:
                    peer = None
            if peer is not None:
                self._jsdz.prime_peer(chat_id, peer)
        r = await self._jsdz.claim_fast(chat_id, msg_id, rp.direct_data, tm)

        tm["done"] = time.time()
        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        else:
            # 秒杀包：结果一律终态（JsdzClaimer 已保证 retryable=False），
            # 绝不重试、不进静默到账回查、不进私聊验证探测。
            self._done.add(key)
            self.stats["failed"] += 1

        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm,
                                     chat_id=chat_id, msg_id=msg_id))
        return r

    async def _run_link_verify_direct(self, rp, key, chat_title):
        """超链验证快路径：/start → 私聊数字验证码按钮题 → 点答案 → 等到账。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包({_KIND_LABEL.get('link_verify')}) [{chat_title}] @{rp.webapp_bot}")

        r = await self._link_verify.claim(rp.webapp_bot, rp.start_param, tm)
        tm["done"] = time.time()

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1

        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_dm_captcha_direct(self, rp, key, chat_title):
        """dm_captcha 快路径：/start → 私聊验证码 → 解题 → 领取。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1

        r = await self._dm_captcha.claim(rp.webapp_bot, rp.start_param, tm)
        tm["done"] = time.time()

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1

        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_vbipay_direct(self, rp, key, chat_title):
        """vbipay 快路径：/start rpl_XXX → WebView 网页点「领取」。"""
        tm = {"detect": time.time(), "msg_date": time.time()}
        self._attempts[key] = self._attempts.get(key, 0) + 1
        self.stats["detected"] += 1
        log.info(f"🧧 检测到红包({_KIND_LABEL.get('vbipay')}) [{chat_title}]")

        for _retry in range(2):
            try:
                if not await self._ensure_browser():
                    tm["feedback"] = "浏览器不可用"
                    r = ClaimResult(False, retryable=False)
                else:
                    r = await self._vbipay.claim(rp.start_param, tm,
                                                 bot_username=rp.webapp_bot or "VbiPayBot")
                break
            except Exception as e:
                msg = str(e)
                if _retry == 0 and ("has been closed" in msg
                                    or "Target page, context or browser" in msg):
                    log.warning(
                        f"VBiPay 浏览器已关闭，重建后重试 [{chat_title}]: {e}")
                    self._browser = None  # 强制 _ensure_browser 重建
                    await asyncio.sleep(0.3)
                    continue
                log.warning(f"VBiPay 领取异常 [{chat_title}]: {e}")
                tm["feedback"] = f"领取异常: {e}"
                r = ClaimResult(False, retryable=False)
                break
        tm["done"] = time.time()

        if r.ok:
            self._done.add(key)
            self.stats["success"] += 1
        elif not r.retryable:
            self._done.add(key)
        else:
            self.stats["failed"] += 1

        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        try:
            await asyncio.wait_for(self._emit_webapp_log(chat_title, rp, r, tm), 5)
        except Exception:
            log.warning("VBiPay 阶段日志写入失败")
        self._bg(self._report_simple(chat_title, rp, r, tm, chat_id=key[0], msg_id=key[1]))
        return r

    async def _run_callback_fast(self, rp, key, chat_id, msg_id, chat_title):
        """direct / captcha 跨账号快路径：仅凭 callback data 点击，不 re-fetch 群消息。

        非检测账号无 _last_emoji_mapping，无法重识别 emoji，故 wrong_captcha 不空转重试。"""
        if self._is_chat_blocked(chat_id):
            return None
        tm0 = {"detect": time.time(), "msg_date": time.time()}
        result = last = None
        while self._attempts.get(key, 0) < self.run.max_attempts:
            self._attempts[key] = self._attempts.get(key, 0) + 1
            n = self._attempts[key]
            if n == 1:
                self.stats["detected"] += 1
                log.info(f"🧧 检测到红包({_KIND_LABEL.get(rp.kind, rp.kind)}) [{chat_title}]")
            else:
                log.info(f"🔁 重试第 {n} 次 [{chat_title}]")

            tm = dict(tm0)
            if rp.kind == "direct":
                r = await self._direct.claim_fast(chat_id, msg_id, rp.direct_data, tm)
                # 携程等钱包：callback 领取后 bot 私聊出算式题 → 转私聊解题
                if not r.ok and self._needs_dm_verification(r, tm):
                    bot_id = None
                    try:
                        m = await self.client.get_messages(chat_id, ids=msg_id)
                        if m:
                            bot_id = self._dm_bot_target(tm, m)
                    except Exception:
                        pass
                    if bot_id:
                        log.info(f"🔐 callback 回执提示私聊验证，转私聊解题 [{chat_title}]")
                        dm_r = await self._dm_captcha.claim_after_callback(bot_id, tm)
                        if dm_r.ok:
                            r = dm_r
            else:  # captcha
                r = await self._captcha.claim_fast(chat_id, msg_id, rp.captcha_expr, rp.captcha_buttons, tm,
                                                   emoji_answer=rp.emoji_answer)
            tm["done"] = time.time()

            if r.ok:
                self._done.add(key)
                self.stats["success"] += 1
                result = (r, tm)
                break
            # red 解不出 captcha → 试 AI 路径（只在第一次失败时试一次）
            # 算式映射异常 / 固定验证码不匹配都已判定弃领，
            # 绝不能再让 AI 盲选按钮点下去
            if (rp.kind == "captcha" and not r.retryable and n == 1
                    and r.error_reason not in ("emoji_map_missing",
                                               "plain_captcha_mismatch")):
                ai_ok = await self._try_ai_fallback(chat_id, msg_id, rp, key, chat_title)
                if ai_ok:
                    result = (ClaimResult(True, amount=None), tm)
                    break
            last = (r, tm)
            # 答错 emoji 验证码：本账号无法重识别，交给检测账号处理，不空转
            if tm.get("wrong_captcha"):
                break
            if not r.retryable:
                self._done.add(key)
                if r.amount is None and any(kw in (tm.get("feedback") or "") for kw in BLOCKED_KW):
                    self._block_chat(chat_id)
                break
            await asyncio.sleep(_RETRY_DELAY)

        if result is None:
            self.stats["failed"] += 1
            result = last
        if result:
            r, tm = result
            r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
            # 空回执未到账 → 可能是携程类钱包：callback 空回执，bot 私聊发题
            if (not r.ok and r.error_reason == "no_feedback"
                    and rp.kind == "direct"):
                bot_id = None
                try:
                    m = await self.client.get_messages(chat_id, ids=msg_id)
                    if m:
                        bot_id = self._dm_bot_target(tm, m)
                except Exception:
                    pass
                if bot_id:
                    log.info(f"🔐 空回执，尝试私聊解题 [{chat_title}]")
                    dm_r = await self._dm_captcha.claim_after_callback(bot_id, tm)
                    if dm_r.ok:
                        r = dm_r
                        self._done.add(key)
                        self.stats["success"] += 1
            await self._report_simple(chat_title, rp, r, tm, chat_id=chat_id, msg_id=msg_id)
            return r
        return None

    async def _run(self, event, msg, rp, key, chat_title):
        # 编辑消息（如解锁后变可领）用 edit_date 算响应，否则用 msg.date
        base_ts = (msg.edit_date.timestamp() if msg.edit_date else msg.date.timestamp())
        tm0 = {"detect": time.time(), "msg_date": base_ts}
        # 点击前的红包正文（空回执时用它比对剩余份数，确认是否静默到账）
        before_text = getattr(msg, "raw_text", None) or ""

        result = last = None
        while self._attempts.get(key, 0) < self.run.max_attempts:
            self._attempts[key] = self._attempts.get(key, 0) + 1
            n = self._attempts[key]
            if n == 1:
                self.stats["detected"] += 1
                log.info(f"🧧 检测到红包({_KIND_LABEL.get(rp.kind, rp.kind)}) [{chat_title}]")
            else:
                log.info(f"🔁 重试第 {n} 次 [{chat_title}]")

            tm = dict(tm0)
            if rp.kind == "direct":
                r = await self._direct.claim(event, msg, rp.direct_data, tm)
                # 携程等钱包：callback 领取后 bot 私聊出算式题（6x6=?）→ 转私聊解题
                if not r.ok and self._needs_dm_verification(r, tm):
                    bot_id = self._dm_bot_target(tm, msg)
                    if bot_id:
                        log.info(f"🔐 callback 回执提示私聊验证，转私聊解题 [{chat_title}]")
                        dm_r = await self._dm_captcha.claim_after_callback(bot_id, tm)
                        if dm_r.ok:
                            r = dm_r
            elif rp.kind == "captcha":
                r = await self._captcha.claim(event, msg, rp.captcha_expr, rp.captcha_buttons, tm,
                                              emoji_answer=rp.emoji_answer)
            elif rp.kind == "kpay":
                r = await self._kpay.claim(msg.chat_id, msg.id, msg, tm)
            elif rp.kind == "dm_captcha":
                r = await self._dm_captcha.claim(rp.webapp_bot, rp.start_param, tm)
            elif rp.kind == "link_verify":
                # 兜底：正常由 claim_remote 快路径接管，这里防止异常路径误走 webapp
                r = await self._link_verify.claim(rp.webapp_bot, rp.start_param, tm)
            elif rp.kind == "tz":
                # 兜底：正常由 claim_remote 的 _run_tz_direct 接管
                # 本地检测账号同样过管理员账户门槛（分发层之外的二次保险）
                if (not self.run.modules.get("tz", True)
                        or not admin_scope.account_allowed(self.run, "tz")):
                    break
                if self._tz is None:
                    self._tz = TZClaimer(self.client)
                r = await self._tz.claim(rp.webview_url, tm,
                                         chat_id=msg.chat_id if msg else None,
                                         chat_title=chat_title)
            elif rp.kind == "ucg":
                # 本地检测账号也要过模块开关 + 管理员账户门槛（二次保险）
                if (not self.run.modules.get("ucg", True)
                        or not admin_scope.account_allowed(self.run, "ucg")):
                    break
                if self._ucg is None:
                    self._ucg = UCGClaimer(self.client)
                r = await self._ucg.claim(rp.start_param, tm,
                                          chat_title=chat_title)
            elif rp.kind == "kk7":
                # 本地检测账号也要过白名单（分发层已过滤，这里二次保险）
                if (not self.run.modules.get("kk7", True)
                        or not kk7_policy.account_allowed(self.run)):
                    break
                if self._kk7 is None:
                    self._kk7 = KK7Claimer(self.client, self.run)
                r = await self._kk7.claim(rp.start_param, tm)
            elif rp.kind == "fulilai":
                if not self._fulilai:
                    log.debug("福利来模块未启用（缺少 capmonster key）")
                    break
                r = await self._fulilai.claim(msg, rp.fulilai_hash, tm, startapp=rp.fulilai_startapp)
            else:
                if not self._webapp:
                    log.debug("webapp 模块未开启，跳过")
                    break
                if not await self._ensure_browser():
                    tm["feedback"] = "浏览器不可用"
                    r = ClaimResult(False, retryable=False)
                else:
                    r = await self._webapp.claim(msg, rp.start_param, tm, bot_username=rp.webapp_bot)
            tm["done"] = time.time()

            if r.ok:
                self._done.add(key)
                self.stats["success"] += 1
                await self._apply_emoji_corrections(tm)
                result = (r, tm)
                break
            last = (r, tm)
            # 验证码答错 → emoji 识别错误，清掉旧映射，重新 AI 识别后重试
            if tm.get("wrong_captcha"):
                new_expr = await self._reidentify_emoji(msg, rp.captcha_buttons)
                if new_expr:
                    rp.captcha_expr = new_expr
                continue
            if not r.retryable:
                self._done.add(key)
                if r.amount is None and any(kw in (tm.get("feedback") or "") for kw in BLOCKED_KW):
                    self._block_chat(msg.chat_id)
                break
            await asyncio.sleep(_RETRY_DELAY)

        if result is None:
            self.stats["failed"] += 1
            result = last
        if not result:
            return None
        r, tm = result
        r.error_reason = r.error_reason or derive_error_reason(tm.get("feedback"))
        if not r.ok and r.error_reason == "no_feedback":
            ok, amount = await self._confirm_silent_direct(
                msg.chat_id, msg.id, before_text)
            if ok:
                r.ok, r.amount, r.error_reason = True, amount, None
                r.retryable = False
                tm["feedback"] = "机器人无文字回执，已按红包剩余减少确认为到账"
                self._done.add(key)
                self.stats["success"] += 1
            elif rp.kind == "direct":
                # 静默到账未命中 → 可能是携程类钱包：callback 空回执，bot 私聊发题
                bot_id = self._dm_bot_target(tm, msg)
                if bot_id:
                    log.info(f"🔐 空回执且未静默到账，尝试私聊解题 [{chat_title}]")
                    dm_r = await self._dm_captcha.claim_after_callback(bot_id, tm)
                    if dm_r.ok:
                        r = dm_r
                        self._done.add(key)
                        self.stats["success"] += 1
        self._bg(self._report(msg, chat_title, rp, r, tm))
        return r

    # callback 领取后提示需私聊验证的关键词（携程等钱包：点领取→私聊出算式题）
    _DM_VERIFY_KW = ("私聊", "请前往", "去验证", "真人验证", "完成验证",
                     "机器人验证", "验证后领取", "验证后")

    @staticmethod
    def _needs_dm_verification(r, tm: dict) -> bool:
        """callback 领取失败且回执明确提示需私聊验证 → 转私聊解题。

        仅回执含「私聊/请前往/验证」等关键词时触发；
        空回执（no_feedback）先走静默到账检测，失败后再由调用方决定是否私聊解题。"""
        if getattr(r, "ok", False):
            return False
        feedback = (tm.get("feedback") or "")
        return any(k in feedback for k in OKPayGrabber._DM_VERIFY_KW)

    @staticmethod
    def _dm_bot_target(tm, msg):
        """私聊验证 bot：优先回调回执里 @提到的账号，其次红包 via_bot / 发送者。"""
        fb = tm.get("feedback") or ""
        m = re.search(r"@([A-Za-z][A-Za-z0-9_]{3,})", fb)
        if m:
            return m.group(1)
        return OKPayGrabber._bot_from_msg(msg)

    @staticmethod
    def _bot_from_msg(msg) -> int | None:
        """从红包消息提取 bot 的 user_id（via_bot_id 优先，from_id 兜底）。"""
        via = getattr(msg, "via_bot_id", None)
        if via:
            return via
        from_id = getattr(msg, "from_id", None)
        uid = getattr(from_id, "user_id", None)
        if uid:
            return uid
        return None

    async def _confirm_silent_direct(self, chat_id, msg_id, before_text):
        """空回执确认：1s 后回查红包消息，剩余份数减少 → 判定本次已到账。

        只认「剩余 x/N 减少」这种无歧义信号；正文被改成中奖名单（按昵称脱敏）
        时无法归属到具体账号，保持「无回执（未确认）」，避免把别人的中奖算到自己头上。"""
        await asyncio.sleep(1.0)
        try:
            m = await self.client.get_messages(chat_id, ids=msg_id)
        except Exception:
            return False, None
        raw = getattr(m, "raw_text", None) or ""
        b = re.search(r"剩余[:：]?\s*(\d+)\s*/\s*(\d+)", before_text or "")
        a = re.search(r"剩余[:：]?\s*(\d+)\s*/\s*(\d+)", raw)
        if b and a:
            try:
                if int(a.group(1)) < int(b.group(1)):
                    return True, None
            except ValueError:
                pass
        return False, None

    def _extract_bot(self, msg) -> str:
        """从消息中提取红包来源 bot（via_bot 或发送者）。"""
        via = getattr(msg, "via_bot", None)
        if via:
            return f"@{via.username}" if via.username else via.first_name or str(via.id)
        sender = getattr(msg, "sender", None)
        if sender and getattr(sender, "bot", False):
            return f"@{sender.username}" if getattr(sender, "username", None) else getattr(sender, "first_name", "") or str(sender.id)
        return ""

    async def _reidentify_emoji(self, msg, buttons=None) -> str | None:
        """验证码答错后，只重新识别本题涉及的 emoji（不动整个包），返回新表达式。"""
        emoji_map = getattr(self, "_last_emoji_mapping", None)
        if not emoji_map:
            return None
        want_digit = None
        if buttons:
            from .claimers.captcha import _buttons_are_digit
            want_digit = _buttons_are_digit([l for l, _ in buttons])
        from .emoji_decoder import reidentify_docs
        captcha_vc = self.run.module_configs.get("captcha") or {}
        try:
            new_map = await reidentify_docs(self.client, list(emoji_map.keys()), want_digit,
                                            vision_config=captcha_vc if captcha_vc.get("vision_api_key") else None)
            if new_map:
                log.info(f"🔄 重新识别 {len(new_map)} 个 emoji")
        except Exception as e:
            log.debug(f"重新识别失败: {e}")
            return None
        # 用新映射重新解码表达式（decode 会命中刚更新的缓存）
        return await self._decode_emoji_expr(msg, buttons)

    async def _apply_emoji_corrections(self, tm: dict):
        """纠错成功后，按 doc_id → hash 精准修正（不按字符匹配，避免误改其他 emoji）。"""
        corrections = tm.get("corrections")  # {"原字符": "正确字符"}
        emoji_map = getattr(self, "_last_emoji_mapping", None)  # {doc_id: char}
        if not corrections or not emoji_map:
            return
        from .emoji_decoder import update_mapping
        # 从表达式结构推断哪些 doc_id 需要修正
        # corrections 是按字符级的，需要精准匹配到具体 doc
        for doc_id, orig_char in emoji_map.items():
            if orig_char in corrections:
                correct = corrections[orig_char]
                try:
                    await update_mapping(doc_id, correct)
                except Exception as e:
                    log.debug(f"emoji 映射回写失败: {e}")
                # 从 corrections 中移除已修正的（避免同字符多 doc 全改）
                del corrections[orig_char]
                if not corrections:
                    break

    @staticmethod
    def _build_msg_link(chat_id: int | None, msg_id: int | None) -> str:
        """构造 Telegram 消息直达链接 https://t.me/c/{chat_id}/{msg_id}。

        超级群/频道的 chat_id 形如 -1001234567890，链接需去掉 -100 前缀。
        仅对超级群/频道有效（红包几乎都在群里）；私聊返回空串。
        """
        if not chat_id or not msg_id:
            return ""
        cid_str = str(chat_id)
        if cid_str.startswith("-100"):
            cid_str = cid_str[4:]
        elif chat_id < 0:
            # 基础群（非超级群）：Telegram 不支持 t.me/c/ 直达，留空
            return ""
        else:
            # 私聊：无直达消息链接
            return ""
        return f"https://t.me/c/{cid_str}/{msg_id}"

    @staticmethod
    def _msg_link(msg) -> str:
        """从消息对象构造直达链接（兼容旧调用）。"""
        return OKPayGrabber._build_msg_link(getattr(msg, "chat_id", None), getattr(msg, "id", None))

    @staticmethod
    def _is_unconfirmed(r, tm: dict) -> bool:
        """领取成功但金额未确认（AI 已提交 / webapp 已提交验证）→ 不推送个人通知。

        判定：ok=True 且无金额，且满足以下任一：
          - 反馈/输出含「未确认/已提交/等待/未解析」等未确认措辞
          - 模式为 ai 或 webapp（这两类无金额必然是已提交未确认）
        direct 模式关键词命中但金额解析失败的，仍按成功推送（有真实回执文本）。
        """
        if not getattr(r, "ok", False):
            return False
        if getattr(r, "amount", None):
            return False  # 有金额 = 已确认到账
        feedback = (tm.get("feedback") or "") + " " + (tm.get("output") or "")
        if any(k in feedback for k in ("未确认", "已提交", "等待", "未解析")):
            return True
        if tm.get("mode") in ("ai", "webapp"):
            return True
        return False

    def _notify_text(self, report: str) -> str:
        """通知正文顶部标注来源账号（统一通知到首要账号后，用于区分是哪个号领的）。"""
        me = getattr(self, "me", None)
        if not me:
            return report
        name = " ".join(x for x in (getattr(me, "first_name", None),
                                    getattr(me, "last_name", None)) if x) or "未知账号"
        return f"👤 账号：{name}（ID {me.id}）\n{report}"

    async def _report_simple(self, chat_title, rp, r, tm, chat_id=None, msg_id=None):
        """无消息对象的报告（webapp/dm_captcha 快路径用）。"""
        report = build_report(rp, r.ok, r.amount, r.winner, tm, chat_title)
        log.info(report.replace("\n", " ｜ "))
        account_name = self.me.first_name if self.me else ""

        link = self._build_msg_link(chat_id, msg_id)

        record = {
            "ts": time.time(), "chat": chat_title,
            "target_bot": f"@{rp.webapp_bot}" if rp.webapp_bot else "",
            "account_name": account_name, "kind": rp.kind,
            "wallet": getattr(rp, "wallet", None),
            "conditions": ",".join(getattr(rp, "conditions", []) or []) or None,
            "ok": r.ok, "amount": r.amount, "winner": r.winner,
            "total_s": round(tm.get("done", 0) - tm.get("detect", 0), 2),
            "report": report,
            "link": link,
        }
        self.history.appendleft(record)
        if self.on_record:
            try:
                await self.on_record(record)
            except Exception:
                pass
        # 终态标记（跨重启持久化）：成功或明确不可再领的红包不再重复处理
        if (r.ok or not r.retryable) and chat_id and msg_id:
            from . import cache
            acct_id = getattr(self.me, "id", 0)
            await cache.set(f"rp:claimdone:{acct_id}:{chat_id}:{msg_id}", "1", ex=172800)

        # 通知追加：来源账号 + 群组ID + 领取金额 + 消息/红包直达链接
        push_report = self._notify_text(report)
        if chat_id:
            push_report += f"\n群组ID: {chat_id}"
        if r.amount:
            push_report += f"\n领取金额: {r.amount}"
        if link:
            push_report += f"\n消息链接: {link}"
        packet_link = claim_link(None, rp)
        if packet_link:
            push_report += f"\n红包链接: {packet_link}"
        push_buttons = []
        if link and link.startswith("http"):
            push_buttons.append({"text": "🔗 打开消息", "url": link})
        if packet_link:
            push_buttons.append({"text": "🧧 领取红包", "url": packet_link})

        # 仅推送已确认到账（有金额）的成功；AI/webapp 已提交但金额未确认的不推送
        if r.ok:
            if self._is_unconfirmed(r, tm):
                log.debug("跳过通知：已提交但金额未确认")
            else:
                from . import cache
                acct_id = getattr(self.me, "id", 0)
                if chat_id and msg_id and not await cache.setnx(
                    f"notify:claimed:{acct_id}:{chat_id}:{msg_id}", "1", ex=3600
                ):
                    log.debug("跳过通知：该红包已推送过")
                elif not await self.notifier.send(push_report, user_id=self.run.notify_primary_id,
                                                  buttons=push_buttons or None):
                    log.debug("通知未发出")
        else:
            log.debug("跳过通知：领取失败")

    async def _report(self, msg, chat_title, rp, r, tm):
        report = build_report(rp, r.ok, r.amount, r.winner, tm, chat_title)
        log.info(report.replace("\n", " ｜ "))
        link = self._msg_link(msg)
        target_bot = self._extract_bot(msg)
        account_name = self.me.first_name if self.me else ""
        record = {
            "ts": time.time(),
            "chat": chat_title,
            "target_bot": target_bot,
            "account_name": account_name,
            "kind": rp.kind,
            "wallet": getattr(rp, "wallet", None),
            "conditions": ",".join(getattr(rp, "conditions", []) or []) or None,
            "ok": r.ok,
            "amount": r.amount,
            "winner": r.winner,
            "total_s": round(tm.get("done", 0) - tm.get("detect", 0), 2),
            "report": report,
            "link": link,
        }
        self.history.appendleft(record)
        if self.on_record:
            try:
                await self.on_record(record)
            except Exception as e:
                log.debug(f"记录持久化失败: {e}")
        # 终态标记（跨重启持久化）：成功或明确不可再领的红包不再重复处理
        if r.ok or not r.retryable:
            _cid0 = getattr(msg, "chat_id", None)
            _mid0 = getattr(msg, "id", None)
            if _cid0 and _mid0:
                from . import cache
                await cache.set(
                    f"rp:claimdone:{getattr(self.me, 'id', 0)}:{_cid0}:{_mid0}",
                    "1", ex=172800)

        # 通知追加：来源账号 + 群组ID + 领取金额 + 消息/红包直达链接
        push_report = self._notify_text(report)
        cid = getattr(msg, "chat_id", None)
        if cid:
            push_report += f"\n群组ID: {cid}"
        if r.amount:
            push_report += f"\n领取金额: {r.amount}"
        if link:
            push_report += f"\n消息链接: {link}"
        packet_link = claim_link(msg, rp, self.run.direct_keywords)
        if packet_link:
            push_report += f"\n红包链接: {packet_link}"
        push_buttons = []
        if link and link.startswith("http"):
            push_buttons.append({"text": "🔗 打开消息", "url": link})
        if packet_link:
            push_buttons.append({"text": "🧧 领取红包", "url": packet_link})

        # 仅推送已确认到账（有金额）的成功；AI/webapp 已提交但金额未确认的不推送
        if r.ok:
            if self._is_unconfirmed(r, tm):
                log.debug("跳过通知：已提交但金额未确认")
            else:
                from . import cache
                mid = getattr(msg, "id", None)
                acct_id = getattr(self.me, "id", 0)
                if cid and mid and not await cache.setnx(
                    f"notify:claimed:{acct_id}:{cid}:{mid}", "1", ex=3600
                ):
                    log.debug("跳过通知：该红包已推送过")
                elif not await self.notifier.send(push_report, user_id=self.run.notify_primary_id,
                                                  buttons=push_buttons or None):
                    log.debug("通知未发出")
        else:
            log.debug("跳过通知：领取失败")