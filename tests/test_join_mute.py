"""批量加群「加入后静音」：Telethon 免打扰请求、开关透传、bot 确认卡片与回报。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.tl import functions, types

from backend import speak_bot
from backend.routers import join as J
from backend.schemas import JoinBatch

UID = 8229799375
G1 = -1001234567890
ACC = SimpleNamespace(id=1, name="甲", phone="p", owner_id=1)
FAKE_META = {"chat_id": -100123, "title": "测试群", "username": "g",
             "members_count": 10, "chat_type": "group"}


class FakeClient:
    """记录 client(...) 调用；可模拟静音失败 / 已在群中。"""

    def __init__(self, *, mute_error="", raise_on=None):
        self.calls = []
        self.mute_error = mute_error
        self.raise_on = raise_on

    async def get_entity(self, val):
        return SimpleNamespace(id=123, access_hash=456, title="测试群")

    async def get_input_entity(self, chat):
        return types.InputPeerChannel(channel_id=123, access_hash=456)

    async def __call__(self, req):
        self.calls.append(req)
        if self.raise_on is not None and isinstance(
                req, (functions.channels.JoinChannelRequest,
                      functions.messages.ImportChatInviteRequest)):
            raise self.raise_on
        if isinstance(req, functions.account.UpdateNotifySettingsRequest):
            if self.mute_error:
                raise RuntimeError(self.mute_error)
            return True
        return SimpleNamespace(chats=[SimpleNamespace()])


def mute_reqs(client):
    return [c for c in client.calls
            if isinstance(c, functions.account.UpdateNotifySettingsRequest)]


class MuteRequest(unittest.IsolatedAsyncioTestCase):
    async def test_request_shape(self):
        c = FakeClient()
        ok, err = await J._mute_chat(c, object())
        self.assertTrue(ok)
        self.assertEqual(err, "")
        rs = mute_reqs(c)
        self.assertEqual(len(rs), 1)
        r = rs[0]
        self.assertIsInstance(r.peer, types.InputNotifyPeer)
        self.assertIsInstance(r.peer.peer, types.InputPeerChannel)
        self.assertFalse(r.settings.show_previews)
        self.assertGreaterEqual(r.settings.mute_until.year, 2038)
        self.assertGreater(len(bytes(r)), 0)      # 请求可正常序列化

    async def test_mute_error_captured(self):
        c = FakeClient(mute_error="rate limited")
        ok, err = await J._mute_chat(c, object())
        self.assertFalse(ok)
        self.assertIn("rate limited", err)


class JoinOneMute(unittest.IsolatedAsyncioTestCase):
    async def _join(self, client, *, mute=True, kind="username"):
        with patch.object(J, "_chat_meta", return_value=dict(FAKE_META)):
            return await J._join_one(client, "@g", kind, "g", mute=mute)

    async def test_off_by_default(self):
        c = FakeClient()
        it = await self._join(c, mute=False)
        self.assertEqual(it["status"], "joined")
        self.assertEqual(it["muted"], "")
        self.assertEqual(mute_reqs(c), [])

    async def test_mute_on_joined(self):
        c = FakeClient()
        it = await self._join(c, mute=True)
        self.assertEqual(it["status"], "joined")
        self.assertEqual(it["muted"], "ok")
        self.assertEqual(len(mute_reqs(c)), 1)

    async def test_mute_failure_does_not_break_join(self):
        c = FakeClient(mute_error="FLOOD")
        it = await self._join(c, mute=True)
        self.assertEqual(it["status"], "joined")     # 静音失败不影响加群结果
        self.assertEqual(it["muted"], "failed")
        self.assertIn("FLOOD", it["mute_error"])

    async def test_already_username_still_mutes(self):
        class Already(Exception):
            pass
        c = FakeClient(raise_on=Already())
        with patch.object(J, "UserAlreadyParticipantError", Already):
            it = await self._join(c, mute=True)
        self.assertEqual(it["status"], "already")
        self.assertEqual(it["muted"], "ok")

    async def test_already_invite_skips_mute(self):
        class Already(Exception):
            pass
        c = FakeClient(raise_on=Already())
        with patch.object(J, "UserAlreadyParticipantError", Already), \
             patch.object(J, "_chat_meta", return_value=dict(FAKE_META)):
            it = await J._join_one(c, "t.me/+Hash", "invite", "Hash", mute=True)
        self.assertEqual(it["status"], "already")
        self.assertEqual(it["muted"], "skipped")
        self.assertEqual(mute_reqs(c), [])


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

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def execute(self, q):
        return _Result(type(self).rows)


class JobMute(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.rows = [ACC]

    async def test_schema_default(self):
        self.assertFalse(JoinBatch(account_ids=[1], text="@g").mute)
        self.assertTrue(JoinBatch(account_ids=[1], text="@g", mute=True).mute)

    async def test_create_job_stores_mute(self):
        with patch.object(J, "SessionLocal", side_effect=lambda: FakeSession()), \
             patch.object(J, "_run_join_job", new=AsyncMock()):
            job = await J.create_join_job(user_id=1, is_admin=True, account_ids=[1],
                                          text="@g", mute=True)
        self.assertTrue(job["mute"])
        self.assertTrue(J.get_join_job(job["id"], user_id=1, is_admin=True)["mute"])

    async def test_run_job_passes_mute(self):
        job = {"id": "j", "state": "running", "mute": True,
               "accounts": [], "total": 0, "done": 0, "targets": ["@g"], "delay": 1}
        with patch.object(J, "_run_account", new=AsyncMock(return_value={"items": []})) as m, \
             patch.object(J, "_upsert_groups", new=AsyncMock()):
            await J._run_join_job([ACC], [("@g", "username", "g")], 1.0, job)
        self.assertTrue(m.await_args.kwargs["mute"])
        self.assertEqual(job["state"], "done")

    async def test_route_passes_mute(self):
        body = JoinBatch(account_ids=[1], text="@g", mute=True)
        user = SimpleNamespace(id=1, is_admin=True)
        with patch.object(J, "create_join_job", new=AsyncMock(
                return_value={"id": "j", "total": 1})) as m:
            r = await J.join_batch(body, user)
        self.assertTrue(m.await_args.kwargs["mute"])
        self.assertEqual(r["job_id"], "j")


class DirectiveMute(unittest.TestCase):
    def test_on_off(self):
        self.assertTrue(speak_bot.parse_join_directive("@group_a\n静音：开")["mute"])
        self.assertFalse(speak_bot.parse_join_directive("@group_a\n静音：关")["mute"])
        self.assertIn("静音", speak_bot.parse_join_directive("@group_a\n静音：也许")["error"])

    def test_mute_line_not_a_target(self):
        r = speak_bot.parse_join_directive("静音：开\n@group_a")
        self.assertEqual(r["count"], 1)
        self.assertNotIn("静音", r["links"])

    def test_speak_unaffected(self):
        r = speak_bot.parse_speak_directive("@group_a 大家好")
        self.assertEqual(r["group"], "group_a")
        self.assertEqual(r["text"], "大家好")


class BotMute(unittest.IsolatedAsyncioTestCase):
    def _bot(self):
        sent = []

        async def fake_send(method, **kw):
            sent.append((method, kw))
            return {"ok": True}

        return speak_bot.SpeakBot(fake_send, {UID}, groups={G1},
                                  username="kongzhitai1bot"), sent

    @staticmethod
    def gmsg(text):
        return {"message": {"from": {"id": UID},
                            "chat": {"type": "group", "id": G1}, "text": text}}

    @staticmethod
    def cb(data, message_id=77):
        return {"callback_query": {"id": "cb1", "from": {"id": UID}, "data": data,
                                   "message": {"message_id": message_id,
                                               "chat": {"type": "group", "id": G1}}}}

    async def _card(self, text="@kongzhitai1bot 加入 @group_a"):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=AsyncMock(
                return_value=[{"id": 1, "name": "甲", "mine": True, "connected": True}])):
            await bot.handle(self.gmsg(text))
        return bot, sent

    @staticmethod
    def _datas(sent):
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        return [b["callback_data"] for row in kb for b in row]

    async def test_card_has_mute_button(self):
        bot, sent = await self._card()
        self.assertIn("sp:gm", self._datas(sent))
        self.assertIn("加入后静音：关", sent[-1][1]["text"])

    async def test_toggle_mute_edits_in_place(self):
        bot, sent = await self._card()
        await bot._callback(G1, "sp:gm", 77)
        self.assertTrue(bot.forms[G1].mute)
        self.assertEqual(sent[-1][0], "editMessageText")   # 原地刷新，不刷屏
        self.assertIn("加入后静音：开", sent[-1][1]["text"])
        await bot._callback(G1, "sp:gm", 77)
        self.assertFalse(bot.forms[G1].mute)

    async def test_directive_mute_on(self):
        bot, sent = await self._card("@kongzhitai1bot 加入 @group_a\n静音：开")
        self.assertTrue(bot.forms[G1].mute)
        self.assertEqual(bot.forms[G1].links, "@group_a")
        self.assertIn("加入后静音：开", sent[-1][1]["text"])

    async def test_execute_passes_mute(self):
        bot, sent = await self._card()
        maker = AsyncMock(return_value={"id": "j1", "total": 1, "targets": ["@group_a"]})
        with patch.object(speak_bot, "create_join_job", new=maker), \
             patch.object(bot, "_report_join", new=AsyncMock()):
            await bot._callback(G1, "sp:gm", 77)
            await bot._callback(G1, "sp:go", 77)
        self.assertTrue(maker.await_args.kwargs["mute"])
        self.assertIn("加入后自动静音",
                      " ".join(kw.get("text", "") for _, kw in sent))

    async def test_private_wizard_mute_button(self):
        bot, sent = self._bot()
        f = speak_bot._Form("join", {1}, chat_id=UID, is_group=False)
        f.links = "@group_a"
        f.stage = "confirm"
        bot.forms[UID] = f
        await bot._callback(UID, "sp:gm", 77)
        self.assertTrue(f.mute)
        self.assertIn("加入后静音：开", sent[-1][1]["text"])

    async def test_report_mute_summary(self):
        bot, sent = self._bot()
        done = {"id": "j", "state": "done", "targets": ["@g"], "mute": True,
                "accounts": [{"account_id": 1, "account_name": "甲", "status": "done",
                              "items": [{"raw": "@g", "status": "joined", "muted": "ok"},
                                        {"raw": "@g2", "status": "joined",
                                         "muted": "failed"}]}]}
        with patch.object(speak_bot, "get_join_job", return_value=done), \
             patch("asyncio.sleep", new=AsyncMock()):
            await bot._report_join(G1, "j")
        texts = " ".join(kw.get("text", "") for _, kw in sent)
        self.assertIn("静音成功 1", texts)
        self.assertIn("静音失败", texts)


if __name__ == "__main__":
    unittest.main()
