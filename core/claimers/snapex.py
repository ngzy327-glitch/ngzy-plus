"""SnapEX 红包领取器：群内「抢红包」URL 按钮 → /start hb_... → 私聊人机验证 → 到账回执。

真实链路（2026-11-28 实盘 @snapex_game / bot id 8909006119）：

    /start hb_xxx
    → "🧧 **抢之前，先做个小验证**…" + 2×3 inline callback 按钮（30 秒限时）
        题型共 5 类（同一模板随机出一种）：
          a) "**二减二** 等于几？" / "**2 + 4** 等于几？"  → 数字按钮，点算式结果
          b) "请点：**老虎**"                             → emoji 按钮，点 🐯
          c) "请点出 **红包**"                            → emoji 按钮，点 🧧
          d) "请点出 **和别的不一样** 的那个"              → 5 同 1 异，点唯一的那个
          e) "下面有几个 🧧？\n\n🐱 🧧 ⚽ ⚽ 🐱 🧧"       → 数字按钮，点目标 emoji 个数
        按钮 data 形如 b'hb:hc:<token>:<idx>'，只从按钮自身取，绝不猜。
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
import hashlib
import logging
import re
import time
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
_OP_WORDS = (("加上", "+"), ("减去", "-"), ("乘以", "*"), ("除以", "/"),
             ("加", "+"), ("减", "-"), ("乘", "*"), ("除", "/"),
             ("＋", "+"), ("－", "-"), ("×", "*"), ("✖", "*"),
             ("÷", "/"), ("−", "-"))
_CN_NUM_RE = re.compile(r"[零〇一二两兩三四五六七八九十百]+")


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
    """中文数字串 → int：二 / 十 / 十一 / 二十 / 二十五 / 一百零五。"""
    if s.isdigit():
        return int(s)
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


def _normalize_math(expr: str) -> str:
    """中文/阿拉伯混排算式 → ASCII 算式：'二减二 等于几？' → '2 - 2'。"""
    s = expr.replace("**", "").strip()
    s = re.sub(r"等于几|等于多少|是多少|等于|＝|=|\?|？", " ", s)
    for w, op in _OP_WORDS:
        s = s.replace(w, f" {op} ")
    s = _CN_NUM_RE.sub(lambda m: str(_cn_number(m.group(0)))
                       if _cn_number(m.group(0)) is not None else m.group(0), s)
    return re.sub(r"\s+", " ", s).strip()


def _quiz_line(text: str) -> str:
    """取出题目行（去掉 **Markdown** 星号）。"""
    for line in (text or "").splitlines():
        s = line.replace("**", "").strip()
        if any(k in s for k in ("请点", "等于几", "下面有几个", "等于多少",
                                "是多少", "不一样")):
            return s
    return ""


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
    """按文字找按钮：emoji 用归一化比较，数字允许去前导零。"""
    wk = _emoji_key(want)
    for label, data in cbs:
        lk = _emoji_key(label)
        if lk == wk:
            return data, label
        if lk.isdigit() and wk.isdigit() and int(lk) == int(wk):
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

    # a) 算式题：等于几 / 等于多少 / 是多少
    if "等于几" in q or "等于多少" in q or "是多少" in q:
        norm = _normalize_math(q)
        answer = solve_expr(f"{norm} = ?") if norm else None
        if answer is None:
            return None, "", f"算式无法求解: {q!r} → {norm!r}", "math"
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
    """是否为「抢之前，先做个小验证」题（不是到账/进行中回执）。"""
    return "先做个小验证" in (text or "") or "抢之前" in (text or "")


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
                f"题型：{kind}\n原因：{reason}\n\n"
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

        async def _solve_and_click(msg, text: str) -> None:
            buttons = list(iter_buttons(msg))
            data, label, reason, kind = solve_verify(text, buttons)
            if data is None:
                log.warning(f"🧩 SnapEX 验证未解出 [{kind}]: {reason}")
                tm["feedback"] = f"验证未解出（{kind}）：{reason}"
                await self._notify_verify_issue(text, buttons, reason, kind)
                if not fut.done():
                    fut.set_result(("verify_fail", reason))
                return
            try:
                res = await self.client(functions.messages.GetBotCallbackAnswerRequest(
                    peer=entity, msg_id=msg.id, data=data))
                tm["verify_click"] = time.time()
                log.info(f"🧩 SnapEX 验证已答 [{kind}] → {label!r}")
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
                log.warning(f"SnapEX 验证点击异常 [{kind}]: {e}")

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
            # 2) 答错可重试 → 点「抢红包」按钮，继续等（最多 2 次）
            if (any(k in text for k in _RETRY_KW) and retries[0] < 2
                    and key not in retry_seen):
                retry_seen.add(key)
                retries[0] += 1
                deadline[0] = max(deadline[0],
                                  time.time() + min(18.0, base_window))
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
