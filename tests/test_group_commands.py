"""群内指令：管理员+群双白名单、/id 取群 ID、单行 /speak /join 解析、
确认卡片按钮流、多会话隔离、结果回报回原群。

私聊向导由 test_speak.py / test_join_bot.py 覆盖，本文件同时做回归。
"""
import unittest
from unittest.mock import AsyncMock, patch

from backend import speak_bot
from backend.speak_bot import (group_help, group_ids, parse_delay_value,
                               parse_join_directive, parse_mention_directive,
                               parse_speak_directive)

UID = 8229799375
G1 = -1001234567890
G2 = -1009876543210


async def fake_accounts():
    return [{"id": 1, "name": "甲", "mine": True, "connected": True},
            {"id": 2, "name": "乙", "mine": False, "connected": False},
            {"id": 3, "name": "丙", "mine": True, "connected": True}]


class Parsers(unittest.TestCase):
    def test_group_ids(self):
        self.assertEqual(group_ids("-1001234567890, -456789 789012"),
                         {-1001234567890, -456789, 789012})
        self.assertEqual(group_ids(""), set())
        self.assertEqual(group_ids("abc, 0, 12x"), set())

    def test_delay(self):
        self.assertEqual(parse_delay_value("2.5"), 2.5)
        self.assertIsNone(parse_delay_value("0.05"))
        self.assertIsNone(parse_delay_value("11"))
        self.assertEqual(parse_delay_value("0.5", "join"), 0.5)
        self.assertIsNone(parse_delay_value("0.1", "join"))
        self.assertIsNone(parse_delay_value("abc"))

    def test_speak_basic(self):
        r = parse_speak_directive("@group_a 大家好啊")
        self.assertEqual(r["group"], "group_a")
        self.assertEqual(r["text"], "大家好啊")
        self.assertEqual(r["delay"], 3.0)

    def test_speak_numeric_and_pipe(self):
        r = parse_speak_directive("-1001234567890 | 大家好")
        self.assertEqual(r["group"], "-1001234567890")
        self.assertEqual(r["text"], "大家好")

    def test_speak_tme_link(self):
        r = parse_speak_directive("https://t.me/group_b?x=1 早上好")
        self.assertEqual(r["group"], "group_b")
        self.assertEqual(r["text"], "早上好")

    def test_speak_structured_lines(self):
        r = parse_speak_directive("群：@group_a\n间隔：2\n内容：大家好")
        self.assertEqual(r["group"], "group_a")
        self.assertEqual(r["text"], "大家好")
        self.assertEqual(r["delay"], 2.0)

    def test_speak_delay_inline(self):
        r = parse_speak_directive("@group_a 第一行\n第二行\n间隔：2.5")
        self.assertEqual(r["text"], "第一行\n第二行")
        self.assertEqual(r["delay"], 2.5)

    def test_speak_requires_target(self):
        self.assertIn("必须写明目标群", parse_speak_directive("")["error"])
        self.assertIn("必须写明目标群", parse_speak_directive("大家好啊")["error"])

    def test_speak_bad_target(self):
        self.assertIn("无法识别", parse_speak_directive("t.me/+Hash123 大家好")["error"])
        self.assertIn("无法识别", parse_speak_directive("@ab 大家好")["error"])

    def test_speak_empty_text(self):
        self.assertIn("内容不能为空", parse_speak_directive("@group_a")["error"])

    def test_speak_bad_delay(self):
        self.assertIn("0.1~10", parse_speak_directive("群：@group_a\n间隔：99\n内容：hi")["error"])

    def test_join_basic(self):
        r = parse_join_directive("@group_a\nt.me/+Hash123\n@group_a")
        self.assertEqual(r["count"], 2)          # 去重
        self.assertEqual(r["delay"], 2.0)
        self.assertIn("Hash123", r["links"])

    def test_join_delay_line(self):
        r = parse_join_directive("间隔：3\n@group_a")
        self.assertEqual(r["delay"], 3.0)
        self.assertEqual(r["links"], "@group_a")

    def test_join_no_targets(self):
        self.assertIn("没有可识别", parse_join_directive("")["error"])
        self.assertIn("没有可识别", parse_join_directive("# 只有注释")["error"])

    def test_join_bad_delay(self):
        self.assertIn("0.5~10", parse_join_directive("间隔：0.1\n@group_a")["error"])


class _Harness(unittest.IsolatedAsyncioTestCase):
    def _bot(self, groups=None, username="", bot_id=0):
        sent = []

        async def fake_send(method, **kw):
            sent.append((method, kw))
            return {"ok": True}

        bot = speak_bot.SpeakBot(fake_send, {UID},
                                 groups={G1} if groups is None else groups,
                                 username=username, bot_id=bot_id)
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


class Permissions(_Harness):
    async def test_unauthorized_group_ignored(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/speak @group_a 大家好", chat_id=G2))
        self.assertEqual(sent, [])
        self.assertNotIn(G2, bot.forms)

    async def test_non_admin_ignored(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/speak @group_a 大家好", sender=123))
        self.assertEqual(sent, [])

    async def test_no_group_whitelist(self):
        bot, sent = self._bot(groups=set())
        await bot.handle(self.msg("/speak @group_a 大家好"))
        self.assertEqual(sent, [])

    async def test_id_works_before_whitelisting(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/id", chat_id=G2))   # G2 未授权
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["chat_id"], G2)
        self.assertIn(str(G2), sent[0][1]["text"])
        self.assertIn("群 ID", sent[0][1]["text"])

    async def test_id_non_admin_ignored(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/id", sender=123))
        self.assertEqual(sent, [])

    async def test_private_chat_still_works(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak", chat_type="private", chat_id=UID))
        self.assertIn(UID, bot.forms)
        self.assertEqual(bot.forms[UID].stage, "accounts")
        self.assertIn("甲", sent[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"])

    async def test_channel_ignored(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/speak @group_a hi", chat_type="channel"))
        self.assertEqual(sent, [])


class GroupSpeak(_Harness):
    async def test_start_help(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/start"))
        self.assertIn("@机器人 发言", sent[-1][1]["text"])
        self.assertIn("/speak", sent[-1][1]["text"])
        self.assertEqual(sent[-1][1]["chat_id"], G1)

    async def test_start_help_with_real_username(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("/start"))
        self.assertIn("@kongzhitai1bot 发言", sent[-1][1]["text"])

    async def test_missing_target_hint(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/speak"))
        self.assertIn("必须写明目标群", sent[-1][1]["text"])
        self.assertNotIn(G1, bot.forms)

    async def test_creates_confirm_card(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak @group_a 大家好啊"))
        f = bot.forms[G1]
        self.assertTrue(f.is_group)
        self.assertEqual(f.stage, "confirm")
        self.assertEqual(f.group, "group_a")
        self.assertEqual(f.text, "大家好啊")
        self.assertEqual(f.delay, 3.0)
        self.assertEqual(f.selected, {1, 3})       # 默认我的在线号
        self.assertEqual(sent[-1][0], "sendMessage")
        self.assertEqual(sent[-1][1]["chat_id"], G1)
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        datas = [b["callback_data"] for row in kb for b in row]
        for d in ("sp:go", "sp:x", "sp:ga", "sp:gd"):
            self.assertIn(d, datas)
        self.assertIn("group_a", sent[-1][1]["text"])

    async def test_numeric_target(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak -1001234567890 | hi"))
        self.assertEqual(bot.forms[G1].group, "-1001234567890")

    async def test_button_flow_and_execute(self):
        bot, sent = self._bot()
        maker = AsyncMock(return_value={"id": "j1", "total": 3,
                                        "delay": 5.0, "group": "group_a"})
        report = AsyncMock()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts), \
             patch.object(speak_bot, "create_speak_job", new=maker), \
             patch.object(bot, "_report", new=report):
            await bot.handle(self.msg("/speak @group_a 大家好"))
            await bot.handle(self.cb("sp:ga"))
            self.assertEqual(bot.forms[G1].stage, "accounts")
            await bot.handle(self.cb("sp:t:2"))
            self.assertEqual(bot.forms[G1].selected, {1, 2, 3})
            await bot.handle(self.cb("sp:done"))
            self.assertEqual(bot.forms[G1].stage, "confirm")
            await bot.handle(self.cb("sp:gd"))
            self.assertEqual(bot.forms[G1].stage, "delay")
            await bot.handle(self.cb("sp:d:5"))
            f = bot.forms[G1]
            self.assertEqual(f.delay, 5.0)
            self.assertEqual(f.stage, "confirm")
            await bot.handle(self.cb("sp:go"))
            self.assertNotIn(G1, bot.forms)
            maker.assert_awaited_once()
            kw = maker.await_args.kwargs
            self.assertEqual(kw["group"], "group_a")
            self.assertEqual(kw["text"], "大家好")
            self.assertEqual(kw["account_ids"], [1, 2, 3])
            self.assertEqual(kw["delay"], 5.0)
            self.assertTrue(kw["is_admin"])
        self.assertIn("任务已提交", " ".join(x[1].get("text", "") for x in sent))

    async def test_cancel(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak @group_a hi"))
        await bot.handle(self.cb("sp:x"))
        self.assertNotIn(G1, bot.forms)
        await bot.handle(self.msg("/cancel"))
        self.assertEqual(sent[-1][1]["text"], "已取消。")

    async def test_menu_blocked_in_group(self):
        bot, sent = self._bot()
        await bot.handle(self.cb("sp:menu:speak"))
        self.assertNotIn(G1, bot.forms)
        self.assertIn("群内请用", sent[-1][1]["text"])

    async def test_plain_text_ignored(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak @group_a hi"))
        f = bot.forms[G1]
        before = len(sent)
        await bot.handle(self.msg("随便说点什么"))
        self.assertIs(bot.forms[G1], f)
        self.assertEqual(f.text, "hi")
        self.assertEqual(len(sent), before)      # 普通聊天零回复


class GroupJoin(_Harness):
    async def test_creates_card(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/join @group_a\nt.me/+Hash123"))
        f = bot.forms[G1]
        self.assertEqual(f.mode, "join")
        self.assertEqual(f.stage, "confirm")
        self.assertEqual(f.delay, 2.0)
        self.assertIn("Hash123", f.links)
        self.assertIn("批量加群", sent[-1][1]["text"])

    async def test_no_targets(self):
        bot, sent = self._bot()
        await bot.handle(self.msg("/join"))
        self.assertIn("没有可识别", sent[-1][1]["text"])
        self.assertNotIn(G1, bot.forms)

    async def test_execute(self):
        bot, sent = self._bot()
        maker = AsyncMock(return_value={"id": "j2", "total": 2,
                                        "targets": ["@group_a"]})
        with patch.object(speak_bot, "list_accounts", new=fake_accounts), \
             patch.object(speak_bot, "create_join_job", new=maker), \
             patch.object(bot, "_report_join", new=AsyncMock()):
            await bot.handle(self.msg("/join @group_a\n间隔：3"))
            self.assertEqual(bot.forms[G1].delay, 3.0)
            await bot.handle(self.cb("sp:go"))
            kw = maker.await_args.kwargs
            self.assertEqual(kw["text"], "@group_a")
            self.assertEqual(kw["delay"], 3.0)
            self.assertEqual(kw["account_ids"], [1, 3])
        self.assertIn("加群任务已提交", " ".join(x[1].get("text", "") for x in sent))


class IsolationAndReport(_Harness):
    async def test_two_groups_independent(self):
        bot, sent = self._bot(groups={G1, G2})
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak @group_a 第一条", chat_id=G1))
            await bot.handle(self.msg("/speak @group_b 第二条", chat_id=G2))
        self.assertEqual(bot.forms[G1].text, "第一条")
        self.assertEqual(bot.forms[G2].text, "第二条")
        self.assertEqual(bot.forms[G1].group, "group_a")
        self.assertEqual(bot.forms[G2].group, "group_b")

    async def test_private_and_group_independent(self):
        bot, sent = self._bot()
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak", chat_type="private", chat_id=UID))
            await bot.handle(self.msg("/speak @group_a hi"))
        self.assertIn(UID, bot.forms)
        self.assertIn(G1, bot.forms)
        self.assertEqual(bot.forms[UID].stage, "accounts")
        self.assertEqual(bot.forms[G1].stage, "confirm")

    async def test_report_goes_to_group(self):
        bot, sent = self._bot()
        done = {"id": "j1", "state": "done", "group": "group_a", "accounts": [
            {"account_id": 1, "account_name": "甲", "status": "sent", "error": ""},
            {"account_id": 2, "account_name": "乙", "status": "skipped", "error": "不在该群"},
        ]}
        with patch.object(speak_bot, "get_speak_job", return_value=done), \
             patch("asyncio.sleep", new=AsyncMock()):
            await bot._report(G1, "j1")
        self.assertTrue(sent)
        self.assertTrue(all(x[1]["chat_id"] == G1 for x in sent))
        self.assertIn("成功 1", " ".join(x[1].get("text", "") for x in sent))


class MentionParsing(unittest.TestCase):
    """新格式：@机器人 发言/加入 ..."""
    U = "kongzhitai1bot"

    def test_speak(self):
        self.assertEqual(
            parse_mention_directive("@kongzhitai1bot 发言 @group_a 大家好", self.U),
            ("speak", "@group_a 大家好"))

    def test_speak_numeric_group(self):
        self.assertEqual(
            parse_mention_directive("@kongzhitai1bot 发言 -1001234567890 大家好", self.U),
            ("speak", "-1001234567890 大家好"))

    def test_join_multiline(self):
        mode, payload = parse_mention_directive(
            "@kongzhitai1bot 加入 t.me/+Hash123\n@group_b", self.U)
        self.assertEqual(mode, "join")
        self.assertIn("Hash123", payload)
        self.assertIn("@group_b", payload)

    def test_multiline_content(self):
        self.assertEqual(
            parse_mention_directive("@kongzhitai1bot 发言 @group_a\n第一行\n第二行", self.U),
            ("speak", "@group_a\n第一行\n第二行"))

    def test_aliases(self):
        self.assertEqual(parse_mention_directive("@bot 发送 @g hi", "bot")[0], "speak")
        self.assertEqual(parse_mention_directive("@bot 说话 @g hi", "bot")[0], "speak")
        self.assertEqual(parse_mention_directive("@bot 加群 @g", "bot")[0], "join")
        self.assertEqual(parse_mention_directive("@bot 进群 @g", "bot")[0], "join")

    def test_wrong_bot_ignored(self):
        self.assertEqual(parse_mention_directive("@otherbot 发言 @g hi", self.U), (None, ""))

    def test_username_case_insensitive(self):
        self.assertEqual(
            parse_mention_directive("@KongZhiTai1Bot 发言 @g hi", self.U)[0], "speak")

    def test_numeric_bot_id(self):
        self.assertEqual(
            parse_mention_directive("@9011781604 加入 @g", "", 9011781604)[0], "join")

    def test_no_at_ignored(self):
        self.assertEqual(parse_mention_directive("发言 @group_a hi", self.U), (None, ""))

    def test_unknown_verb(self):
        self.assertEqual(parse_mention_directive("@kongzhitai1bot 查询 @g", self.U), (None, ""))

    def test_mention_only(self):
        self.assertEqual(parse_mention_directive("@kongzhitai1bot", self.U), (None, ""))

    def test_help_uses_username(self):
        self.assertIn("@kongzhitai1bot 发言", group_help("kongzhitai1bot"))


class MentionCommands(_Harness):
    """新格式端到端：解析 → 确认卡片 → 按钮执行，以及权限与兼容回归。"""

    async def test_speak_creates_card(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a 大家好啊"))
        f = bot.forms[G1]
        self.assertEqual(f.stage, "confirm")
        self.assertEqual(f.group, "group_a")
        self.assertEqual(f.text, "大家好啊")
        kb = sent[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn("sp:go", [b["callback_data"] for row in kb for b in row])
        self.assertEqual(sent[-1][1]["chat_id"], G1)

    async def test_join_creates_card(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 加入 t.me/+Hash123\n@group_b"))
        f = bot.forms[G1]
        self.assertEqual(f.mode, "join")
        self.assertEqual(f.stage, "confirm")
        self.assertIn("Hash123", f.links)

    async def test_numeric_group_id(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 发言 -1001234567890 hi"))
        self.assertEqual(bot.forms[G1].group, "-1001234567890")

    async def test_multiline_content(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a\n第一行\n第二行"))
        self.assertEqual(bot.forms[G1].text, "第一行\n第二行")

    async def test_execute_via_button(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        maker = AsyncMock(return_value={"id": "j9", "total": 2,
                                        "delay": 3.0, "group": "group_a"})
        with patch.object(speak_bot, "list_accounts", new=fake_accounts), \
             patch.object(speak_bot, "create_speak_job", new=maker), \
             patch.object(bot, "_report", new=AsyncMock()):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a 大家好"))
            await bot.handle(self.cb("sp:go"))
        kw = maker.await_args.kwargs
        self.assertEqual(kw["group"], "group_a")
        self.assertEqual(kw["text"], "大家好")

    async def test_wrong_bot_ignored(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("@otherbot 发言 @group_a hi"))
        self.assertNotIn(G1, bot.forms)
        self.assertEqual(sent, [])               # @错人也不回消息

    async def test_without_at_ignored(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("发言 @group_a hi"))
        self.assertNotIn(G1, bot.forms)
        self.assertEqual(sent, [])               # 不带 @ 也不回消息

    async def test_missing_target_hint(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("@kongzhitai1bot 发言"))
        self.assertNotIn(G1, bot.forms)
        self.assertIn("必须写明目标群", sent[-1][1]["text"])

    async def test_unauthorized_group_ignored(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a hi", chat_id=G2))
        self.assertEqual(sent, [])

    async def test_non_admin_ignored(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a hi", sender=123))
        self.assertEqual(sent, [])

    async def test_legacy_slash_still_works(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("/speak @group_a 大家好"))
        self.assertEqual(bot.forms[G1].text, "大家好")

    async def test_private_mention_works(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a hi",
                                      chat_type="private", chat_id=UID))
        self.assertIn(UID, bot.forms)
        self.assertEqual(bot.forms[UID].stage, "confirm")
        self.assertEqual(sent[-1][1]["chat_id"], UID)


class QuietInGroup(_Harness):
    """群里普通聊天绝不弹消息：只有明确指令才有回复。"""

    async def test_various_chats_all_silent(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        chats = [
            "大家好，今晚几点开抢？",
            "这个口令是 1234 吧",
            "发言 这句话只是聊天内容",
            "@张三 你看下这个",
            "@otherbot 发言 @group_a hi",
            "@kongzhitai1bot 你好呀",            # @本机器人但没有动词
            "@kongzhitai1bot 查询 @g",
            "https://t.me/+Hash123 这个群不错",
            "🧧 红包来了",
        ]
        for t in chats:
            await bot.handle(self.msg(t))
        self.assertEqual(sent, [])
        self.assertFalse(bot.forms)

    async def test_slash_for_other_bot_silent(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        for t in ("/start@otherbot", "/speak@otherbot @g hi",
                  "/cancel@somebot", "/join@xyz @g"):
            await bot.handle(self.msg(t))
        self.assertEqual(sent, [])

    async def test_slash_for_this_bot_still_replies(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("/start@kongzhitai1bot"))
        self.assertEqual(len(sent), 1)
        self.assertIn("@kongzhitai1bot 发言", sent[-1][1]["text"])

    async def test_valid_directive_still_replies(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot, "list_accounts", new=fake_accounts):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a 大家好"))
        self.assertEqual(len(sent), 1)
        self.assertIn(G1, bot.forms)

    async def test_private_plain_text_still_hints(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        await bot.handle(self.msg("随便说点什么", chat_type="private", chat_id=UID))
        self.assertEqual(len(sent), 1)
        self.assertIn("/speak", sent[-1][1]["text"])

    async def test_internal_error_silent_in_group(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot.log, "exception", new=lambda *a, **k: None), \
             patch.object(bot, "_quick", new=AsyncMock(side_effect=RuntimeError("boom"))):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a hi"))
        self.assertEqual(sent, [])

    async def test_internal_error_hinted_in_private(self):
        bot, sent = self._bot(username="kongzhitai1bot")
        with patch.object(speak_bot.log, "exception", new=lambda *a, **k: None), \
             patch.object(bot, "_quick", new=AsyncMock(side_effect=RuntimeError("boom"))):
            await bot.handle(self.msg("@kongzhitai1bot 发言 @group_a hi",
                                      chat_type="private", chat_id=UID))
        self.assertEqual(len(sent), 1)
        self.assertIn("处理失败", sent[-1][1]["text"])


if __name__ == "__main__":
    unittest.main()
