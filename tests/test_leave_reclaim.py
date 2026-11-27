"""批量退群 / 重领：目标解析、任务引擎、群内指令、确认卡片与结果回报。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import speak_bot
from backend.routers import leave as L
from backend.routers.join import JoinError
from backend.routers.leave import create_leave_job, parse_leave_targets, resolve_chat_id
from backend.speak_bot import (group_help, parse_leave_directive,
                               parse_mention_directive, parse_reclaim_directive)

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


class Parsers(unittest.TestCase):
    def test_leave_targets_forms(self):
        out = parse_leave_targets(
            "@group_a\nhttps://t.me/group_b\n-1001234567890\n"
            "https://t.me/c/4396758074/999\nt.me/+Hash123\n# 注释\n@group_a")
        self.assertEqual([k for _, k, _ in out],
                         ["username", "username", "id", "id", "invite"])
        self.assertEqual([v for _, _, v in out],
                         ["group_a", "group_b", "-1001234567890",
                          "-1004396758074", "Hash123"])

    def test_leave_directive(self):
        r = parse_leave_directive("间隔：3\n@group_a\n-1001234567890")
        self.assertEqual(r["count"], 2)
        self.assertEqual(r["delay"], 3.0)
        self.assertFalse(r["error"])

    def test_leave_directive_errors(self):
        self.assertIn("没有可识别", parse_leave_directive("")["error"])
        self.assertIn("0.5~10", parse_leave_directive("间隔：0.1\n@g")["error"])

    def test_reclaim_defaults(self):
        r = parse_reclaim_directive("@group_a")
        self.assertEqual(r["group"], "group_a")
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["limit"], 40)

    def test_reclaim_count_and_range(self):
        r = parse_reclaim_directive("-1001234567890\n数量：3\n范围：100")
        self.assertEqual(r["group"], "-1001234567890")
        self.assertEqual(r["count"], 3)
        self.assertEqual(r["limit"], 100)

    def test_reclaim_message_link_normalized(self):
        r = parse_reclaim_directive("https://t.me/c/4396758074/999")
        self.assertEqual(r["group"], "-1004396758074")

    def test_reclaim_errors(self):
        self.assertIn("必须写明群", parse_reclaim_directive("")["error"])
        self.assertIn("1~5", parse_reclaim_directive("@g\n数量：9")["error"])
        self.assertIn("1~5", parse_reclaim_directive("@g\n数量：x")["error"])
        self.assertIn("10~200", parse_reclaim_directive("@g\n范围：5")["error"])

    def test_new_verbs(self):
        self.assertEqual(parse_mention_directive("@kongzhitai1bot 退出 @g", "kongzhitai1bot"),
                         ("leave", "@g"))
        self.assertEqual(parse_mention_directive("@kongzhitai1bot 退群 -1001234567890",
                                                 "kongzhitai1bot")[0], "leave")
        self.assertEqual(parse_mention_directive("@kongzhitai1bot 重领 @g", "kongzhitai1bot"),
                         ("reclaim", "@g"))
        self.assertEqual(parse_mention_directive("@kongzhitai1bot 补领 @g",
                                                 "kongzhitai1bot")[0], "reclaim")

    def test_help_lists_new_commands(self):
        h = group_help("kongzhitai1bot")
        self.assertIn("@kongzhitai1bot 退出", h)
        self.assertIn("@kongzhitai1bot 重领", h)


class LeaveEngine(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.queries = []
        FakeSession.rows = [ACC]

    def _patches(self):
        self.run_mock = AsyncMock()
        return (patch.object(L, "SessionLocal", side_effect=fake_session_factory()),
                patch.object(L, "_run_leave_job", new=self.run_mock))

    async def test_no_targets(self):
        p1, p2 = self._patches()
        with p1, p2, self.assertRaises(JoinError):
            await create_leave_job(user_id=1, is_admin=True,
                                   account_ids=[1], text="  \n# 注释")

    async def test_no_accounts(self):
        p1, p2 = self._patches()
        with p1, p2, self.assertRaises(JoinError):
            await create_leave_job(user_id=1, is_admin=True,
                                   account_ids=[], text="@group_a")

    async def test_creates_job(self):
        p1, p2 = self._patches()
        with p1, p2:
            job = await create_leave_job(user_id=1, is_admin=True,
                                         account_ids=[1], text="@group_a\n@group_b",
                                         delay=2)
        self.assertEqual(job["state"], "running")
        self.assertEqual(job["total"], 2)
        self.assertEqual(job["targets"], ["@group_a", "@group_b"])
        self.run_mock.assert_called_once()   # 通过 asyncio.create_task 派发


class FakeLeaveClient:
    def __init__(self, entity=None):
        self.entity = entity or SimpleNamespace(title="测试群")
        self.requests = []

    async def get_entity(self, v): return self.entity
    async def get_input_entity(self, e): return "peer"
    async def __call__(self, req):
        self.requests.append(type(req).__name__)
        return SimpleNamespace(chats=[])


class LeaveOne(unittest.IsolatedAsyncioTestCase):
    async def test_success(self):
        c = FakeLeaveClient()
        with patch.object(L, "get_peer_id", return_value=-1001234567890):
            item = await L._leave_one(c, "@group_a", "username", "group_a")
        self.assertEqual(item["status"], "left")
        self.assertEqual(item["title"], "测试群")
        self.assertIn("LeaveChannelRequest", c.requests)

    async def test_invalid_entity(self):
        c = FakeLeaveClient()
        async def boom(_): raise ValueError("bad username")
        c.get_entity = boom
        with patch.object(L, "get_peer_id", return_value=-1001):
            item = await L._leave_one(c, "@bad", "username", "bad")
        self.assertEqual(item["status"], "invalid")


class ResolveChatId(unittest.IsolatedAsyncioTestCase):
    async def test_numeric_id_direct(self):
        self.assertEqual(await resolve_chat_id("-1001234567890"), -1001234567890)

    async def test_message_link(self):
        self.assertEqual(await resolve_chat_id("https://t.me/c/4396758074/999"),
                         -1004396758074)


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


class GroupCommands(_Harness):
    async def test_leave_quick_confirm(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 退出 -1001234567890\n@group_b"))
        f = bot.forms[G1]
        self.assertEqual(f.mode, "leave")
        self.assertEqual(f.stage, "confirm")
        self.assertIn("批量退群", sent[-1][1]["text"])
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn("sp:go", [b["callback_data"] for row in kb for b in row])

    async def test_reclaim_quick_confirm(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 重领 @group_a\n数量：3"))
        f = bot.forms[G1]
        self.assertEqual(f.mode, "reclaim")
        self.assertEqual(f.group, "group_a")
        self.assertEqual(f.count, 3)
        # 默认只勾选自己登录的在线账号，不含子账户账号
        self.assertEqual(f.selected, {1})
        self.assertIn("重领红包", sent[-1][1]["text"])
        self.assertIn("仅自己登录的账号", sent[-1][1]["text"])
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        cbs = [b["callback_data"] for row in kb for b in row]
        self.assertIn("sp:rc", cbs)
        self.assertIn("sp:ga", cbs)

    async def test_reclaim_count_toggle(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 重领 @group_a"))
            await bot.handle(self.cb("sp:rc"))
        self.assertEqual(bot.forms[G1].count, 2)
        self.assertIn("最近 2 个红包", sent[-1][1]["text"])

    async def test_leave_bad_target_silent_error(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 退出"))
        self.assertNotIn(G1, bot.forms)
        self.assertIn("没有可识别", sent[-1][1]["text"])

    async def test_leave_go_submits_job(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 退出 @group_a"))
        fake_job = {"id": "j1", "total": 1, "targets": ["@group_a"]}
        with patch.object(speak_bot, "create_leave_job",
                          new=AsyncMock(return_value=fake_job)), \
             patch.object(speak_bot.SpeakBot, "_report_leave", new=AsyncMock()):
            await bot.handle(self.cb("sp:go"))
        self.assertNotIn(G1, bot.forms)
        self.assertTrue(any("退群任务已提交" in m[1].get("text", "")
                            for m in sent if m[0] == "sendMessage"))

    async def test_reclaim_go_dispatches(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts), \
             patch.object(speak_bot.SpeakBot, "_run_reclaim", new=AsyncMock()):
            await bot.handle(self.msg("@kongzhitai1bot 重领 -1001234567890"))
            await bot.handle(self.cb("sp:go"))
        self.assertNotIn(G1, bot.forms)
        self.assertTrue(any("正在重领" in m[1].get("text", "")
                            for m in sent if m[0] == "sendMessage"))

    async def test_run_reclaim_report(self):
        bot, sent = self._bot()
        packets = [{
            "chat": "测试群", "msg_id": 999, "kind": "captcha", "wallet": "kkpay",
            "expr": "425 + 309 = ?", "options": ["734", "735"], "answer": "734",
            "conditions": [], "note": "",
            "accounts": [{"account": "甲", "ok": True, "amount": "12 USDT",
                          "error_reason": None},
                         {"account": "乙", "ok": False, "amount": None,
                          "error_reason": "blocked"}],
        }]
        with patch.object(speak_bot, "resolve_chat_id",
                          new=AsyncMock(return_value=G1)), \
             patch.object(speak_bot.runner, "reclaim_latest",
                          new=AsyncMock(return_value=packets)):
            await bot._run_reclaim(G1, "-1001234567890", 1, 40)
        text = "\n".join(m[1].get("text", "") for m in sent if m[0] == "sendMessage")
        self.assertIn("重领完成", text)
        self.assertIn("425 + 309 = ?", text)
        self.assertIn("734", text)
        self.assertIn("甲", text)
        self.assertIn("✅", text)

    async def test_run_reclaim_no_packets(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "resolve_chat_id",
                          new=AsyncMock(return_value=G1)), \
             patch.object(speak_bot.runner, "reclaim_latest",
                          new=AsyncMock(return_value=[])):
            await bot._run_reclaim(G1, "-1001234567890", 1, 40)
        self.assertIn("没有找到可重领", sent[-1][1]["text"])

    # ── 重领只控制自己登录的账号 ──────────────────────────────
    async def test_reclaim_accounts_list_only_mine(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 重领 @group_a"))
            await bot.handle(self.cb("sp:ga"))
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        labels = " ".join(b["text"] for row in kb for b in row)
        self.assertIn("#1", labels)
        self.assertNotIn("#2", labels)
        self.assertIn("子账户账号不会被控制", sent[-1][1]["text"])

    async def test_reclaim_go_filters_subaccounts(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts), \
             patch.object(speak_bot.SpeakBot, "_run_reclaim",
                          new=AsyncMock()) as run:
            await bot.handle(self.msg("@kongzhitai1bot 重领 @group_a"))
            f = bot.forms[G1]
            f.selected = {1, 2}          # 模拟误勾了子账户账号
            await bot.execute_reclaim(G1, f)
        self.assertEqual(run.call_args.args[-1], [1])
        self.assertIn("不含子账户账号", sent[-1][1]["text"])

    async def test_reclaim_rejects_subaccount_only(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            f = speak_bot._Form("reclaim", {2}, chat_id=G1, is_group=True)
            f.group = "group_a"
            await bot.execute_reclaim(G1, f)
        self.assertIn("没有可重领的账号", sent[-1][1]["text"])

    async def test_reclaim_rejects_offline_only(self):
        async def offline_accounts():
            return [{"id": 1, "name": "甲", "mine": True, "connected": False}]
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=offline_accounts):
            f = speak_bot._Form("reclaim", {1}, chat_id=G1, is_group=True)
            f.group = "group_a"
            await bot.execute_reclaim(G1, f)
        self.assertIn("均未在线", sent[-1][1]["text"])

    async def test_run_reclaim_forwards_account_ids(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "resolve_chat_id",
                          new=AsyncMock(return_value=G1)), \
             patch.object(speak_bot.runner, "reclaim_latest",
                          new=AsyncMock(return_value=[])) as rec:
            await bot._run_reclaim(G1, "-1001234567890", 1, 40, [1, 3])
        self.assertEqual(rec.call_args.kwargs.get("account_ids"), [1, 3])


if __name__ == "__main__":
    unittest.main()
