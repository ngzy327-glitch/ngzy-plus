"""SnapEX「抢红包」红包识别与领取回归。

真实链路：群内一个 inline URL 按钮「🧧 抢红包」，长按可复制
https://t.me/snapex_game?start=hb_qzuwsggf_eratxw4d；
点击后跳转 @snapex_game 私聊，bot 回「🧧 抢到了！…的红包：$1.15，已存入奖金余额」。

此前 classify 对它返回 None（钱包未登记 + 按钮不含「领取」关键词），
grabber 把「rp is None + 正文含红包 + 有按钮」一律当成未解锁红包，只广播不领取。
"""
import inspect
import unittest
from types import SimpleNamespace

from core import detector, grabber
from core.claimers import snapex as S
from core.claimers.snapex import SnapexClaimer

URL = "https://t.me/snapex_game?start=hb_qzuwsggf_eratxw4d"
START = "hb_qzuwsggf_eratxw4d"
REAL_REPLY = ("🧧 抢到了！ wudie 的红包：$1.15，已存入奖金余额。\n\n"
              "奖金可以直接玩。所有游戏投注累计满奖金的 10 倍（流水 10 倍），"
              "奖金连同赢利全部可提现：还差 $11.50，7 天内有效。\n\n"
              "你是第 1 个抢到的（共 5 个）。")


def fake_msg(url=None, label="🧧 抢红包",
             text="🧧 SnapEX 发送了一个红包\n点击抢红包领取",
             entities=None):
    btn = SimpleNamespace(text=label, url=url)
    row = SimpleNamespace(buttons=[btn] if url else [])
    rm = SimpleNamespace(rows=[row]) if url else None
    return SimpleNamespace(
        raw_text=text, text=text, reply_markup=rm, entities=entities or [],
        via_bot=None, via_bot_id=None, from_id=None, sender=None)


class FindSnapex(unittest.TestCase):
    def test_url_button(self):
        self.assertEqual(detector.find_snapex(fake_msg(URL)),
                         ("snapex_game", START))

    def test_plain_text_link(self):
        m = fake_msg(None, text=f"红包来了 {URL} 快抢")
        self.assertEqual(detector.find_snapex(m), ("snapex_game", START))

    def test_text_url_entity(self):
        m = fake_msg(None, text="🧧 红包",
                     entities=[SimpleNamespace(url=URL)])
        self.assertEqual(detector.find_snapex(m), ("snapex_game", START))

    def test_nav_links_ignored(self):
        for p in ("grp_welcome", "vip", "home", "help", "grp_zh"):
            self.assertIsNone(detector.find_snapex(fake_msg(
                f"https://t.me/snapex_game?start={p}", label="🎮 去玩")))

    def test_startapp_ignored(self):
        self.assertIsNone(detector.find_snapex(
            fake_msg("https://t.me/snapex_game?startapp=grp_zh", label="🎮 充值")))

    def test_other_bot_ignored(self):
        self.assertIsNone(detector.find_snapex(
            fake_msg("https://t.me/other_bot?start=hb_abc", label="🧧 抢红包")))

    def test_claim_label_allows_non_hb_start(self):
        self.assertEqual(detector.find_snapex(fake_msg(
            "https://t.me/snapex_game?start=xyz_123", label="🧧 抢红包")),
            ("snapex_game", "xyz_123"))


class ClassifySnapex(unittest.TestCase):
    def test_returns_dm_captcha_not_none_or_locked(self):
        rp = detector.classify(fake_msg(URL))
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "dm_captcha")
        self.assertEqual(rp.wallet, "snapex")
        self.assertEqual(rp.start_param, START)
        self.assertEqual(rp.webapp_bot, "snapex_game")
        self.assertEqual(rp.state, "claimable")

    def test_locked_text_still_claimable(self):
        m = fake_msg(URL, text="🧧 红包\n未解锁，点击抢红包领取")
        rp = detector.classify(m)
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "dm_captcha")
        self.assertEqual(rp.state, "claimable")

    def test_claim_link(self):
        self.assertEqual(detector.claim_link(fake_msg(URL)), URL)

    def test_registry(self):
        self.assertEqual(detector.WALLET_BOTS[8909006119], "snapex")
        self.assertEqual(detector.WALLET_USERNAMES["snapex_game"], "snapex")
        self.assertIn("snapex", detector.WALLET_LABELS)


class ParseAmount(unittest.TestCase):
    def test_real_reply_amount(self):
        self.assertEqual(S.parse_amount(REAL_REPLY), "$1.15")

    def test_not_the_10x_wager(self):
        self.assertEqual(S.parse_amount(REAL_REPLY), "$1.15")

    def test_unit_form(self):
        self.assertEqual(S.parse_amount("🧧 抢到了 8.88 USDT"), "8.88 USDT")

    def test_none(self):
        self.assertIsNone(S.parse_amount(""))
        self.assertIsNone(S.parse_amount("✅ 验证通过，正在抢……"))


class FakeClient:
    def __init__(self, replies=(), fail_send=False, fail_entity=False):
        self.replies = list(replies)
        self.handlers = []
        self.sent = []
        self.fail_send = fail_send
        self.fail_entity = fail_entity

    async def get_entity(self, v):
        if self.fail_entity:
            raise ValueError("bad username")
        return SimpleNamespace(id=8909006119)

    async def get_input_entity(self, e):
        return "peer"

    def add_event_handler(self, h, ev):
        self.handlers.append(h)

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


class ClaimSnapex(unittest.IsolatedAsyncioTestCase):
    async def test_success_after_progress_reply(self):
        c = FakeClient(["✅ 验证通过，正在抢……", REAL_REPLY])
        r = await SnapexClaimer(c).claim("snapex_game", START, {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "$1.15")
        self.assertEqual(c.sent, [f"/start {START}"])
        self.assertEqual(c.handlers, [])
        self.assertFalse(r.retryable)

    async def test_empty_packet(self):
        c = FakeClient(["❌ 未抢到，红包已被抢完"])
        r = await SnapexClaimer(c).claim("snapex_game", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "exhausted")

    async def test_blocked(self):
        c = FakeClient(["条件不满足，流水不足"])
        r = await SnapexClaimer(c).claim("snapex_game", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "blocked")

    async def test_progress_only_is_retryable_timeout(self):
        c = FakeClient(["✅ 验证通过，正在抢……"])
        r = await SnapexClaimer(c).claim("snapex_game", START, {}, timeout=0.05)
        self.assertFalse(r.ok)
        self.assertTrue(r.retryable)
        self.assertEqual(c.handlers, [])

    async def test_already_claimed_real_reply(self):
        # 实盘真实回执：同一红包重复进入时 bot 回这一句，不算本次到账
        c = FakeClient(["你已经抢过这个红包了：**$1.15**。"])
        r = await SnapexClaimer(c).claim("snapex_game", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "already_claimed")
        self.assertIsNone(r.amount)
        self.assertFalse(r.retryable)

    async def test_unknown_reply(self):
        c = FakeClient(["👋 欢迎来到 SnapEX"])
        r = await SnapexClaimer(c).claim("snapex_game", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "unknown_reply")

    async def test_invalid_bot(self):
        c = FakeClient(fail_entity=True)
        r = await SnapexClaimer(c).claim("nope_bot", START, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "invalid_bot")

    async def test_send_failure(self):
        c = FakeClient(fail_send=True)
        r = await SnapexClaimer(c).claim("snapex_game", START, {})
        self.assertFalse(r.ok)
        self.assertTrue(r.retryable)


class Wiring(unittest.TestCase):
    def test_grabber_routes_snapex_to_dedicated_claimer(self):
        src = inspect.getsource(grabber.OKPayGrabber)
        self.assertIn("_run_snapex_direct", src)
        self.assertIn("SnapexClaimer", src)
        self.assertIn('"snapex"', src)


if __name__ == "__main__":
    unittest.main()
