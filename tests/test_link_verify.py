"""超链验证红包（蓝色文字超链 → bot 私聊验证码按钮题）回归测试。

覆盖：bot 数字 ID 白名单热读解析、超链识别（entity / URL 按钮 / 纯文本）、
专属 bot 不抢链路、classify 走兜底、验证码题目解析、答案必须在选项内、
领取器白名单硬拦截（绝不发 /start）、callback / 键盘按钮两种提交、回执归类。
"""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import detector, link_verify_policy
from core.claimers.base import ClaimResult
from core.claimers.link_verify import (LinkVerifyClaimer, _judge, _norm_code,
                                       parse_verify_quiz)
from core.detector import classify, find_link_verify

BOT_ID = 7123456789
START = "rp361_10369459"
LINK = f"https://t.me/xhft?start={START}"
QUIZ_TEXT = ("🧧 红包领取验证\n红包个数：66\n已领取：51\n\n"
             "请选择正确的验证码 7216 领取红包")


def _entity(url):
    return SimpleNamespace(url=url)


def _btn(*, url=None, data=None, text=""):
    t = SimpleNamespace(url=url, data=(data.encode() if isinstance(data, str) else data))
    return SimpleNamespace(text=text, type=t)


def _msg(text="⭐ 领取红包：点击领取流水红包", entities=None, buttons=None):
    rows = [SimpleNamespace(buttons=buttons)] if buttons else []
    return SimpleNamespace(
        text=text, raw_text=text,
        entities=entities or [],
        reply_markup=SimpleNamespace(rows=rows) if buttons else None,
        chat_id=-1001234567890, id=1001, date=None, edit_date=None,
        via_bot_id=None, from_id=None, sender=None, via_bot=None,
        sender_id=None, fwd_from=None, media=None, message=text,
    )


def _quiz_msg(text=QUIZ_TEXT, buttons=None):
    rows = [SimpleNamespace(buttons=buttons)] if buttons else []
    return SimpleNamespace(text=text, raw_text=text, id=2002,
                           sender_id=BOT_ID,
                           reply_markup=SimpleNamespace(rows=rows) if buttons else None)


class TestWhitelist(unittest.TestCase):
    def test_parse_digit_ids_and_usernames(self):
        ids, names = link_verify_policy.parse_whitelist(
            "7123456789, @xhft\n7987654321；@VipBot  abc")
        self.assertEqual(ids, frozenset({7123456789, 7987654321}))
        self.assertEqual(names, frozenset({"xhft", "vipbot", "abc"}))

    def test_parse_empty(self):
        self.assertEqual(link_verify_policy.parse_whitelist(""),
                         (frozenset(), frozenset()))
        self.assertEqual(link_verify_policy.parse_whitelist(None),
                         (frozenset(), frozenset()))

    def test_bot_allowed_by_id(self):
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset({BOT_ID}), frozenset())):
            self.assertTrue(link_verify_policy.bot_allowed(BOT_ID, "xhft"))
            self.assertFalse(link_verify_policy.bot_allowed(7999999999, "other"))

    def test_bot_allowed_by_username_fallback(self):
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset(), frozenset({"xhft"}))):
            self.assertTrue(link_verify_policy.bot_allowed(1234567, "@XhFt"))
            self.assertFalse(link_verify_policy.bot_allowed(1234567, "other"))

    def test_has_any(self):
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset(), frozenset())):
            self.assertFalse(link_verify_policy.has_any())
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset({1}), frozenset())):
            self.assertTrue(link_verify_policy.has_any())

    def test_only_admin_global_key_applies(self):
        """识别是全局开关：只读管理员全局 key，子账户私有值不得误开白名单。"""
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
            con.execute("INSERT INTO settings VALUES('u5:link_verify_bot_ids','7999999999')")
            con.commit()
            con.close()
            saved = (link_verify_policy._cache, link_verify_policy._cache_ts)
            try:
                with patch.object(link_verify_policy, "db_path", return_value=path):
                    link_verify_policy._cache = None
                    link_verify_policy._cache_ts = 0
                    self.assertFalse(link_verify_policy.has_any())
                    self.assertFalse(link_verify_policy.bot_allowed(7999999999, "other"))
                    con = sqlite3.connect(path)
                    con.execute("INSERT INTO settings VALUES('link_verify_bot_ids','7123456789')")
                    con.commit()
                    con.close()
                    link_verify_policy._cache = None
                    link_verify_policy._cache_ts = 0
                    self.assertTrue(link_verify_policy.bot_allowed(7123456789, "xhft"))
                    self.assertFalse(link_verify_policy.bot_allowed(7999999999, "other"))
            finally:
                link_verify_policy._cache, link_verify_policy._cache_ts = saved
        finally:
            os.unlink(path)


class TestFindLinkVerify(unittest.TestCase):
    def test_text_link_entity(self):
        self.assertEqual(find_link_verify(_msg(entities=[_entity(LINK)])),
                         ("xhft", START))

    def test_url_button_with_claim_label(self):
        m = _msg(buttons=[_btn(url=LINK, text="🧧 领取红包")])
        self.assertEqual(find_link_verify(m), ("xhft", START))

    def test_nav_button_ignored(self):
        m = _msg(buttons=[_btn(url=LINK, text="官方财务")])
        self.assertIsNone(find_link_verify(m))

    def test_plain_text_link(self):
        m = _msg(text=f"⭐ 点击领取流水红包 {LINK}")
        self.assertEqual(find_link_verify(m), ("xhft", START))

    def test_no_redpacket_hint(self):
        m = _msg(text="点此查看说明", entities=[_entity(LINK)])
        self.assertIsNone(find_link_verify(m))

    def test_known_bots_excluded(self):
        for bot in ("snapex_game", "VbiPayBot", "KK7Chbbot", "ppay",
                    "okpay", "vbipaybot", "htjiamibot"):
            with self.subTest(bot=bot):
                url = f"https://t.me/{bot}?start={START}"
                self.assertIsNone(find_link_verify(_msg(entities=[_entity(url)])))

    def test_navigation_start_excluded(self):
        for p in ("home", "help", "menu", "vip", "grp_welcome"):
            with self.subTest(p=p):
                url = f"https://t.me/xhft?start={p}"
                self.assertIsNone(find_link_verify(_msg(entities=[_entity(url)])))

    def test_startapp_not_matched(self):
        url = "https://t.me/xhft?startapp=abcdef"
        self.assertIsNone(find_link_verify(_msg(entities=[_entity(url)])))

    def test_ordinary_link_not_matched(self):
        self.assertIsNone(find_link_verify(_msg(entities=[_entity("https://xh89.com")])))


class TestClassifyLinkVerify(unittest.TestCase):
    def test_classify_returns_link_verify(self):
        m = _msg(entities=[_entity(LINK)])
        with patch.object(detector, "link_verify_enabled", return_value=True):
            rp = classify(m)
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "link_verify")
        self.assertEqual(rp.wallet, "link_verify")
        self.assertEqual(rp.webapp_bot, "xhft")
        self.assertEqual(rp.start_param, START)

    def test_disabled_when_no_whitelist(self):
        m = _msg(entities=[_entity(LINK)])
        with patch.object(detector, "link_verify_enabled", return_value=False):
            self.assertIsNone(classify(m))

    def test_trap_still_blocked(self):
        m = _msg(text="测挂勿抢 🧧 领取红包：点击领取流水红包",
                 entities=[_entity(LINK)])
        with patch.object(detector, "link_verify_enabled", return_value=True):
            self.assertIsNone(classify(m))

    def test_snapex_keeps_own_kind(self):
        url = "https://t.me/snapex_game?start=hb_qzuwsggf_eratxw4d"
        m = _msg(text="🧧 抢红包", buttons=[_btn(url=url, text="🧧 抢红包")])
        with patch.object(detector, "link_verify_enabled", return_value=True):
            rp = classify(m)
        self.assertIsNotNone(rp)
        self.assertNotEqual(rp.kind, "link_verify")


class TestParseVerifyQuiz(unittest.TestCase):
    def test_inline_callback_buttons(self):
        btns = [_btn(data="c1", text="2696"), _btn(data="c2", text="3375"),
                _btn(data="c3", text="3146"), _btn(data="c4", text="7216")]
        q = parse_verify_quiz(_quiz_msg(buttons=btns))
        self.assertEqual(q[0], "7216")
        self.assertEqual([b[0] for b in q[1]], ["2696", "3375", "3146", "7216"])
        self.assertEqual(q[1][3][1], b"c4")

    def test_reply_keyboard_buttons_have_no_data(self):
        btns = [_btn(data=None, text="2696"), _btn(data=None, text="7216")]
        q = parse_verify_quiz(_quiz_msg(buttons=btns))
        self.assertEqual(q[0], "7216")
        self.assertIsNone(q[1][1][1])

    def test_not_a_quiz(self):
        self.assertIsNone(parse_verify_quiz(_quiz_msg(text="🎉 领取成功 8.88 USDT")))

    def test_traditional_and_colon_forms(self):
        for text in ("請選擇正確的驗證碼：7216 領取紅包",
                     "验证码为 7216，请点击对应按钮"):
            with self.subTest(text=text):
                q = parse_verify_quiz(_quiz_msg(text=text, buttons=[
                    _btn(data="x", text="7216")]))
                self.assertIsNotNone(q)
                self.assertEqual(q[0], "7216")

    def test_norm_code(self):
        self.assertEqual(_norm_code(" 7 2 1 6 "), "7216")
        self.assertEqual(_norm_code("７２１６"), "7216")
        self.assertEqual(_norm_code("07216"), "7216")


class TestJudge(unittest.TestCase):
    def test_success_with_amount(self):
        r = _judge("🎉 领取成功 8.88 USDT", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "8.88 USDT")

    def test_exhausted(self):
        r = _judge("红包已领完", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "exhausted")

    def test_wrong_code(self):
        r = _judge("❌ 验证码错误，请重试", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "wrong_captcha")

    def test_blocked(self):
        r = _judge("流水不足，无法领取", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "blocked")

    def test_unknown_not_optimistic(self):
        r = _judge("系统提示", {})
        self.assertFalse(r.ok)


class _FakeClient:
    """最小 Telethon client 替身：发 /start 后按脚本推送 bot 私聊消息。"""

    def __init__(self, bot_id=BOT_ID, replies=(), replies_after_answer=()):
        self.bot_id = bot_id
        self.replies = list(replies)
        self.replies_after_answer = list(replies_after_answer)
        self.handlers = []
        self.sent = []
        self.callback_text = ""
        self.callbacks = []

    def add_event_handler(self, cb, event=None):
        self.handlers.append(cb)

    def remove_event_handler(self, cb, event=None):
        # Telethon：event=None 时移除该 callback 注册的所有事件
        self.handlers = [h for h in self.handlers if h is not cb]

    async def get_input_entity(self, who):
        return "peer"

    async def get_entity(self, peer):
        return SimpleNamespace(id=self.bot_id)

    async def send_message(self, peer, text):
        self.sent.append(text)
        if text.startswith("/start"):
            push = self.replies
        else:
            push = self.replies_after_answer   # 键盘按钮点击后 bot 的回执
        for reply in push:
            for h in list(self.handlers):
                await h(SimpleNamespace(message=reply))

    async def get_messages(self, peer, limit=6):
        return []

    def __call__(self, request):
        # GetBotCallbackAnswerRequest → 立即回执
        class _Awaitable:
            def __init__(self, text):
                self.text = text

            def __await__(self):
                async def _ret():
                    return SimpleNamespace(message=self.text)
                return _ret().__await__()
        self.callbacks.append(request)
        return _Awaitable(self.callback_text)


class TestLinkVerifyClaimer(unittest.IsolatedAsyncioTestCase):
    async def test_not_whitelisted_never_sends_start(self):
        client = _FakeClient(replies=[_quiz_msg()])
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset({999}), frozenset())):
            r = await LinkVerifyClaimer(client).claim("xhft", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "link_verify_not_allowed")
        self.assertEqual(client.sent, [])          # 绝不发 /start
        self.assertEqual(client.handlers, [])      # handler 已清理

    async def test_full_flow_inline_callback(self):
        quiz = _quiz_msg(buttons=[
            _btn(data="c1", text="2696"), _btn(data="c2", text="3375"),
            _btn(data="c3", text="3146"), _btn(data="c4", text="7216"),
            _btn(data="c5", text="9566"), _btn(data="c6", text="2318")])
        client = _FakeClient(replies=[quiz])
        client.callback_text = "🎉 领取成功 8.88 USDT"
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset({BOT_ID}), frozenset())):
            r = await LinkVerifyClaimer(client).claim("xhft", START, {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "8.88 USDT")
        self.assertEqual(client.sent, [f"/start {START}"])
        self.assertEqual(len(client.callbacks), 1)
        self.assertEqual(client.callbacks[0].data, b"c4")
        self.assertEqual(client.handlers, [])

    async def test_reply_keyboard_sends_button_text(self):
        quiz = _quiz_msg(buttons=[
            _btn(data=None, text="2696"), _btn(data=None, text="7216")])
        # 键盘按钮无 callback → 发送答案文本，bot 回一条到账回执
        client = _FakeClient(
            replies=[quiz],
            replies_after_answer=[_quiz_msg(text="🎉 领取成功 3.20 USDT")])
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset({BOT_ID}), frozenset())):
            r = await LinkVerifyClaimer(client).claim("xhft", START, {})
        self.assertIn("7216", client.sent)
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "3.20 USDT")
        self.assertEqual(client.handlers, [])

    async def test_answer_not_in_options_gives_up(self):
        quiz = _quiz_msg(buttons=[_btn(data="c1", text="1111"),
                                 _btn(data="c2", text="2222")])
        client = _FakeClient(replies=[quiz])
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset({BOT_ID}), frozenset())):
            r = await LinkVerifyClaimer(client).claim("xhft", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "answer_not_in_options")
        self.assertEqual(len(client.callbacks), 0)
        self.assertEqual(client.sent, [f"/start {START}"])

    async def test_username_whitelist_works(self):
        quiz = _quiz_msg(buttons=[_btn(data="c1", text="7216")])
        client = _FakeClient(replies=[quiz])
        client.callback_text = "领取成功 1.00 U"
        with patch.object(link_verify_policy, "load_whitelist",
                          return_value=(frozenset(), frozenset({"xhft"}))):
            r = await LinkVerifyClaimer(client).claim("@xhft", START, {})
        self.assertTrue(r.ok)
        self.assertEqual(client.sent, [f"/start {START}"])


if __name__ == "__main__":
    unittest.main()
