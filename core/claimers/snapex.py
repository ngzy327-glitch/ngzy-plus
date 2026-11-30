"""SnapEX 红包领取器：群内「抢红包」URL 按钮 → /start hb_... → 私聊人机验证 → 到账回执。

真实链路（2026-11-28 实盘 @snapex_game / bot id 8909006119）：

    /start hb_xxx
    → "🧧 **抢之前，先做个小验证**…" + 2×3 inline callback 按钮（30 秒限时）
        题型共 5 类（同一模板随机出一种，均为固定模板，全部由本地规则表
        纯 CPU 直解、零网络零渲染；AI 视觉只在规则未覆盖时兜底）：
          a) "**二减二** 等于几？" / "**2 + 4** 等于几？"  → 数字按钮，点算式结果
          b) "请点：**老虎**"                             → emoji 按钮，点 🐯
          c) "请点出 **红包**"                            → emoji 按钮，点 🧧
          d) "请点出 **和别的不一样** 的那个"              → 5 同 1 异，点唯一的那个
          e) "下面有几个 🧧？\n\n🐱 🧧 ⚽ ⚽ 🐱 🧧"       → 数字按钮，点目标 emoji 个数
        按钮 data 形如 b'hb:hc:<token>:<idx>'，只从按钮自身取，绝不猜。
        a/e 的答案选项也可能写成汉字/大写数字（六、陸、贰拾），按数值等价匹配。
    → 另一种验证（无按钮，需直接发文字答案）：
        "九减三等于几？请直接回复答案（阿拉伯数字或汉字）"
        → 算出结果后 send_message 发 "6"；若 bot 要求汉字则发 "六"；
          答错/超时提示再试时，自动换另一种格式重发（最多 2 次）。
    → "✅ 验证通过，正在抢……"                     （进行中，忽略，继续等）
    → "🧧 **抢到了！** … **$1.15**，已存入奖金余额。…"  （正式回执）
      或 "你已经抢过这个红包了：**$1.15**。"

刻意不复用 dm_captcha 的通用判定，有两个真实坑：
1. 到账回执含「还差 $11.50」，会被通用 BLOCKED_KW（含「还差」）判成失败；
   且「✅ 验证通过，正在抢……」会抢在正式回执前被当成结果。
2. 通用 extract_amount 锚定 🎉/🧧 后第一个「数字+单位」，会误取后文「10 倍」。

另外：解不出验证题时**绝不盲点**（用户明确要求），放弃领取并把题目原文
与按钮选项推给通知机器人，便于补中文词→emoji 映射；按题目文本做 30 分钟去重。
"""
import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import time
import weakref
from collections import Counter

from telethon import events
from telethon.tl import functions

from core.buttons import btn_text, btn_type, cb_data, iter_buttons
from core.charset import solve_expr
from .base import ClaimResult

log = logging.getLogger("core.snapex")

_SUCCESS_KW = ("抢到了", "抢到", "领到了", "領到了", "领取到了", "领取了",
               "領取了", "已存入", "到账", "到帳", "获得红包")
_PROGRESS_KW = ("验证通过", "驗證通過", "正在抢", "正在搶", "正在领取",
                "正在处理", "處理中", "处理中", "请稍候", "請稍候", "稍等",
                "正在验证")
_EMPTY_KW = ("未抢到", "沒搶到", "没抢到", "未搶到", "手慢", "已抢完",
             "已被抢完", "已被領完", "已被领完", "已领完", "已領完",
             "已過期", "已过期", "红包已结束", "紅包已結束", "来晚", "來晚")
_BLOCKED_KW = ("条件不满足", "條件不滿足", "流水不足", "需要注册", "请先注册",
               "請先註冊", "不在群组", "不在群組", "次数不足", "次數不足",
               "無權限", "无权限", "被限制", "未达标", "未達標", "未开通")
# 同一红包重复进入时 bot 回「你已经抢过这个红包了：$X」——不是本次到账，
# 也不能算未知回执（红包雨里多数账号会收到这条），单独归类。
_ALREADY_KW = ("已经抢过", "已抢过", "抢过了", "已經搶過", "已经领取",
               "已领取过", "已領取過", "你已领取", "已领取了该红包")
# 答错/超时的点击回执，不能干等到总超时
_FAIL_KW = ("答错", "答錯", "超时", "超時", "这次不算", "這次不算",
            "验证失败", "驗證失敗", "回答错误", "回答錯誤")
# bot 常驻菜单/欢迎消息：/start 后可能先发一条，不是领取结果，
# 绝不能当成最终回执提前结算，否则会漏掉随后的验证题和到账消息。
_IGNORE_KW = _PROGRESS_KW + (
    "点击下方按钮", "立即开始游戏", "还在等您", "无法打开", "無法打開",
    "火箭、扫雷", "满15美元", "滿15美元", "满 15 美元",
    "分享挣钱", "分享賺錢", "请开启全局", "請開啟全局",
    "直接在浏览器中打开",
)
# 答错后 bot 把验证消息编辑成「还可以再试 1 次：再点一次『抢』」，
# 并给一个「🧧 抢红包」按钮 —— 点它重新进入流程，别直接判失败。
_RETRY_KW = ("还可以再试", "還可以再試", "再点一次", "再點一次", "再试一次")
# callback answer 里只有出现明确结果词才结算，其余（如「✅ 答对了」）继续等
_RESULT_MARK = ("抢到了", "领到了", "領到了", "已存入", "到账", "到帳",
                "未抢到", "没抢到", "沒搶到", "手慢", "已抢完", "已被抢完",
                "已经抢过", "已抢过", "条件不满足", "流水不足",
                "答错", "答錯", "超时", "超時", "这次不算", "這次不算",
                "已过期", "已過期")

_CASH_RE = re.compile(r"[$￥¥]\s*([\d,]+(?:\.\d+)?)")
_NUM_UNIT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(USDT|CNY|TRX|U|元|币)", re.I)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")

# ── 中文词 → emoji（覆盖实盘见过的全部图标，按词长降序匹配）──
_EMOJI_BY_WORD = {
    "和别的不一样": "", "不一样": "",       # 找不同题专用，走单独分支
    # 2026-11-28 实盘补录（未覆盖时会推通知，这里一次性补齐）
    "胡萝卜": "🥕", "紅蘿蔔": "🥕", "萝卜": "🥕", "蘿蔔": "🥕",
    "菠萝": "🍍", "菠蘿": "🍍", "凤梨": "🍍", "鳳梨": "🍍",
    "桃子": "🍑", "水蜜桃": "🍑", "西瓜": "🍉",
    "公鸡": "🐔", "公雞": "🐔", "母鸡": "🐔", "鸡": "🐔", "雞": "🐔",
    "闹钟": "⏰", "鬧鐘": "⏰", "玫瑰": "🌹", "玫瑰花": "🌹",
    "蝴蝶结": "🎀", "蝴蝶結": "🎀", "樱花": "🌸", "櫻花": "🌸",
    "四叶草": "🍀", "幸运草": "🍀", "三叶草": "☘️", "红苹果": "🍎",
    "西红柿": "🍅", "红心": "❤️", "爱心": "❤️", "小心心": "❤️",
    "小汽车": "🚗", "香蕉": "🍌", "樱桃": "🍒", "櫻桃": "🍒",
    "草莓": "🍓", "葡萄": "🍇", "苹果": "🍎", "蘋果": "🍎",
    "番茄": "🍅", "气球": "🎈", "氣球": "🎈", "鞭炮": "🧨",
    "爆竹": "🧨", "拳击": "🥊", "拳套": "🥊", "吉他": "🎸",
    "老虎": "🐯", "熊猫": "🐼", "熊貓": "🐼", "足球": "⚽",
    "篮球": "🏀", "排球": "🏐", "星星": "⭐", "月亮": "🌙",
    "太阳": "☀️", "太陽": "☀️", "飞机": "✈️", "飛機": "✈️",
    "火箭": "🚀", "汽车": "🚗", "車": "🚗", "火车": "🚂",
    "自行车": "🚲", "轮船": "🚢", "钥匙": "🔑", "鑰匙": "🔑",
    "红包": "🧧", "紅包": "🧧", "礼物": "🎁", "禮物": "🎁",
    "蛋糕": "🍰", "咖啡": "☕", "啤酒": "🍺", "皇冠": "👑",
    "钻石": "💎", "鑽石": "💎", "铃铛": "🔔", "铃鐺": "🔔",
    "灯泡": "💡", "燈泡": "💡", "时钟": "⏰", "時鐘": "⏰",
    "相机": "📷", "相機": "📷", "手机": "📱", "手機": "📱",
    "电脑": "💻", "電腦": "💻", "书本": "📖", "書本": "📖",
    "音乐": "🎵", "音樂": "🎵", "音符": "🎶", "鼓": "🥁",
    "喇叭": "📢", "雨伞": "☂️", "雨傘": "☂️", "火焰": "🔥",
    "水滴": "💧", "雪花": "❄️", "雪人": "⛄", "彩虹": "🌈",
    "闪电": "⚡", "閃電": "⚡", "地球": "🌍", "大树": "🌳",
    "大樹": "🌳", "树叶": "🍃", "樹葉": "🍃", "蘑菇": "🍄",
    "仙人掌": "🌵", "花朵": "🌸", "花": "🌸", "猫": "🐱",
    "貓": "🐱", "小狗": "🐶", "狗": "🐶", "鱼": "🐟", "魚": "🐟",
    "兔子": "🐰", "狮子": "🦁", "獅子": "🦁", "猴子": "🐵",
    "小鸡": "🐤", "小雞": "🐤", "企鹅": "🐧", "企鵝": "🐧",
    "爱心眼": "😍", "笑脸": "😀", "笑臉": "😀", "帽子": "🎩",
    "眼镜": "👓", "眼鏡": "👓", "手表": "⌚", "手錶": "⌚",
    "刀": "🔪", "锁": "🔒", "鎖": "🔒", "心形": "❤️",
}

# 中文数字 / 运算符
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "兩": 2,
              "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# 大写/繁体数字 → 简体，供 _cn_number 统一解析（答案按钮可能是「陆」「贰拾」）
_CN_ALIAS = str.maketrans({
    "壹": "一", "貮": "二", "贰": "二", "貳": "二", "叁": "三", "參": "三",
    "肆": "四", "伍": "五", "陆": "六", "陸": "六", "柒": "七", "捌": "八",
    "玖": "九", "拾": "十", "佰": "百", "兩": "两", "兩": "两",
})
_CN_DIGITS_SIMPLE = "零一二三四五六七八九"
_OP_WORDS = (("加上", "+"), ("减去", "-"), ("乘以", "*"), ("除以", "/"),
             ("加", "+"), ("减", "-"), ("乘", "*"), ("除", "/"),
             ("＋", "+"), ("－", "-"), ("×", "*"), ("✖", "*"),
             ("÷", "/"), ("−", "-"))
_CN_NUM_RE = re.compile(r"[零〇一二两兩三四五六七八九十百]+")
# 题目行里只保留「数字/中文数字/运算符/空白」，其余说明文字（等于几、
# 请用汉字回答、答案格式…）全部剔除，避免污染算式求解。
_MATH_KEEP_RE = re.compile(
    r"[^0-9零〇一二两兩三四五六七八九十百廿卅壹贰叁肆伍陆柒捌玖拾佰"
    r"加减去乘除以減＋－＊／+\-*/×✖÷\s]")
_MATH_TOKEN = (r"[0-9零〇一二两兩三四五六七八九十百廿卅壹贰叁肆伍陆柒捌玖拾佰]+")
_MATH_OP = (r"(?:乘以|除以|加上|减去|乘以|加|减|減|乘|除|"
            r"＋|－|×|✖|÷|−|\+|\-|\*|/)")
_MATH_PAIR_RE = re.compile(rf"({_MATH_TOKEN})\s*({_MATH_OP})\s*({_MATH_TOKEN})")
# 明确要求「用汉字/中文」作答时，文字答案优先发汉字，答错再换阿拉伯数字。
# 注意「阿拉伯数字或汉字」只是说明两者皆可，不算明确要求，仍默认发阿拉伯数字。
_CN_ANSWER_HINT = ("请用汉字", "請用漢字", "用汉字回答", "用漢字回答",
                   "汉字作答", "漢字作答", "请用中文", "請用中文",
                   "用中文回答", "中文数字作答", "中文數字作答",
                   "大写数字", "大寫數字")
# 文字作答型验证的提示词（配合算式/计数关键词才认定为验证题）
_TEXT_VERIFY_KW = ("请输入", "請輸入", "输入答案", "輸入答案", "直接回复",
                   "直接回覆", "回复答案", "回覆答案", "发送答案", "發送答案",
                   "请回答", "請回答", "打字", "汉字", "漢字", "阿拉伯",
                   "输入消息", "輸入消息")
_QUESTION_KW = ("等于几", "等于多少", "是多少", "下面有几个", "请回答", "請回答")


def parse_amount(text: str) -> str | None:
    """到账回执 → 金额字符串。优先 $1.15，其次 1.15 USDT。"""
    if not text:
        return None
    m = _CASH_RE.search(text)
    if m:
        return "$" + m.group(1)
    m = _NUM_UNIT_RE.search(text)
    if m:
        return f"{m.group(1)} {m.group(2).upper()}"
    return None


def _emoji_key(s) -> str:
    """去掉零宽字符与变体选择符，让 ✈️ / ✈、❤️ / ❤ 等价。"""
    return _ZERO_WIDTH_RE.sub("", str(s or "")).replace("\ufe0f", "").strip()


def _looks_emoji(s) -> bool:
    """像 emoji 图标（无汉字、非纯 ASCII）。"""
    s = str(s or "").strip()
    return bool(s) and not _CJK_RE.search(s) and not s.isascii()


def _word_to_emoji(word: str) -> str | None:
    """题目里的中文词 → 目标 emoji；词本身是 emoji 时原样返回。"""
    w = _ZERO_WIDTH_RE.sub("", str(word or "")).replace("**", "").strip()
    w = re.sub(r"\s*的那个\s*$", "", w).strip()
    if not w:
        return None
    if _looks_emoji(w):
        return w
    if w in _EMOJI_BY_WORD and _EMOJI_BY_WORD[w]:
        return _EMOJI_BY_WORD[w]
    # 按词长降序，避免「苹果」先于「红苹果」命中
    for k in sorted(_EMOJI_BY_WORD, key=len, reverse=True):
        if _EMOJI_BY_WORD[k] and k in w:
            return _EMOJI_BY_WORD[k]
    return None


def _cn_number(s: str) -> int | None:
    """中文数字串 → int：二 / 十 / 十一 / 二十 / 二十五 / 一百零五 / 陆 / 廿。

    兼容繁体与大写数字（壹贰叁…拾佰）、廿/卅/卌。
    """
    if s.isdigit():
        return int(s)
    s = str(s or "").translate(_CN_ALIAS)
    # 廿 20 / 卅 30 / 卌 40（可带个位：廿三 = 23）
    for ch, base in (("廿", 20), ("卅", 30), ("卌", 40)):
        if s.startswith(ch):
            rest = s[1:]
            return base + (_cn_number(rest) if rest else 0) if rest else base
    if "百" in s:
        left, _, right = s.partition("百")
        hundreds = _CN_DIGITS.get(left, 1) if left else 1
        rest = right.lstrip("零〇")
        tail = 0
        if rest:
            if "十" in rest:
                a, _, b = rest.partition("十")
                tail = (_CN_DIGITS.get(a, 1) if a else 1) * 10 + (_CN_DIGITS.get(b, 0) if b else 0)
            elif len(rest) == 1:
                tail = _CN_DIGITS.get(rest, 0)
        return hundreds * 100 + tail
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(s) == 1:
        return _CN_DIGITS.get(s)
    return None


def to_cn_number(n: int) -> str:
    """阿拉伯数字 → 汉字数字：6 → '六'，11 → '十一'，25 → '二十五'。

    文字作答型验证里，bot 可能要求用汉字回答；大数直接退回阿拉伯数字。
    """
    if n < 0:
        return "负" + to_cn_number(-n)
    if n < 10:
        return _CN_DIGITS_SIMPLE[n]
    if n < 20:
        return "十" + (_CN_DIGITS_SIMPLE[n - 10] if n > 10 else "")
    if n < 100:
        tens, ones = divmod(n, 10)
        return _CN_DIGITS_SIMPLE[tens] + "十" + (_CN_DIGITS_SIMPLE[ones] if ones else "")
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        head = _CN_DIGITS_SIMPLE[hundreds] + "百"
        if not rest:
            return head
        if rest < 10:
            return head + "零" + _CN_DIGITS_SIMPLE[rest]
        return head + to_cn_number(rest)
    return str(n)


def _button_number(label: str) -> int | None:
    """按钮文字 → 数值：'6' / '06' / '六' / '陸' / '贰拾' 都认。"""
    s = _ZERO_WIDTH_RE.sub("", str(label or "")).strip()
    if not s:
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"[零〇一二两兩三四五六七八九十百廿卅"
                    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰]+", s):
        return _cn_number(s)
    return None


def _normalize_math(expr: str) -> str:
    """中文/阿拉伯混排算式 → ASCII 算式：'二减二 等于几？' → '2 - 2'。"""
    s = expr.replace("**", "").strip()
    s = re.sub(r"等于几|等于多少|是多少|等于|＝|=|\?|？", " ", s)
    for w, op in _OP_WORDS:
        s = s.replace(w, f" {op} ")
    s = _CN_NUM_RE.sub(lambda m: str(_cn_number(m.group(0)))
                       if _cn_number(m.group(0)) is not None else m.group(0), s)
    return re.sub(r"\s+", " ", s).strip()


def _op_norm(op: str) -> str | None:
    """运算符（含中文词）→ ASCII 运算符。"""
    for w, sym in _OP_WORDS:
        if op == w:
            return sym
    return op if op in ("+", "-", "*", "/") else None


def _is_int_answer(v) -> bool:
    return v is not None and re.fullmatch(r"-?\d+", str(v)) is not None


def _quiz_answer(question: str) -> str | None:
    """从题目行解出算式答案（阿拉伯数字字符串）。

    兼容三类写法：
      "**九减三** 等于几？"                      → 6
      "**9 − 3** 等于几？"                       → 6
      "请回答：九减三等于几？答案用阿拉伯数字或汉字" → 6（说明文字被剔除）
    先按整行归一化走链式算式（支持 a+b+c），失败再精确抠二元算式。
    """
    cleaned = _MATH_KEEP_RE.sub("", (question or "").replace("**", ""))
    norm = _normalize_math(cleaned)
    ans = solve_expr(f"{norm} = ?") if norm else None
    if _is_int_answer(ans):
        return str(ans)
    for m in _MATH_PAIR_RE.finditer(question or ""):
        a = _cn_number(m.group(1))
        b = _cn_number(m.group(3))
        op = _op_norm(m.group(2))
        if a is None or b is None or op is None:
            continue
        v = solve_expr(f"{a} {op} {b} = ?")
        if _is_int_answer(v):
            return str(v)
    return None


def _quiz_line(text: str) -> str:
    """取出题目行（去掉 **Markdown** 星号）。"""
    for line in (text or "").splitlines():
        s = line.replace("**", "").strip()
        if any(k in s for k in ("请点", "等于几", "下面有几个", "等于多少",
                                "是多少", "不一样")):
            return s
    return ""


def _text_quiz_line(text: str) -> str:
    """文字作答验证的题目行：优先问句行，其次含算式/计数关键词的行。"""
    lines = [(ln or "").replace("**", "").strip() for ln in (text or "").splitlines()]
    for s in lines:
        if any(k in s for k in _QUESTION_KW):
            return s
    for s in lines:
        if _MATH_PAIR_RE.search(s) or "下面有几个" in s:
            return s
    return ""


def solve_text_verify(text: str) -> tuple[str | None, str | None, str, str]:
    """解「直接发文字答案」型验证题。

    返回 (阿拉伯数字答案, 汉字答案, 原因, 题型)。
    解不出返回 (None, None, reason, kind) —— 调用方绝不盲发。
    支持算式题（中文/阿拉伯数字）与计数题；点选/找不同题无法文字作答。
    """
    q = _text_quiz_line(text)
    if not q:
        return None, None, "未提取到文字验证题目行", "unknown"

    # 计数题：下面有几个 X？ + 一行 emoji
    if "下面有几个" in q:
        m = re.search(r"下面有几个\s*(\S+?)\s*[?？]", q)
        row = _emoji_row(text)
        if not m or not row:
            return None, None, f"计数题无法提取目标/emoji 串: {q!r}", "count"
        target = m.group(1)
        count = sum(1 for p in row if _emoji_key(p) == _emoji_key(target))
        if count <= 0:
            return None, None, f"计数题目标 {target!r} 在 {row} 中出现 0 次", "count"
        return str(count), to_cn_number(count), "", "count"

    # 算式题：等于几 / 等于多少 / 是多少 / 请回答
    if _MATH_PAIR_RE.search(q):
        ans = _quiz_answer(q)
        if ans is None:
            return None, None, f"文字算式无法求解: {q!r}", "math"
        n = int(ans)
        return str(n), to_cn_number(n), "", "math"

    return None, None, f"未知文字验证题型: {q!r}", "unknown"


def _emoji_row(text: str) -> list[str] | None:
    """计数题里那行空格分隔的 emoji 串。"""
    for line in (text or "").splitlines():
        s = _ZERO_WIDTH_RE.sub("", line.strip())
        if not s or _CJK_RE.search(s):
            continue
        parts = s.split()
        if len(parts) >= 2 and all(_looks_emoji(p) for p in parts):
            return parts
    return None


def _callback_buttons(buttons) -> list[tuple[str, bytes]]:
    """[(按钮文字, callback data)]，只保留可点的 callback 按钮。"""
    out = []
    for b in buttons:
        if btn_type(b) != "callback":
            continue
        d = cb_data(b)
        if d:
            out.append((str(btn_text(b)).strip(), d))
    return out


def _match_button(cbs: list[tuple[str, bytes]], want: str):
    """按文字找按钮：emoji 用归一化比较；数字支持阿拉伯/汉字/大写等价。

    '6' == '06' == '六' == '陸'，即答案选项写成汉字数字时也能点中。
    """
    wk = _emoji_key(want)
    wn = _button_number(wk)
    for label, data in cbs:
        lk = _emoji_key(label)
        if lk == wk:
            return data, label
        ln = _button_number(lk)
        if ln is not None and wn is not None and ln == wn:
            return data, label
    return None, None


def solve_verify(text: str, buttons) -> tuple[bytes | None, str, str, str]:
    """解一道 SnapEX 私聊验证题。

    返回 (目标按钮 callback_data, 目标按钮文字, 原因, 题型)。
    解不出返回 (None, "", reason, kind) —— 调用方**绝不盲点**。
    """
    cbs = _callback_buttons(buttons)
    if not cbs:
        return None, "", "验证消息没有可点的 callback 按钮", "unknown"
    q = _quiz_line(text)
    if not q:
        return None, "", "未提取到题目行", "unknown"

    # d) 找不同：5 个相同 + 1 个不同，点出现次数为 1 的那个
    if "不一样" in q or "不同的那个" in q:
        counts = Counter(_emoji_key(l) for l, _ in cbs)
        uniq = [k for k, v in counts.items() if v == 1]
        if len(uniq) == 1:
            data, label = _match_button(cbs, uniq[0])
            if data:
                return data, label, "", "odd_one_out"
        return None, "", f"找不同题无法确定唯一项: {[l for l, _ in cbs]}", "odd_one_out"

    # e) 计数题：下面有几个 X？ + 一行 emoji
    if "下面有几个" in q:
        m = re.search(r"下面有几个\s*(\S+?)\s*[?？]", q)
        row = _emoji_row(text)
        if not m or not row:
            return None, "", f"计数题无法提取目标/emoji 串: {q!r}", "count"
        target = m.group(1)
        count = sum(1 for p in row if _emoji_key(p) == _emoji_key(target))
        if count <= 0:
            return None, "", f"计数题目标 {target!r} 在 {row} 中出现 0 次", "count"
        data, label = _match_button(cbs, str(count))
        if data:
            return data, label, "", "count"
        return None, "", (f"计数答案 {count} 不在按钮选项中: "
                          f"{[l for l, _ in cbs]}"), "count"

    # a) 算式题：等于几 / 等于多少 / 是多少（含中文数字、带说明文字）
    if "等于几" in q or "等于多少" in q or "是多少" in q:
        answer = _quiz_answer(q)
        if answer is None:
            return None, "", f"算式无法求解: {q!r}", "math"
        data, label = _match_button(cbs, answer)
        if data:
            return data, label, "", "math"
        return None, "", (f"算式答案 {answer} 不在按钮选项中: "
                          f"{[l for l, _ in cbs]}"), "math"

    # b/c) 点选图标：请点：X / 请点出 X
    if "请点" in q:
        m = re.search(r"请点[出：:\s]*(.+?)\s*$", q)
        word = m.group(1).strip() if m else ""
        word = re.sub(r"\s*的那个\s*$", "", word).strip()
        emoji = _word_to_emoji(word)
        if not emoji:
            return None, "", (f"未知图标词 {word!r}，中文词→emoji 映射缺失；"
                              f"按钮: {[l for l, _ in cbs]}"), "pick"
        data, label = _match_button(cbs, emoji)
        if data:
            return data, label, "", "pick"
        return None, "", (f"目标图标 {emoji!r}（{word}）不在按钮选项中: "
                          f"{[l for l, _ in cbs]}"), "pick"

    return None, "", f"未知验证题型: {q!r}", "unknown"


def is_verify_message(text: str) -> bool:
    """是否为验证题（不是到账/进行中回执）。

    两类：① 「抢之前，先做个小验证」按钮题；② 要求直接发文字答案的
    新题型（提示词 + 算式/计数问句同时出现），例如
    「请回答：九减三等于几？答案用阿拉伯数字或汉字」。
    """
    t = text or ""
    if "先做个小验证" in t or "抢之前" in t:
        return True
    if any(k in t for k in _TEXT_VERIFY_KW) and any(k in t for k in _QUESTION_KW):
        return True
    # 兜底：带问句且不是明确回执 → 按验证题处理，覆盖 bot 换了提示文案的情况。
    # （解不出时不会盲发答案，只会告警放弃，所以宁可多认不可漏认。）
    if any(k in t for k in _QUESTION_KW) and not any(
            k in t for k in ("抢到了", "已存入", "到账", "到帳", "还差",
                             "未抢到", "没抢到", "答错", "答錯", "验证通过",
                             "驗證通過", "已经抢过", "手慢", "已抢完")):
        return True
    return False


# ── 千问视觉：仅作规则表未覆盖题型时的兜底 ──────────────────────────
# 2026-12-01：用户明确「三种验证都是固定模板，直接用脚本针对，否则太慢」。
# 主流程改为 solve_verify / solve_text_verify 纯本地直出（零网络、零渲染），
# 只有规则解不出（映射缺词 / 新题型 / 答案不在按钮中）才走到这里。
# 历史过渡：此前因「请点：XX」映射误命中答错而改成 AI 主答；现在规则表
# 已补齐实盘词表，且解不出绝不盲点，故 AI 降级为兜底、正常路径永不触发。
# 关键：不让模型猜「第几个按钮」——实盘回放里模型猜编号只有 7/11
# （乱序数字按钮、汉字数字「六」、计数题极易点错）；模型只出答案值、
# 由 _resolve_answer 用确定性规则映射到按钮。
# 复用 webapp/vbipay 那套 VISION_* 配置（dashscope 兼容模式，qwen vl）。
# SNAPEX_AI_VERIFY=0 可彻底关闭（连兜底也不走，速度最快）。
_AI_PROMPT = """你是 Telegram 红包机器人的「人机验证」解题器。请解题，只给出【答案内容】，不要选按钮编号、不要解释。

题目原文：
{quiz}

按钮选项（仅供参考，不需要你数编号）：
{options}

按题型给出答案：
- 算式题（"X 加/减/乘/除 Y 等于几"，数字可能是汉字或阿拉伯数字）：算出结果，只输出结果的阿拉伯数字，如 6
- 计数题（"下面有几个 X？" 后跟一行 emoji）：数出目标 emoji 出现的次数，只输出次数的阿拉伯数字
- 点选图标（"请点：老虎" / "请点出 红包"）：输出该物体对应的单个 emoji，如 🐯
- 找不同（"请点出和别的不一样的那个"）：输出那个唯一与其他选项不同的 emoji
- 没有按钮、要求直接回复文字答案：输出答案数值

严格只输出一行 JSON，不要解释、不要 markdown 代码块、不要按钮编号：
{{"answer": "答案"}}"""

_FONT_PATHS = (
    "/usr/share/fonts/noto-cjk/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
_ai_client = None
_ai_client_tried = False
_AI_SEM: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AI_CACHE: dict[str, tuple[float, dict]] = {}
_AI_TTL = 20.0


def _ai_enabled() -> bool:
    return os.getenv("SNAPEX_AI_VERIFY", "1") != "0"


def _ai_model() -> str:
    try:
        from core.config import config
        return config.vision_model or "qwen3.8-flash"
    except Exception:
        return "qwen3.8-flash"


def _get_ai_client():
    """懒加载 AsyncOpenAI（复用 VISION_* 配置），失败返回 None。"""
    global _ai_client, _ai_client_tried
    if _ai_client is not None or _ai_client_tried:
        return _ai_client
    _ai_client_tried = True
    try:
        from openai import AsyncOpenAI
        from core.config import config
        if not getattr(config, "vision_api_key", ""):
            log.info("🤖 未配置 VISION_API_KEY，AI 答题不可用")
            return None
        _ai_client = AsyncOpenAI(api_key=config.vision_api_key,
                                 base_url=config.vision_base_url, timeout=10.0)
        log.info(f"🤖 千问视觉答题已启用: {_ai_model()} @ {config.vision_base_url}")
    except Exception as e:
        log.info(f"🤖 千问视觉客户端初始化失败: {type(e).__name__}: {e}")
    return _ai_client


def _ai_semaphore() -> asyncio.Semaphore:
    """按事件循环隔离的并发闸（红包雨时限制同时请求数，避免打爆 API）。"""
    loop = asyncio.get_running_loop()
    sem = _AI_SEM.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(6)
        _AI_SEM[loop] = sem
    return sem


def _font(size: int):
    from PIL import ImageFont
    for p in _FONT_PATHS:
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_verify_image(text: str, labels: list[str]) -> bytes:
    """把验证消息渲染成题面图：题目文字 + 带编号的按钮网格。

    图片只作辅助（emoji 可能受字体限制显示成方框），精确的题目与按钮
    文字同时在文本 prompt 里给一份，模型两端信息都有。
    """
    from PIL import Image, ImageDraw
    lines = [(ln or "").replace("**", "").strip()
             for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln][:8]
    f_text = _font(30)
    f_num = _font(36)
    top, line_h = 24, 44
    grid_top = top + max(1, len(lines)) * line_h + 18
    rows = (len(labels) + 2) // 3 if labels else 0
    width, cell_w, cell_h = 720, 214, 62
    height = grid_top + rows * (cell_h + 12) + 24
    img = Image.new("RGB", (width, max(height, 180)), "#17212b")
    d = ImageDraw.Draw(img)
    for i, ln in enumerate(lines):
        try:
            d.text((26, top + i * line_h), ln[:42], font=f_text, fill="#e8f1ff")
        except Exception:
            pass
    for i, lab in enumerate(labels):
        r, c = divmod(i, 3)
        x, y = 26 + c * (cell_w + 14), grid_top + r * (cell_h + 12)
        d.rounded_rectangle([x, y, x + cell_w, y + cell_h], radius=10,
                            fill="#2b3a4a")
        try:
            d.text((x + 12, y + 10), str(i + 1), font=f_num, fill="#ffd166")
            d.text((x + 58, y + 13), str(lab)[:6], font=f_text, fill="#ffffff")
        except Exception:
            pass
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _parse_ai_reply(raw: str, n_buttons: int) -> dict | None:
    """解析模型输出 → {'index': 1..N} / {'answer': ...} / {'label': ...}。"""
    s = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL).strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.M).strip()
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group())
    except (ValueError, TypeError):
        return None
    idx = data.get("index")
    if isinstance(idx, str) and idx.isdigit():
        idx = int(idx)
    if isinstance(idx, int) and n_buttons and 1 <= idx <= n_buttons:
        return {"index": idx}
    for key in ("answer", "label"):
        v = data.get(key)
        if v is not None:
            a = str(v).strip().strip("`’'\" ")
            if a and len(a) <= 16:
                return {key: a}
    return None


def _resolve_answer(value: str, cbs: list[tuple[str, bytes]]):
    """AI 给的「答案值」→ 真实按钮 (data, label)。

    AI 只负责看懂题、给出答案内容；按钮定位一律由此确定性完成，避免模型
    在乱序按钮上数错编号。依次尝试：数值等价（6 == 06 == 六 == 陸）、
    emoji 归一化（❤️ == ❤）、中文词→emoji（桃子 → 🍑）。
    """
    if not value:
        return None, None
    d, label = _match_button(cbs, value)
    if d:
        return d, label
    emo = _word_to_emoji(value)
    if emo and emo != value:
        d, label = _match_button(cbs, emo)
        if d:
            return d, label
    return None, None


async def ask_ai_verify(text: str, labels: list[str]) -> dict | None:
    """调千问视觉解一道验证题；失败/超时/无法解析返回 None（调用方回退规则）。"""
    if not _ai_enabled():
        return None
    client = _get_ai_client()
    if client is None:
        return None
    key = hashlib.md5(
        ((text or "") + "|" + "|".join(labels)).encode("utf-8")).hexdigest()
    now = time.time()
    hit = _AI_CACHE.get(key)
    if hit and now - hit[0] < _AI_TTL:
        return hit[1]
    # 选项只给文字、不给编号，避免诱导模型去数「第几个按钮」
    opts = " / ".join(str(l) for l in labels) or "（本题没有按钮，需要直接回复文字答案）"
    prompt = _AI_PROMPT.format(quiz=(text or "")[:600], options=opts)
    content = []
    try:
        png = render_verify_image(text, labels)
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(png).decode()}})
    except Exception as e:
        log.info(f"🤖 题面渲染失败，改为纯文本提问: {e}")
    content.append({"type": "text", "text": prompt})
    try:
        async with _ai_semaphore():
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=_ai_model(),
                    messages=[{"role": "user", "content": content}],
                    max_tokens=120, temperature=0.0,
                    extra_body={"enable_thinking": False}),
                timeout=8.0)
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        log.info(f"🤖 千问视觉调用失败: {type(e).__name__}: {str(e)[:120]}")
        return None
    parsed = _parse_ai_reply(raw, len(labels))
    if parsed:
        _AI_CACHE[key] = (now, parsed)
        log.info(f"🤖 千问视觉解题 → {parsed} ｜ 原始 {raw[:80]!r}")
    else:
        log.info(f"🤖 千问视觉返回无法解析: {raw[:100]!r}")
    return parsed


class SnapexClaimer:
    """给 SnapEX bot 发 /start <红包参数>，解私聊人机验证后监听到账回执。"""

    def __init__(self, client):
        self.client = client

    async def _notify_verify_issue(self, text: str, buttons, reason: str,
                                   kind: str) -> None:
        """解不出的验证题 → 推给通知机器人补映射（按题目文本 30 分钟去重）。"""
        try:
            from core import cache
            digest = hashlib.md5(
                (str(text or "") + "|" + str(reason or "")).encode("utf-8")
            ).hexdigest()[:16]
            if not await cache.setnx(f"notify:snapex_verify:{digest}", "1", ex=1800):
                return
        except Exception as e:
            log.debug(f"SnapEX 验证告警去重失败: {e}")
            return
        try:
            from core.notifier import broadcast_channel, emoji_issue_channel
            token, uid = await emoji_issue_channel()
            if not token or not uid:
                return
            opts = " / ".join(str(btn_text(b)) for b in buttons) or "（无）"
            body = (
                "⚠️ SnapEX 私聊验证未覆盖 · 本次已放弃领取\n"
                f"题型：{kind}（按钮题 / 文字作答题均可能）\n原因：{reason}\n\n"
                f"题目原文：\n{(text or '')[:400]}\n\n"
                f"按钮选项：{opts}\n\n"
                "请把这条消息转发给开发，补齐中文词→emoji 映射或新题型规则；"
                "补完后下一波红包自动生效（领取模块热重载，无需重启）。"
            )
            await broadcast_channel(token, uid, body)
            log.info(f"📨 已推送 SnapEX 验证未覆盖告警: {kind} {reason[:60]}")
        except Exception as e:
            log.debug(f"SnapEX 验证告警推送失败: {e}")

    async def claim(self, bot_username: str, start_param: str,
                    tm: dict, timeout: float = 28.0) -> ClaimResult:
        tm["mode"] = "snapex"
        t0 = time.time()
        try:
            entity = await self.client.get_input_entity(bot_username)
            full = await self.client.get_entity(entity)
            bot_id = full.id
        except Exception as e:
            log.warning(f"SnapEX 机器人解析失败 [{bot_username}]: {e}")
            return ClaimResult(False, error_reason="invalid_bot", retryable=False)

        loop = asyncio.get_running_loop()
        # 结果：("reply", 文本) | ("verify_fail", 原因)
        fut: asyncio.Future = loop.create_future()
        # 默认 28s 覆盖「验证题→点击→验证通过→到账」全链路；
        # 尊重调用方显式传入的小超时（测试用），不强制下限。
        base_window = float(timeout) if timeout else 28.0
        deadline = [t0 + base_window]
        # 按 (msg_id, 文本) 去重：bot 会编辑同一条验证消息换题/给结果，
        # 换题要能重解，同一份文本不要重复点击。
        solved: set[tuple[int, str]] = set()
        retry_seen: set[tuple[int, str]] = set()
        retries = [0]
        tasks: list[asyncio.Task] = []
        # 文字作答型验证：没有 inline 按钮，需把答案当普通消息发给 bot。
        # 题目可能接受阿拉伯数字或汉字，答错时按未试过的格式再发一次。
        text_state: dict = {"active": False, "answers": [], "tried": set()}

        async def _send_text_answer(msg, text: str, answer: str | None = None) -> None:
            """把算式/计数答案以纯文本发给 bot（绝不盲发，只发已解出的答案）。"""
            if answer is None:
                answer = next((a for a in text_state["answers"]
                               if a not in text_state["tried"]), None)
            if not answer:
                return
            text_state["tried"].add(answer)
            try:
                await self.client.send_message(entity, answer)
                log.info(f"🧩 SnapEX 文字验证已答 → {answer!r}")
            except Exception as e:
                log.warning(f"SnapEX 文字验证答案发送失败: {e}")

        async def _click_retry(msg, text: str) -> None:
            """答错可重试：点 bot 给的「🧧 抢红包」按钮，重新进入流程。"""
            for b in iter_buttons(msg):
                if btn_type(b) == "callback" and "抢" in str(btn_text(b)):
                    d = cb_data(b)
                    if not d:
                        continue
                    try:
                        await self.client(functions.messages.GetBotCallbackAnswerRequest(
                            peer=entity, msg_id=msg.id, data=d))
                        log.info(f"🔁 SnapEX 答错重试：已点「{btn_text(b)}」")
                        return
                    except Exception as e:
                        log.warning(f"SnapEX 重试点击异常: {e}")
                        break
            if not fut.done():
                fut.set_result(("reply", text))

        async def _click(msg_id: int, data: bytes, label: str,
                         source: str) -> None:
            """执行按钮点击并处理 callback 回执（AI / 规则共用）。"""
            try:
                res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                    peer=entity, msg_id=msg_id, data=data))
                tm["verify_click"] = time.time()
                log.info(f"{source} SnapEX 验证已答 → {label!r}")
                # bot 也可能把结果直接放在 callback answer 里，而不另发消息
                reply = (getattr(res, "message", None) or "").strip()
                if reply:
                    log.info(f"📨 SnapEX 点击回执: {reply[:120]!r}")
                    if (not any(k in reply for k in _IGNORE_KW)
                            and not any(k in reply for k in _RETRY_KW)
                            and any(k in reply for k in _RESULT_MARK)
                            and not fut.done()):
                        fut.set_result(("reply", reply))
            except Exception as e:
                # 点击失败不立刻判死：bot 可能仍会发到账回执（回调无文本也常见）
                log.warning(f"SnapEX 验证点击异常 [{source}]: {e}")

        async def _solve_and_click(msg, text: str) -> None:
            buttons = list(iter_buttons(msg))
            cbs = _callback_buttons(buttons)
            labels = [str(btn_text(b)).strip() for b, _ in cbs]
            t_solve = time.time()

            # ── 固定模板直出（用户要求「绝对速度」）──────────────────────
            # SnapEX 验证题是固定模板：① 选 🧧 ② 汉字/阿拉伯算式
            # 「七减三 等于几」③ 6 个 emoji 找不同（外加计数题）。
            # solve_verify / solve_text_verify 是纯本地规则表，零网络、零渲染，
            # 解出立即点击/发送，绝不先等千问视觉。规则解不出时**不盲点**，
            # 才降级到 AI 兜底（覆盖映射表缺词、新题型），兼顾速度与容错。
            if cbs:
                rule_data, rule_label, reason, kind = solve_verify(text, buttons)
                if rule_data:
                    log.info(f"🧩 SnapEX 固定模板直解 [{kind}] → {rule_label!r}"
                             f"（本地 {(time.time() - t_solve) * 1000:.1f}ms，未调 AI）")
                    await _click(msg.id, rule_data, rule_label, "🧩")
                    return

                # 规则未覆盖 → 才动用千问视觉（慢路径，极少数）。
                # 兼容模型仍返回按钮编号的旧格式：转成按钮文字再走确定性映射。
                ai = await ask_ai_verify(text, labels)
                ai_value = ""
                if ai:
                    if ai.get("answer") or ai.get("label"):
                        ai_value = str(ai.get("answer") or ai.get("label"))
                    elif (isinstance(ai.get("index"), int)
                          and 1 <= ai["index"] <= len(cbs)):
                        ai_value = cbs[ai["index"] - 1][0]
                if ai_value:
                    d, lab = _resolve_answer(ai_value, cbs)
                    if d:
                        log.info(f"🤖 SnapEX 千问视觉兜底 → 答案 {ai_value!r} "
                                 f"→ 按钮 {lab!r}（规则未解出: {reason[:60]}）")
                        await _click(msg.id, d, lab, "🤖")
                        return
                    log.info(f"🤖 千问视觉答案 {ai_value!r} 无法对应按钮，放弃")
                log.warning(f"🧩 SnapEX 验证未解出 [{kind}]: {reason}")
                tm["feedback"] = f"验证未解出（{kind}）：{reason}"
                await self._notify_verify_issue(text, buttons, reason, kind)
                if not fut.done():
                    fut.set_result(("verify_fail", reason))
                return

            # ── 无 inline 按钮 → 直接发文字答案，同样规则优先 ────────────
            ar, cn, reason, kind = solve_text_verify(text)
            if ar is not None:
                prefer_cn = any(k in text for k in _CN_ANSWER_HINT)
                order: list[str] = []
                for a in ((cn, ar) if prefer_cn else (ar, cn)):
                    if a and a not in order:
                        order.append(a)
                text_state.update({"active": True, "answers": order,
                                   "tried": set()})
                log.info(f"🧩 SnapEX 固定模板文字答案 [{kind}] → {order!r}"
                         f"（本地 {(time.time() - t_solve) * 1000:.1f}ms，未调 AI）")
                await _send_text_answer(msg, text)
                return

            ai = await ask_ai_verify(text, [])
            if ai and (ai.get("answer") or ai.get("label")):
                ans = str(ai.get("answer") or ai.get("label")).strip()
                alt = None
                n = _button_number(ans)
                if n is not None:
                    cn_ai = to_cn_number(n)
                    alt = cn_ai if ans != cn_ai else str(n)
                order = [a for a in (ans, alt) if a]
                text_state.update({"active": True, "answers": order,
                                   "tried": set()})
                log.info(f"🤖 SnapEX 千问视觉文字答案 → {ans!r}")
                await _send_text_answer(msg, text, ans)
                return
            log.warning(f"🧩 SnapEX 文字验证未解出 [{kind}]: {reason}")
            tm["feedback"] = f"文字验证未解出（{kind}）：{reason}"
            await self._notify_verify_issue(text, buttons, reason, kind)
            if not fut.done():
                fut.set_result(("verify_fail", reason))

        async def _on_dm(ev):
            msg = ev.message
            text = (msg.text or "").strip()
            if not text or fut.done():
                return
            # 兼容只带 text 的假消息对象（测试/简化事件），真实消息一定有 id
            key = (getattr(msg, "id", 0), text)
            # 1) 人机验证题（含编辑后换的新题）：解题并点击，不结算
            if is_verify_message(text) and key not in solved:
                solved.add(key)
                # 每解一道题都给足后续回执时间（30 秒限时是 bot 侧答题窗口）；
                # 延长量不超过本次调用的基础窗口，避免显式小超时被无限放大。
                deadline[0] = max(deadline[0],
                                  time.time() + min(18.0, base_window))
                tasks.append(asyncio.create_task(_solve_and_click(msg, text)))
                return
            # 2) 答错/可重试：文字验证先换另一种答案格式，否则点「抢红包」
            retry_like = (any(k in text for k in _RETRY_KW)
                          or (text_state["active"]
                              and any(k in text for k in _FAIL_KW)))
            if (retry_like and retries[0] < 2 and key not in retry_seen):
                retry_seen.add(key)
                retries[0] += 1
                deadline[0] = max(deadline[0],
                                  time.time() + min(18.0, base_window))
                nxt = next((a for a in text_state["answers"]
                            if a not in text_state["tried"]), None)
                if text_state["active"] and nxt:
                    log.info("🔁 SnapEX 文字验证答错，换答案格式重试")
                    tasks.append(asyncio.create_task(
                        _send_text_answer(msg, text, nxt)))
                else:
                    tasks.append(asyncio.create_task(_click_retry(msg, text)))
                return
            # 3) 菜单/欢迎/「验证通过，正在抢……」都不是结果，继续等
            if any(k in text for k in _IGNORE_KW):
                return
            el = time.time() - tm.get("start_sent", t0)
            log.info(f"📨 SnapEX 回执 +{el:.1f}s: {text[:120]!r}")
            fut.set_result(("reply", text))

        # bot 会把验证消息「编辑」成结果（实测 edit_date 晚 1 秒），
        # 只监听 NewMessage 会漏收，必须同时监听 MessageEdited。
        new_ev = events.NewMessage(from_users=bot_id)
        edit_ev = events.MessageEdited(from_users=bot_id)
        self.client.add_event_handler(_on_dm, new_ev)
        self.client.add_event_handler(_on_dm, edit_ev)
        cmd = f"/start {start_param}" if start_param else "/start"
        try:
            await self.client.send_message(entity, cmd)
            tm["start_sent"] = time.time()
            # 动态 deadline：验证题出现后自动延长，直到总超时
            while not fut.done():
                remain = deadline[0] - time.time()
                if remain <= 0:
                    raise asyncio.TimeoutError
                try:
                    await asyncio.wait_for(asyncio.shield(fut), min(remain, 5.0))
                except asyncio.TimeoutError:
                    continue
            result_kind, text = fut.result()
        except asyncio.TimeoutError:
            log.info(f"⏱️ SnapEX 回执超时 [{bot_username}]")
            return ClaimResult(False, retryable=True)
        except Exception as e:
            log.warning(f"SnapEX /start 发送失败 [{bot_username}]: {e}")
            return ClaimResult(False, retryable=True)
        finally:
            for ev in (new_ev, edit_ev):
                try:
                    self.client.remove_event_handler(_on_dm, ev)
                except TypeError:
                    # 兼容测试里只接收 (handler) 的假 client
                    self.client.remove_event_handler(_on_dm)
            for t in tasks:
                if not t.done():
                    t.cancel()

        if result_kind == "verify_fail":
            return ClaimResult(False, retryable=False,
                               error_reason="verify_unsolved")

        tm["feedback"] = text
        amount = parse_amount(text)
        # 「❌ 答错了，这次没抢到」含「没抢到」，但语义是验证答错/超时，
        # 优先归 blocked，别被下面的 EMPTY_KW 抢先判成「红包已空」。
        if any(k in text for k in _FAIL_KW):
            log.info(f"🚫 SnapEX 验证答错/超时: {text[:80]!r}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="blocked")
        # 否定/失败必须先判：「未抢到」含子串「抢到」，顺序反了会误报成功
        if any(k in text for k in _EMPTY_KW):
            log.info(f"🈳 SnapEX 红包已空: {text[:80]!r}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="exhausted")
        if any(k in text for k in _ALREADY_KW):
            log.info(f"↪ SnapEX 该账号已抢过: {text[:80]!r}")
            return ClaimResult(False, None, retryable=False,
                               error_reason="already_claimed")
        if any(k in text for k in _BLOCKED_KW):
            log.info(f"🚫 SnapEX 条件不足: {text[:80]!r}")
            return ClaimResult(False, amount, retryable=False,
                               error_reason="blocked")
        if any(k in text for k in _SUCCESS_KW) or ("🧧" in text and amount):
            tm["amount"] = time.time()
            log.info(f"💰 SnapEX 领取成功 {amount or ''}: {text[:80]!r}")
            return ClaimResult(True, amount, "snapex", retryable=False)
        # 有回复但无法归类：带原文收尾，便于排查新文案
        tm["submit"] = time.time()
        log.info(f"❓ SnapEX 回执未识别: {text[:100]!r}")
        return ClaimResult(False, amount, retryable=False,
                           error_reason="unknown_reply")
