"""SnapEX「另一种验证」回归：文字作答 + 汉字/大写数字按钮。

2026-11-29 用户反馈：闪赢（SnapEX）还有一类验证，题目是中文算式
「九减三等于几」，答案可以用阿拉伯数字或汉字；这类题不给 inline 按钮，
需要把答案当普通消息直接发给 bot。

覆盖：
  - 算式/计数题文字作答（阿拉伯数字、汉字、答错换格式）
  - 题目带说明文字时仍能正确求解
  - 答案按钮写成汉字/大写数字（六、陸、贰拾）时按数值等价匹配
  - 解不出绝不盲发（沿用原有「不盲点」约定）
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.claimers import snapex as S
from core.claimers.snapex import SnapexClaimer

BOT_ID = 8909006119
TOKEN = "hb:hc:unittest"
TAIL = "⏱ 30 秒内点对，这份红包就是你的。答错或超时，这次不算。"
REAL_REPLY = ("🧧 抢到了！ wudie 的红包：$1.15，已存入奖金余额。\n\n"
              "奖金可以直接玩。所有游戏投注累计满奖金的 10 倍（流水 10 倍），"
              "奖金连同赢利全部可提现：还差 $11.50，7 天内有效。")

# 文字作答型验证：无 inline 按钮
V_TEXT_CN = ("🧧 **抢之前，先做个小验证**\n\n"
             "**九减三** 等于几？\n\n"
             "请直接回复答案（阿拉伯数字或汉字）")
V_TEXT_CN_HINT = ("🧧 **抢之前，先做个小验证**\n\n"
                  "**九减三** 等于几？\n\n"
                  "请用汉字回答，30 秒内有效。")
V_TEXT_NO_HEADER = "请回答：九减三等于几？答案用阿拉伯数字或汉字"
V_TEXT_AR = ("🧧 **抢之前，先做个小验证**\n\n"
             "**9 − 3** 等于几？\n\n"
             "请直接输入答案（阿拉伯数字或汉字）")
V_TEXT_COUNT = ("🧧 **抢之前，先做个小验证**\n\n"
                "下面有几个 🧧？\n\n🐱 🧧 ⚽ ⚽ 🐱 🧧\n\n"
                "请直接回复答案（阿拉伯数字或汉字）")
WRONG = "❌ 答错了，这次不算，再试一次。"


def cb(text, idx):
    cls = type("InlineButtonTypeCallback", (), {})
    t = cls()
    t.data = f"{TOKEN}:{idx}".encode()
    return SimpleNamespace(text=text, type=t)


def buttons_of(labels):
    return [cb(labels[i], i) for i in range(len(labels))]


def verify_msg(text, labels, msg_id=100):
    rows = [SimpleNamespace(buttons=buttons_of(labels)[0:3]),
            SimpleNamespace(buttons=buttons_of(labels)[3:6])]
    return SimpleNamespace(id=msg_id, text=text,
                           reply_markup=SimpleNamespace(rows=rows))


def plain(text, msg_id=200):
    return SimpleNamespace(id=msg_id, text=text, reply_markup=None)


def expected_data(idx):
    return f"{TOKEN}:{idx}".encode()


class NumberHelpers(unittest.TestCase):
    """汉字/大写数字解析与生成。"""

    def test_to_cn_number(self):
        self.assertEqual(S.to_cn_number(0), "零")
        self.assertEqual(S.to_cn_number(6), "六")
        self.assertEqual(S.to_cn_number(10), "十")
        self.assertEqual(S.to_cn_number(11), "十一")
        self.assertEqual(S.to_cn_number(20), "二十")
        self.assertEqual(S.to_cn_number(25), "二十五")
        self.assertEqual(S.to_cn_number(105), "一百零五")
        self.assertEqual(S.to_cn_number(-2), "负二")

    def test_cn_number_aliases(self):
        self.assertEqual(S._cn_number("陆"), 6)
        self.assertEqual(S._cn_number("陸"), 6)
        self.assertEqual(S._cn_number("贰拾"), 20)
        self.assertEqual(S._cn_number("廿三"), 23)
        self.assertEqual(S._cn_number("卅"), 30)
        self.assertEqual(S._cn_number("壹佰零伍"), 105)

    def test_button_number(self):
        self.assertEqual(S._button_number("6"), 6)
        self.assertEqual(S._button_number("06"), 6)
        self.assertEqual(S._button_number("六"), 6)
        self.assertEqual(S._button_number("陸"), 6)
        self.assertEqual(S._button_number("贰拾"), 20)
        self.assertIsNone(S._button_number("🧧"))
        self.assertIsNone(S._button_number("abc"))


class QuizAnswer(unittest.TestCase):
    """题目行带说明文字、中文数字、全角符号都能求解。"""

    def test_variants(self):
        cases = (
            ("九减三 等于几？", "6"),
            ("请回答：九减三等于几？答案用阿拉伯数字或汉字", "6"),
            ("**9 − 3** 等于几？", "6"),
            ("**2 + 4** 等于几？", "6"),
            ("**二减二** 等于几？", "0"),
            ("**二十除以四** 等于几？", "5"),
            ("**十一加二** 等于几？", "13"),
            ("请用汉字回答：八减一等于几？", "7"),
        )
        for q, want in cases:
            with self.subTest(q=q):
                self.assertEqual(S._quiz_answer(q), want)

    def test_chained_expr(self):
        self.assertEqual(S._quiz_answer("**2 + 4 + 1** 等于几？"), "7")


class SolveTextVerify(unittest.TestCase):
    """文字作答纯函数：返回阿拉伯数字 + 汉字两种答案。"""

    def test_math_cn(self):
        ar, cn, reason, kind = S.solve_text_verify(V_TEXT_CN)
        self.assertEqual(kind, "math", reason)
        self.assertEqual((ar, cn), ("6", "六"))

    def test_math_no_header(self):
        ar, cn, reason, kind = S.solve_text_verify(V_TEXT_NO_HEADER)
        self.assertEqual(kind, "math", reason)
        self.assertEqual((ar, cn), ("6", "六"))

    def test_math_arabic(self):
        ar, cn, _, kind = S.solve_text_verify(V_TEXT_AR)
        self.assertEqual(kind, "math")
        self.assertEqual((ar, cn), ("6", "六"))

    def test_count(self):
        ar, cn, reason, kind = S.solve_text_verify(V_TEXT_COUNT)
        self.assertEqual(kind, "count", reason)
        self.assertEqual((ar, cn), ("2", "二"))

    def test_unsolved_no_answer(self):
        ar, cn, reason, kind = S.solve_text_verify(
            "请回答：和别的不一样的是哪个？请直接回复答案")
        self.assertIsNone(ar)
        self.assertIsNone(cn)

    def test_is_verify_message(self):
        for t in (V_TEXT_CN, V_TEXT_CN_HINT, V_TEXT_NO_HEADER, V_TEXT_AR,
                  V_TEXT_COUNT, "请回答：九减三等于几？"):
            with self.subTest(t=t[:30]):
                self.assertTrue(S.is_verify_message(t))
        for t in (REAL_REPLY, "✅ 验证通过，正在抢……",
                  "你已经抢过这个红包了：**$1.15**。"):
            with self.subTest(t=t[:30]):
                self.assertFalse(S.is_verify_message(t))


class HanziButtons(unittest.TestCase):
    """答案选项写成汉字/大写数字时也要点中。"""

    def test_hanzi_button(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**九减三** 等于几？\n\n{TAIL}"
        data, label, reason, kind = S.solve_verify(
            text, buttons_of(["三", "六", "九", "一", "十二", "五"]))
        self.assertEqual(kind, "math", reason)
        self.assertEqual(label, "六")
        self.assertEqual(data, expected_data(1))

    def test_big_writing_button(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**二十除以四** 等于几？\n\n{TAIL}"
        data, label, reason, _ = S.solve_verify(
            text, buttons_of(["贰", "伍", "陸", "壹", "肆", "叁"]))
        self.assertEqual(label, "伍", reason)
        self.assertEqual(data, expected_data(1))

    def test_mixed_digits_and_hanzi(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**3 + 7** 等于几？\n\n{TAIL}"
        data, label, reason, _ = S.solve_verify(
            text, buttons_of(["6", "12", "7", "8", "十", "13"]))
        self.assertEqual(label, "十", reason)
        self.assertEqual(data, expected_data(4))

    def test_existing_arabic_buttons_unchanged(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**2 + 4** 等于几？\n\n{TAIL}"
        data, label, _, _ = S.solve_verify(
            text, buttons_of(["0", "5", "2", "9", "6", "4"]))
        self.assertEqual(label, "6")
        self.assertEqual(data, expected_data(4))


class TextClient:
    """按脚本喂 bot 私聊消息；只有 /start 会重放脚本，避免发送答案时递归。"""

    def __init__(self, script):
        self.script = list(script)
        self.handlers = []
        self.sent = []
        self.clicks = []

    async def get_entity(self, v):
        return SimpleNamespace(id=BOT_ID)

    async def get_input_entity(self, e):
        return "peer"

    def add_event_handler(self, h, ev):
        self.handlers.append(h)

    def remove_event_handler(self, h, *args):
        if h in self.handlers:
            self.handlers.remove(h)

    async def send_message(self, entity, text, **kwargs):
        self.sent.append(text)
        if text.startswith("/start"):
            for item in self.script:
                await self.handlers[-1](SimpleNamespace(message=item))
                await asyncio.sleep(0.02)

    async def __call__(self, req):
        self.clicks.append(req)
        return SimpleNamespace(message="")


class ClaimTextVerify(unittest.IsolatedAsyncioTestCase):
    """完整链路：文字验证 → 发答案 → 到账回执。"""

    def setUp(self):
        # 单测隔离 AI，保持规则路径可测（生产环境 AI 默认开启）
        p = patch.object(S, "ask_ai_verify", new=AsyncMock(return_value=None))
        p.start()
        self.addCleanup(p.stop)

    async def test_send_arabic_answer_then_success(self):
        c = TextClient([plain(V_TEXT_CN, 100), plain(REAL_REPLY, 101)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$1.15")
        self.assertEqual(c.sent, ["/start hb_abc", "6"])
        self.assertEqual(c.clicks, [])

    async def test_send_hanzi_when_hinted(self):
        c = TextClient([plain(V_TEXT_CN_HINT, 100), plain(REAL_REPLY, 101)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "六"])

    async def test_no_header_text_verify(self):
        c = TextClient([plain(V_TEXT_NO_HEADER, 100), plain(REAL_REPLY, 101)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "6"])

    async def test_unknown_wording_fallback(self):
        # bot 换了提示文案，既没有「抢之前」也没有「请输入」：仍按验证题处理
        c = TextClient([plain("请回答：九减三等于几？", 100),
                        plain(REAL_REPLY, 101)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "6"])

    async def test_wrong_answer_switches_format(self):
        # 先发阿拉伯数字，答错后自动换汉字重发
        c = TextClient([
            plain(V_TEXT_CN, 100),
            plain(WRONG, 101),
            plain(REAL_REPLY, 102),
        ])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "6", "六"])
        self.assertEqual(c.clicks, [])

    async def test_count_text_answer(self):
        c = TextClient([plain(V_TEXT_COUNT, 100), plain(REAL_REPLY, 101)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "2"])

    async def test_unsolved_no_send_and_notify(self):
        text = "请回答：和别的不一样的是哪个？请直接回复答案"
        c = TextClient([plain(text, 100)])
        with patch.object(SnapexClaimer, "_notify_verify_issue",
                          new=AsyncMock()) as notify:
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "verify_unsolved")
        self.assertEqual(c.sent, ["/start hb_abc"])   # 绝不盲发
        notify.assert_awaited_once()

    async def test_button_verify_still_clicks(self):
        # 原有按钮题不受影响：仍然点 callback，不发文字答案
        msg = verify_msg(
            f"🧧 **抢之前，先做个小验证**\n\n**2 + 4** 等于几？\n\n{TAIL}",
            ["0", "5", "2", "9", "6", "4"], 100)
        c = TextClient([msg, plain(REAL_REPLY, 101)])
        r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc"])
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(4))


class AiParsing(unittest.TestCase):
    """千问视觉输出解析 + 题面渲染（不联网）。"""

    def test_parse_index(self):
        self.assertEqual(S._parse_ai_reply('{"index": 2}', 6), {"index": 2})

    def test_parse_index_as_string(self):
        self.assertEqual(S._parse_ai_reply('{"index": "3"}', 6), {"index": 3})

    def test_parse_with_think_and_code_fence(self):
        raw = '<think>9-3=6，第2个按钮</think>\n```json\n{"index": 2}\n```'
        self.assertEqual(S._parse_ai_reply(raw, 6), {"index": 2})

    def test_parse_out_of_range_index(self):
        self.assertIsNone(S._parse_ai_reply('{"index": 0}', 6))
        self.assertIsNone(S._parse_ai_reply('{"index": 9}', 6))

    def test_parse_text_answer(self):
        self.assertEqual(S._parse_ai_reply('{"answer": "6"}', 0), {"answer": "6"})
        self.assertEqual(S._parse_ai_reply('{"answer": "六"}', 0), {"answer": "六"})

    def test_parse_label(self):
        self.assertEqual(S._parse_ai_reply('{"label": "🍑"}', 6), {"label": "🍑"})

    def test_parse_garbage(self):
        self.assertIsNone(S._parse_ai_reply("我觉得应该选第二个", 6))
        self.assertIsNone(S._parse_ai_reply("", 6))

    def test_render_verify_image(self):
        png = S.render_verify_image(V_TEXT_CN, ["3", "六", "9", "1", "12", "5"])
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertGreater(len(png), 1000)


class ClaimAiVerify(unittest.IsolatedAsyncioTestCase):
    """AI 优先于规则；AI 不可用或结果非法时自动回退规则。"""

    async def test_ai_index_rescues_rule_failure(self):
        # 规则解不出「独角兽」（映射表缺词），AI 直接报按钮编号 → 成功
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**独角兽**\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["🍎", "🦄", "⚽", "⭐", "🍇", "🐼"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"index": 2})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(1))

    async def test_ai_answer_matches_hanzi_button(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**九减三** 等于几？\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["三", "九", "一", "十二", "六", "五"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "6"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(4))

    async def test_ai_label_matches_emoji_button(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**桃子**\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["🍇", "🍌", "🥕", "🍉", "🍑", "🌙"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"label": "🍑"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(4))

    async def test_ai_text_answer(self):
        c = TextClient([plain(V_TEXT_CN, 100), plain(REAL_REPLY, 101)])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "6"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "6"])

    async def test_ai_text_answer_switches_format_on_wrong(self):
        # AI 给阿拉伯数字，答错后自动补发汉字答案
        c = TextClient([plain(V_TEXT_CN, 100), plain(WRONG, 101),
                        plain(REAL_REPLY, 102)])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "6"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "6", "六"])

    async def test_ai_failure_falls_back_to_rule(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**2 + 4** 等于几？\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["0", "5", "2", "9", "6", "4"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify", new=AsyncMock(return_value=None)):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(4))

    async def test_ai_invalid_index_falls_back_to_rule(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**2 + 4** 等于几？\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["0", "5", "2", "9", "6", "4"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"index": 99})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(4))


class ResolveAnswer(unittest.TestCase):
    """AI 答案值 → 按钮的确定性映射：数值等价 / emoji / 中文词。"""

    def test_numeric_equivalence(self):
        cbs = [(l, str(i).encode()) for i, l in
               enumerate(["3", "六", "9", "1", "12", "5"])]
        d, lab = S._resolve_answer("6", cbs)
        self.assertEqual(lab, "六")
        self.assertEqual(d, b"1")

    def test_emoji_normalization(self):
        cbs = [(l, str(i).encode()) for i, l in
               enumerate(["🍇", "🔑", "🌸", "🐟", "🍑", "🐯"])]
        self.assertEqual(S._resolve_answer("🍑", cbs)[1], "🍑")

    def test_chinese_word_to_emoji(self):
        cbs = [(l, str(i).encode()) for i, l in
               enumerate(["🍇", "🔑", "🌸", "🐟", "🍑", "🐯"])]
        self.assertEqual(S._resolve_answer("桃子", cbs)[1], "🍑")

    def test_value_not_in_buttons(self):
        cbs = [(l, str(i).encode()) for i, l in
               enumerate(["0", "5", "2", "9", "6", "4"])]
        self.assertEqual(S._resolve_answer("999", cbs), (None, None))


class ClaimAiAnswerValue(unittest.IsolatedAsyncioTestCase):
    """AI 只给答案值时的完整链路：映射按钮 / 覆盖规则盲区 / 幻觉回退。"""

    async def test_numeric_answer_picks_matching_button(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n**四加七** 等于几？\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["15", "17", "16", "8", "13", "11"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "11"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(5))

    async def test_chinese_word_answer_picks_emoji_button(self):
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**桃子**\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["🍇", "🔑", "🌸", "🐟", "🍑", "🐯"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "桃子"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(4))

    async def test_ai_answer_rescues_rule_blind_spot(self):
        # 规则映射表没有「独角兽」，AI 直接给 emoji 答案值 → 命中
        text = f"🧧 **抢之前，先做个小验证**\n\n请点：**独角兽**\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["🍎", "🦄", "⚽", "⭐", "🍇", "🐼"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "🦄"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(1))

    async def test_hallucinated_answer_falls_back_to_rule(self):
        # AI 给了按钮里根本不存在的答案值 → 不盲点，改用规则结果
        text = f"🧧 **抢之前，先做个小验证**\n\n**2 + 4** 等于几？\n\n{TAIL}"
        c = TextClient([
            verify_msg(text, ["0", "5", "2", "9", "6", "4"], 100),
            plain(REAL_REPLY, 101),
        ])
        with patch.object(S, "ask_ai_verify",
                          new=AsyncMock(return_value={"answer": "999"})):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(4))


if __name__ == "__main__":
    unittest.main()
