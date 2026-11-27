"""回归：@wuer 红包雨「首发消息带金额、编辑/回执消息触发领取」的真实链路。

上一版把「金额识别不出」改成放行后门槛形同虚设，低额包被全部抢走。
本组测试锁定修复：grabber 在 classify 之前记住首发消息的总金额，
后续无金额的领取消息沿用该金额判定；完全拿不到金额时保守跳过。
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import bot_limits as BL

BOT_ID = 8964592069
GROUP_ID = -1003943399267
CONF = {"rules": [{"bot_id": BOT_ID, "username": "wuer",
                   "chat_ids": [GROUP_ID], "min_total": 3000,
                   "on_unknown": "skip"}]}

FIRST_LOW = ("🧧恭喜发财，大吉大利🧧\n红包雨活动 00:00-23:59\n"
             "总金额：888.00 ，剩余：666/666 ，点击抢红包领取")
FIRST_HIGH = FIRST_LOW.replace("888.00", "8,888.00")
# 编辑后的消息：只剩按钮、没有金额行（真实日志里的「窗口验证码 / 关键词领取」）
EDITED = "🧧 点击抢红包领取"


def msg(chat_id, msg_id, text="", via=None):
    return SimpleNamespace(chat_id=chat_id, id=msg_id, raw_text=text, text=text,
                           via_bot_id=via, from_id=None, via_bot=None, sender=None)


def rp(amount=None):
    return SimpleNamespace(wallet="unknown", amount_text=amount)


class BotAmountMemory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "bot-amount-limits.json"
        self.path.write_text(json.dumps(CONF))
        self.mem_path = Path(self.tmp.name) / "memory.json"
        self.p = patch.object(BL, "CONFIG_PATH", str(self.path))
        self.pm = patch.object(BL, "MEMORY_PATH", str(self.mem_path))
        self.p.start()
        self.pm.start()
        BL.reset_memory()

    def tearDown(self):
        self.p.stop()
        self.pm.stop()
        BL.reset_memory()
        self.tmp.cleanup()

    def check(self, m, text=""):
        return BL.check_bot_limit(m, rp(None), SimpleNamespace(), text)

    # ── 真实链路：首发记住金额 → 编辑消息沿用 ────────────────────────────
    def test_low_first_packet_blocks_edited_claim(self):
        """低额首发 → 后续无金额的领取消息被拦。"""
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)
        r = self.check(msg(GROUP_ID, 1001, EDITED), EDITED)   # 同一条消息被编辑
        self.assertIn("低于 3000", r)
        self.assertIn("888", r)

    def test_low_first_packet_blocks_new_claim_message(self):
        """低额首发 → 另一条无金额的领取消息（同群）也被拦。"""
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)
        r = self.check(msg(GROUP_ID, 2050, EDITED), EDITED)
        self.assertIn("低于 3000", r)

    def test_high_first_packet_allows_edited_claim(self):
        """8888 首发 → 后续领取消息放行（门槛只拦 <3000）。"""
        BL.remember_amount(GROUP_ID, 1001, FIRST_HIGH)
        self.assertIsNone(self.check(msg(GROUP_ID, 1001, EDITED), EDITED))

    def test_boundary_3000_allows(self):
        mid = FIRST_LOW.replace("888.00", "3,000.00")
        BL.remember_amount(GROUP_ID, 1001, mid)
        self.assertIsNone(self.check(msg(GROUP_ID, 1001, EDITED), EDITED))

    def test_2999_blocks(self):
        mid = FIRST_LOW.replace("888.00", "2,999.00")
        BL.remember_amount(GROUP_ID, 1001, mid)
        self.assertIn("低于 3000", self.check(msg(GROUP_ID, 1001, EDITED), EDITED))

    # ── 来源：首发/编辑消息 sender、via_bot、from_id 全为空，靠 chat_id 兜底 ─
    def test_no_sender_still_matches_via_chat_id(self):
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)
        m = msg(GROUP_ID, 1001, EDITED)   # 无任何 bot 来源字段
        self.assertIsNotNone(self.check(m, EDITED))

    def test_other_group_not_affected(self):
        """别的群没有金额记忆 → 保守跳过；但规则未命中时应放行（不误伤）。"""
        self.path.write_text(json.dumps({"rules": [
            {"bot_id": BOT_ID, "username": "wuer", "chat_ids": [GROUP_ID],
             "min_total": 3000, "on_unknown": "skip"}]}))
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)
        # 别的群 + 只靠 chat_ids 兜底 → 规则不命中，直接放行
        self.assertIsNone(self.check(msg(-100999, 900, EDITED), EDITED))

    # ── 记忆本身 ────────────────────────────────────────────────────────
    def test_remember_ignores_plain_chat(self):
        """普通聊天里随口一句「总金额」不污染缓存。"""
        BL.remember_amount(GROUP_ID, 1, "今天总金额：100")
        self.assertEqual(BL._by_chat, {})
        self.assertEqual(BL._by_msg, {})

    def test_remember_ignores_text_without_amount(self):
        BL.remember_amount(GROUP_ID, 1, EDITED)
        self.assertEqual(BL._by_chat, {})

    def test_reset_memory_clears_all(self):
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)
        self.assertTrue(BL._by_chat)
        BL.reset_memory()
        self.assertEqual(BL._by_chat, {})
        self.assertEqual(BL._by_msg, {})

    def test_unknown_amount_skipped_when_no_memory(self):
        """没有任何金额记忆时保守跳过，不再无条件放行。"""
        r = self.check(msg(GROUP_ID, 1001, EDITED, via=BOT_ID), EDITED)
        self.assertIn("无法识别总金额", r)

    def test_msg_id_memory_preferred_over_chat_fallback(self):
        """两条不同金额的红包交替时，同 msg_id 的记忆优先，不串味。"""
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)     # 888
        BL.remember_amount(GROUP_ID, 1002, FIRST_HIGH)    # 8888
        # msg 1001 的编辑消息应沿用 888 被拦，而不是被同群最新的 8888 放行
        self.assertIn("低于 3000", self.check(msg(GROUP_ID, 1001, EDITED), EDITED))
        self.assertIsNone(self.check(msg(GROUP_ID, 1002, EDITED), EDITED))

    def test_zero_width_amount_remembered(self):
        text = FIRST_LOW.replace("总金额", "总金\u200b额")
        BL.remember_amount(GROUP_ID, 1001, text)
        self.assertIn("低于 3000", self.check(msg(GROUP_ID, 1001, EDITED), EDITED))

    # ── 落盘持久化：服务重启后首波红包仍能判定 ──────────────────────────
    def test_memory_persists_across_restart(self):
        BL.remember_amount(GROUP_ID, 1001, FIRST_LOW)
        self.assertTrue(self.mem_path.exists())
        # 模拟进程重启：清空内存、重置加载标记
        BL._by_chat.clear()
        BL._by_msg.clear()
        BL._loaded = False
        r = self.check(msg(GROUP_ID, 2050, EDITED), EDITED)
        self.assertIn("低于 3000", r)

    def test_persisted_high_amount_allows_after_restart(self):
        BL.remember_amount(GROUP_ID, 1001, FIRST_HIGH)
        BL._by_chat.clear()
        BL._by_msg.clear()
        BL._loaded = False
        self.assertIsNone(self.check(msg(GROUP_ID, 2050, EDITED), EDITED))

    def test_expired_persisted_memory_ignored(self):
        """落盘记录过期后不再沿用，退回保守跳过。"""
        BL.remember_amount(GROUP_ID, 1001, FIRST_HIGH)
        data = json.loads(self.mem_path.read_text())
        for v in data["by_chat"].values():
            v[1] = time.time() - BL._AMOUNT_MEM_TTL - 10
        self.mem_path.write_text(json.dumps(data))
        BL._by_chat.clear()
        BL._by_msg.clear()
        BL._loaded = False
        r = self.check(msg(GROUP_ID, 2050, EDITED, via=BOT_ID), EDITED)
        self.assertIn("无法识别总金额", r)

    def test_single_packet_amount_format_remembered(self):
        single = ("🧧恭喜发财，大吉大利🧧\n红包雨活动 00:00-23:59\n"
                  "单个红包金额：0.10 ，剩余：379/500 ，点击抢红包领取")
        BL.remember_amount(GROUP_ID, 1001, single)
        self.assertIn("低于 3000", self.check(msg(GROUP_ID, 1001, EDITED), EDITED))


if __name__ == "__main__":
    unittest.main()
