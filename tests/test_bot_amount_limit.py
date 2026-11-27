"""来源 bot 金额下限：@wuer(8964592069) 总金额低于 3000 不抢，其他 bot 不受影响。"""
import inspect
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import bot_limits as BL
from core.detector import parse_metadata

BOT_ID = 8964592069
RULES = {"rules": [{"bot_id": BOT_ID, "username": "wuer", "min_total": 3000}]}


def fake_msg(via=None, sender_id=None, uname=None, text="", chat_id=None, msg_id=None):
    return SimpleNamespace(
        via_bot_id=via,
        from_id=SimpleNamespace(user_id=sender_id) if sender_id else None,
        via_bot=SimpleNamespace(username=uname) if uname else None,
        sender=None,
        raw_text=text,
        chat_id=chat_id,
        id=msg_id,
    )


def fake_rp(amount="8,888.00", wallet="unknown"):
    return SimpleNamespace(wallet=wallet, amount_text=amount)


class BotAmountLimit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "bot-amount-limits.json"
        self.path.write_text(json.dumps(RULES))
        self.p = patch.object(BL, "CONFIG_PATH", str(self.path))
        self.pm = patch.object(BL, "MEMORY_PATH",
                               str(Path(self.tmp.name) / "memory.json"))
        self.p.start()
        self.pm.start()
        BL.reset_memory()

    def tearDown(self):
        self.p.stop()
        self.pm.stop()
        BL.reset_memory()
        self.tmp.cleanup()

    def _check(self, m, r, text=""):
        return BL.check_bot_limit(m, r, SimpleNamespace(), text)

    def test_above_limit_allowed(self):
        m = fake_msg(via=BOT_ID)
        self.assertIsNone(self._check(m, fake_rp("8,888.00")))
        self.assertIsNone(self._check(m, fake_rp("3,000.00")))   # 含 3000 边界
        self.assertIsNone(self._check(m, fake_rp("3000.01")))

    def test_below_limit_skipped(self):
        m = fake_msg(via=BOT_ID)
        for amount in ("2,999.99", "100", "2,999"):
            r = self._check(m, fake_rp(amount))
            self.assertIsNotNone(r)
            self.assertIn("低于 3000", r)

    def test_other_bot_unaffected(self):
        self.assertIsNone(self._check(fake_msg(via=123456789), fake_rp("100")))
        self.assertIsNone(self._check(fake_msg(), fake_rp("100")))

    def test_match_by_sender_id(self):
        r = self._check(fake_msg(sender_id=BOT_ID), fake_rp("100"))
        self.assertIsNotNone(r)

    def test_match_by_via_bot_username(self):
        self.assertIsNotNone(self._check(fake_msg(uname="wuer"), fake_rp("100")))

    def test_match_by_at_username_in_text(self):
        text = "🧧恭喜发财🧧\n总金额：100.00 ，剩余：5/666\n\n@wuer\n8964592069"
        self.assertIsNotNone(self._check(fake_msg(), fake_rp("100"), text))

    def test_match_by_chat_id_fallback(self):
        """群里红包由匿名/频道身份发出，sender、via_bot、from_id 全空，按群 ID 兜底。"""
        self.path.write_text(json.dumps({"rules": [
            {"bot_id": BOT_ID, "username": "wuer", "chat_ids": [-1003943399267],
             "min_total": 3000}]}))
        m = fake_msg(chat_id=-1003943399267, msg_id=777)
        self.assertIn("低于 3000", self._check(m, fake_rp("100")))
        # 别的群不受影响
        self.assertIsNone(self._check(fake_msg(chat_id=-100999), fake_rp("100")))

    def test_unknown_amount_skipped_by_default(self):
        """保守默认：完全拿不到金额时跳过，不再无条件放行。"""
        r = self._check(fake_msg(via=BOT_ID), fake_rp(None))
        self.assertIsNotNone(r)
        self.assertIn("无法识别总金额", r)

    def test_on_unknown_allow_switch(self):
        self.path.write_text(json.dumps({"rules": [
            {"bot_id": BOT_ID, "username": "wuer", "min_total": 3000,
             "on_unknown": "allow"}]}))
        self.assertIsNone(self._check(fake_msg(via=BOT_ID), fake_rp(None)))

    def test_on_unknown_skip_switch(self):
        self.path.write_text(json.dumps({"rules": [
            {"bot_id": BOT_ID, "username": "wuer", "min_total": 3000,
             "on_unknown": "skip"}]}))
        r = self._check(fake_msg(via=BOT_ID), fake_rp(None))
        self.assertIsNotNone(r)
        self.assertIn("无法识别总金额", r)

    def test_text_amount_fallback(self):
        """rp.amount_text 为空时从原文「总金额：X」兜底解析。"""
        low = "🧧恭喜发财🧧\n红包雨活动 00:00-23:59\n总金额：2,999.00 ，剩余：5/666"
        high = low.replace("2,999.00", "8,888.00")
        m = fake_msg(via=BOT_ID, text=low)
        self.assertIn("低于 3000", self._check(m, fake_rp(None), low))
        self.assertIsNone(self._check(m, fake_rp(None), high))

    def test_zero_width_anti_crawl(self):
        text = "总金\u200b额：2,999.00 ，剩余：5/666"
        self.assertIn("低于 3000",
                      self._check(fake_msg(via=BOT_ID), fake_rp(None), text))

    def test_single_packet_amount_format(self):
        """@wuer 真实文案「单个红包金额：0.10」也要能识别并拦下。"""
        text = ("🧧恭喜发财，大吉大利🧧\n红包雨活动 00:00-23:59\n"
                "单个红包金额：0.10 ，剩余：379/500 ，点击抢红包领取")
        r = self._check(fake_msg(via=BOT_ID), fake_rp(None), text)
        self.assertIn("低于 3000", r)

    def test_high_amount_with_currency(self):
        text = "💵总金额: 8,888.00 USDT💎剩余: 0/666"
        self.assertIsNone(self._check(fake_msg(via=BOT_ID), fake_rp(None), text))

    def test_real_template_metadata(self):
        """用户给的真实文案能被解析出总金额，并正确触发门槛。"""
        for total, expect_skip in (("8,888.00", False), ("2,999.00", True)):
            text = ("🧧恭喜发财，大吉大利🧧\n红包雨活动 00:00-23:59\n"
                    f"总金额：{total} ，剩余：5/666 ，点击抢红包领取\n\n@wuer\n8964592069")
            meta = parse_metadata(fake_msg(text=text))
            self.assertEqual(meta["amount_text"], total)
            r = self._check(fake_msg(via=BOT_ID, text=text),
                            fake_rp(meta["amount_text"]), text)
            self.assertEqual(r is not None, expect_skip)

    def test_config_missing(self):
        with patch.object(BL, "CONFIG_PATH", str(self.path) + ".missing"):
            self.assertIsNone(self._check(fake_msg(via=BOT_ID), fake_rp("100")))

    def test_config_broken(self):
        self.path.write_text("{not json")
        r = self._check(fake_msg(via=BOT_ID), fake_rp("100"))
        self.assertIsNotNone(r)
        self.assertIn("配置异常", r)

    def test_zero_limit_disabled(self):
        self.path.write_text(json.dumps({"rules": [
            {"bot_id": BOT_ID, "username": "wuer", "min_total": 0}]}))
        self.assertIsNone(self._check(fake_msg(via=BOT_ID), fake_rp("100")))

    def test_grabber_wires_both_paths(self):
        from core import grabber
        src = inspect.getsource(grabber)
        self.assertGreaterEqual(src.count("check_bot_limit("), 2)
        self.assertIn("remember_amount(", src)


if __name__ == "__main__":
    unittest.main()
