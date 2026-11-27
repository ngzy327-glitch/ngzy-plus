"""控制 bot「@机器人 注册 <@机器人 / 邀请链接>」指令与批量注册任务引擎回归。"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import speak_bot
from backend.routers import register as R
from backend.routers.register import (RegisterError, create_register_job,
                                      get_register_job, parse_register_targets)
from backend.speak_bot import (group_help, parse_mention_directive,
                               parse_register_directive)

UID = 8229799375
G1 = -1001234567890
ACC = type("A", (), {"id": 1, "name": "甲", "phone": "p", "owner_id": 1})()


async def fake_accounts():
    return [{"id": 1, "name": "甲", "mine": True, "connected": True},
            {"id": 2, "name": "乙", "mine": False, "connected": False}]


class _Scalars:
    def __init__(self, rows): self.rows = rows
    def all(self): return self.rows


class _Result:
    def __init__(self, rows): self.rows = rows
    def scalars(self): return _Scalars(self.rows)


class FakeSession:
    rows = [ACC]
    queries = []

    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def execute(self, q):
        type(self).queries.append(q)
        return _Result(type(self).rows)


def fake_session_factory():
    return lambda: FakeSession()


class TargetParsers(unittest.TestCase):
    def test_target_forms(self):
        out = parse_register_targets(
            "@snapex_game\n"
            "https://t.me/snapex_game?start=hb_qzuwsggf_eratxw4d\n"
            "t.me/other_bot\n# 注释\n@snapex_game")
        self.assertEqual([(b, s) for _, b, s in out],
                         [("snapex_game", ""),
                          ("snapex_game", "hb_qzuwsggf_eratxw4d"),
                          ("other_bot", "")])

    def test_directive(self):
        r = parse_register_directive(
            "间隔：3\n@snapex_game\nhttps://t.me/foo_bot?start=abc")
        self.assertEqual(r["count"], 2)
        self.assertEqual(r["delay"], 3.0)
        self.assertFalse(r["error"])

    def test_directive_errors(self):
        self.assertIn("没有可识别", parse_register_directive("")["error"])
        self.assertIn("0.5~10", parse_register_directive("间隔：0.1\n@bot")["error"])

    def test_mention_verb(self):
        self.assertEqual(
            parse_mention_directive("@kongzhitai1bot 注册 @snapex_game",
                                    "kongzhitai1bot"),
            ("register", "@snapex_game"))
        self.assertEqual(
            parse_mention_directive("@kongzhitai1bot 开户 t.me/foo_bot?start=x",
                                    "kongzhitai1bot")[0], "register")

    def test_help_lists_register(self):
        self.assertIn("注册", group_help("kongzhitai1bot"))
        self.assertIn("/register", group_help("kongzhitai1bot"))


class RegisterEngine(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.queries = []
        FakeSession.rows = [ACC]

    def _patches(self):
        self.run_mock = AsyncMock()
        return (patch.object(R, "SessionLocal", side_effect=fake_session_factory()),
                patch.object(R, "_run_register_job", new=self.run_mock))

    async def test_no_targets(self):
        p1, p2 = self._patches()
        with p1, p2, self.assertRaises(RegisterError):
            await create_register_job(user_id=1, is_admin=True,
                                      account_ids=[1], text="  \n# 注释")

    async def test_no_accounts(self):
        p1, p2 = self._patches()
        with p1, p2, self.assertRaises(RegisterError):
            await create_register_job(user_id=1, is_admin=True,
                                      account_ids=[], text="@snapex_game")

    async def test_creates_job(self):
        p1, p2 = self._patches()
        with p1, p2:
            job = await create_register_job(
                user_id=1, is_admin=True, account_ids=[1],
                text="@snapex_game\nhttps://t.me/foo_bot?start=abc", delay=2)
        self.assertEqual(job["state"], "running")
        self.assertEqual(job["total"], 2)
        self.assertEqual(job["targets"],
                         ["@snapex_game", "https://t.me/foo_bot?start=abc"])
        self.run_mock.assert_called_once()
        self.assertEqual(get_register_job(job["id"], user_id=1, is_admin=True), job)


class FakeRegisterClient:
    def __init__(self, replies=(), fail_entity=False, fail_send=False):
        self.replies = list(replies)
        self.handlers = []
        self.sent = []
        self.fail_entity = fail_entity
        self.fail_send = fail_send

    async def get_entity(self, v):
        if self.fail_entity:
            raise ValueError("bad username")
        return SimpleNamespace(id=8909006119)

    async def get_input_entity(self, e): return "peer"

    def add_event_handler(self, h, ev): self.handlers.append(h)

    def remove_event_handler(self, h):
        if h in self.handlers:
            self.handlers.remove(h)

    async def send_message(self, entity, text):
        self.sent.append(text)
        if self.fail_send:
            raise RuntimeError("send failed")
        for r in self.replies:
            await self.handlers[-1](
                SimpleNamespace(message=SimpleNamespace(text=r)))


class RegisterOne(unittest.IsolatedAsyncioTestCase):
    async def test_sends_start_with_invite(self):
        c = FakeRegisterClient(["👋 注册成功，欢迎！"])
        it = await R._register_one(c, "https://t.me/foo_bot?start=abc",
                                   "foo_bot", "abc")
        self.assertEqual(it["status"], "sent")
        self.assertEqual(c.sent, ["/start abc"])
        self.assertIn("注册成功", it["reply"])
        self.assertEqual(c.handlers, [])

    async def test_plain_username_sends_bare_start(self):
        c = FakeRegisterClient([])
        it = await R._register_one(c, "@foo_bot", "foo_bot", "")
        self.assertEqual(c.sent, ["/start"])
        self.assertEqual(it["status"], "sent")

    async def test_progress_reply_ignored(self):
        c = FakeRegisterClient(["✅ 验证通过，正在抢……", "🧧 抢到了！$1.15"])
        it = await R._register_one(c, "@foo_bot", "foo_bot", "hb_x")
        self.assertEqual(it["status"], "sent")
        self.assertIn("抢到了", it["reply"])

    async def test_invalid_bot(self):
        c = FakeRegisterClient(fail_entity=True)
        it = await R._register_one(c, "@nope", "nope", "")
        self.assertEqual(it["status"], "invalid")

    async def test_send_failure(self):
        c = FakeRegisterClient(fail_send=True)
        it = await R._register_one(c, "@foo_bot", "foo_bot", "")
        self.assertEqual(it["status"], "failed")
        self.assertEqual(c.handlers, [])


class _Harness(unittest.IsolatedAsyncioTestCase):
    def _bot(self, groups=None, username="kongzhitai1bot"):
        sent = []

        async def fake_send(method, **kw):
            sent.append((method, kw))
            return {"ok": True}

        bot = speak_bot.SpeakBot(fake_send, {UID},
                                 groups={G1} if groups is None else groups,
                                 username=username)
        return bot, sent

    @staticmethod
    def msg(text, chat_type="group", chat_id=G1, sender=UID):
        return {"message": {"from": {"id": sender},
                            "chat": {"type": chat_type, "id": chat_id},
                            "text": text}}

    @staticmethod
    def cb(data, chat_id=G1, sender=UID, message_id=77):
        return {"callback_query": {
            "id": "cb1", "from": {"id": sender}, "data": data,
            "message": {"message_id": message_id,
                        "chat": {"type": "group", "id": chat_id}}}}


class GroupRegisterCommands(_Harness):
    async def test_mention_quick_confirm(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg(
                "@kongzhitai1bot 注册 @snapex_game\n"
                "https://t.me/foo_bot?start=hb_x"))
        f = bot.forms[G1]
        self.assertEqual(f.mode, "register")
        self.assertEqual(f.stage, "confirm")
        self.assertIn("批量注册", sent[-1][1]["text"])
        self.assertIn("目标机器人", sent[-1][1]["text"])
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn("sp:go", [b["callback_data"] for row in kb for b in row])
        self.assertIn("sp:ga", [b["callback_data"] for row in kb for b in row])

    async def test_slash_register(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/register @snapex_game"))
        self.assertEqual(bot.forms[G1].mode, "register")
        self.assertIn("批量注册", sent[-1][1]["text"])

    async def test_invalid_target_replies_error(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("@kongzhitai1bot 注册 随便写点什么"))
        self.assertIn("没有可识别的机器人", sent[-1][1]["text"])
        self.assertNotIn(G1, bot.forms)

    async def test_normal_chat_still_silent(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("大家好，今天天气不错"))
        self.assertEqual(sent, [])

    async def test_confirm_submits_job(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 注册 @snapex_game"))
        job = {"id": "j1", "state": "running", "targets": ["@snapex_game"],
               "total": 1, "accounts": []}
        with patch.object(speak_bot, "create_register_job",
                          new=AsyncMock(return_value=job)), \
             patch.object(speak_bot.SpeakBot, "_report_register",
                          new=AsyncMock()) as report:
            await bot.handle(self.cb("sp:go"))
        self.assertIn("注册任务已提交", sent[-1][1]["text"])
        self.assertNotIn(G1, bot.forms)
        report.assert_called_once()

    async def test_report_summarizes(self):
        bot, sent = self._bot()
        job = {"id": "j1", "state": "done", "targets": ["@snapex_game"],
               "total": 2, "accounts": [
                   {"account_id": 1, "account_name": "甲", "status": "done",
                    "items": [
                        {"raw": "@snapex_game", "bot": "snapex_game",
                         "start": "hb_x", "status": "sent",
                         "reply": "🧧 抢到了！$1.15", "error": "", "command": ""},
                        {"raw": "@bad", "bot": "bad", "start": "",
                         "status": "invalid", "reply": "",
                         "error": "找不到机器人", "command": ""}]},
               ]}
        with patch.object(speak_bot, "get_register_job", return_value=job):
            await asyncio.wait_for(bot._report_register(UID, "j1"), 6)
        head = sent[0][1]["text"]
        self.assertIn("批量注册完成", head)
        self.assertIn("已发送 1", head)
        self.assertIn("机器人无效 1", head)


if __name__ == "__main__":
    unittest.main()
