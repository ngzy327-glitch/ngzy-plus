"""SnapEX 固定模板「脚本直出」回归（2026-12-01 提速需求）。

用户明确：闪赢验证只有三种固定模板 —— ① 选 🧧 emoji、② 计算题
「七减三 等于几」、③ 6 个 emoji 里选不同的那个，要求直接用脚本针对，
不要先调千问视觉（渲染题面图 + 网络往返太慢）。

本文件验证：
  - 三种模板 + 文字作答型在完整 claim 链路里 **ask_ai_verify 一次都不调用**；
  - 点击/发送的答案正确（即使故意把 AI 答案设成错的也不受影响）；
  - 规则解不出时才降级到 AI 兜底（能力不回归）；
  - 解不出绝不盲点/盲发。
"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.claimers import snapex as S
from core.claimers.snapex import SnapexClaimer

BOT_ID = 8909006119
TOKEN = "hb:hc:unittest"
HEAD = "🧧 **抢之前，先做个小验证**\n\n"
TAIL = "\n\n⏱ 30 秒内点对，这份红包就是你的。答错或超时，这次不算。"
REAL_REPLY = ("🧧 抢到了！ wudie 的红包：$1.15，已存入奖金余额。\n\n"
              "奖金可以直接玩。所有游戏投注累计满奖金的 10 倍（流水 10 倍），"
              "奖金连同赢利全部可提现：还差 $11.50，7 天内有效。")
V_TEXT_CN = (HEAD + "**九减三** 等于几？\n\n"
             "请直接回复答案（阿拉伯数字或汉字）")


def cb(text, idx):
    cls = type("InlineButtonTypeCallback", (), {})
    t = cls()
    t.data = f"{TOKEN}:{idx}".encode()
    return SimpleNamespace(text=text, type=t)


def buttons_of(labels):
    return [cb(labels[i], i) for i in range(len(labels))]


def verify_msg(text, labels, msg_id=100):
    bs = buttons_of(labels)
    rows = [SimpleNamespace(buttons=bs[0:3]),
            SimpleNamespace(buttons=bs[3:6])]
    return SimpleNamespace(id=msg_id, text=text,
                           reply_markup=SimpleNamespace(rows=rows))


def plain(text, msg_id=200):
    return SimpleNamespace(id=msg_id, text=text, reply_markup=None)


def expected_data(idx):
    return f"{TOKEN}:{idx}".encode()


class TextClient:
    """极简假 Telethon 客户端：/start 后按脚本回放 bot 私聊消息。"""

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


# (名称, 题干, 按钮标签, 期望点中的按钮下标)
TEMPLATES = [
    # ② 计算题（截图原题 + 用户例子）
    ("算式-七加六", HEAD + "七加六 等于几?" + TAIL,
     ["7", "11", "17", "12", "13", "18"], 4),
    ("算式-七加三", HEAD + "七加三 等于几?" + TAIL,
     ["13", "7", "9", "8", "11", "10"], 5),
    ("算式-七减三", HEAD + "七减三 等于几?" + TAIL,
     ["4", "7", "3", "10", "5", "6"], 0),
    ("算式-阿拉伯", HEAD + "**2 + 4** 等于几?" + TAIL,
     ["0", "5", "2", "9", "6", "4"], 4),
    ("算式-汉字按钮", HEAD + "九减三 等于几?" + TAIL,
     ["三", "九", "一", "十二", "六", "五"], 4),
    # ① 选出 🧧 emoji
    ("选🧧-请点出红包", HEAD + "请点出 **红包**" + TAIL,
     ["🐯", "⚽", "🧧", "🍎", "🚀", "🎉"], 2),
    ("选🧧-请点 红包", HEAD + "请点：**红包**" + TAIL,
     ["🍎", "🧧", "🐱", "⚽", "🎁", "🚀"], 1),
    ("选🧧-题目给emoji", HEAD + "请点：**🧧**" + TAIL,
     ["🐯", "⚽", "🧧", "🍎", "🚀", "🎉"], 2),
    # ③ 6 个 emoji 找不同
    ("找不同-5猫1红包", HEAD + "请点出 **和别的不一样** 的那个" + TAIL,
     ["🐱", "🐱", "🐱", "🧧", "🐱", "🐱"], 3),
    ("找不同-5苹果1香蕉", HEAD + "请点出和别的不一样的那个" + TAIL,
     ["🍎", "🍎", "🍌", "🍎", "🍎", "🍎"], 2),
]


class SolveTemplates(unittest.TestCase):
    """纯函数层：三种固定模板全部本地解出，解不出返回 None（不盲点）。"""

    def test_all_templates_solved_locally(self):
        for name, text, labels, want_idx in TEMPLATES:
            with self.subTest(name=name):
                data, label, reason, kind = S.solve_verify(
                    text, buttons_of(labels))
                self.assertEqual(data, expected_data(want_idx),
                                 f"{name}: {reason}")
                self.assertEqual(label, labels[want_idx])
                self.assertTrue(S.is_verify_message(text))

    def test_odd_no_unique_never_clicks(self):
        # 变体选择符导致所有按钮归一化后相同，无法确定唯一项 → 不盲点
        text = HEAD + "请点出和别的不一样的那个" + TAIL
        labels = ["❤️", "❤", "❤️", "❤️", "❤️", "❤️"]
        data, label, reason, kind = S.solve_verify(text, buttons_of(labels))
        self.assertIsNone(data)
        self.assertEqual(kind, "odd_one_out")

    def test_answer_not_in_buttons_never_clicks(self):
        text = HEAD + "**9 + 9** 等于几?" + TAIL
        data, label, reason, kind = S.solve_verify(
            text, buttons_of(["1", "2", "3", "4", "5", "6"]))
        self.assertIsNone(data)
        self.assertEqual(kind, "math")

    def test_text_verify_no_buttons(self):
        ar, cn, reason, kind = S.solve_text_verify(V_TEXT_CN)
        self.assertEqual((ar, cn, kind), ("6", "六", "math"))


class FastPathNeverCallsAI(unittest.IsolatedAsyncioTestCase):
    """完整链路：固定模板直出，AI 视觉一次都不调用。"""

    async def _assert_fast(self, text, labels, want_idx):
        c = TextClient([verify_msg(text, labels, 100), plain(REAL_REPLY, 101)])
        # 故意给一个错误答案：若代码仍走 AI 主答，点击必然出错/落空
        ai = AsyncMock(return_value={"answer": "999"})
        with patch.object(S, "ask_ai_verify", new=ai):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok, f"{text[:30]!r} 未领取成功: {r.error_reason}")
        self.assertEqual(len(c.clicks), 1)
        self.assertEqual(c.clicks[0].data, expected_data(want_idx))
        ai.assert_not_called()          # ← 核心：零 AI 调用

    async def test_all_templates_fast(self):
        for name, text, labels, want_idx in TEMPLATES:
            with self.subTest(name=name):
                await self._assert_fast(text, labels, want_idx)

    async def test_text_answer_fast(self):
        c = TextClient([plain(V_TEXT_CN, 100), plain(REAL_REPLY, 101)])
        ai = AsyncMock(return_value={"answer": "999"})
        with patch.object(S, "ask_ai_verify", new=ai):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.sent, ["/start hb_abc", "6"])
        ai.assert_not_called()

    async def test_ai_disabled_still_fast(self):
        """SNAPEX_AI_VERIFY=0 时规则照常直出（连兜底都不需要）。"""
        text, labels, want_idx = TEMPLATES[0][1], TEMPLATES[0][2], TEMPLATES[0][3]
        c = TextClient([verify_msg(text, labels, 100), plain(REAL_REPLY, 101)])
        with patch.dict(os.environ, {"SNAPEX_AI_VERIFY": "0"}), \
             patch.object(S, "ask_ai_verify", new=AsyncMock()) as ai:
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(want_idx))
        ai.assert_not_called()


class AIFallbackPreserved(unittest.IsolatedAsyncioTestCase):
    """规则表未覆盖的题型仍由千问视觉兜底（能力不回归）。"""

    async def test_unknown_word_falls_back_to_ai(self):
        # 「独角兽」不在中文词→emoji 映射表 → 规则解不出 → 才调 AI
        text = HEAD + "请点：**独角兽**" + TAIL
        labels = ["🍎", "🦄", "⚽", "⭐", "🍇", "🐼"]
        c = TextClient([verify_msg(text, labels, 100), plain(REAL_REPLY, 101)])
        ai = AsyncMock(return_value={"index": 2})
        with patch.object(S, "ask_ai_verify", new=ai):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(1))
        ai.assert_awaited_once()

    async def test_ai_answer_value_fallback(self):
        text = HEAD + "请点：**独角兽**" + TAIL
        labels = ["🍎", "🦄", "⚽", "⭐", "🍇", "🐼"]
        c = TextClient([verify_msg(text, labels, 100), plain(REAL_REPLY, 101)])
        ai = AsyncMock(return_value={"answer": "🦄"})
        with patch.object(S, "ask_ai_verify", new=ai):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {})
        self.assertTrue(r.ok)
        self.assertEqual(c.clicks[0].data, expected_data(1))
        ai.assert_awaited_once()

    async def test_unsolved_no_blind_click(self):
        """规则解不出 + AI 也给不出有效答案 → 不点击、不误报成功。"""
        text = HEAD + "请点：**独角兽**" + TAIL
        labels = ["🍎", "🦄", "⚽", "⭐", "🍇", "🐼"]
        c = TextClient([verify_msg(text, labels, 100), plain(REAL_REPLY, 101)])
        with patch.object(S, "ask_ai_verify", new=AsyncMock(return_value=None)), \
             patch.object(SnapexClaimer, "_notify_verify_issue",
                          new=AsyncMock()):
            r = await SnapexClaimer(c).claim("snapex_game", "hb_abc", {},
                                             timeout=2.0)
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "verify_unsolved")
        self.assertEqual(c.clicks, [])


if __name__ == "__main__":
    unittest.main()
