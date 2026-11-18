"""批量发言：群链接解析、单号发送错误映射、任务权限与执行流。"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from telethon.errors import (ChannelPrivateError, ChatWriteForbiddenError,
                             FloodWaitError, SlowModeWaitError,
                             UsernameNotOccupiedError)

from backend.routers import speak
from backend.routers.speak import SpeakError, parse_group_target


class ParseGroupTarget(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_group_target("@my_group"), "my_group")
        self.assertEqual(parse_group_target("my_group"), "my_group")
        self.assertEqual(parse_group_target("https://t.me/my_group"), "my_group")
        self.assertEqual(parse_group_target("t.me/my_group?x=1"), "my_group")
        self.assertEqual(parse_group_target("t.me/my_group/123"), "my_group")

    def test_numeric_id(self):
        self.assertEqual(parse_group_target("-1001234567890"), "-1001234567890")
        self.assertEqual(parse_group_target("123456789"), "123456789")

    def test_invalid(self):
        for raw in ("", "  ", "@ab", "@has space", "https://t.me/+Hash",
                    "t.me/joinchat/Hash", "https://t.me/c/123/88", "t.me/",
                    "中文群组名"):
            self.assertIsNone(parse_group_target(raw), raw)


class SpeakOne(unittest.IsolatedAsyncioTestCase):
    async def test_sent(self):
        client = AsyncMock()
        entity = type("E", (), {"title": "测试群"})()
        client.get_entity.return_value = entity
        r = await speak._speak_one(client, "my_group", "hello")
        self.assertEqual(r["status"], "sent")
        self.assertEqual(r["title"], "测试群")
        client.send_message.assert_awaited_once_with(entity, "hello")

    async def test_numeric_id_not_member(self):
        client = AsyncMock()
        client.get_entity.side_effect = ValueError("Cannot find any entity")
        r = await speak._speak_one(client, "-1001234567890", "hi")
        self.assertEqual(r["status"], "skipped")
        self.assertIn("不在该群", r["error"])
        client.get_entity.assert_awaited_once_with(-1001234567890)

    async def test_numeric_id_sent(self):
        client = AsyncMock()
        entity = type("E", (), {"title": "私有群"})()
        client.get_entity.return_value = entity
        r = await speak._speak_one(client, "-1001234567890", "hi")
        self.assertEqual(r["status"], "sent")
        client.get_entity.assert_awaited_once_with(-1001234567890)

    async def test_unknown_group(self):
        client = AsyncMock()
        client.get_entity.side_effect = UsernameNotOccupiedError(None)
        r = await speak._speak_one(client, "nope_group", "hi")
        self.assertEqual(r["status"], "invalid")

    async def test_not_member_skip(self):
        client = AsyncMock()
        client.get_entity.return_value = type("E", (), {"title": "G"})()
        client.send_message.side_effect = ChatWriteForbiddenError(None)
        r = await speak._speak_one(client, "g1234", "hi")
        self.assertEqual(r["status"], "skipped")
        self.assertIn("跳过", r["error"])

    async def test_channel_private_skip(self):
        client = AsyncMock()
        client.get_entity.return_value = type("E", (), {"title": "G"})()
        client.send_message.side_effect = ChannelPrivateError(None)
        r = await speak._speak_one(client, "g1234", "hi")
        self.assertEqual(r["status"], "skipped")

    async def test_flood_wait(self):
        client = AsyncMock()
        client.get_entity.return_value = type("E", (), {"title": "G"})()
        client.send_message.side_effect = FloodWaitError(None, 30)
        r = await speak._speak_one(client, "g1234", "hi")
        self.assertEqual(r["status"], "failed")
        self.assertIn("30", r["error"])

    async def test_slow_mode(self):
        client = AsyncMock()
        client.get_entity.return_value = type("E", (), {"title": "G"})()
        client.send_message.side_effect = SlowModeWaitError(None, 15)
        r = await speak._speak_one(client, "g1234", "hi")
        self.assertEqual(r["status"], "failed")
        self.assertIn("15", r["error"])


class CreateJobValidation(unittest.IsolatedAsyncioTestCase):
    async def test_bad_group(self):
        with self.assertRaises(SpeakError):
            await speak.create_speak_job(user_id=1, is_admin=True,
                account_ids=[1], group="https://t.me/+Hash", text="hi")

    async def test_empty_text(self):
        with self.assertRaises(SpeakError):
            await speak.create_speak_job(user_id=1, is_admin=True,
                account_ids=[1], group="@g1234", text="   ")

    async def test_no_accounts(self):
        with self.assertRaises(SpeakError):
            await speak.create_speak_job(user_id=1, is_admin=True,
                account_ids=[], group="@g1234", text="hi")


class DelayClamp(unittest.IsolatedAsyncioTestCase):
    async def test_clamp(self):
        captured = {}

        async def fake_run(job, accs, username, text, delay):
            captured["delay"] = delay
            job["state"] = "done"

        acc = type("A", (), {"id": 1, "name": "甲", "phone": "p"})()

        class FakeSession:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                pass
            async def execute(self, q):
                return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda self: [acc]})()})()

        with patch.object(speak, "SessionLocal", side_effect=lambda: FakeSession()), \
             patch.object(speak, "_run_speak_job", new=fake_run):
            job = await speak.create_speak_job(user_id=1, is_admin=True,
                account_ids=[1], group="@g1234", text="hi", delay=99)
            self.assertEqual(job["delay"], 10.0)
            job2 = await speak.create_speak_job(user_id=1, is_admin=True,
                account_ids=[1], group="@g1234", text="hi", delay=0.01)
            self.assertEqual(job2["delay"], 0.1)
            job3 = await speak.create_speak_job(user_id=1, is_admin=True,
                account_ids=[1], group="@g1234", text="hi", delay=2.5)
            self.assertEqual(job3["delay"], 2.5)


class RunJob(unittest.IsolatedAsyncioTestCase):
    async def test_worker_mixed_results(self):
        acc1 = type("A", (), {"id": 1, "name": "甲", "phone": "p1"})()
        acc2 = type("A", (), {"id": 2, "name": "乙", "phone": "p2"})()
        job = {"accounts": [], "done": 0, "state": "running"}
        side_effects = [
            {"status": "sent", "title": "G", "error": ""},
            {"status": "skipped", "title": "G", "error": "不在该群"},
        ]

        class G:
            client = type("C", (), {"is_connected": lambda self: True})()
        with patch.object(speak.runner, "grabber", side_effect=lambda i: G()), \
             patch.object(speak, "_speak_one", new=AsyncMock(side_effect=side_effects)), \
             patch("asyncio.sleep", new=AsyncMock()):
            await speak._run_speak_job(job, [acc1, acc2], "g1234", "hi", 3.0)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["done"], 2)
        self.assertEqual([a["status"] for a in job["accounts"]], ["sent", "skipped"])


class SpeakBotWizard(unittest.IsolatedAsyncioTestCase):
    """控制 bot 向导：/speak 出账号面板、点选、下一步、群链接、内容、确认。"""

    def _bot(self):
        from backend import speak_bot
        sent = []

        async def fake_send(method, **kw):
            sent.append((method, kw))
            return {"ok": True}

        bot = speak_bot.SpeakBot(fake_send, {8229799375})
        return bot, sent

    async def test_flow(self):
        from backend import speak_bot

        async def fake_accounts():
            return [{"id": 1, "name": "甲", "mine": True, "connected": True},
                    {"id": 2, "name": "乙", "mine": False, "connected": False}]

        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            update = {"message": {"from": {"id": 8229799375},
                                  "chat": {"type": "private", "id": 8229799375},
                                  "text": "/speak"}}
            await bot.handle(update)
            kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertIn("甲", kb[0][0]["text"])
            self.assertTrue(kb[0][0]["callback_data"].startswith("sp:t:"))

            uid = 8229799375
            f = bot.forms[uid]
            f.selected = {1}
            await bot._callback(uid, "sp:done", 10)
            self.assertEqual(f.stage, "group")

            await bot._callback(uid, "sp:t:2", 10)  # 非 accounts 阶段点账号无效
            f.group = "test_group"
            await bot.ask_text(uid, f)
            self.assertEqual(f.stage, "text")

            f.text = "hello"
            await bot.ask_delay(uid, f)
            self.assertEqual(f.stage, "delay")
            kbd = sent[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertEqual(kbd[0][0]["callback_data"], "sp:d:0.5")

            await bot._callback(uid, "sp:d:2.5", 10)
            self.assertEqual(f.stage, "confirm")
            self.assertEqual(f.delay, 2.5)
            kb2 = sent[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertEqual(kb2[0][0]["callback_data"], "sp:go")

    async def test_unauthorized_ignored(self):
        bot, sent = self._bot()
        update = {"message": {"from": {"id": 123},
                              "chat": {"type": "private", "id": 123},
                              "text": "/speak"}}
        await bot.handle(update)
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
