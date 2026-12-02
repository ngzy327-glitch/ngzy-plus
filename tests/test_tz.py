"""天子娱乐 0597 TZ Mini App 红包回归测试。

覆盖：完整链接识别（蓝色超链 / URL 按钮 / 纯文本）、不串 VBiPay/超链验证/导航、
classify 强特征前置（无 reply_markup 也能识别）、陷阱词仍拦、钱包/标签、
签名 URL 入口校验、结果四类判定、自动点击脚本红线（绝不点设置密码/彩票）、
领取器签名失败/入口丢失、grabber 分流。
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import detector
from core.detector import classify, find_tz, find_vbipay, find_link_verify
from core.claimers.base import ClaimResult
from core.claimers import tz as tzmod
from core.claimers.tz import (TZClaimer, build_autoclick_js, extract_amount,
                              judge_tz, validate_signed_url)

SA = "eyJpc3N1ZU51bWJlciI6IjIwMjYxMjAyMTA1NTQ4IiwiYm90X2lkIjo0OX0="
LINK = f"https://t.me/TZ0597HBbot/tzfl?startapp={SA}"
TEXT = ("🧧 天子娱乐 | 红包总额 3888\n"
        "🎁 金额随机 · 数量有限 · 先到先得！\n"
        "👇 点击下方文字，立即领取 👇\n"
        "✨【点击这里领取红包】✨\n"
        "🧧 彩金仅限电子，满 6 倍有效流水可提现。")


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
        chat_id=-1001234567890, id=1001, date=None, edit_date=None,
        via_bot_id=None, from_id=None, sender=None, via_bot=None,
        sender_id=None, fwd_from=None, media=None, message=text,
    )


class TestFindTz(unittest.TestCase):
    def test_entity_text_url(self):
        """蓝色文字超链（主形态）→ 完整链接。"""
        self.assertEqual(find_tz(_msg(entities=[_entity(LINK)])), LINK)

    def test_entity_without_scheme(self):
        self.assertEqual(find_tz(_msg(entities=[_entity(f"t.me/TZ0597HBbot/tzfl?startapp={SA}")])), LINK)

    def test_url_button(self):
        btn = _btn(url=LINK, text="【点击这里领取红包】")
        self.assertEqual(find_tz(_msg(buttons=[btn])), LINK)

    def test_plain_text(self):
        self.assertEqual(find_tz(_msg(text=TEXT + "\n" + LINK)), LINK)

    def test_requires_redpacket_hint(self):
        """正文无红包/领取关键词 → 不识别，避免导航链接误入。"""
        self.assertIsNone(find_tz(_msg(text="查看 " + LINK, entities=[])))

    def test_other_bot_not_matched(self):
        self.assertIsNone(find_tz(_msg(entities=[_entity(
            f"https://t.me/OtherBot/tzfl?startapp={SA}")])))

    def test_other_path_not_matched(self):
        self.assertIsNone(find_tz(_msg(entities=[_entity(
            f"https://t.me/TZ0597HBbot/other?startapp={SA}")])))

    def test_start_not_startapp_not_matched(self):
        self.assertIsNone(find_tz(_msg(entities=[_entity(
            f"https://t.me/TZ0597HBbot/tzfl?start={SA}")])))

    def test_normalized_link_preserves_padding(self):
        """规范化后 base64 的 = padding 必须保留（签名要用完整值）。"""
        got = find_tz(_msg(entities=[_entity(LINK)]))
        self.assertTrue(got.endswith("OX0="))
        self.assertIn("startapp=", got)

    def test_vbipay_not_confused(self):
        """VBiPay 的解码校验天然排除 TZ 的 startapp（含 issueNumber 而非 tg-red-packet）。"""
        self.assertIsNone(find_vbipay(_msg(entities=[_entity(LINK)])))

    def test_link_verify_not_confused(self):
        """超链验证只认 ?start=，不认 /tzfl?startapp=。"""
        self.assertIsNone(find_link_verify(_msg(entities=[_entity(LINK)])))

    def test_tz_wallet_tables(self):
        self.assertEqual(detector.WALLET_BOTS.get(8971715019), "tz")
        self.assertEqual(detector.WALLET_USERNAMES.get("tz0597hbbot"), "tz")
        self.assertEqual(detector.WALLET_LABELS.get("tz"), "天子娱乐")
        self.assertEqual(detector.KIND_LABELS.get("tz"), "天子红包")


class TestClassify(unittest.TestCase):
    def test_classify_entity_no_reply_markup(self):
        """无 reply_markup 的蓝色超链也必须识别（前置拦截不能被门控吃掉）。"""
        rp = classify(_msg(entities=[_entity(LINK)]))
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "tz")
        self.assertEqual(rp.wallet, "tz")
        self.assertEqual(rp.webview_url, LINK)
        self.assertEqual(rp.webapp_bot, "TZ0597HBbot")

    def test_classify_plain_text(self):
        rp = classify(_msg(text=TEXT + "\n" + LINK))
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "tz")

    def test_trap_still_blocks(self):
        """陷阱词（测挂模板）仍凌驾强特征。"""
        trap = "🧧 拼手气红包 真人勿抢 测挂 " + LINK
        self.assertIsNone(classify(_msg(text=trap, entities=[_entity(LINK)])))

    def test_claim_link_returns_full_url(self):
        rp = classify(_msg(entities=[_entity(LINK)]))
        self.assertEqual(detector.claim_link(_msg(entities=[_entity(LINK)]), rp), LINK)

    def test_non_tz_message_unchanged(self):
        self.assertIsNone(find_tz(_msg(text="普通聊天，没有链接")))


class TestSignedUrl(unittest.TestCase):
    def test_valid_signed_url(self):
        url = f"https://h5.usdt-prod.com/index?tgWebAppStartParam={SA}%3D#tgWebAppData=x"
        self.assertTrue(validate_signed_url(url))

    def test_entry_lost_no_start_param(self):
        """只开首页（无 tgWebAppStartParam）→ 判定入口丢失。"""
        self.assertFalse(validate_signed_url("https://h5.usdt-prod.com/index#tgWebAppData=x"))

    def test_empty_or_non_http(self):
        self.assertFalse(validate_signed_url(""))
        self.assertFalse(validate_signed_url("tg://resolve?x=1"))


class TestJudge(unittest.TestCase):
    def test_success_with_amount(self):
        self.assertEqual(judge_tz("恭喜获得 8.88 USDT，已存入余额"),
                         ("success", "8.88 USDT"))

    def test_success_cn(self):
        v, _ = judge_tz("领取成功，到账 12.5 U")
        self.assertEqual(v, "success")

    def test_success_en(self):
        v, _ = judge_tz("Congratulations! You received 3.2 USDT")
        self.assertEqual(v, "success")

    def test_need_group(self):
        self.assertEqual(judge_tz("请先加入红包指定的TG群后再领取"),
                         ("need_group", None))

    def test_need_group_over_success(self):
        """「领取成功前请先加入…」不能误判成功。"""
        v, _ = judge_tz("请先加入红包指定的TG群后再领取，即可领取成功")
        self.assertEqual(v, "need_group")

    def test_busy(self):
        self.assertEqual(judge_tz("TG群成员验证暂时不可用，请稍后重试"),
                         ("busy", None))

    def test_busy_en(self):
        v, _ = judge_tz("Group verification temporarily unavailable, try again later")
        self.assertEqual(v, "busy")

    def test_empty(self):
        self.assertEqual(judge_tz("红包已领完"), ("empty", None))

    def test_none(self):
        self.assertEqual(judge_tz(""), ("none", None))
        self.assertEqual(judge_tz("Lottery 彩票 我的彩票 下注记录"),
                         ("none", None))

    def test_extract_amount(self):
        self.assertEqual(extract_amount("到账 66.6 USDT"), "66.6 USDT")


class TestAutoclickJs(unittest.TestCase):
    def test_contains_key_selectors(self):
        js = build_autoclick_js()
        self.assertIn(".floatingEffect", js)
        self.assertIn(".stepOne", js)
        self.assertIn(".openBtn", js)
        self.assertIn("__tz", js)

    def test_bilingual_prompts(self):
        js = build_autoclick_js()
        for kw in ("不再提醒", "Don't Remind Again", "暂不设置", "Not Now",
                   "Open", "开"):
            self.assertIn(kw, js)

    def test_forbidden_keywords_present(self):
        """设置密码/彩票必须在禁止点击名单里。"""
        js = build_autoclick_js()
        for kw in ("Set Up Now", "设置密码", "彩票", "Lottery"):
            self.assertIn(kw, js)
        self.assertIn("FORBID_KW", js)
        self.assertIn("forbidden(t)", js)


class TestClaimerGuards(unittest.IsolatedAsyncioTestCase):
    def _client(self, signed_url):
        client = AsyncMock()
        client.get_input_entity = AsyncMock(return_value="BOTPEER")
        resp = SimpleNamespace(url=signed_url)
        # self.client(...) 返回可 await 对象
        client.return_value = AsyncMock(return_value=resp)()
        return client

    async def test_no_url_short_circuit(self):
        c = TZClaimer(AsyncMock())
        r = await c.claim("", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "tz_no_url")

    async def test_entry_lost_short_circuit(self):
        """签名 URL 丢 startapp → 不打开浏览器，直接失败。"""
        client = AsyncMock()
        client.get_input_entity = AsyncMock(return_value="BOTPEER")

        async def _call(req):
            return SimpleNamespace(url="https://h5.usdt-prod.com/index#tgWebAppData=x")
        client.side_effect = _call
        c = TZClaimer(client)
        r = await c.claim(LINK, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "tz_entry_lost")


class _FakePage:
    def __init__(self, states):
        self.states = list(states)
        self.i = 0
        self.scripts = []
    def set_default_timeout(self, *a):
        pass
    async def route(self, *a, **k):
        pass
    async def add_init_script(self, s):
        self.scripts.append(s)
    async def goto(self, *a, **k):
        return None
    async def evaluate(self, expr):
        if "window.__tz" in expr and "..." in expr:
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


class TestClaimerEndToEnd(unittest.IsolatedAsyncioTestCase):
    """完整 claim→_drive→_verdict 链路（假浏览器喂 window.__tz 状态）。

    这组用例专门钉住「_verdict 必须 await」这类回归：纯短路用例测不到。
    """
    async def _run(self, states, timeout=6.0):
        signed = f"https://h5.usdt-prod.com/index?tgWebAppStartParam={SA}%3D#tgWebAppData=x"
        page = _FakePage(states)
        claimer = TZClaimer(AsyncMock(), timeout=timeout)

        async def _signed(url):
            return signed
        claimer._signed_url = _signed

        async def _getb():
            return _FakeBrowser(page)
        with patch.object(tzmod, "_get_browser", new=_getb):
            r = await claimer.claim(LINK, {}, chat_id=-1001, chat_title="测试群")
        self.assertTrue(isinstance(r, ClaimResult),
                        "claim 必须返回 ClaimResult，不能是 coroutine")
        self.assertTrue(page.scripts and ".floatingEffect" in page.scripts[0])
        return r

    async def test_success_with_amount(self):
        r = await self._run([
            {"steps": ["float:", "open:开"], "done": True, "newText": ""},
            {"steps": ["float:", "open:开"], "done": True,
             "newText": "恭喜获得 8.88 USDT，已存入余额"},
        ])
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "8.88 USDT")
        self.assertEqual(r.winner, "tz")

    async def test_need_group(self):
        r = await self._run([
            {"steps": ["float:", "open:开"], "done": True,
             "newText": "请先加入红包指定的TG群后再领取"},
        ])
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "need_join_group")

    async def test_busy(self):
        r = await self._run([
            {"steps": ["float:", "open:开"], "done": True,
             "newText": "TG群成员验证暂时不可用，请稍后重试"},
        ])
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "busy")

    async def test_empty(self):
        r = await self._run([
            {"steps": ["float:", "open:开"], "done": True, "newText": "红包已领完"},
        ])
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "exhausted")

    async def test_no_popup_retryable(self):
        """弹窗没出现不能直接判「账号不可领取」→ retryable=True。"""
        r = await self._run([
            {"steps": ["close:不再提醒"], "done": False, "newText": ""},
        ], timeout=2.0)
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "tz_no_popup")
        self.assertTrue(r.retryable)


class TestGrabberDispatch(unittest.TestCase):
    def test_source_has_tz_branch(self):
        """静态校验 grabber 已接入 tz 专属快路径（防止改动被回退）。"""
        import inspect
        from core import grabber
        src = inspect.getsource(grabber.OKPayGrabber.claim_remote)
        self.assertIn('rp.kind == "tz"', src)
        self.assertIn("_run_tz_direct", src)
        self.assertTrue(hasattr(grabber.OKPayGrabber, "_run_tz_direct"))

    def test_runner_no_member_filter_for_tz(self):
        """runner 的群成员过滤只针对 direct/captcha/kpay，tz 不受影响。"""
        import inspect
        from backend import runner
        src = inspect.getsource(runner)
        self.assertIn('("direct", "captcha", "kpay")', src)
        self.assertNotIn('("direct", "captcha", "kpay", "tz")', src)


if __name__ == "__main__":
    unittest.main()
