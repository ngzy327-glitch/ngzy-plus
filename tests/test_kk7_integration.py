"""7C(PC7C) 红包并入主程序的回归测试。

覆盖：detector 识别（URL / callback / 功能按钮 / 纯文本 / 大小写）、
classify 走 kk7 专用链路、会员号白名单（只 4 个 TG 会员号）、Premium 硬门槛、
领取器非会员不盲领、模块开关。
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import kk7_policy
from core.claimers.base import ClaimResult
from core.claimers.kk7 import KK7Claimer
from core.detector import find_kk7, classify

TOKEN = "gQ83ucbDuw0DJacs"   # 16 位，含大小写（故意用来验证不被 lower 破坏）

# 用户确认的 4 个 TG 会员号（DB accounts.id）
MEMBERS = {1, 8, 9, 68}


def _btn(*, url=None, data=None, text=""):
    t = SimpleNamespace(url=url, data=(data.encode() if isinstance(data, str) else data))
    return SimpleNamespace(text=text, type=t)


def _msg(text="🧧 7C 万U红包 开抢", buttons=None, entities=None):
    rows = [SimpleNamespace(buttons=buttons)] if buttons else []
    return SimpleNamespace(
        text=text, raw_text=text,
        reply_markup=SimpleNamespace(rows=rows) if buttons else None,
        entities=entities or [],
        chat_id=-1001234567890, id=1001, date=None, edit_date=None,
        via_bot_id=None, from_id=None, sender=None, via_bot=None,
        sender_id=None, fwd_from=None, media=None, message=text,
    )


class TestFindKK7(unittest.TestCase):
    def test_url_button(self):
        m = _msg(buttons=[_btn(url=f"https://t.me/KK7Chbbot?startapp={TOKEN}",
                               text="🧧 抢红包")])
        self.assertEqual(find_kk7(m), TOKEN)

    def test_url_button_keeps_case(self):
        self.assertEqual(find_kk7(_msg(buttons=[
            _btn(url=f"https://t.me/KK7Chbbot?startapp={TOKEN}")])), TOKEN)

    def test_callback_claim(self):
        m = _msg(text="🧧 万U红包 盛典 开抢",
                 buttons=[_btn(data=f"claim:{TOKEN}", text="抢红包")])
        self.assertEqual(find_kk7(m), TOKEN)

    def test_callback_other_prefix(self):
        for p in ("sold", "count", "open", "packet"):
            with self.subTest(p=p):
                m = _msg(text="红包雨 万U", buttons=[_btn(data=f"{p}:{TOKEN}")])
                self.assertEqual(find_kk7(m), TOKEN)

    def test_callback_needs_packet_keyword(self):
        m = _msg(text="系统通知", buttons=[_btn(data=f"claim:{TOKEN}")])
        self.assertIsNone(find_kk7(m))

    def test_nav_button_not_packet(self):
        m = _msg(buttons=[_btn(url="https://t.me/KK7Chbbot?startapp=tickets",
                               text="我的票据")])
        self.assertIsNone(find_kk7(m))

    def test_plain_text_link(self):
        m = _msg(text=f"长按复制领取 https://t.me/KK7Chbbot?startapp={TOKEN}",
                 buttons=None)
        self.assertEqual(find_kk7(m), TOKEN)

    def test_entity_link(self):
        e = SimpleNamespace(url=f"https://t.me/KK7Chbbot?startapp={TOKEN}")
        self.assertEqual(find_kk7(_msg(entities=[e])), TOKEN)

    def test_unrelated_message(self):
        self.assertIsNone(find_kk7(_msg(text="大家好", buttons=[
            _btn(url="https://t.me/otherbot?start=abcdefghijklmnop")])))

    def test_trap_text_still_identified(self):
        # 7C 强特征链路必须在通用陷阱词/验证门控之前命中
        m = _msg(text="测挂勿抢 🧧 万U红包",
                 buttons=[_btn(url=f"https://t.me/KK7Chbbot?startapp={TOKEN}")])
        self.assertEqual(find_kk7(m), TOKEN)


class TestClassifyKK7(unittest.TestCase):
    def test_classify_returns_kk7(self):
        m = _msg(buttons=[_btn(url=f"https://t.me/KK7Chbbot?startapp={TOKEN}")])
        rp = classify(m)
        self.assertIsNotNone(rp)
        self.assertEqual(rp.kind, "kk7")
        self.assertEqual(rp.wallet, "kk7")
        self.assertEqual(rp.start_param, TOKEN)
        self.assertEqual(rp.webapp_bot, "KK7Chbbot")
        self.assertEqual(rp.state, "claimable")

    def test_non_kk7_unchanged(self):
        self.assertIsNone(classify(_msg(text="普通聊天")))


def _run(owner_id=1, account_id=68, claim_enabled=True, settings_owner_id=None,
         modules=None):
    return SimpleNamespace(owner_id=owner_id, account_id=account_id,
                           claim_enabled=claim_enabled,
                           settings_owner_id=settings_owner_id,
                           modules=modules or {}, session="x", api_id=1,
                           api_hash="x")


class TestKK7Policy(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(kk7_policy.DEFAULTS)
        self.patcher = patch.object(kk7_policy, "load_config",
                                    side_effect=lambda: self.cfg)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_member_account_allowed(self):
        for aid in sorted(MEMBERS):
            with self.subTest(account_id=aid):
                self.assertTrue(kk7_policy.account_allowed(_run(account_id=aid)))

    def test_only_four_member_accounts_allowed(self):
        """实盘账号清单：管理员名下 7 个号里只 4 个会员放行，子账户全拒。"""
        cases = [
            (1, 1, True),     # 小蒲 / jbyI444
            (7, 1, False),    # 莉莉娅 / Aaa_liliya（非会员）
            (8, 1, True),     # 水下888米 / aaalmsn
            (9, 1, True),     # 无极 / clvvvbl
            (10, 1, False),   # 沈行之（已停用）
            (11, 1, False),   # 霸家军-温暖 / nuan_2（非会员）
            (68, 1, True),    # wudie / AAAngzy
            (26, 5, False),   # 子账户
            (134, 5, False),
            (999, 0, False),
        ]
        for aid, oid, expected in cases:
            with self.subTest(account_id=aid, owner_id=oid):
                self.assertEqual(
                    kk7_policy.account_allowed(_run(owner_id=oid, account_id=aid)),
                    expected)

    def test_subaccount_denied(self):
        for oid in (2, 3, 5, 17, 28):
            with self.subTest(owner_id=oid):
                self.assertFalse(kk7_policy.account_allowed(
                    _run(owner_id=oid, account_id=200 + oid)))

    def test_owner_id_cannot_bypass_whitelist(self):
        """管理员归属不再是通行证：owner_id=1 但非会员号依然拒绝。"""
        self.assertFalse(kk7_policy.account_allowed(_run(owner_id=1, account_id=7)))
        r = SimpleNamespace(claim_enabled=True, account_id=11,
                            settings_owner_id=None, modules={})
        self.assertFalse(kk7_policy.account_allowed(r))

    def test_claim_disabled_denied(self):
        self.assertFalse(kk7_policy.account_allowed(_run(claim_enabled=False)))

    def test_module_disabled_denied(self):
        self.cfg["enabled"] = False
        self.assertFalse(kk7_policy.account_allowed(_run()))

    def test_explicit_account_ids_subset(self):
        self.cfg["account_ids"] = [68]
        self.assertTrue(kk7_policy.account_allowed(_run(account_id=68)))
        self.assertFalse(kk7_policy.account_allowed(_run(account_id=1)))

    def test_bad_account_ids_cannot_open_non_member(self):
        """配置误写成非会员号：一个都不放行，不会误开功能。"""
        self.cfg["account_ids"] = [7, 11, 999]
        for aid in (1, 7, 8, 9, 11, 68, 999):
            with self.subTest(account_id=aid):
                self.assertFalse(kk7_policy.account_allowed(_run(account_id=aid)))

    def test_empty_account_ids_defaults_to_all_members(self):
        self.cfg["account_ids"] = []
        for aid in sorted(MEMBERS):
            self.assertTrue(kk7_policy.account_allowed(_run(account_id=aid)))
        for aid in (7, 11, 999):
            self.assertFalse(kk7_policy.account_allowed(_run(account_id=aid)))

    def test_premium_ok(self):
        self.assertTrue(kk7_policy.premium_ok({"is_premium": True}))
        self.assertTrue(kk7_policy.premium_ok({"premium": 1}))
        self.assertTrue(kk7_policy.premium_ok({"is_premium": "true"}))
        self.assertFalse(kk7_policy.premium_ok({"is_premium": False}))
        self.assertFalse(kk7_policy.premium_ok({}))
        self.assertFalse(kk7_policy.premium_ok(None))


class TestKK7Claimer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = dict(kk7_policy.DEFAULTS)
        self.patcher = patch.object(kk7_policy, "load_config",
                                    side_effect=lambda: self.cfg)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    async def test_non_premium_skipped_no_browser(self):
        c = object()
        claimer = KK7Claimer(c, _run())
        claimer._bot_peer, claimer._bot_input = object(), object()
        claimer._runner = object()
        with patch.object(claimer, "_ensure_ready", new=AsyncMock()), \
             patch("core.claimers.kk7.get_initdata_cached",
                   new=AsyncMock(return_value=("init=xxx", {"id": 123}))):
            r = await claimer.claim(TOKEN, {})
        self.assertIsInstance(r, ClaimResult)
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "premium")

    async def test_account_not_allowed_short_circuit(self):
        # 非会员号（莉莉娅 id=7）即便 owner_id=1 也在领取器入口被短路
        claimer = KK7Claimer(object(), _run(owner_id=1, account_id=7))
        r = await claimer.claim(TOKEN, {})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_reason, "kk7_account_not_allowed")

    async def test_premium_paid_returns_amount(self):
        claimer = KK7Claimer(object(), _run())
        claimer._bot_peer, claimer._bot_input = object(), object()
        runner = SimpleNamespace(solve=lambda *a, **k: (
            {"claim": {"amount": "1.15", "status": "paid"}}, 3.2, ""))
        claimer._runner = runner
        with patch.object(claimer, "_ensure_ready", new=AsyncMock()), \
             patch("core.claimers.kk7.get_initdata_cached",
                   new=AsyncMock(return_value=("init=xxx",
                                               {"id": 123, "is_premium": True}))):
            r = await claimer.claim(TOKEN, {})
        self.assertTrue(r.ok)
        self.assertEqual(r.amount, "1.15")
        self.assertEqual(r.winner, "kk7")

    async def test_ended_not_retryable(self):
        claimer = KK7Claimer(object(), _run())
        claimer._bot_peer, claimer._bot_input = object(), object()
        runner = SimpleNamespace(solve=lambda *a, **k:
                                 (None, 1.0, "红包已领完或已结束"))
        claimer._runner = runner
        with patch.object(claimer, "_ensure_ready", new=AsyncMock()), \
             patch("core.claimers.kk7.get_initdata_cached",
                   new=AsyncMock(return_value=("init=xxx",
                                               {"id": 123, "is_premium": True}))):
            r = await claimer.claim(TOKEN, {})
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(r.error_reason, "exhausted")


if __name__ == "__main__":
    unittest.main()
