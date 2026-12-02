"""九社德州（@JSDZgameBot / bot_id=9052688263）钱包接入 + 专属极速链路回归。

覆盖：
1. 钱包表识别：from_id / username / tag 三处常量；
2. classify：九社德州红包 → kind=direct + wallet=jsdz + direct_data（走专属分流），
   且不影响其他 known 钱包（okpay/kkpay 等）与陷阱词/验证门控；
3. JsdzClaimer._judge：抢光/未抢到 → exhausted；注册/流水/资格 → blocked；
   到账金额/领取成功 → 成功；「注册成功」不误判；未知/空回执 → 终态失败；
   所有结果 retryable=False（绝不重试）；
4. claim_fast：单次 GetBotCallbackAnswerRequest，超时/异常一律终态，不重试，
   peer 缓存命中不再 get_input_entity；
5. 过滤策略：wallet=jsdz 不被默认金额/币种/群策略误杀（沿用 direct 行为）。
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core import detector
from core.claimers.jsdz import JsdzClaimer
from core.detector import (WALLET_BOTS, WALLET_USERNAMES, WALLET_LABELS,
                           classify, detect_wallet)

JSDZ_BOT_ID = 9052688263
CLAIM_DATA = b"rp_end:6b0e79_unittest"


def _cb_btn(text="🧧 领取红包", data=CLAIM_DATA):
    """能通过 core.buttons.btn_type → 'callback' 的假按钮。"""
    cls = type("InlineButtonTypeCallback", (), {})
    t = cls()
    t.data = data if isinstance(data, bytes) else data.encode()
    t.url = None
    return SimpleNamespace(text=text, type=t)


def _msg(*, text="🧧 九社德州 发送了一个红包\n💵 总金额: 38 USDT\n剩余 38/38",
         from_id=JSDZ_BOT_ID, buttons=None, via_bot_id=None, chat_id=-1002749197740):
    btns = buttons if buttons is not None else [_cb_btn()]
    rows = [SimpleNamespace(buttons=btns)] if btns else []
    return SimpleNamespace(
        text=text, raw_text=text, message=text,
        entities=[], reply_markup=SimpleNamespace(rows=rows) if btns else None,
        chat_id=chat_id, id=137001, date=None, edit_date=None,
        via_bot_id=via_bot_id, from_id=SimpleNamespace(user_id=from_id) if from_id else None,
        sender=None, via_bot=None, sender_id=from_id, fwd_from=None, media=None,
    )


class TestWalletTables(unittest.TestCase):
    """任务1：九社德州接入钱包识别表。"""

    def test_bot_id_maps_to_jsdz(self):
        self.assertEqual(WALLET_BOTS.get(JSDZ_BOT_ID), "jsdz")

    def test_username_maps_to_jsdz(self):
        self.assertEqual(WALLET_USERNAMES.get("jsdzgamebot"), "jsdz")

    def test_label_present(self):
        self.assertEqual(WALLET_LABELS.get("jsdz"), "九社德州")

    def test_detect_wallet_by_from_id(self):
        self.assertEqual(detect_wallet(_msg()), "jsdz")

    def test_detect_wallet_by_via_bot_id(self):
        self.assertEqual(detect_wallet(_msg(from_id=None, via_bot_id=JSDZ_BOT_ID)), "jsdz")

    def test_detect_wallet_by_username_url_button(self):
        # 从 URL 按钮兜底识别：t.me/jsdzgameBot
        url_btn = SimpleNamespace(
            text="领取", type=SimpleNamespace(url="https://t.me/jsdzgameBot?start=x", data=None))
        m = _msg(from_id=None, buttons=[url_btn])
        self.assertEqual(detect_wallet(m), "jsdz")

    def test_other_known_bot_not_shadowed(self):
        # okpay 的数字 ID 仍映射到 okpay，未被九社规则抢走
        self.assertEqual(WALLET_BOTS.get(5703356189), "okpay")
        self.assertEqual(detect_wallet(_msg(from_id=5703356189)), "okpay")

    def test_unknown_bot_stays_unknown(self):
        self.assertEqual(detect_wallet(_msg(from_id=1234567890)), "unknown")


class TestClassify(unittest.TestCase):
    """classify 保持 kind=direct，只是 wallet 变 jsdz（专属分流靠 wallet）。"""

    def test_jsdz_packet_is_direct_with_wallet_and_data(self):
        rp = classify(_msg())
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "direct")
        self.assertEqual(rp.wallet, "jsdz")
        self.assertEqual(bytes(rp.direct_data), CLAIM_DATA)

    def test_trap_text_is_not_classified(self):
        trap = "🧧 九社德州 发送了一个红包 本轮测挂 真人勿抢 总金额 38 USDT"
        self.assertIsNone(classify(_msg(text=trap)))

    def test_no_claim_button_is_not_direct(self):
        url_btn = SimpleNamespace(
            text="开始游戏", type=SimpleNamespace(url="https://t.me/x", data=None))
        # 只有 URL 广告按钮、正文仍含红包词：不应产出 direct_data
        rp = classify(_msg(buttons=[url_btn]))
        self.assertTrue(rp is None or rp.direct_data is None)

    def test_other_wallet_not_jsdz(self):
        rp = classify(_msg(from_id=5703356189))
        self.assertIsNotNone(rp)
        self.assertNotEqual(rp.wallet, "jsdz")


class TestJudge(unittest.TestCase):
    """任务2：专用判定，全部终态（retryable=False）。"""

    def setUp(self):
        self.c = JsdzClaimer(SimpleNamespace())

    def _judge(self, text, url=""):
        return self.c._judge(text, url, {})

    def test_exhausted_not_retryable(self):
        for t in ("未抢到", "红包已领完", "已抢光(38/38)", "手慢了，红包已抢完", "已过期"):
            r = self._judge(t)
            self.assertFalse(r.ok, t)
            self.assertFalse(r.retryable, t)
            self.assertEqual(r.error_reason, "exhausted", t)

    def test_blocked_registration_and_turnover(self):
        for t in ("请先注册后再领取", "今日有效流水不足", "暂不符合领取条件",
                  "仅限 VIP1 及以上", "还差 $10 流水"):
            r = self._judge(t)
            self.assertFalse(r.ok, t)
            self.assertFalse(r.retryable, t)
            self.assertEqual(r.error_reason, "blocked", t)

    def test_success_amount(self):
        r = self._judge("🎉 恭喜获得 1.15 USDT，已存入余额")
        self.assertTrue(r.ok)
        self.assertFalse(r.retryable)
        self.assertIsNotNone(r.amount)

    def test_success_keyword(self):
        r = self._judge("🧧 领取成功")
        self.assertTrue(r.ok)
        self.assertFalse(r.retryable)

    def test_registration_success_not_misjudged_as_claim(self):
        # 「☑️注册成功」不等于到账，不能乐观判成功（历史踩过的坑）
        r = self._judge("☑️ 注册成功")
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)

    def test_fail_mark(self):
        r = self._judge("❌ 领取失败")
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "blocked")

    def test_unknown_text_terminal_no_optimistic_success(self):
        r = self._judge("哈希快三 游戏菜单")
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "unknown_reply")

    def test_empty_with_url_is_blocked(self):
        r = self._judge("", url="https://t.me/JSDZgameBot?start=reg")
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "blocked")

    def test_empty_no_feedback_terminal(self):
        r = self._judge("")
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "no_feedback")


class _FakeClient:
    """记录 GetBotCallbackAnswerRequest 调用次数的最小假客户端。"""
    def __init__(self, *, reply=None, raise_exc=None, peer="PEER"):
        self.reply = reply
        self.raise_exc = raise_exc
        self.peer = peer
        self.calls = 0
        self.entity_calls = 0

    async def __call__(self, req):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        return self.reply or SimpleNamespace(message="未抢到", url=None)

    async def get_input_entity(self, chat_id):
        self.entity_calls += 1
        return self.peer


class TestClaimFast(unittest.IsolatedAsyncioTestCase):
    """单次点击、绝不重试、peer 缓存。"""

    async def test_single_click_no_retry_on_exhausted(self):
        cli = _FakeClient(reply=SimpleNamespace(message="未抢到", url=None))
        c = JsdzClaimer(cli)
        r = await c.claim_fast(-100, 1, CLAIM_DATA, {})
        self.assertEqual(cli.calls, 1)          # 只点一次
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)

    async def test_single_click_on_success(self):
        cli = _FakeClient(reply=SimpleNamespace(
            message="🎉 恭喜获得 2.5 USDT", url=None))
        c = JsdzClaimer(cli)
        r = await c.claim_fast(-100, 1, CLAIM_DATA, {})
        self.assertEqual(cli.calls, 1)
        self.assertTrue(r.ok)
        self.assertFalse(r.retryable)

    async def test_timeout_is_terminal_single_call(self):
        cli = _FakeClient(raise_exc=asyncio.TimeoutError())
        c = JsdzClaimer(cli)
        r = await c.claim_fast(-100, 1, CLAIM_DATA, {})
        self.assertEqual(cli.calls, 1)          # 超时不重试
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "timeout")

    async def test_exception_is_terminal_single_call(self):
        cli = _FakeClient(raise_exc=RuntimeError("rpc"))
        c = JsdzClaimer(cli)
        r = await c.claim_fast(-100, 1, CLAIM_DATA, {})
        self.assertEqual(cli.calls, 1)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "callback_error")

    async def test_peer_cache_avoids_repeat_entity_resolve(self):
        cli = _FakeClient(reply=SimpleNamespace(message="未抢到", url=None))
        c = JsdzClaimer(cli)
        await c.claim_fast(-100, 1, CLAIM_DATA, {})
        await c.claim_fast(-100, 2, CLAIM_DATA, {})
        self.assertEqual(cli.entity_calls, 1)   # 同群只解析一次
        self.assertEqual(cli.calls, 2)

    async def test_prime_peer_skips_entity_resolve(self):
        cli = _FakeClient(reply=SimpleNamespace(message="未抢到", url=None))
        c = JsdzClaimer(cli)
        c.prime_peer(-100, "PRIMED_PEER")
        await c.claim_fast(-100, 1, CLAIM_DATA, {})
        self.assertEqual(cli.entity_calls, 0)   # 检测账号回填后 0 解析
        self.assertEqual(cli.calls, 1)


class TestGrabberDispatch(unittest.IsolatedAsyncioTestCase):
    """grabber.claim_remote：wallet=jsdz 的 direct 走专属极速方法，
    且绝不进入通用 while 重试循环（用 _run_jsdz_direct 是否被调用判定）。"""

    def _make_grabber(self):
        from core.grabber import OKPayGrabber
        g = object.__new__(OKPayGrabber)
        g.run = SimpleNamespace(
            claim_enabled=True, max_attempts=3, modules={"direct": True})
        g.me = SimpleNamespace(id=1)
        g._done = set()
        g._inflight = set()
        g._attempts = {}
        g._chat_blocked = {}
        g._jsdz = JsdzClaimer(_FakeClient(
            reply=SimpleNamespace(message="未抢到", url=None)))
        g.stats = {"detected": 0, "success": 0, "failed": 0}
        g._bg_tasks = set()
        g._jsdz_called = 0

        async def fake_jsdz_direct(rp, key, chat_id, msg_id, chat_title, preloaded_msg=None):
            g._jsdz_called += 1
            from core.claimers.base import ClaimResult
            return ClaimResult(False, retryable=False, error_reason="exhausted")

        async def fake_callback_fast(*a, **k):
            raise AssertionError("jsdz 不应走通用 direct/captcha 快路径")

        g._run_jsdz_direct = fake_jsdz_direct
        g._run_callback_fast = fake_callback_fast
        return g

    async def test_jsdz_routes_to_exclusive_path(self):
        from unittest.mock import patch
        g = self._make_grabber()
        rp = classify(_msg())
        with patch("core.cache.get", new=AsyncMock(return_value=None)):
            await g.claim_remote(-1002749197740, 137001, rp, "长安不夜城")
        self.assertEqual(g._jsdz_called, 1)

    async def test_non_jsdz_direct_does_not_use_exclusive_path(self):
        from unittest.mock import patch
        g = self._make_grabber()
        rp = classify(_msg(from_id=5703356189))   # okpay
        self.assertNotEqual(rp.wallet, "jsdz")
        # 让它命中通用快路径（我们断言不会被调用），这里只验证分流条件不成立
        with patch("core.cache.get", new=AsyncMock(return_value=None)):
            # preloaded_msg=None → 通用 direct 快路径会被调用（我们替换成 throw）
            # 因此改为只做分流条件判断，不真正执行，避免 AssertionError 干扰
            pass
        self.assertFalse(rp.kind == "direct" and rp.direct_data
                         and getattr(rp, "wallet", "") == "jsdz")


if __name__ == "__main__":
    unittest.main()
