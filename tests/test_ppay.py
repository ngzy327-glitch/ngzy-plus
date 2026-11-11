"""PPay（@ppay）口令/人机验证的纯逻辑单测。

只测不依赖网络的判定函数：口令提取、bot 私聊回复分类。
真实领取流程（/start、私聊、小程序点击）需要账号与 bot，走线上验证。
"""
import unittest

from core.claimers.ppay import classify_bot_reply, extract_passphrase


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

    def test_unknown(self):
        act, _ = classify_bot_reply("你好，欢迎使用", [])
        self.assertEqual(act, "unknown")


if __name__ == "__main__":
    unittest.main()
