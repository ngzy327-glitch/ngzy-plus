"""emoji 映射异常：算出的答案不在按钮里 / 回执提示验证错误时弃领，
并把红包消息链接通过通知机器人推给管理员（全局去重、绝不盲点按钮）。
"""
import inspect
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import cache, notifier
from core.claimers import captcha
from core.grabber import OKPayGrabber
from core.notifier import message_link, notify_emoji_issue

CHAT = -1004396758074
MSG = 12345
ADMIN = 8229799375


class NotifierHelpers(unittest.IsolatedAsyncioTestCase):
    def test_message_link(self):
        self.assertEqual(message_link(CHAT, MSG),
                         "https://t.me/c/4396758074/12345")
        self.assertIn("tg://openmessage", message_link(-456, 7))
        self.assertIsNone(message_link(0, MSG))

    async def test_dedup_blocks_second_push(self):
        with patch.object(cache, "setnx", new=AsyncMock(return_value=False)), \
             patch.object(notifier, "emoji_issue_channel",
                          new=AsyncMock(return_value=("tok", ADMIN))), \
             patch.object(notifier, "broadcast_channel", new=AsyncMock()) as bc:
            ok = await notify_emoji_issue(CHAT, MSG, expr="1+1=?", answer="2")
        self.assertFalse(ok)
        bc.assert_not_awaited()

    async def test_push_contains_link_answer_and_hint(self):
        with patch.object(cache, "setnx", new=AsyncMock(return_value=True)), \
             patch.object(notifier, "emoji_issue_channel",
                          new=AsyncMock(return_value=("tok", ADMIN))), \
             patch.object(notifier, "broadcast_channel",
                          new=AsyncMock(return_value=True)) as bc:
            ok = await notify_emoji_issue(
                CHAT, MSG, expr="425 + 309 = ?", answer="734",
                options=["700", "800"], reason="算出的答案不在按钮选项中")
        self.assertTrue(ok)
        args = bc.await_args.args          # broadcast_channel(token, uid, text, buttons)
        self.assertEqual(args[1], ADMIN)
        self.assertIn("https://t.me/c/4396758074/12345", args[2])
        self.assertIn("734", args[2])
        self.assertIn("Emoji 映射库", args[2])
        self.assertIn("重领", args[2])
        self.assertEqual(args[3][0]["url"], message_link(CHAT, MSG))

    async def test_no_channel_config_skips(self):
        with patch.object(cache, "setnx", new=AsyncMock(return_value=True)), \
             patch.object(notifier, "emoji_issue_channel",
                          new=AsyncMock(return_value=("", None))), \
             patch.object(notifier, "broadcast_channel", new=AsyncMock()) as bc:
            ok = await notify_emoji_issue(CHAT, MSG)
        self.assertFalse(ok)
        bc.assert_not_awaited()


class FakeClient:
    def __init__(self, reply=""):
        self.reply = reply
        self.requests = []

    async def get_input_entity(self, chat_id):
        return "input-peer"

    async def __call__(self, req):
        self.requests.append(req)
        return SimpleNamespace(message=self.reply)


class CaptchaEmojiIssue(unittest.IsolatedAsyncioTestCase):
    """弃领判定：不点按钮、不重试、不可被 AI 兜底接管。"""

    def _client(self, reply=""):
        return captcha.CaptchaClaimer(FakeClient(reply))

    def _cache_patches(self, answer=None):
        return (patch.object(cache, "get", new=AsyncMock(return_value=answer)),
                patch.object(cache, "set", new=AsyncMock()),
                patch.object(cache, "delete", new=AsyncMock()))

    async def test_answer_not_in_options_abandons(self):
        c = self._client()
        p1, p2, p3 = self._cache_patches()
        with p1, p2, p3, \
             patch.object(captcha, "notify_emoji_issue",
                          new=AsyncMock(return_value=True)) as alert:
            r = await c.claim_fast(CHAT, MSG, "425 + 309 = ?",
                                   [("700", b"a"), ("800", b"b")], {})
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "emoji_map_missing")
        self.assertEqual(c.client.requests, [])       # 绝不盲点按钮
        alert.assert_awaited_once()
        self.assertEqual(alert.await_args.kwargs["answer"], "734")
        self.assertIn("不在按钮", alert.await_args.kwargs["reason"])

    async def test_wrong_feedback_abandons_without_reidentify(self):
        c = self._client(reply="答案错误，请重试")
        p1, p2, p3 = self._cache_patches(answer="734")
        with p1, p2, p3, \
             patch.object(captcha, "notify_emoji_issue",
                          new=AsyncMock(return_value=True)) as alert:
            tm = {}
            r = await c.claim_fast(CHAT, MSG, "425 + 309 = ?",
                                   [("734", b"a"), ("735", b"b")], tm)
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "emoji_map_missing")
        self.assertNotIn("wrong_captcha", tm)         # 不再触发重新识别重试
        self.assertEqual(len(c.client.requests), 1)
        alert.assert_awaited_once()

    async def test_normal_answer_still_clicks(self):
        c = self._client(reply="恭喜 领取了 10 USDT")
        p1, p2, p3 = self._cache_patches()
        with p1, p2, p3, \
             patch.object(captcha, "notify_emoji_issue",
                          new=AsyncMock(return_value=True)) as alert:
            r = await c.claim_fast(CHAT, MSG, "1 + 1 = ?",
                                   [("2", b"a"), ("3", b"b")], {})
        self.assertTrue(r.ok)
        self.assertEqual(len(c.client.requests), 1)
        alert.assert_not_awaited()

    def test_grabber_skips_ai_fallback(self):
        src = inspect.getsource(OKPayGrabber._run_callback_fast)
        self.assertIn("emoji_map_missing", src)


if __name__ == "__main__":
    unittest.main()
