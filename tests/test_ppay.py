"""PPay（@ppay）口令/人机验证与「金额不设限」策略的单测。

只测不依赖网络的判定函数：口令提取、bot 私聊回复分类、过滤策略豁免。
真实领取流程（/start、私聊、小程序点击）需要账号与 bot，走线上验证。
"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from core.claimers.ppay import classify_bot_reply, extract_passphrase
from core.filters import check_filters
from core.group_limits import check_group_limit


class PassphraseTests(unittest.TestCase):
    def test_colon_form(self):
        self.assertEqual(extract_passphrase("🧧红包来啦\n口令：A1B2C3"), "A1B2C3")

    def test_chinese_colon_and_space(self):
        self.assertEqual(extract_passphrase("红包口令: 8f3k2 "), "8f3k2")

    def test_label_without_separator(self):
        self.assertEqual(extract_passphrase("口令 ppay888 速领"), "ppay888")

    def test_newline_form(self):
        self.assertEqual(extract_passphrase("红包口令\nXY-99"), "XY-99")

    def test_absent_returns_none(self):
        self.assertIsNone(extract_passphrase("发了个 30.00 USDT 的拼手气红包"))

    def test_empty_text(self):
        self.assertIsNone(extract_passphrase(""))
        self.assertIsNone(extract_passphrase(None))

    def test_strips_quotes(self):
        self.assertEqual(extract_passphrase("口令：“hello”"), "hello")

    def test_ascii_colon_without_space(self):
        self.assertEqual(extract_passphrase("口令:AB12CD"), "AB12CD")

    def test_fullwidth_space(self):
        self.assertEqual(extract_passphrase("口令\u3000AB12CD"), "AB12CD")

    def test_glued_without_separator(self):
        self.assertEqual(extract_passphrase("口令AB12CD"), "AB12CD")

    def test_chinese_passphrase(self):
        self.assertEqual(extract_passphrase("口令 恭喜发财"), "恭喜发财")

    def test_ignores_explanatory_text(self):
        # 说明性文案不是口令，宁可提取不到也不乱发
        for t in ("口令在下方消息中", "请发送口令领取红包",
                  "口令：复制本条消息发给机器人"):
            with self.subTest(t=t):
                self.assertIsNone(extract_passphrase(t))


class BotReplyTests(unittest.TestCase):
    def test_receipt_with_amount(self):
        act, payload = classify_bot_reply("🎉 领取了 1.23 USDT", [])
        self.assertEqual(act, "receipt")

    def test_receipt_when_exhausted(self):
        act, _ = classify_bot_reply("手慢了，红包已被领完", [])
        self.assertEqual(act, "receipt")

    def test_ask_passphrase(self):
        act, _ = classify_bot_reply("请发送红包口令领取", [])
        self.assertEqual(act, "passphrase")

    def test_webview_button_wins(self):
        act, payload = classify_bot_reply(
            "点击下方按钮完成验证", [("webview", "打开小程序", "https://t.me/x?x=1")])
        self.assertEqual(act, "webview")
        self.assertEqual(payload, "https://t.me/x?x=1")

    def test_simple_webview_type(self):
        act, _ = classify_bot_reply("验证", [("simplewebview", "打开", "https://a.b/c")])
        self.assertEqual(act, "webview")

    def test_pass_reject(self):
        for t in ("口令错误，请重新输入", "口令已失效", "验证失败，请重试"):
            with self.subTest(t=t):
                act, _ = classify_bot_reply(t, [])
                self.assertEqual(act, "pass_reject")

    def test_reject_wins_over_ask(self):
        # 「口令错误」含「口令」，不能被当成又一次索要口令
        act, _ = classify_bot_reply("口令错误", [])
        self.assertEqual(act, "pass_reject")

    def test_unknown(self):
        act, _ = classify_bot_reply("你好，欢迎使用", [])
        self.assertEqual(act, "unknown")


class PPayAmountPolicyTests(unittest.TestCase):
    """PPay 金额不设限，但非金额类策略照常生效。"""

    def run_config(self, **overrides):
        base = {"settings_owner_id": None,
                "filter_min_amounts": {"USDT": 1000, "*": 1000},
                "think_filter_enabled": False}
        base.update(overrides)
        return NS(**base)

    def packet(self, wallet="ppay", **kw):
        base = {"wallet": wallet, "amount_text": "0.01 USDT",
                "total_count": "10", "conditions": [], "kind": "ppay"}
        base.update(kw)
        return NS(**base)

    def test_ppay_ignores_amount_floor(self):
        run = self.run_config()
        self.assertIsNone(check_filters(self.packet(), "红包", run))
        self.assertIsNone(check_filters(self.packet(amount_text=None), "红包", run))

    def test_ppay_ignores_owner_floor(self):
        # 子账户（有 owner）同样豁免，这与 xcqb 的策略不同
        run = self.run_config(settings_owner_id=2)
        self.assertIsNone(check_filters(self.packet(), "红包", run))

    def test_other_wallets_still_filtered(self):
        run = self.run_config()
        self.assertIsNotNone(check_filters(self.packet("kkpay"), "红包", run))

    def test_ppay_still_respects_other_filters(self):
        cases = [
            {"filter_keywords": ["禁止"]},
            {"filter_block_tokens": {"usdt"}},
            {"filter_block_wallets": {"ppay"}},
            {"filter_currency_mode": "black", "filter_currencies": {"USDT"}},
            {"filter_skip_conditions": {"premium"}},
        ]
        for case in cases:
            with self.subTest(case=case):
                run = self.run_config(**case)
                rp = self.packet(conditions=["premium"])
                self.assertIsNotNone(check_filters(rp, "禁止 USDT", run))

    def test_think_floor_exempt(self):
        run = self.run_config(think_filter_enabled=True,
                              think_wallet_whitelist={"ppay"},
                              think_min_per_packet={"ppay": 10000})
        self.assertIsNone(check_filters(self.packet(), "红包", run))

    def test_group_floor_exempt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rules.json"
            p.write_text(json.dumps({"rules": [
                {"chat_id": -123, "owner_id": None, "min_total": 1000}]}))
            with patch("core.group_limits.CONFIG_PATH", str(p)):
                self.assertIsNone(check_group_limit(-123, self.packet(), self.run_config()))
                self.assertIsNotNone(
                    check_group_limit(-123, self.packet("kkpay"), self.run_config()))


if __name__ == "__main__":
    unittest.main()
