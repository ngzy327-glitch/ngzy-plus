"""SnapEX 私聊人机验证自动解答回归（5 类实盘题型回放）。

真实文案来自 2026-11-28 服务器账号 @snapex_game 私聊历史 dump：
  a) "**二减二** 等于几？" / "**2 + 4** 等于几？"  → 数字按钮
  b) "请点：**老虎**"                             → emoji 按钮 🐯
  c) "请点出 **红包**"                            → emoji 按钮 🧧
  d) "请点出 **和别的不一样** 的那个"              → 5 同 1 异
  e) "下面有几个 🧧？" + 一行 emoji                → 数字按钮
按钮均为 2×3 inline callback，data 形如 b'hb:hc:<token>:<idx>'。
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.claimers import snapex as S
from core.claimers.snapex import SnapexClaimer

BOT_ID = 8909006119
TOKEN = "hb:hc:unittest"
REAL_REPLY = ("🧧 抢到了！ wudie 的红包：$1.15，已存入奖金余额。\n\n"
              "奖金可以直接玩。所有游戏投注累计满奖金的 10 倍（流水 10 倍），"
              "奖金连同赢利全部可提现：还差 $11.50，7 天内有效。\n\n"
              "你是第 1 个抢到的（共 5 个）。")
TAIL = "⏱ 30 秒内点对，这份红包就是你的。答错或超时，这次不算。"

V_MATH_CN = f"🧧 **抢之前，先做个小验证**\n\n**二减二** 等于几？\n\n{TAIL}"
V_MATH_AR = f"🧧 **抢之前，先做个小验证**\n\n**2 + 4** 等于几？\n\n{TAIL}"
V_PICK = f"🧧 **抢之前，先做个小验证**\n\n请点：**老虎**\n\n{TAIL}"
V_PICK2 = f"🧧 **抢之前，先做个小验证**\n\n请点出 **红包**\n\n{TAIL}"
V_ODD = f"🧧 **抢之前，先做个小验证**\n\n请点出 **和别的不一样** 的那个\n\n{TAIL}"
V_COUNT = (f"🧧 **抢之前，先做个小验证**\n\n下面有几个 🧧？\n\n"
           f"🐱 🧧 ⚽ ⚽ 🐱 🧧\n\n{TAIL}")
V_COUNT_SCREENSHOT = (f"🧧 **抢之前，先做个小验证**\n\n下面有几个 🧧？\n\n"
                      f"🐟 🧧 🧧 🧧 🐟 🧧 🧧 🔑 🐟\n\n{TAIL}")


def cb(text, idx):
    """造一个能通过 core.buttons.btn_type → 'callback' 的假按钮。"""
    cls = type("InlineButtonTypeCallback", (), {})
    t = cls()
    t.data = f"{TOKEN}:{idx}".encode()
    return SimpleNamespace(text=text, type=t)


def buttons_of(labels):
    return [cb(labels[i], i) for i in range(6)]


def verify_msg(text, labels, msg_id=100):
    rows = [SimpleNamespace(buttons=buttons_of(labels)[0:3]),
            SimpleNamespace(buttons=buttons_of(labels)[3:6])]
    return SimpleNamespace(id=msg_id, text=text,
                           reply_markup=SimpleNamespace(rows=rows))


def expected_data(idx):
    return f"{TOKEN}:{idx}".encode()


class SolveVerify(unittest.TestCase):
    """纯函数：5 类真实题型都必须点中正确按钮，解不出必须返回 None（不盲点）。"""

    def test_math_chinese(self):
        # 二减二 = 0 → 按钮 ['3','2','0','5','4','1'] 的 idx 2
        data, label, reason, kind = S.solve_verify(
            V_MATH_CN, buttons_of(["3", "2", "0", "5", "4", "1"]))
        self.assertEqual(kind, "math")
        self.assertEqual(data, expected_data(2))
        self.assertEqual(label, "0")

    def test_math_arabic(self):
        # 2 + 4 = 6 → 按钮 ['0','5','2','9','6','4'] 的 idx 4
        data, label, _, kind = S.solve_verify(
            V_MATH_AR, buttons_of(["0", "5", "2", "9", "6", "4"]))
        self.assertEqual(kind, "math")
        self.assertEqual(data, expected_data(4))
        self.assertEqual(label, "6")

    def test_math_more_operators(self):
        for expr, labels, want in (
            ("**八减三** 等于几？", ["1", "5", "3", "2", "6", "4"], "5"),
            ("**三乘二** 等于几？", ["6", "1", "2", "3", "4", "5"], "6"),
            ("**二十除以四** 等于几？", ["2", "5", "3", "4", "6", "1"], "5"),
            ("**十一加二** 等于几？", ["11", "13", "2", "9", "12", "10"], "13"),
        ):
            text = f"🧧 **抢之前，先做个小验证**\n\n{expr}\n\n{TAIL}"
            data, label, reason, kind = S.solve_verify(text, buttons_of(labels))
            self.assertEqual(kind, "math", reason)
            self.assertEqual(label, want, f"{expr}: {reason}")

    def test_pick_icon(self):
        # 请点：老虎 → 🐯 在 idx 1
        data, label, _, kind = S.solve_verify(
            V_PICK, buttons_of(["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"]))
        self.assertEqual(kind, "pick")
        self.assertEqual(data, expected_data(1))
        self.assertEqual(label, "🐯")

    def test_pick_out_icon(self):
        # 请点出 红包 → 🧧 在 idx 0
        data, label, _, kind = S.solve_verify(
            V_PICK2, buttons_of(["🧧", "❤️", "🎈", "🍅", "🧨", "🥊"]))
        self.assertEqual(kind, "pick")
        self.assertEqual(data, expected_data(0))

    def test_pick_football_from_screenshot(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**足球**\n\n{TAIL}"
        data, label, _, _ = S.solve_verify(
            text, buttons_of(["🍎", "⚽", "🐯", "⭐", "🍇", "🐼"]))
        self.assertEqual(data, expected_data(1))

    def test_pick_word_is_emoji(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n请点出 **🧧**\n\n{TAIL}"
        data, label, reason, _ = S.solve_verify(
            text, buttons_of(["🎈", "🧧", "🍅", "🧨", "🥊", "❤️"]))
        self.assertEqual(data, expected_data(1), reason)

    def test_pick_variation_selector(self):
        # 映射值 ✈️ 与按钮 ✈（无变体符）应等价
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**飞机**\n\n{TAIL}"
        data, label, reason, _ = S.solve_verify(
            text, buttons_of(["🍎", "✈", "🐯", "⭐", "🍇", "🐼"]))
        self.assertEqual(data, expected_data(1), reason)

    def test_odd_one_out(self):
        data, label, _, kind = S.solve_verify(
            V_ODD, buttons_of(["🍌", "🍌", "🍌", "🍇", "🍌", "🍌"]))
        self.assertEqual(kind, "odd_one_out")
        self.assertEqual(data, expected_data(3))
        self.assertEqual(label, "🍇")

    def test_count_two(self):
        # 🐱 🧧 ⚽ ⚽ 🐱 🧧 → 2 个 🧧
        data, label, _, kind = S.solve_verify(
            V_COUNT, buttons_of(["6", "4", "5", "3", "1", "2"]))
        self.assertEqual(kind, "count")
        self.assertEqual(label, "2")
        self.assertEqual(data, expected_data(5))

    def test_count_five_screenshot(self):
        # 用户截图那条：🐟 🧧 🧧 🧧 🐟 🧧 🧧 🔑 🐟 → 5 个 🧧
        data, label, _, kind = S.solve_verify(
            V_COUNT_SCREENSHOT, buttons_of(["3", "1", "5", "4", "6", "2"]))
        self.assertEqual(kind, "count")
        self.assertEqual(label, "5")
        self.assertEqual(data, expected_data(2))

    def test_count_other_target(self):
        text = (f"🧧 **抢之前，先做个小验证**\n\n下面有几个 ⚽？\n\n"
                f"⚽ ⚽ ⚽ 🧧 ⚽\n\n{TAIL}")
        data, label, reason, _ = S.solve_verify(
            text, buttons_of(["3", "2", "4", "5", "1", "6"]))
        self.assertEqual(label, "4", reason)
        self.assertEqual(data, expected_data(2))

    # ── 解不出绝不盲点 ──

    def test_unknown_word_no_click(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**独角兽**\n\n{TAIL}"
        data, _, reason, kind = S.solve_verify(
            text, buttons_of(["🍎", "⚽", "🐯", "⭐", "🍇", "🐼"]))
        self.assertIsNone(data)
        self.assertEqual(kind, "pick")
        self.assertIn("映射缺失", reason)

    def test_answer_not_in_buttons_no_click(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**9 + 9** 等于几？\n\n{TAIL}"
        data, _, reason, _ = S.solve_verify(
            text, buttons_of(["1", "2", "3", "4", "5", "6"]))
        self.assertIsNone(data)
        self.assertIn("不在按钮选项", reason)

    def test_odd_no_unique_no_click(self):
        data, _, reason, _ = S.solve_verify(
            V_ODD, buttons_of(["🍌", "🍇", "⚽", "⭐", "🍎", "🐼"]))
        self.assertIsNone(data)
        self.assertIn("无法确定唯一项", reason)

    def test_no_callback_buttons(self):
        data, _, reason, _ = S.solve_verify(V_PICK, [])
        self.assertIsNone(data)
        self.assertIn("callback", reason)

    def test_is_verify_message(self):
        self.assertTrue(S.is_verify_message(V_PICK))
        self.assertTrue(S.is_verify_message(V_COUNT))
        self.assertFalse(S.is_verify_message(REAL_REPLY))
        self.assertFalse(S.is_verify_message("✅ 验证通过，正在抢……"))
        self.assertFalse(S.is_verify_message("你已经抢过这个红包了：**$1.15**。"))

    def test_cn_number(self):
        self.assertEqual(S._cn_number("二"), 2)
        self.assertEqual(S._cn_number("十"), 10)
        self.assertEqual(S._cn_number("十一"), 11)
        self.assertEqual(S._cn_number("二十"), 20)
        self.assertEqual(S._cn_number("二十五"), 25)
        self.assertEqual(S._cn_number("一百零五"), 105)

    def test_words_seen_in_production(self):
        # 17:40 实盘告警里未覆盖的词，已补进映射表
        cases = [
            ("鸡", "🐔", ["🐔", "🍌", "🥕", "🍉", "⏰", "🌙"]),
            ("菠萝", "🍍", ["⭐", "🌙", "🐼", "🍍", "🐱", "🍇"]),
            ("胡萝卜", "🥕", ["🌸", "🐶", "🌙", "🍇", "🐟", "🥕"]),
            ("桃子", "🍑", ["🍑", "🔑", "🌸", "🐟", "🐯", "🐶"]),
            ("西瓜", "🍉", ["🍉", "🐶", "🌙", "🍍", "🍑", "🍎"]),
            ("小猫", "🐱", ["🌸", "🐶", "🌙", "🍇", "🐟", "🐱"]),
            ("小狗", "🐶", ["🌸", "🐶", "🌙", "🍇", "🐟", "🍉"]),
            ("闹钟", "⏰", ["⭐", "🌙", "🐼", "🍍", "🐱", "⏰"]),
        ]
        for word, emoji, labels in cases:
            with self.subTest(word=word):
                text = (f"🧧 **抢之前，先做个小验证**\n\n"
                        f"请点：**{word}**\n\n{TAIL}")
                data, label, reason, kind = S.solve_verify(
                    text, buttons_of(labels))
                self.assertEqual(kind, "pick", reason)
                self.assertIsNotNone(data, reason)
                self.assertEqual(S._emoji_key(label), S._emoji_key(emoji), reason)


MENU = ("**SnapEX Games** — 点击下方按钮立即开始游戏。\n\n"
        "火箭、扫雷、骰子、老虎机等 · 支付宝充值 · 满15美元即可提现。\n\n"
        "无法打开？请开启全局 VPN。")
RETRY = "❌ 答错了，这次没抢到。\n\n还可以再试 1 次：再点一次「抢」。"


class VerifyClient:
    """按脚本依次把 bot 私聊消息喂给 claim，并记录点击的 callback。"""

    def __init__(self, script):
        self.script = list(script)
        self.handlers = []
        self.sent = []
        self.clicks = []
        self.callback_message = ""

    async def get_entity(self, v):
        return SimpleNamespace(id=BOT_ID)

    async def get_input_entity(self, e):
        return "peer"

    def add_event_handler(self, h, ev):
        self.handlers.append(h)

    def remove_event_handler(self, h):
        if h in self.handlers:
            self.handlers.remove(h)

    async def send_message(self, entity, text):
        self.sent.append(text)
        for item in self.script:
            await self.handlers[-1](SimpleNamespace(message=item))
            # 让 create_task(_solve_and_click) 完成点击
            await asyncio.sleep(0.01)

    async def __call__(self, req):
        self.clicks.append(req)
        return SimpleNamespace(message=self.callback_message)


def plain(text, msg_id=200):
    return SimpleNamespace(id=msg_id, text=text, reply_markup=None)


def retry_msg(text=RETRY, msg_id=100):
    """bot 把验证消息编辑成「答错了，还可以再试」并给「🧧 抢红包」按钮。"""
    row = SimpleNamespace(buttons=[cb("🧧 抢红包", 0)])
    return SimpleNamespace(id=msg_id, text=text,
                           reply_markup=SimpleNamespace(rows=[row]))


class ClaimWithVerify(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        # AI 答题默认开启；单测里隔离掉，避免真调千问 API，
        # 让这些用例继续验证「规则兜底」路径的原有行为。
        p = patch.object(S, "ask_ai_verify", new=AsyncMock(return_value=None))
        p.start()
        self.addCleanup(p.stop)

    async def test_verify_then_success(self):
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"]),
            plain(REAL_REPLY),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$1.15")
        self.assertEqual(c.sent, ["/start hb_abc"])
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(1))
        self.assertEqual(c.handlers, [])

    async def test_progress_reply_ignored(self):
        c = VerifyClient([
            verify_msg(V_COUNT, ["6", "4", "5", "3", "1", "2"]),
            plain("✅ 验证通过，正在抢……", 201),
            plain(REAL_REPLY, 202),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$1.15")
        self.assertEqual(c.clicks[0].data, expected_data(5))

    async def test_two_verify_then_success(self):
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 100),
            verify_msg(V_MATH_AR, ["0", "5", "2", "9", "6", "4"], 101),
            plain(REAL_REPLY, 102),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(len(c.clicks), 2)
        self.assertEqual(c.clicks[0].data, expected_data(1))
        self.assertEqual(c.clicks[1].data, expected_data(4))

    async def test_unsolved_no_click_and_notify(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**独角兽**\n\n{TAIL}"
        c = VerifyClient([verify_msg(text, ["🍎", "⚽", "🐯", "⭐", "🍇", "🐼"])])
        with patch.object(SnapexClaimer, "_notify_verify_issue",
                          new=AsyncMock()) as notify:
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "verify_unsolved")
        self.assertFalse(r.retryable)
        self.assertEqual(c.clicks, [])          # 绝不盲点
        notify.assert_awaited_once()

    async def test_verify_wrong_callback_reply(self):
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"]),
        ])
        c.callback_message = "❌ 答错了，这次不算"
        with patch.object(SnapexClaimer, "_notify_verify_issue", new=AsyncMock()):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {},
                                            timeout=0.5)
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "blocked")

    async def test_verify_only_times_out_retryable(self):
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"]),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {},
                                        timeout=0.15)
        self.assertFalse(r.ok)
        self.assertTrue(r.retryable)
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.handlers, [])

    async def test_no_verify_direct_reply_still_works(self):
        c = VerifyClient([plain(REAL_REPLY)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks, [])

    async def test_menu_message_ignored(self):
        # /start 后 bot 先发常驻菜单，不能当成最终回执
        c = VerifyClient([
            plain(MENU, 200),
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 201),
            plain(REAL_REPLY, 202),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$1.15")
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(1))

    async def test_edited_verify_message_becomes_result(self):
        # 实测：bot 把同一条验证消息编辑成结果（edit_date 晚 1 秒）
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 100),
            plain(REAL_REPLY, 100),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$1.15")

    async def test_retry_after_wrong_answer(self):
        # 答错可重试：点「🧧 抢红包」按钮后再等到账
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 100),
            retry_msg(msg_id=100),
            plain(REAL_REPLY, 101),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(len(c.clicks), 2)
        self.assertEqual(c.clicks[0].data, expected_data(1))
        self.assertEqual(c.clicks[1].data, expected_data(0))

    async def test_retry_without_button_falls_back_to_blocked(self):
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 100),
            plain(RETRY, 100),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "blocked")

    async def test_callback_answer_carries_result(self):
        # bot 不发新消息，结果直接放在 GetBotCallbackAnswer 的 message 里
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 100),
        ])
        c.callback_message = "🧧 抢到了！红包：$2.00，已存入奖金余额。"
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$2.00")

    async def test_progress_callback_answer_not_settled(self):
        c = VerifyClient([
            verify_msg(V_PICK, ["🎸", "🐯", "🌙", "✈️", "🍓", "🍎"], 100),
            plain(REAL_REPLY, 101),
        ])
        c.callback_message = "✅ 验证通过，正在抢……"
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)


if __name__ == "__main__":
    unittest.main()
