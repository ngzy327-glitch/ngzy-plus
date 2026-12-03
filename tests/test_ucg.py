"""UCG 幸运箱红包回归测试。

覆盖：只认群消息「领取红包」卡片按钮（排除 ?start=888「立即游戏」、
callback=noop 隐藏按钮、纯文本/蓝色超链、其它 bot）、classify 强特征前置、
MainWebView 签名 URL 入口校验、自动点击红线、结果判定（钉住实盘坑：
「好運已到帳」是点击前常驻文案，不能判成功）、领取器端到端、grabber 分流
与管理员账户门槛（含 apply_to 单独放开策略）。
"""
import inspect
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import admin_scope, detector, grabber
from core.claimers import ucg as ucgmod
from core.claimers.base import ClaimResult
from core.claimers.ucg import (UCGClaimer, build_autoclick_js, classify_error,
                               fmt_amount, judge_ucg, validate_ucg_url)
from core.detector import classify, find_ucg

START = "grab-redpacket_281230"
LINK = f"https://t.me/ucgame?startapp={START}"
GAME_LINK = "https://t.me/ucgame?start=888"
SIGNED = ("https://ucg.gaip.chk01.net/?tgWebAppStartParam=" + START +
          "#tgWebAppData=user%3D%257B%2522id%2522%253A8227359769%257D"
          "&auth_date=1764670000&hash=abc123")
TEXT = ("🧧 UC 大放送 🧧\n"
        "NO.66 发了个 5000.00 USDT 的拼手气红包")


def _entity(url):
    return SimpleNamespace(url=url)


def _btn(*, url=None, data=None, text=""):
    t = SimpleNamespace(url=url, data=(data.encode() if isinstance(data, str) else data))
    return SimpleNamespace(text=text, type=t)


def _msg(text=TEXT, entities=None, buttons=None):
    rows = [SimpleNamespace(buttons=buttons)] if buttons else []
    return SimpleNamespace(
        text=text, raw_text=text,
        entities=entities or [],
        reply_markup=SimpleNamespace(rows=rows) if buttons else None,
        chat_id=-1001234567890, id=281230, date=None, edit_date=None,
        via_bot_id=None, from_id=None, sender=None, via_bot=None,
        sender_id=None, fwd_from=None, media=None, message=text,
    )


def _claim_btn():
    return _btn(url=LINK, text="🧧 领取红包 (38/10000)")


class TestFindUcg(unittest.TestCase):

    def test_card_button(self):
        self.assertEqual(find_ucg(_msg(buttons=[_claim_btn()])), ("ucgame", START))

    def test_full_card_with_decoys(self):
        """实盘形态：领取卡片 + 立即游戏 + noop 隐藏按钮同时存在。"""
        m = _msg(buttons=[_claim_btn(),
                          _btn(url=GAME_LINK, text="立即游戏"),
                          _btn(data=b"noop", text="🧧")])
        self.assertEqual(find_ucg(m), ("ucgame", START))

    def test_reject_game_button_only(self):
        """只有 ?start=888「立即游戏」→ 不识别（模板红线）。"""
        self.assertIsNone(find_ucg(_msg(buttons=[
            _btn(url=GAME_LINK, text="立即游戏")])))

    def test_reject_noop_callback_only(self):
        self.assertIsNone(find_ucg(_msg(buttons=[_btn(data=b"noop", text="🧧")])))

    def test_reject_label_without_claim_intent(self):
        """URL 对但按钮是「立即游戏」→ 不认（必须从领取红包卡片触发）。"""
        self.assertIsNone(find_ucg(_msg(buttons=[
            _btn(url=LINK, text="立即游戏")])))

    def test_reject_plain_text_link(self):
        """纯文本粘贴 t.me 链接 → 不认（不允许复制成普通网页打开）。"""
        self.assertIsNone(find_ucg(_msg(text=TEXT + "\n" + LINK)))

    def test_reject_blue_text_url_entity(self):
        """蓝色文字超链 → 不认（UCG 只走卡片按钮，与 TZ 不同）。"""
        self.assertIsNone(find_ucg(_msg(entities=[_entity(LINK)])))

    def test_reject_other_bot(self):
        self.assertIsNone(find_ucg(_msg(buttons=[
            _btn(url="https://t.me/otherbot?startapp=" + START,
                 text="🧧 领取红包 (0/10000)")])))

    def test_reject_non_grab_startapp(self):
        self.assertIsNone(find_ucg(_msg(buttons=[
            _btn(url="https://t.me/ucgame?startapp=home", text="🧧 领取红包")])))

    def test_no_redpacket_hint_in_text(self):
        self.assertIsNone(find_ucg(_msg(text="系统公告", buttons=[_claim_btn()])))


class TestClassifyUcg(unittest.TestCase):

    def test_priority_over_dm_captcha_and_trap_gate(self):
        """强特征前置：含 ?start=888 干扰按钮也不能被判成 dm_captcha / 被门控吃掉。"""
        m = _msg(buttons=[_claim_btn(), _btn(url=GAME_LINK, text="立即游戏"),
                          _btn(data=b"noop", text="🧧")])
        rp = classify(m)
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "ucg")
        self.assertEqual(rp.wallet, "ucg")
        self.assertEqual(rp.start_param, START)
        self.assertEqual(rp.webapp_bot, "ucgame")
        self.assertEqual(rp.state, "claimable")

    def test_kind_label_registered(self):
        self.assertIn("ucg", detector.KIND_LABELS)
        self.assertIn("ucg", detector.WALLET_LABELS)

    def test_trap_still_blocks(self):
        self.assertIsNone(classify(_msg(text=TEXT + "\n测挂，真人勿抢",
                                        buttons=[_claim_btn()])))

    def test_exhausted_still_blocks(self):
        self.assertIsNone(classify(_msg(text=TEXT + "\n剩余: 0/10000",
                                        buttons=[_claim_btn()])))

    def test_ucgame_excluded_from_link_verify(self):
        self.assertIn("ucgame", detector._LINK_VERIFY_EXCLUDE_BOTS)


class TestSignedUrl(unittest.TestCase):

    def test_real_signed_url(self):
        self.assertTrue(validate_ucg_url(SIGNED, START))

    def test_missing_start_param(self):
        self.assertFalse(validate_ucg_url(
            "https://ucg.gaip.chk01.net/#tgWebAppData=user%3Dx", START))

    def test_wrong_start_param(self):
        """防串包：签名 URL 里的红包 ID 必须等于本次红包。"""
        self.assertFalse(validate_ucg_url(SIGNED, "grab-redpacket_999"))

    def test_missing_initdata(self):
        self.assertFalse(validate_ucg_url(
            "https://ucg.gaip.chk01.net/?tgWebAppStartParam=" + START, START))

    def test_not_http(self):
        self.assertFalse(validate_ucg_url("tg://open?x=1", START))

    def test_fmt_amount(self):
        self.assertEqual(fmt_amount(0.6), "0.60 USDT")
        self.assertEqual(fmt_amount("0.6"), "0.60 USDT")
        self.assertEqual(fmt_amount("0.60 USDT"), "0.60 USDT")
        self.assertIsNone(fmt_amount(None))


class TestJudge(unittest.TestCase):
    """钉住实盘坑：好運已到帳是点击前常驻文案，金额为空，不能判成功。"""

    def test_success_by_api(self):
        self.assertEqual(judge_ucg({"code": 0, "data": {"amount": 0.6}}, {}),
                         ("success", "0.60 USDT"))

    def test_success_by_dom_amount(self):
        self.assertEqual(judge_ucg(None, {"amount": "0.60"}),
                         ("success", "0.60 USDT"))

    def test_standing_congrats_text_is_not_success(self):
        """只有常驻「好運已到帳」+ 空金额 → none，绝不误报成功。"""
        dom = {"amount": "", "error": "", "opened": False,
               "standingText": "USDT\n好運已到帳"}
        self.assertEqual(judge_ucg(None, dom), ("none", None))

    def test_error_api_not_exist(self):
        self.assertEqual(judge_ucg({"code": 2000, "msg": "紅包不存在"}, {}),
                         ("empty", None))

    def test_error_claimed(self):
        self.assertEqual(judge_ucg({"code": 2001, "msg": "已經搶過"}, {}),
                         ("claimed", None))

    def test_error_busy(self):
        self.assertEqual(judge_ucg({"code": 500, "msg": "請稍後再試"}, {}),
                         ("busy", None))

    def test_error_unknown_retryable(self):
        self.assertEqual(judge_ucg({"code": 9999, "msg": "未知错误"}, {}),
                         ("retryable", None))

    def test_dom_error(self):
        self.assertEqual(judge_ucg(None, {"error": "紅包不存在"}),
                         ("empty", None))

    def test_opened_without_amount(self):
        self.assertEqual(judge_ucg(None, {"opened": True}), ("success", None))

    def test_classify_error_variants(self):
        self.assertEqual(classify_error("红包已领完"), "empty")
        self.assertEqual(classify_error("already claimed"), "claimed")
        self.assertEqual(classify_error("服务不可用，请稍后重试"), "busy")
        self.assertEqual(classify_error("something weird"), "retryable")


class TestAutoclickJs(unittest.TestCase):

    def test_only_clicks_lucky_box(self):
        js = build_autoclick_js()
        self.assertIn(".redpacket-card.clickable", js)
        self.assertIn("card.click()", js)
        self.assertIn("bot/grabRedPacket", js)
        self.assertIn(".amount-value.packet-amount", js)
        # 红线：绝不点「立即游戏」，绝不打开 t.me 普通网页
        self.assertNotIn(".enter-game", js)
        self.assertNotIn("t.me", js)
        self.assertNotIn("location.href", js)


class _FakePage:
    def __init__(self, states):
        self.states = list(states)
        self.i = 0
        self.scripts = []

    def set_default_timeout(self, *a):
        pass

    async def route(self, *a, **k):
        pass

    def on(self, *a, **k):
        # UCGClaimer 用 try/except 包住；这里不模拟响应事件
        raise AttributeError("no response events in fake page")

    async def add_init_script(self, s):
        self.scripts.append(s)

    async def goto(self, *a, **k):
        return None

    async def evaluate(self, expr):
        if "window.__ucg" in expr and "..." in expr:
            if self.i < len(self.states):
                st = self.states[self.i]
                self.i += 1
                return st
            return self.states[-1] if self.states else None
        return ""

    async def close(self):
        pass


class _FakeCtx:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page

    async def close(self):
        pass


class _FakeBrowser:
    def __init__(self, page):
        self.page = page

    def is_connected(self):
        return True

    async def new_context(self, **k):
        return _FakeCtx(self.page)


def _client(signed_url=SIGNED):
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=SimpleNamespace(
        id=8426390770, access_hash=123456789))

    async def _call(req):
        return SimpleNamespace(url=signed_url)

    client.side_effect = _call
    return client


class TestClaimer(unittest.IsolatedAsyncioTestCase):

    async def _run(self, states, timeout=6.0, signed=SIGNED, expect_script=True):
        page = _FakePage(states)
        claimer = UCGClaimer(_client(signed), timeout=timeout)

        async def _getb():
            return _FakeBrowser(page)

        with patch.object(ucgmod, "get_shared_browser", new=_getb):
            r = await claimer.claim(START, {}, chat_title="测试群")
        self.assertIsInstance(r, ClaimResult,
                              "claim 必须返回 ClaimResult，不能是 coroutine")
        if expect_script:
            # 签名校验/浏览器前置失败时不会进页面流程，自然不该有注入脚本
            self.assertTrue(
                page.scripts and ".redpacket-card.clickable" in page.scripts[0],
                "进入页面流程后必须注入自动点击脚本")
        return r

    async def test_no_param(self):
        c = UCGClaimer(AsyncMock())
        r = await c.claim("", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "ucg_no_param")

    async def test_entry_lost(self):
        r = await self._run([], signed="https://ucg.gaip.chk01.net/#tgWebAppData=x",
                            expect_script=False)
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "ucg_entry_lost")

    async def test_sign_failure(self):
        client = AsyncMock()
        client.get_entity = AsyncMock(return_value=SimpleNamespace(
            id=8426390770, access_hash=1))

        async def _boom(req):
            raise RuntimeError("BotInvalid")

        client.side_effect = _boom
        r = await UCGClaimer(client).claim(START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "claim_error")

    async def test_success(self):
        r = await self._run([{
            "steps": ["click:lucky-box"],
            "api": {"code": 0, "data": {"amount": 0.6}},
            "amount": "0.60", "error": "", "opened": True, "done": True,
        }])
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "0.60 USDT")
        self.assertEqual(r.winner, "ucg")

    async def test_empty_not_success(self):
        """实盘假红包：只有常驻文案 + 接口报紅包不存在 → 判已领完，不重试。"""
        r = await self._run([{
            "steps": ["click:lucky-box"],
            "api": {"code": 2000, "msg": "紅包不存在"},
            "amount": "", "error": "紅包不存在", "opened": False, "done": True,
        }])
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "exhausted")
        self.assertFalse(r.retryable)

    async def test_busy_retryable(self):
        r = await self._run([{
            "steps": ["click:lucky-box"],
            "api": {"code": 500, "msg": "請稍後再試"},
            "amount": "", "error": "請稍後再試", "opened": False, "done": True,
        }])
        self.assertFalse(r.ok)
        self.assertTrue(r.retryable)
        self.assertEqual(r.error_reason, "busy")


def _run(*, owner_id=1, settings_owner_id=None, account_id=1,
         claim_enabled=True, modules=None):
    return SimpleNamespace(
        owner_id=owner_id, settings_owner_id=settings_owner_id,
        account_id=account_id, claim_enabled=claim_enabled,
        modules=modules if modules is not None else {"ucg": True, "tz": True},
        max_attempts=3,
    )


def _scope(apply_to=None):
    return patch.object(admin_scope, "load_config", return_value={
        "enabled": True, "admin_owner_ids": [1], "account_ids": [],
        "apply_to": ["tz", "ucg"] if apply_to is None else apply_to,
    }), patch.object(admin_scope, "_admin_owner_ids",
                     return_value=frozenset({1}))


class TestGrabberDispatch(unittest.TestCase):

    def test_source_has_ucg_branch(self):
        src = inspect.getsource(grabber.OKPayGrabber.claim_remote)
        self.assertIn('rp.kind == "ucg"', src)
        self.assertIn("_run_ucg_direct", src)
        self.assertTrue(hasattr(grabber.OKPayGrabber, "_run_ucg_direct"))

    def test_both_paths_have_admin_gate(self):
        src = inspect.getsource(grabber.OKPayGrabber)
        self.assertGreaterEqual(
            src.count('admin_scope.account_allowed(self.run, "ucg")'), 2)


class TestGrabberGate(unittest.IsolatedAsyncioTestCase):

    async def _call(self, run, apply_to=None):
        g = grabber.OKPayGrabber.__new__(grabber.OKPayGrabber)
        g.run = run
        g.me = SimpleNamespace(id=999001)
        g._done = set()
        g._inflight = set()
        g._attempts = {}
        g._ucg = None
        g._run_ucg_direct = AsyncMock(return_value=None)
        rp = SimpleNamespace(kind="ucg", start_param=START)
        p1, p2 = _scope(apply_to)
        with p1, p2, patch("core.cache.get", new=AsyncMock(return_value=None)):
            result = await g.claim_remote(-1001234567890, 281230, rp, "测试群")
        return result, g._run_ucg_direct, g._inflight

    async def test_admin_enters_ucg(self):
        _, direct, inflight = await self._call(_run())
        direct.assert_awaited_once()
        self.assertEqual(inflight, set())

    async def test_sub_account_blocked(self):
        _, direct, _ = await self._call(
            _run(owner_id=5, settings_owner_id=5, account_id=42))
        direct.assert_not_awaited()

    async def test_module_switch_wins(self):
        _, direct, _ = await self._call(_run(modules={"ucg": False}))
        direct.assert_not_awaited()

    async def test_apply_to_can_release_ucg_only(self):
        """配置 apply_to 只留 tz 时，UCG 不再受管理员门槛约束。"""
        _, direct, _ = await self._call(
            _run(owner_id=5, settings_owner_id=5, account_id=42),
            apply_to=["tz"])
        direct.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
