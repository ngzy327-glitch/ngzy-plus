"""固定格式（明文）验证码红包：无需计算、不共享答案缓存、失败不误报 emoji 映射告警。

回归案例（2026-11-27）：红包 bot 编辑同一条消息轮换验证码（6402 → 9130），
答案缓存只按 chat:msg 存，旧答案 6402 被复用到新验证码上，按钮里明明有
9130 却拿 6402 去匹配，触发「Emoji 映射异常」误报告警。
"""
import inspect
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import cache
from core.claimers import captcha
from core.grabber import OKPayGrabber

CHAT = -1004445811079
MSG = 1311

# 用户反馈的那个红包的真实按钮选项
OPTIONS = [("2310", b"a"), ("5569", b"b"), ("7888", b"c"),
           ("5035", b"d"), ("9130", b"e"), ("7412", b"f")]


class FakeClient:
    def __init__(self, reply=""):
        self.reply = reply
        self.requests = []

    async def get_input_entity(self, chat_id):
        return "input-peer"

    async def __call__(self, req):
        self.requests.append(req)
        return SimpleNamespace(message=self.reply)


class PlainCaptcha(unittest.IsolatedAsyncioTestCase):
    def _bot(self, reply="恭喜 领取了 8888 CNY", cached=None):
        client = FakeClient(reply)
        c = captcha.CaptchaClaimer(client)
        patches = (
            patch.object(cache, "get", new=AsyncMock(return_value=cached)),
            patch.object(cache, "set", new=AsyncMock()),
            patch.object(cache, "delete", new=AsyncMock()),
            patch.object(captcha, "notify_emoji_issue",
                         new=AsyncMock(return_value=True)),
        )
        return c, client, patches

    async def test_plain_ignores_stale_cache(self):
        """缓存里是上一轮换的 6402，仍必须用文案里的 9130 点按钮。"""
        c, client, ps = self._bot(cached="6402")
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r = await c.claim_fast(CHAT, MSG, "9130", OPTIONS, {})
        self.assertTrue(r.ok)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(client.requests[0].data, b"e")   # 9130 对应按钮
        alert.assert_not_awaited()

    async def test_plain_never_touches_answer_cache(self):
        """明文验证码不读不写答案缓存（expr 自带答案，共享没有意义且会串）。"""
        c, client, ps = self._bot(cached="6402")
        with ps[0] as g, ps[1] as s, ps[2], ps[3]:
            r = await c.claim_fast(CHAT, MSG, "9130", OPTIONS, {})
        self.assertTrue(r.ok)
        g.assert_not_awaited()
        s.assert_not_awaited()

    async def test_plain_mismatch_is_silent(self):
        """按钮里没有该固定验证码 → 静默弃领，不盲点、不推 emoji 映射告警。"""
        c, client, ps = self._bot()
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r = await c.claim_fast(CHAT, MSG, "9130",
                                   [("1111", b"a"), ("2222", b"b")], {})
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "plain_captcha_mismatch")
        self.assertEqual(client.requests, [])
        alert.assert_not_awaited()

    async def test_plain_wrong_reply_is_silent(self):
        """固定验证码被回执判错：照样弃领，但不误报「emoji 映射错误」。"""
        c, client, ps = self._bot(reply="答案错误，请重试")
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r = await c.claim_fast(CHAT, MSG, "9130", OPTIONS, {})
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "plain_captcha_mismatch")
        self.assertEqual(len(client.requests), 1)
        alert.assert_not_awaited()

    async def test_edited_message_rotation(self):
        """同一条消息验证码从 6402 换成 9130，两次都各点各的正确答案。"""
        c, client, ps = self._bot(reply="恭喜 领取了 8888 CNY")
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r1 = await c.claim_fast(CHAT, MSG, "6402", [("6402", b"x")], {})
            r2 = await c.claim_fast(CHAT, MSG, "9130", OPTIONS, {})
        self.assertTrue(r1.ok)
        self.assertTrue(r2.ok)
        self.assertEqual(client.requests[0].data, b"x")
        self.assertEqual(client.requests[-1].data, b"e")
        alert.assert_not_awaited()

    async def test_calc_cache_fingerprint_rejects_stale(self):
        """算式红包：缓存里是另一道算式的答案 → 不复用，重新解当前算式。"""
        c, client, ps = self._bot(reply="恭喜 领取了 10 USDT",
                                  cached="2 + 3 = ?\t5")
        with ps[0], ps[1] as s, ps[2], ps[3]:
            r = await c.claim_fast(CHAT, MSG, "1 + 1 = ?",
                                   [("2", b"a"), ("3", b"b")], {})
        self.assertTrue(r.ok)
        self.assertEqual(client.requests[0].data, b"a")   # 点是 2 不是 5
        self.assertIn("1 + 1 = ?\t2", [x.args[1] for x in s.await_args_list])

    async def test_calc_cache_reuses_same_expr(self):
        """算式红包：expr 一致才复用，且不重复写缓存。"""
        c, client, ps = self._bot(reply="恭喜 领取了 10 USDT",
                                  cached="1 + 1 = ?\t2")
        with ps[0], ps[1] as s, ps[2], ps[3]:
            r = await c.claim_fast(CHAT, MSG, "1 + 1 = ?",
                                   [("2", b"a"), ("3", b"b")], {})
        self.assertTrue(r.ok)
        self.assertEqual(client.requests[0].data, b"a")
        s.assert_not_awaited()

    async def test_calc_unsolvable_still_alerts(self):
        """算式解不出（emoji 未解码）→ 仍推补映射告警（上一轮需求不回退）。"""
        c, client, ps = self._bot()
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r = await c.claim_fast(CHAT, MSG, "🧧 + 🧧 = ?", [("2", b"a")], {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "emoji_map_missing")
        self.assertEqual(client.requests, [])
        alert.assert_awaited_once()

    async def test_calc_answer_not_in_options_still_alerts(self):
        """算出的答案不在选项里 → 仍推补映射告警。"""
        c, client, ps = self._bot()
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r = await c.claim_fast(CHAT, MSG, "425 + 309 = ?",
                                   [("700", b"a"), ("800", b"b")], {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "emoji_map_missing")
        self.assertEqual(client.requests, [])
        alert.assert_awaited_once()

    async def test_calc_wrong_reply_still_alerts(self):
        """算式红包回执答错 → 仍推补映射告警。"""
        c, client, ps = self._bot(reply="答案错误，请重试")
        with ps[0], ps[1], ps[2], ps[3] as alert:
            r = await c.claim_fast(CHAT, MSG, "425 + 309 = ?",
                                   [("734", b"a")], {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "emoji_map_missing")
        alert.assert_awaited_once()

    def test_grabber_skips_ai_fallback_for_plain(self):
        """固定验证码弃领不能被 AI 盲选按钮接管。"""
        src = inspect.getsource(OKPayGrabber._run_callback_fast)
        self.assertIn("plain_captcha_mismatch", src)

    def test_is_calc_expr(self):
        self.assertTrue(captcha._is_calc_expr("425 + 309 = ?"))
        self.assertTrue(captcha._is_calc_expr("A + B = ？"))
        for expr in ("9130", "ABC", "hsns", "6272", ""):
            self.assertFalse(captcha._is_calc_expr(expr), expr)


if __name__ == "__main__":
    unittest.main()
