"""账号运行管理：按账号启动/停止 grabber（每账号一个 asyncio 任务）。

直接信任 DB 中的 session 启动 grabber，运行中出异常再标记状态。
"""
import asyncio
import importlib
import logging
import pathlib
import sys
import time
from datetime import datetime

from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    UserDeactivatedBanError,
    UserDeactivatedError,
)
from telethon.utils import get_peer_id

from core import cache
from core.config import config
from core.detector import KIND_LABELS, classify
from core.grabber import OKPayGrabber
from core.notifier import broadcast_channel
from core.reporter import build_detect_report, build_summary_report

from .db import SessionLocal
from .models import Account, GrabRecord, WebappLog
from .settings_store import (build_runconfig, get_settings,
                             load_blocklist, parse_vision_providers)

log = logging.getLogger("backend.runner")

_KIND_LABEL = KIND_LABELS  # 唯一文案来源在 detector.KIND_LABELS
_ALL_OWNERS = object()  # hot_reload_settings 的默认作用域：不按归属过滤


class Runner:
    # 每账号启动间隔秒数：避免多个 Telethon 客户端同时 connect/get_dialogs 触发 FloodWait
    _START_GAP = 3.0

    def __init__(self):
        self._runs: dict[int, dict] = {}  # account_id -> {grabber, task}
        self._start_lock = asyncio.Lock()  # 启动节流器
        self._registry_lock = asyncio.Lock()  # 注册/去重启动：避免并发 start 同一账号
        self._last_start_ts = 0.0  # 上一个账号启动时间戳
        # 启动汇总：一批账号全部就绪后只推一条，失败账号单独推
        self._boot: dict | None = None
        self._boot_seq = 0

    _BOOT_TIMEOUT = 300.0

    def begin_boot(self, accounts) -> None:
        """批量启动前预登记，避免先就绪的账号提前触发汇总。"""
        for acc in accounts:
            if not self.is_running(acc.id):
                aid = acc.id
                name = getattr(acc, "name", None) or getattr(acc, "phone", None) or f"账号 {aid}"
                self._boot_add(aid, name)

    def _boot_add(self, aid: int, name: str) -> None:
        b = self._boot
        if b is None:
            b = {"pending": {}, "ready": {}, "failed": {}, "names": {},
                 "notifier": None, "target": None, "finalized": False}
            self._boot = b
            self._boot_seq += 1
            b["seq"] = self._boot_seq
            asyncio.create_task(self._boot_timeout(b["seq"]))
        b["names"][aid] = name
        b["failed"].pop(aid, None)
        if aid in b["ready"]:
            return
        b["pending"].setdefault(aid, name)

    def _boot_ready(self, aid: int, g) -> None:
        b = self._boot
        if not b or b["finalized"] or aid not in b["pending"]:
            return
        name = b["pending"].pop(aid)
        b["ready"][aid] = name
        n = getattr(g, "notifier", None)
        if b["notifier"] is None and n is not None and getattr(n, "enabled", False):
            b["notifier"] = n
            b["target"] = getattr(g.run, "notify_primary_id", None)
        asyncio.create_task(self._boot_maybe_finalize())

    def note_boot_failed(self, aid: int, reason: str) -> None:
        b = self._boot
        if not b or b["finalized"] or aid not in b["pending"]:
            return
        b["pending"].pop(aid, None)
        b["failed"][aid] = reason or "启动失败"
        asyncio.create_task(self._boot_maybe_finalize())

    async def _boot_timeout(self, seq: int) -> None:
        await asyncio.sleep(self._BOOT_TIMEOUT)
        b = self._boot
        if not b or b.get("seq") != seq or b["finalized"]:
            return
        await self._boot_maybe_finalize()

    async def _boot_maybe_finalize(self) -> None:
        b = self._boot
        if not b or b["finalized"] or b["pending"]:
            return
        await self._boot_finalize()

    async def _boot_finalize(self) -> None:
        b = self._boot
        if not b or b["finalized"]:
            return
        b["finalized"] = True
        # 超时仍未就绪的账号按启动失败上报
        for aid in list(b["pending"]):
            b["failed"][aid] = "启动超时"
        b["pending"].clear()
        ready_n = len(b["ready"])
        failed = b["failed"]
        text = ""
        if failed:
            text = f"⚠️ 账号启动失败（{len(failed)}/{ready_n + len(failed)}）"
            for aid, reason in failed.items():
                name = b["names"].get(aid) or f"账号 {aid}"
                text += f"\n• {name}：{reason}"
        elif ready_n:
            text = f"✅ 所有账号已启动（{ready_n} 个）"
        notifier = b["notifier"]
        target = b["target"]
        self._boot = None
        if text and notifier is not None and target:
            try:
                await notifier.send(text, user_id=target)
                log.info(text.replace("\n", " ｜ "))
            except Exception as e:
                log.debug(f"启动汇总通知失败: {e}")

    def is_running(self, account_id: int) -> bool:
        r = self._runs.get(account_id)
        return bool(r and not r["task"].done())

    def grabber(self, account_id: int) -> OKPayGrabber | None:
        """返回运行中的 grabber（未运行/已结束返回 None）。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            return r["grabber"]
        return None

    def groups_count(self, account_id: int) -> int:
        """该账号监听的群组/频道数（窗口数）。未运行返回 0。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            return getattr(r["grabber"], "groups_count", 0)
        return 0

    def stats(self, account_id: int) -> dict:
        """该账号本次运行累计战绩 {detected, success, failed}。未运行返回空。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            return dict(getattr(r["grabber"], "stats", None) or {})
        return {}

    def uptime(self, account_id: int) -> float | None:
        """该账号本次运行时长（秒）。未运行返回 None。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            return max(0.0, time.time() - r.get("started_at", time.time()))
        return None

    def is_connected(self, account_id: int) -> bool:
        """telethon 是否实际处于连接态（区别于 task 是否存活）。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            client = getattr(r["grabber"], "client", None)
            try:
                return bool(client and client.is_connected())
            except Exception:
                return False
        return False

    def update_flags(self, account_id: int, monitor: bool | None = None, claim: bool | None = None):
        """热更新运行中账号的监控/秒包开关（无需重启）。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            if monitor is not None:
                r["grabber"].run.monitor_enabled = monitor
            if claim is not None:
                r["grabber"].run.claim_enabled = claim

    def hot_reload_settings(self, owner_id=_ALL_OWNERS, **kwargs):
        """热更新运行中 grabber 的配置字段（无需重启）。

        支持: direct_keywords, max_attempts, modules 等 RunConfig 上的属性。
        owner_id 传 None/用户 id 时只更新该归属的账号（系统配置按账号分离，
        管理员改动不影响子账户）；不传 = 更新全部（如全局模块开关）。"""
        count = 0
        scope = "全部账号" if owner_id is _ALL_OWNERS else f"owner={owner_id}"
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            run = info["grabber"].run
            if owner_id is not _ALL_OWNERS \
                    and getattr(run, "settings_owner_id", None) != owner_id:
                continue
            for k, v in kwargs.items():
                if hasattr(run, k):
                    setattr(run, k, v)
            count += 1
        if kwargs and count:
            log.info(f"热更新配置（{scope}）: {list(kwargs.keys())} → {count} 账号")

    def hot_reload_module_config(self, module_key: str, cfg: dict):
        """热更新单个模块的独立配置到所有运行中 grabber。"""
        count = 0
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            g = info["grabber"]
            g.run.module_configs[module_key] = cfg
            # webapp 视觉多厂商配置变更 → 重解析并同步到运行中的领取器
            if module_key == "webapp":
                providers = parse_vision_providers(
                    cfg.get("vision_providers_json") or "", config.vision_providers)
                g.run.vision_providers = providers
                w = getattr(g, "_webapp", None)
                if w is not None:
                    w.providers = providers
            count += 1
        if count:
            log.info(f"热更新模块配置 [{module_key}] → {count} 账号")

    async def scan_all_groups(self) -> list[dict]:
        """遍历所有运行中 grabber，汇总去重所有账号的群组/频道列表。
        返回 [{chat_id, title, username, members_count, source_accounts:[aid,...]}]。"""
        merged: dict[int, dict] = {}
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            grabber = info["grabber"]
            try:
                groups = await grabber.scan_groups()
            except Exception as e:
                log.debug(f"账号 {aid} 扫描群组失败: {e}")
                continue
            for g in groups:
                cid = g["chat_id"]
                if cid not in merged:
                    merged[cid] = {
                        "chat_id": cid,
                        "title": g.get("title") or "",
                        "username": g.get("username") or "",
                        "members_count": g.get("members_count"),
                        "chat_type": g.get("chat_type") or "group",
                        "source_accounts": [aid],
                    }
                else:
                    m = merged[cid]
                    if aid not in m["source_accounts"]:
                        m["source_accounts"].append(aid)
                    # 用更完整的信息补全
                    if not m["title"] and g.get("title"):
                        m["title"] = g["title"]
                    if not m["username"] and g.get("username"):
                        m["username"] = g["username"]
                    if m["members_count"] is None and g.get("members_count") is not None:
                        m["members_count"] = g["members_count"]
                    if g.get("chat_type"):
                        m["chat_type"] = g["chat_type"]
        return list(merged.values())

    async def download_avatar(self, chat_id: int) -> bytes | None:
        """用任一运行中账号的 telethon 客户端下载群组头像缩略图（小图）。
        私有群也能取到（只要账号在群里），优于 t.me 公开接口。"""
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            client = info["grabber"].client
            try:
                data = await client.download_profile_photo(
                    chat_id, file=bytes, download_big=False)
                if data:
                    return data
            except Exception as e:
                log.debug(f"账号 {aid} 下载头像 {chat_id} 失败: {e}")
                continue
        return None

    async def download_self_avatar(self, account_id: int, user_id: int | None) -> bytes | None:
        """下载账号本人头像缩略图：优先用账号自己的 client 取 'me'，
        不在线时回退用任一在线账号按 user_id 取（需双方可见）。"""
        r = self._runs.get(account_id)
        if r and not r["task"].done():
            client = getattr(r["grabber"], "client", None)
            try:
                if client and client.is_connected():
                    data = await client.download_profile_photo(
                        "me", file=bytes, download_big=False)
                    if data:
                        return data
            except Exception as e:
                log.debug(f"账号 {account_id} 下载自身头像失败: {e}")
        if user_id:
            return await self.download_avatar(user_id)
        return None

    async def resolve_username(self, username: str) -> tuple[int, str | None] | None:
        """通过任一运行中账号的 Telethon 客户端解析 @用户名 → (数字 ID, 显示名)。

        用于屏蔽规则：用户/机器人/群组/频道均可填 @用户名，后端解析为数字 ID 后存储。
        - 用户/机器人返回正数 ID；群组/频道返回负数 chat_id（与 msg.chat_id 一致）。
        解析失败（用户名不存在 / 无在线账号）返回 None。
        """
        uname = username.strip().lstrip("@")
        if not uname:
            return None
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            client = info["grabber"].client
            try:
                entity = await client.get_entity(uname)
            except Exception as e:
                log.debug(f"账号 {aid} 解析用户名 @{uname} 失败: {e}")
                continue
            if not hasattr(entity, "id"):
                continue
            # 拼显示名：用户取 first_name + last_name，群组/频道取 title
            name: str | None = None
            fn = getattr(entity, "first_name", None)
            if fn:
                ln = getattr(entity, "last_name", None)
                name = f"{fn} {ln}".strip() if ln else fn
            else:
                title = getattr(entity, "title", None)
                if title:
                    name = title
            # get_peer_id 会把 PeerChannel/PeerChat 转成负数 chat_id，User 保持正数
            try:
                peer_id = int(get_peer_id(entity))
            except Exception:
                peer_id = int(entity.id)
            return peer_id, name
        return None

    def hot_reload_disabled_groups(self, disabled_ids: set[int]):
        """热更新关闭秒包的群 ID 集合到所有运行中 grabber。"""
        count = 0
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            info["grabber"].run.disabled_chat_ids = set(disabled_ids)
            count += 1
        if count:
            log.info(f"热更新秒包群开关 → {count} 账号（关闭 {len(disabled_ids)} 个群）")

    async def hot_reload_blocklist(self):
        """按策略归属重新装载屏蔽规则并热推送：管理员账号用全局策略，
        子账户用各自的策略（互不影响）。"""
        owners = {getattr(info["grabber"].run, "block_owner_id", None)
                  for aid, info in self._runs.items() if not info["task"].done()}
        loaded: dict[int | None, tuple[set[int], set[int], bool]] = {}
        for owner in owners:
            async with SessionLocal() as s:
                gs = await get_settings(s, owner)
                eff = owner
                # 子账户开启「使用管理员屏蔽策略」→ 跟随管理员全局规则与私信开关
                if owner is not None and (gs.get("use_admin_blocklist") or "0") == "1":
                    eff = None
                    gs = await get_settings(s, None)
                chats, senders = await load_blocklist(s, eff)
                private = (gs.get("block_private") or "0") == "1"
            loaded[owner] = (chats, senders, private)
        count = 0
        for aid, info in self._runs.items():
            if info["task"].done():
                continue
            run = info["grabber"].run
            data = loaded.get(getattr(run, "block_owner_id", None))
            if not data:
                continue
            chats, senders, private = data
            run.blocked_chat_ids = set(chats)
            run.blocked_sender_ids = set(senders)
            run.block_private = private
            count += 1
        if count:
            log.info(f"热更新屏蔽规则 → {count} 账号（策略 {len(loaded)} 份）")

    async def start(self, account: Account):
        if self.is_running(account.id):
            return
        self._boot_add(account.id, account.name or account.phone or f"账号 {account.id}")
        try:
            async with SessionLocal() as s:
                run = await build_runconfig(s, account)
        except Exception as e:
            self.note_boot_failed(account.id, str(e))
            raise
        aid = account.id

        # 启动节流：确保多个账号不会同时 connect() 触发 FloodWait
        async with self._start_lock:
            now = time.time()
            delta = now - self._last_start_ts
            if delta < self._START_GAP:
                wait = self._START_GAP - delta
                log.info(f"账号 {aid} 启动排队，等待 {wait:.1f}s（节流）")
                await asyncio.sleep(wait)
            self._last_start_ts = time.time()

        async def on_record(rec: dict):
            async with SessionLocal() as s:
                s.add(GrabRecord(
                    account_id=aid,
                    account_name=rec.get("account_name"),
                    chat=rec.get("chat"),
                    target_bot=rec.get("target_bot"),
                    kind=rec.get("kind"),
                    wallet=rec.get("wallet"),
                    conditions=rec.get("conditions"),
                    ok=rec.get("ok", False),
                    amount=rec.get("amount"),
                    winner=rec.get("winner"),
                    total_s=rec.get("total_s"),
                    report=rec.get("report")))
                await s.commit()

        async def on_webapp_log(rec: dict):
            async with SessionLocal() as s:
                s.add(WebappLog(
                    account_id=aid,
                    account_name=rec.get("account_name"),
                    chat=rec.get("chat"),
                    bot=rec.get("bot"),
                    step=rec.get("step") or "start",
                    ok=rec.get("ok", False),
                    fail_reason=rec.get("fail_reason"),
                    amount=rec.get("amount"),
                    winner=rec.get("winner"),
                    output=rec.get("output"),
                    ms_webview=rec.get("ms_webview"),
                    ms_submit=rec.get("ms_submit"),
                    ms_result=rec.get("ms_result"),
                    total_ms=rec.get("total_ms"),
                    detail=rec.get("detail")))
                await s.commit()

        async def on_ready(g: OKPayGrabber):
            await self._sync_name(aid, g)
            self._boot_ready(aid, g)

        async def on_redpacket(chat_id, msg_id, rp, chat_title, msg):
            await self._on_redpacket(aid, chat_id, msg_id, rp, chat_title, msg)

        try:
            grabber = OKPayGrabber(
                run=run, on_record=on_record, on_ready=on_ready,
                on_redpacket=on_redpacket, on_webapp_log=on_webapp_log)
        except Exception as e:
            self.note_boot_failed(account.id, str(e))
            raise
        # 检查与注册放在同一把锁内：并发点“启动”不会创建两个任务
        async with self._registry_lock:
            if self.is_running(aid):
                return
            task = asyncio.create_task(self._run(aid, grabber))
            self._runs[aid] = {"grabber": grabber, "task": task, "started_at": time.time()}
            await self._set_status(aid, "running")
        log.info(f"账号 {aid} 已启动监听")

    async def _on_redpacket(self, detector_aid, chat_id, msg_id, rp, chat_title, msg,
                            force: bool = False, account_ids=None):
        """红包统一调度：Redis 去重 → 广播通信频道 → 分发账号并发领取。

        account_ids 非空时只分发给这些账号（人工重领：默认登录的账号），
        None 表示正常监控流程，分发给全部运行中账号。
        """
        # Redis 去重：同一红包+同种分类 只处理一次（key 含 kind，消息编辑切换类型后可重新触发）。
        # TTL 必须覆盖红包整个生命周期（每次被领取都触发编辑事件）：曾用 300s，
        # 过期后旧红包的编辑事件会被当新红包重复调度（叠加重启丢内存 _done），故拉长到 24h。
        dedup_key = f"rp:{chat_id}:{msg_id}:{rp.kind}"
        if force:
            try:
                # 先清再用同样的 key 重新占用：否则后续「剩余份数变化」的编辑事件会再次分发
                await cache.delete(dedup_key)
                await cache.set(dedup_key, "1", ex=86400)
            except Exception:
                pass
        else:
            try:
                first = await cache.setnx(dedup_key, "1", ex=86400)
            except Exception as e:
                log.debug(f"Redis 去重失败，降级本地处理: {e}")
                first = True
            if not first:
                return []

        # 只分发给开启了「秒包」的账号
        grabbers = [(aid, info["grabber"]) for aid, info in self._runs.items()
                    if not info["task"].done()
                    and getattr(info["grabber"].run, "claim_enabled", True)]
        # 人工重领：只对指令所选账号（默认登录的账号）分发，不碰子账户账号
        if account_ids is not None:
            allow = {int(x) for x in account_ids}
            grabbers = [(aid, g) for aid, g in grabbers if aid in allow]
        # 7C 红包：只开放 4 个指定 TG 会员号（core/kk7_policy.py 硬门槛）。
        # 在分发层就过滤，非会员号/子账户 100+ 个号连页面都不会起，避免资源浪费与风控。
        if rp.kind == "kk7":
            from core import kk7_policy
            before = len(grabbers)
            grabbers = [(aid, g) for aid, g in grabbers
                        if kk7_policy.account_allowed(g.run)]
            if before and not grabbers:
                log.info("🧧 7C 红包：无允许的会员账号在线，跳过分发")
            elif before != len(grabbers):
                log.info("🧧 7C 红包：仅分发 %d/%d 个账号（非会员号/子账户已排除）",
                         len(grabbers), before)
        if not grabbers:
            return []

        # 群内红包只有成员点得动：非成员账号跳过，避免空点击 + 失败记录刷屏。
        # webapp/dm_captcha/link_verify/fulilai 走 bot /start，不依赖群成员身份，不做过滤。
        if rp.kind in ("direct", "captcha", "kpay"):
            async def _member_flag(aid, g):
                if aid == detector_aid:
                    return True
                try:
                    return await g.is_member(chat_id)
                except Exception:
                    return True
            flags = await asyncio.gather(*(_member_flag(aid, g) for aid, g in grabbers))
            members = [(aid, g) for (aid, g), m in zip(grabbers, flags) if m]
            skipped = len(grabbers) - len(members)
            if skipped:
                log.info(f"👥 跳过 {skipped} 个非成员账号 [{chat_title}]")
            grabbers = members
            if not grabbers:
                return []

        kind_label = _KIND_LABEL.get(rp.kind, rp.kind)
        log.info(f"🧧 红包调度 [{chat_title}] {kind_label} → 分发 {len(grabbers)} 账号")

        cid_str = str(chat_id).replace("-100", "") if chat_id < 0 else str(chat_id)
        link = f"https://t.me/c/{cid_str}/{msg_id}"
        bc_buttons = [{"text": f"直达「{chat_title}」", "url": link}]

        # 阶段1：检测广播（结构化：钱包/金额/条件/算式/分发数）
        # 人工重领只回填结果，不向通知频道重复播报「检测到红包」
        # 播报目标独立配置（REDPACKET_BROADCAST_CHANNEL），默认关闭
        if not force and config.redpacket_broadcast_channel:
            asyncio.create_task(
                broadcast_channel(config.monitor_bot_token or config.notify_bot_token,
                                  config.redpacket_broadcast_channel,
                                  build_detect_report(rp, chat_title, len(grabbers)),
                                  bc_buttons))

        # 并发分发：detector 用自带 msg（免 re-fetch），其他账号 re-fetch
        t0 = time.monotonic()

        async def timed_claim(g: OKPayGrabber, preloaded):
            """各账号独立计时（同一起点 t0 → 本账号出结果），供汇总逐账号展示。"""
            res = await g.claim_remote(chat_id, msg_id, rp, chat_title, preloaded)
            if res is not None and getattr(res, "total_s", None) is None:
                res.total_s = round(time.monotonic() - t0, 2)
            return res

        tasks = []
        for aid, g in grabbers:
            preloaded = msg if aid == detector_aid else None
            tasks.append(timed_claim(g, preloaded))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 阶段3：领取汇总广播（仅统计真正参与并有结果的账号）
        summary: list[tuple[str, object]] = []
        for (aid, g), res in zip(grabbers, results):
            if isinstance(res, Exception):
                log.debug(f"账号 {aid} 领取异常: {res}")
                continue
            if res is None:
                continue
            name = (g.me.first_name if getattr(g, "me", None) else None) or f"账号{aid}"
            summary.append((name, res))
        if summary and config.redpacket_broadcast_channel:
            asyncio.create_task(
                broadcast_channel(config.monitor_bot_token or config.notify_bot_token,
                                  config.redpacket_broadcast_channel,
                                  build_summary_report(rp, summary, chat_title),
                                  bc_buttons))
        return summary

    async def reclaim_latest(self, chat_id: int, limit: int = 40,
                            max_packets: int = 2, account_ids=None) -> list[dict]:
        """人工重领：扫描群/频道最近消息，把最新红包重新分发给指定账号。

        用于「映射库更新后立刻验证」：绕过 Redis 与本地去重，返回识别结果（算式/答案）
        和逐账号领取结果。不向通知频道播报检测消息。
        account_ids 非空时只让这些账号参与（控制 bot 传「默认登录的账号」），
        None 时沿用旧行为：全部运行中账号。
        """
        allow = None if account_ids is None else {int(x) for x in account_ids}
        runs = [(aid, info["grabber"]) for aid, info in self._runs.items()
                if not info["task"].done()
                and getattr(info["grabber"], "client", None)
                and info["grabber"].client.is_connected()
                and (allow is None or aid in allow)]
        if not runs:
            raise RuntimeError("没有正在运行的所选账号（重领只对已启动监听的账号生效）")

        # 选一个成员账号做检测/解码（非成员账号读不到历史消息）
        det_aid, det_g = runs[0]
        for aid, g in runs:
            try:
                if await g.is_member(chat_id):
                    det_aid, det_g = aid, g
                    break
            except Exception:
                continue

        try:
            entity = await det_g.client.get_entity(chat_id)
        except Exception as e:
            raise RuntimeError(f"无法读取该群/频道: {e}")
        chat_title = (getattr(entity, "title", None)
                      or getattr(entity, "first_name", None) or str(chat_id))

        msgs = await det_g.client.get_messages(chat_id, limit=max(1, min(int(limit), 200)))
        if not msgs:
            return []
        if msgs[0].id < msgs[-1].id:
            msgs = list(reversed(msgs))

        picked = []
        for m in reversed(msgs):  # 新 → 旧
            try:
                rp = classify(m, det_g.run.direct_keywords,
                              wallet_whitelist=getattr(det_g.run, "wallet_whitelist", None))
            except Exception:
                continue
            if rp is None or rp.kind == "locked":
                continue
            picked.append((m, rp))
            if len(picked) >= max_packets:
                break

        out: list[dict] = []
        for m, rp in picked:
            note = ""
            if getattr(rp, "needs_emoji_decode", False):
                try:
                    decoded = await det_g._decode_emoji_expr(m, rp.captcha_buttons)
                except Exception as e:
                    decoded, note = None, f"表情解码异常: {e}"
                if decoded:
                    rp2 = classify(m, det_g.run.direct_keywords, decoded_text=decoded,
                                   wallet_whitelist=getattr(det_g.run, "wallet_whitelist", None))
                    if rp2:
                        rp = rp2
                elif not note:
                    note = "表情验证码解码失败"

            expr = getattr(rp, "captcha_expr", "") or ""
            labels = [l for l, _ in (getattr(rp, "captcha_buttons", None) or [])]
            # 清掉检测/领取/答案三处去重，让所有账号重新参与
            for key in (f"rp:detect:{chat_id}:{m.id}", f"rp:{chat_id}:{m.id}:{rp.kind}",
                        f"rp_answer:{chat_id}:{m.id}"):
                try:
                    await cache.delete(key)
                except Exception:
                    pass
            for _, g in runs:
                g.forget_claim(chat_id, m.id)

            summary = await self._on_redpacket(det_aid, chat_id, m.id, rp, chat_title, m,
                                               force=True, account_ids=allow)

            answer = None
            try:
                from core.charset import solve_expr_with_buttons
                if expr:
                    answer, _ = solve_expr_with_buttons(expr, labels)
            except Exception:
                pass
            if not answer:
                try:
                    answer = await cache.get(f"rp_answer:{chat_id}:{m.id}")
                except Exception:
                    pass

            accounts = [{
                "account": name,
                "ok": bool(getattr(res, "ok", False)),
                "amount": getattr(res, "amount", None),
                "error_reason": getattr(res, "error_reason", None),
                "winner": getattr(res, "winner", None),
                "total_s": getattr(res, "total_s", None),
            } for name, res in summary]

            out.append({
                "chat": chat_title,
                "msg_id": getattr(m, "id", None),
                "kind": rp.kind,
                "wallet": getattr(rp, "wallet", None),
                "conditions": getattr(rp, "conditions", None) or [],
                "expr": expr,
                "options": labels,
                "answer": answer,
                "note": note,
                "accounts": accounts,
            })
        log.info(f"🔁 人工重领 [{chat_title}] 处理 {len(out)} 个红包，"
                 f"参与账号 {sum(len(x['accounts']) for x in out)} 人次")
        return out

    async def _sync_name(self, aid: int, grabber: OKPayGrabber):
        """grabber 连接后同步昵称到 DB（非阻塞，失败不影响运行）。"""
        try:
            if grabber.me:
                async with SessionLocal() as s:
                    acc = await s.get(Account, aid)
                    if acc and acc.name != grabber.me.first_name:
                        acc.name = grabber.me.first_name
                        await s.commit()
        except Exception:
            pass

    async def _run(self, aid: int, grabber: OKPayGrabber):
        # 先记录退出原因，finally 统一落库：避免 return 后 finally 把 banned/expired/error 覆盖成 stopped
        final_status = "stopped"
        final_enabled: bool | None = None
        try:
            await grabber.start()
        except asyncio.CancelledError:
            pass
        except (UserDeactivatedError, UserDeactivatedBanError):
            log.error(f"账号 {aid} 已被封禁")
            self.note_boot_failed(aid, "账号已被封禁")
            final_status, final_enabled = "banned", False
        except (AuthKeyUnregisteredError, AuthKeyDuplicatedError):
            log.error(f"账号 {aid} Session 已失效")
            self.note_boot_failed(aid, "Session 已失效")
            final_status, final_enabled = "expired", False
        except Exception as e:
            log.error(f"账号 {aid} 运行异常: {e}")
            self.note_boot_failed(aid, f"运行异常: {e}")
            final_status, final_enabled = "error", False
        finally:
            # 仅当当前任务仍是注册表中的那个任务时才写状态：
            # 否则 stop 后立刻重启时，旧任务的 finally 会把新任务状态覆盖成 stopped
            if self._runs.get(aid, {}).get("task") is asyncio.current_task():
                await self._set_status(aid, final_status, enabled=final_enabled)

    async def stop(self, account_id: int):
        r = self._runs.pop(account_id, None)
        if not r:
            return
        try:
            await r["grabber"].stop()
        except Exception as e:
            log.debug(f"停止账号 {account_id} 异常: {e}")
        r["task"].cancel()
        try:
            # 等旧任务真正退出：避免它稍后在 finally 里覆盖新任务的状态
            await asyncio.wait_for(r["task"], timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        await self._set_status(account_id, "stopped")
        log.info(f"账号 {account_id} 已停止")

    async def stop_all(self):
        for aid in list(self._runs):
            await self.stop(aid)

    async def _set_status(self, aid: int, status: str, enabled: bool | None = None):
        try:
            async with SessionLocal() as s:
                acc = await s.get(Account, aid)
                if acc:
                    acc.status = status
                    if status == "running":
                        acc.last_started_at = datetime.utcnow()
                    if enabled is not None:
                        acc.enabled = enabled
                    await s.commit()
        except Exception as e:
            log.debug(f"更新状态失败: {e}")


runner = Runner()


async def _watch_claimer_sources():
    """监视 core/claimers/*.py：文件一变就地热重载类，不重启进程。

    - 直接改现有类对象的属性（实例持有的旧类引用因此自动用上新代码）
    - Telethon 连接 / 监控机器人 / 通知机器人全部不受影响，不会断线重连
    """
    d = pathlib.Path(__file__).resolve().parent.parent / "core" / "claimers"
    seen = {}
    for f in sorted(d.glob("*.py")):
        try:
            seen[f] = f.stat().st_mtime
        except Exception:
            pass
    log.info(f"♻️ 领取模块热重载已启用（监视 {len(seen)} 个文件，更新无需重启）")

    while True:
        await asyncio.sleep(2)
        for f, m in list(seen.items()):
            try:
                cur = f.stat().st_mtime
            except Exception:
                continue
            if abs(cur - m) < 1e-6:
                continue
            seen[f] = cur
            modname = f"core.claimers.{f.stem}"
            mod = sys.modules.get(modname)
            if mod is None:
                continue
            # 记录模块内定义的类对象，reload 后用新实现覆盖旧类（保持实例引用有效）
            olds = {n: v for n, v in vars(mod).items()
                    if isinstance(v, type) and getattr(v, "__module__", "") == modname}
            try:
                importlib.reload(mod)
            except Exception as e:
                log.exception(f"♻️ 热重载 {modname} 失败: {e}")
                continue
            patched = []
            for n, old_cls in olds.items():
                new_cls = getattr(mod, n, None)
                if not isinstance(new_cls, type) or new_cls is old_cls:
                    continue
                for k, v in list(new_cls.__dict__.items()):
                    if k in ("__dict__", "__weakref__"):
                        continue
                    setattr(old_cls, k, v)
                setattr(mod, n, old_cls)  # 后续 import 也拿到打过补丁的类
                patched.append(n)
            log.info(f"♻️ 热重载 {modname}: {', '.join(patched) or '模块级函数'}")
