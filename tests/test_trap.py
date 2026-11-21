"""测挂诱饵拦截：明示词、初始态模板、繁体、回执、以及不误伤正常红包。"""
import unittest

from core.detector import is_bait_template, is_trap

# 用户实测的完整公示模板（发包方事后编辑后的形态）
FULL_TEMPLATE = """🧧 拼手气红包

💵 746 USDT · 6 份

发放：Aaa情
状态：本轮测挂已结束

🔒 领取条件
· 仅限本群成员领取
· 答对下方算式：425 + 309 = ?

剩余：0/6
1️⃣  229.07 💰 - 胖虎。
2️⃣  143.16 💰 - 詹姆士JMLR 🍂
3️⃣  128.69 💰 - 路西法
4️⃣  128.43 💰 - wudie· 𝕏会员代开
5️⃣  110.00 💰 - 南风天
6️⃣    6.65 💰 - 白桃"""

# 抢之前的初始态：没有「测挂」二字、没有名单、状态还在进行中
# —— 这正是旧版 _TRAP_KW 漏掉、导致号被钓出来公示的形态
INITIAL_TEMPLATE = """🧧 拼手气红包

💵 746 USDT · 6 份

发放：Aaa情
状态：进行中

🔒 领取条件
· 仅限本群成员领取
· 答对下方算式：425 + 309 = ?

剩余：6/6"""

TRAD_TEMPLATE = """🧧 拼手氣紅包
💵 746 USDT · 6 份
發放：Aaa情
狀態：進行中
🔒 領取條件
· 僅限本群成員領取
· 答對下方算式：425 + 309 = ?
剩餘：6/6"""

RECEIPT = "首次作答正确 · 18.021秒。本轮只记录首次选择，无实际到账。"

# 正常验证码红包：钱包 bot 发的「答对算式 + 数字按钮」，必须照抢不误
NORMAL_CAPTCHA = """🧧 VbiPay 发了个 8888.00 USDT 的拼手气红包，剩余红包个数 168/200
🔐 请答对下方算式：6x6 = ?"""

NORMAL_DIRECT = "🧧 华人 ₊₈₈₈₈₇₇₇ 发了一个拼手气红包，大家快来抢"

NORMAL_PLAIN_MATH = "🧧 发了一个红包，答对下方算式 12 + 8 = ? 即可领取"


class TrapKeyword(unittest.TestCase):
    def test_full_template(self):
        self.assertTrue(is_trap(FULL_TEMPLATE))

    def test_initial_without_cegua_word(self):
        # 核心回归：抢之前没有「测挂」二字，也必须拦住
        self.assertNotIn("测挂", INITIAL_TEMPLATE)
        self.assertTrue(is_trap(INITIAL_TEMPLATE))
        self.assertTrue(is_bait_template(INITIAL_TEMPLATE))

    def test_traditional(self):
        self.assertTrue(is_trap(TRAD_TEMPLATE))
        self.assertTrue(is_bait_template(TRAD_TEMPLATE))

    def test_receipt_words(self):
        self.assertTrue(is_trap(RECEIPT))

    def test_variants(self):
        for t in ("本轮测挂已结束", "測掛已結束", "真人勿抢", "无实际到账",
                  "只记录首次选择", "首次作答正确"):
            self.assertTrue(is_trap(t), t)

    def test_zero_width_and_space_evasion(self):
        self.assertTrue(is_trap("测\u200b挂"))
        self.assertTrue(is_trap("测 挂"))
        self.assertTrue(is_trap("真\u200b人勿抢"))

    def test_empty(self):
        for t in ("", "   ", None):
            self.assertFalse(is_trap(t), t)


class NoFalsePositive(unittest.TestCase):
    def test_normal_captcha_not_blocked(self):
        self.assertFalse(is_trap(NORMAL_CAPTCHA))
        self.assertFalse(is_bait_template(NORMAL_CAPTCHA))

    def test_normal_direct_not_blocked(self):
        self.assertFalse(is_trap(NORMAL_DIRECT))

    def test_plain_math_no_template_not_blocked(self):
        # 只有答题行、没有「领取条件」清单/发包人署名 → 正常验证码红包
        self.assertFalse(is_trap(NORMAL_PLAIN_MATH))
        self.assertFalse(is_bait_template(NORMAL_PLAIN_MATH))

    def test_regular_chat_not_blocked(self):
        for t in ("大家好", "今天群里发红包了吗", "领取条件是什么", "状态：正常"):
            self.assertFalse(is_trap(t), t)


class BaitMarks(unittest.TestCase):
    def test_initial_marks(self):
        from core.detector import _deinvis, _bait_marks
        m = _bait_marks(_deinvis(INITIAL_TEMPLATE))
        self.assertTrue({"cond", "member", "quiz", "sender", "share"} <= m)

    def test_normal_captcha_marks_lack_cond(self):
        from core.detector import _deinvis, _bait_marks
        m = _bait_marks(_deinvis(NORMAL_CAPTCHA))
        self.assertNotIn("cond", m)


if __name__ == "__main__":
    unittest.main()
