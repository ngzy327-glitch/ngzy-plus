"""批量加群：可复用任务引擎 + Telegram bot /join 向导。"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from backend import speak_bot
from backend.routers import join as J
from backend.routers.join import JoinError, _parse_targets, create_join_job, get_join_job

UID = 8229799375
ACC = type("A", (), {"id": 1, "name": "甲", "phone": "p", "owner_id": 1})()


class _Scalars:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return _Scalars(self.rows)


class FakeSession:
    rows = [ACC]
    queries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def execute(self, q):
        type(self).queries.append(q)
        return _Result(type(self).rows)


def fake_session_factory():
    return lambda: FakeSession()


class ParseTargets(unittest.TestCase):
    def test_forms(self):
        out = _parse_targets("@group_a\nhttps://t.me/group_b\nt.me/+Hash123\n+Hash456\n# 注释\n\n@group_a")
        kinds = [k for _, k, _ in out]
        vals = [v for _, _, v in out]
        self.assertEqual(len(out), 4)  # 去重
        self.assertEqual(kinds, ["username", "username", "invite", "invite"])
        self.assertEqual(vals, ["group_a", "group_b", "Hash123", "Hash456"])


class CreateJoinJob(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.queries = []
        FakeSession.rows = [ACC]

    def _patches(self):
        return (
            patch.object(J, "SessionLocal", side_effect=fake_session_factory()),
            patch.object(J, "_run_join_job", new=AsyncMock()),
        )

    async def test_no_targets(self):
        p1, p2 = self._patches()
        with p1, p2:
            with self.assertRaises(JoinError) as e:
                await create_join_job(user_id=1, is_admin=True,
                                      account_ids=[1], text="   \n# 只有注释", delay=2)
            self.assertIn("没有可识别", str(e.exception))

    async def test_no_accounts(self):
        p1, p2 = self._patches()
        with p1, p2:
            with self.assertRaises(JoinError):
                await create_join_job(user_id=1, is_admin=True,
                                      account_ids=[], text="@g1234", delay=2)

    async def test_too_many_targets(self):
        p1, p2 = self._patches()
        with p1, p2:
            with self.assertRaises(JoinError):
                await create_join_job(user_id=1, is_admin=True,
                                      account_ids=[1], text="\n".join(f"@g{i:04d}" for i in range(201)))

    async def test_delay_clamp(self):
        p1, p2 = self._patches()
        with p1, p2:
            j1 = await create_join_job(user_id=1, is_admin=True, account_ids=[1],
                                       text="@g1234", delay=99)
            self.assertEqual(j1["delay"], 10.0)
            j2 = await create_join_job(user_id=1, is_admin=True, account_ids=[1],
                                       text="@g1234", delay=0.01)
            self.assertEqual(j2["delay"], 0.5)
            j3 = await create_join_job(user_id=1, is_admin=True, account_ids=[1],
                                       text="@g1234", delay=2.5)
            self.assertEqual(j3["delay"], 2.5)

    async def test_creates_job(self):
        p1, p2 = self._patches()
        with p1, p2:
            job = await create_join_job(user_id=1, is_admin=True, account_ids=[1, 1],
                                        text="@g1234\nt.me/+Hash", delay=2)
            self.assertEqual(job["total"], 2)
            self.assertEqual(job["targets"], ["@g1234", "t.me/+Hash"])
            self.assertEqual(job["state"], "running")
            self.assertTrue(get_join_job(job["id"], user_id=1, is_admin=True))

    async def test_subaccount_scope(self):
        p1, p2 = self._patches()
        with p1, p2:
            await create_join_job(user_id=7, is_admin=False, account_ids=[1], text="@g1234")
            where = str(FakeSession.queries[-1]).split("WHERE", 1)[-1]
            self.assertIn("accounts.owner_id", where)

    async def test_admin_no_scope(self):
        p1, p2 = self._patches()
        with p1, p2:
            await create_join_job(user_id=7, is_admin=True, account_ids=[1], text="@g1234")
            where = str(FakeSession.queries[-1]).split("WHERE", 1)[-1]
            self.assertNotIn("accounts.owner_id", where)


class GetJoinJob(unittest.TestCase):
    def test_owner_scope(self):
        J._JOBS["x"] = {"id": "x", "owner_id": 5, "state": "done"}
        try:
            self.assertIsNone(get_join_job("x", user_id=6, is_admin=False))
            self.assertIsNotNone(get_join_job("x", user_id=5, is_admin=False))
            self.assertIsNotNone(get_join_job("x", user_id=99, is_admin=True))
            self.assertIsNone(get_join_job("missing", user_id=5, is_admin=True))
        finally:
            J._JOBS.pop("x", None)


class JoinBotWizard(unittest.IsolatedAsyncioTestCase):
    def _bot(self):
        sent = []

        async def fake_send(method, **kw):
            sent.append((method, kw))
            return {"ok": True}

        return speak_bot.SpeakBot(fake_send, {UID}), sent

    @staticmethod
    async def fake_accounts():
        return [{"id": 1, "name": "甲", "mine": True, "connected": True},
                {"id": 2, "name": "乙", "mine": False, "connected": False}]

    @staticmethod
    def msg(text):
        return {"message": {"from": {"id": UID},
                            "chat": {"type": "private", "id": UID}, "text": text}}

    async def test_join_full_flow(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=self.fake_accounts):
            await bot.handle(self.msg("/join"))
            f = bot.forms[UID]
            self.assertEqual(f.mode, "join")
            self.assertIn("批量加群", sent[-1][1]["text"])
            f.selected = {1}
            await bot._callback(UID, "sp:done", 10)
            self.assertEqual(f.stage, "links")

            await bot.handle(self.msg("@group_a\nt.me/+Hash123"))
            self.assertEqual(f.stage, "delay")
            self.assertIn("t.me/+Hash123", f.links)

            await bot._callback(UID, "sp:d:2", 10)
            self.assertEqual(f.stage, "confirm")
            self.assertEqual(f.delay, 2.0)
            text = sent[-1][1]["text"]
            self.assertIn("确认批量加群", text)
            self.assertIn("2 个", text)
            kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertEqual(kb[0][0]["callback_data"], "sp:go")

    async def test_join_with_arg_skips_links(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=self.fake_accounts):
            await bot.handle(self.msg("/join t.me/+AbCd"))
            f = bot.forms[UID]
            self.assertEqual(f.links, "t.me/+AbCd")
            f.selected = {1}
            await bot._callback(UID, "sp:done", 10)
            self.assertEqual(f.stage, "delay")

    async def test_start_menu(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=self.fake_accounts):
            await bot.handle(self.msg("/start"))
            kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertEqual([b["callback_data"] for b in kb[0]],
                             ["sp:menu:speak", "sp:menu:join"])
            await bot._callback(UID, "sp:menu:join", 10)
            self.assertEqual(bot.forms[UID].mode, "join")

    async def test_speak_still_works(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=self.fake_accounts):
            await bot.handle(self.msg("/speak"))
            f = bot.forms[UID]
            self.assertEqual(f.mode, "speak")
            f.selected = {1}
            await bot._callback(UID, "sp:done", 10)
            self.assertEqual(f.stage, "group")

    async def test_execute_join(self):
        bot, sent = self._bot()
        created = {"id": "j1", "total": 2, "targets": ["@g1234"]}
        maker = AsyncMock(return_value=created)
        report = AsyncMock()
        with patch.object(speak_bot, "list_accounts", new=self.fake_accounts), \
             patch.object(speak_bot, "create_join_job", new=maker), \
             patch.object(bot, "_report_join", new=report):
            await bot.handle(self.msg("/join @g1234"))
            f = bot.forms[UID]
            f.selected = {1, 2}
            await bot._callback(UID, "sp:done", 10)
            await bot._callback(UID, "sp:d:2", 10)
            await bot._callback(UID, "sp:go", 10)
            self.assertNotIn(UID, bot.forms)
            maker.assert_awaited_once()
            kw = maker.await_args.kwargs
            self.assertEqual(kw["text"], "@g1234")
            self.assertEqual(kw["account_ids"], [1, 2])
            self.assertEqual(kw["delay"], 2.0)
            self.assertIn("加群任务已提交", " ".join(x.get("text", "") for _, x in sent))

    async def test_report_join(self):
        bot, sent = self._bot()
        done_job = {
            "id": "j1", "state": "done", "targets": ["@g1234"], "accounts": [
                {"account_id": 1, "account_name": "甲", "status": "done", "items": [
                    {"raw": "@g1234", "status": "joined", "title": "测试群", "error": ""}]},
                {"account_id": 2, "account_name": "乙", "status": "done", "items": [
                    {"raw": "@g1234", "status": "already", "title": "测试群", "error": ""}]},
            ],
        }
        with patch.object(speak_bot, "get_join_job", return_value=done_job), \
             patch("asyncio.sleep", new=AsyncMock()):
            await bot._report_join(UID, "j1")
        texts = " ".join(kw.get("text", "") for _, kw in sent)
        self.assertIn("新加入 1", texts)
        self.assertIn("已在群 1", texts)
        self.assertIn("测试群", texts)

    async def test_unauthorized_ignored(self):
        bot, sent = self._bot()
        await bot.handle({"message": {"from": {"id": 123},
                                      "chat": {"type": "private", "id": 123},
                                      "text": "/join"}})
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
