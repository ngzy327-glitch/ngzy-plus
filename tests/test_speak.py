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


if __name__ == "__main__":
    unittest.main()
