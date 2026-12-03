"""红包识别与分类：把一条消息归类并提取完整识别上下文 + 领取载荷。

classify(msg) 返回 RedPacket，含三层信息：
1. 识别维度（全 kind 共用）：wallet 钱包 / state 状态 / conditions 条件 / 金额·剩余·发送者
2. kind 分类（领取方式）：direct / captcha / dm_captcha / webapp / fulilai / locked
3. 领取载荷：按 kind 取用（direct_data / start_param / captcha_buttons / fulilai_hash ...）

领取分类优先级：direct > captcha > fulilai > webapp(vweb--) > dm_captcha。

- direct     : 含关键词 callback 按钮 → 点一下即到账（最快）
- captcha    : 文本含算式 + callback 选项按钮 → 群内解题点按钮（窗口验证码）
- fulilai    : 按钮 URL 含 fllqb hash → hCaptcha token 池 + HTTP 领取（福利来红包）
- webapp     : start_param 以 vweb-- 开头 → /start → RequestWebView → 网页 AI 图片验证码
- dm_captcha : 其余 t.me?start= URL 按钮 → /start → bot 私聊出回执/解题（私信验证）
- locked     : 红包未解锁（含「解锁」按钮）→ 只通知不领取，等解锁后的编辑事件再领

状态机：detect_state 优先于领取分类。exhausted→None；locked→kind='locked'；
claimable→走领取分类。编辑事件（解锁/倒计时）会重复触发，靠 grabber 去重。
"""
import base64
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from core.buttons import btn_text, btn_type, cb_data, btn_url
from core.charset import (MATH_RE as _MATH_RE, buttons_are_digit, normalize_char,
                      normalize_operand)
from core.config import config

# telethon 1.45+ 把按钮结构改为 KeyboardInlineButton(text, type=...)，
# 旧 KeyboardButton* 类名虽保留为别名但 isinstance 恒为 False；
# 所有按钮类型判断/属性访问统一走 core.buttons 兼容层。

_ZERO_WIDTH = "\u200b\u200c\u200d\ufeff\u2060"

# ── 五类红包的唯一文案来源（grabber/runner 共用，前端 RecordsView 镜像保持一致）──
KIND_LABELS: dict[str, str] = {
    "direct": "关键词领取",
    "captcha": "窗口验证码",
    "kpay": "KPay红包",
    "dm_captcha": "私信验证",
    "webapp": "网页验证",
    "fulilai": "福利来红包",
    "vbipay": "VBiPay红包",
    "ppay": "PPay验证",
    "kk7": "7C红包",
    "link_verify": "超链验证",
    "tz": "天子红包",
    "ucg": "UCG幸运箱",
    "locked": "未解锁红包",
}

# 真·网页验证（RequestWebView 图片验证码）的 bot 用户名白名单（小写）。
# 仅作回退：现在主要靠 start_param 前缀 `vweb--` 判定 webapp（见 classify）。
WEBAPP_BOTS: set[str] = {"okpay", "kkpay"}

# ── 钱包识别 ──────────────────────────────────────────────────────
# 新增钱包来源：只需在下面三张表各加一行（bot_id / username / 中文标签）。
WALLET_BOTS: dict[int, str] = {
    5703356189: "okpay",
    6505600437: "kkpay",
    8656187862: "wlqb",     # @HtjiamiBOT
    7826631206: "dlqb",
    5495837487: "fllqb",    # @fllqb 福利来
    8721454389: "tcqb",     # 汤臣钱包
    6998002275: "ppay",     # @ppay
    8909006119: "snapex",   # @snapex_game（「抢红包」URL 按钮 → /start hb_...）
    9052688263: "jsdz",     # @JSDZgameBot 九社德州（bot 直发群消息 +「领取红包」callback 秒杀包）
    8971715019: "tz",       # @TZ0597HBbot 天子娱乐 0597（Mini App 悬浮红包两步点击）
}

# bot username（小写）→ 钱包标识；用于无 via_bot/from 时从 URL 按钮兜底识别
WALLET_USERNAMES: dict[str, str] = {
    "okpay": "okpay",
    "kkpay": "kkpay",
    "htjiamibot": "wlqb",
    "dlqb": "dlqb",
    "fllqb": "fllqb",
    "tcqb": "tcqb",       # 汤臣钱包
    "vbipaybot": "vbipay",  # VBiPay（@vbqb 群发的 rpl_ 跳转链接红包）
    "ppay": "ppay",        # PPay（@ppay）
    "snapex_game": "snapex",  # SnapEX（群内「抢红包」URL 按钮）
    "kk7chbbot": "kk7",    # 7C 万 U 红包（@pc7c 频道 → @KK7Chbbot Mini App）
    "jsdzgamebot": "jsdz",  # 九社德州（@JSDZgameBot）
    "tz0597hbbot": "tz",   # 天子娱乐 0597（@TZ0597HBbot /tzfl Mini App）
}

# callback data 前缀 → 钱包（bot_id 识别失败时的回退；kkpay/dlqb 前缀相同，靠 bot_id 区分）
_CB_WALLET_PREFIXES: list[tuple[str, str]] = [
    ("redpacket--", "okpay"),
    ("receive_redpacket", "wlqb"),
    ("locked_redpacket", "wlqb"),
    ("mhblock", "fllqb"),
    ("rpi--", "kkpay"),
    ("rpg--", "kkpay"),
]

# 领取按钮 callback data 前缀（小写）：按钮文案不带领取关键词时靠它识别直接领取。
# GRAB_Grp* 为世信/飞投系的「🧧 抢红包」按钮（文案不含「领取」，旧逻辑会静默丢弃）。
CLAIM_DATA_PREFIXES: tuple[str, ...] = ("grab_",)

WALLET_LABELS: dict[str, str] = {
    "xcqb": "携诚钱包",
    "okpay": "OKPay钱包", "kkpay": "KKPay钱包", "wlqb": "未来钱包",
    "dlqb": "达利钱包", "fllqb": "福利来钱包", "tcqb": "汤臣钱包",
    "kpay": "KPay钱包", "vbipay": "VBiPay钱包", "ppay": "PPay钱包",
    "snapex": "SnapEX红包",
    "kk7": "7C红包",
    "jsdz": "九社德州",
    "link_verify": "超链验证红包",
    "tz": "天子娱乐",
    "ucg": "UCG幸运箱红包",
    "unknown": "未知钱包",
}

CONDITION_LABELS: dict[str, str] = {
    "premium": "Premium会员", "group": "指定群组", "user": "指定用户",
    "turnover": "流水要求", "winloss": "输赢要求", "locked": "已锁定",
}

# ── 条件解析（只匹配中英文关键词，忽略 emoji 前缀——各钱包装饰不同）──────
# 只覆盖本项目 5 个钱包（okpay/kkpay/wlqb/dlqb/fllqb）实测存在的条件：
# premium / 指定群 / 指定用户 / 流水 / 输赢。红包监控.py 里的发言/充值/关注公众号
# 等是别家 bot 的玩法，本项目用不到，不引入以免误判。
_PREMIUM_RE = re.compile(r"仅限\s*Premium\s*会员")
_GROUP_RE = re.compile(r"仅限群组成员领取")
_GROUP_NAME_RE = re.compile(r"【\s*(.+?)\s*】")
_USER_RE = re.compile(r"专属红包")
_USER_NAME_RE = re.compile(r"专属红包[:：]\s*(.+?)(?:\n|$)")
_TURNOVER_RE = re.compile(r"流水要求|流水金额")
_TURNOVER_AMOUNT_RE = re.compile(r"流水金额[:：]\s*(.+?)(?:\n|$)")
_WINLOSS_RE = re.compile(r"输赢要求|输赢金额")
_WINLOSS_AMOUNT_RE = re.compile(r"输赢金额[:：]\s*(.+?)(?:\n|$)")
_LOCKED_TEXT_RE = re.compile(r"红包已锁定")

# ── 元数据解析 ──────────────────────────────────────────────────
# 金额+币种：币种只认 ASCII 字母（CNY/KKCOIN/WLCOIN/USDT），避免误吞「剩余」等中文
# total_count 直接取「剩余 x/N」的分母 N，不另写 共X个/有效期 等本项目钱包没有的字段。
_TOTAL_RE = re.compile(r"总金额[:：]?\s*([\d,]+(?:\.\d+)?)\s*([A-Za-z]+)?")
_REMAIN_RE = re.compile(r"剩余[:：]?\s*(\d+)\s*/\s*(\d+)")
_SENDER_RE = re.compile(r"🧧\s*(.+?)\s*发送了一个红包")

# ── 锁定状态：按钮文字含「解锁/已锁定」或 callback data 含以下标记 ──────
_LOCK_DATA_MARKERS = ("unlock_lucky", "unlock_redpacket", "locked_redpacket", "mhblock")


def _raw(msg) -> str:
    """优先用 raw_text（无 markdown 噪声），便于元数据/条件正则提取。"""
    return getattr(msg, "raw_text", None) or getattr(msg, "text", None) or ""


def _cb_data_str(btn) -> str:
    """callback 按钮 data → 小写字符串（非 callback 或无 data 返回 ''）。"""
    data = cb_data(btn)
    if not data:
        return ""
    try:
        return data.decode("utf-8", "ignore").lower()
    except Exception:
        return ""


def detect_wallet(msg, whitelist: set[str] | None = None) -> str:
    """识别红包来源钱包：via_bot/from → 白名单用户名 → callback 前缀 → URL bot 名。

    whitelist（控制台「钱包白名单」，热更新）：bot username 集合（小写不带@）。
    命中白名单 → 返回该 username 作为钱包标识（未知钱包变已知，URL/小程序领取路径放行）。
    仅影响识别，不越过屏蔽策略与领取过滤（grabber._blocked / filters.check_filters）。"""
    via = getattr(msg, "via_bot_id", None)
    if via and via in WALLET_BOTS:
        return WALLET_BOTS[via]
    from_id = getattr(getattr(msg, "from_id", None), "user_id", None)
    if from_id and from_id in WALLET_BOTS:
        return WALLET_BOTS[from_id]

    # XCQB has callback questions but no unique callback prefix. Identify it
    # from the actual bot username or exact Telegram bot URL, never its display name.
    for entity in (getattr(msg, "via_bot", None), getattr(msg, "sender", None)):
        names = [(getattr(entity, "username", None) or "").lstrip("@").lower()]
        names.extend((getattr(alias, "username", None) or "").lower()
                     for alias in (getattr(entity, "usernames", None) or [])
                     if getattr(alias, "active", False))
        if "xcqb" in names:
            return "xcqb"
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if url:
                try:
                    parsed = urlparse(url)
                    if (parsed.scheme in ("https", "http") and
                            parsed.hostname in ("t.me", "telegram.me") and
                            parsed.path.strip("/").split("/")[0].lower() == "xcqb"):
                        return "xcqb"
                except ValueError:
                    pass

    # 白名单（via_bot 用户名优先；via_bot 对象在事件里不一定带，尽力取）
    if whitelist:
        uname = (getattr(getattr(msg, "via_bot", None), "username", None) or "")
        uname = uname.strip().lstrip("@").lower()
        if uname and uname in whitelist:
            return uname

    # callback data 前缀
    for row in _rows(msg):
        for btn in row.buttons:
            data = _cb_data_str(btn)
            if not data:
                continue
            for prefix, wallet in _CB_WALLET_PREFIXES:
                if data.startswith(prefix):
                    return wallet

    # URL 按钮的 bot username（仅匹配已知钱包/白名单，避免误把发包人主页当钱包）
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if not url:
                continue
            if "fllqb" in url:
                return "fllqb"
            parsed = urlparse(url)
            path = parsed.path.strip("/")
            bot = path.split("/")[0].lower() if path else ""
            if bot == "xcqb":
                # Valid XCQB links were handled above with exact host checks.
                continue
            if bot in WALLET_USERNAMES:
                return WALLET_USERNAMES[bot]
            if whitelist and bot and bot in whitelist:
                return bot
    return "unknown"


def parse_conditions(msg) -> list[str]:
    """解析领取条件（只靠关键词，忽略 emoji）。返回如
    ['premium', 'group:28圈 @er888', 'user:淋雨', 'turnover:1.0 U']。
    每项格式 'base' 或 'base:value'，base ∈ CONDITION_LABELS。"""
    t = _raw(msg)
    conds: list[str] = []
    if _PREMIUM_RE.search(t):
        conds.append("premium")
    if _GROUP_RE.search(t):
        m = _GROUP_NAME_RE.search(t)
        name = _clean_inline(m.group(1)) if m else ""
        conds.append(f"group:{name}" if name else "group")
    if _USER_RE.search(t):
        m = _USER_NAME_RE.search(t)
        name = _clean_inline(m.group(1)) if m else ""
        conds.append(f"user:{name}" if name else "user")
    if _TURNOVER_RE.search(t):
        m = _TURNOVER_AMOUNT_RE.search(t)
        val = _clean_inline(m.group(1)) if m else ""
        conds.append(f"turnover:{val}" if val else "turnover")
    if _WINLOSS_RE.search(t):
        m = _WINLOSS_AMOUNT_RE.search(t)
        val = _clean_inline(m.group(1)) if m else ""
        conds.append(f"winloss:{val}" if val else "winloss")
    return conds


def _clean_inline(s: str) -> str:
    """清理提取出的内联文本：去 markdown 星号、折叠空白。"""
    s = (s or "").replace("*", " ")
    return re.sub(r"\s+", " ", s).strip()


def detect_state(msg) -> str:
    """红包当前状态：exhausted（已领完）| locked（未解锁）| claimable（可领）。

    注意「已解锁」是解锁完成的正向表述（如「已解锁，立即领取」），不能因
    含「解锁」二字误判为未解锁——先剔除「已解锁」再做子串匹配。

    锁判定覆盖三层（任一命中即 locked）：
    1. 消息正文含明确未解锁提示（「未解锁/请先解锁/前往解锁/需要解锁/去解锁」）
    2. 任意按钮（callback/url/webview）文字含「解锁/锁定」（剔除「已解锁」后）
    3. callback data 含锁标记（mhblock/unlock/locked_redpacket 等）

    第 2 点覆盖所有按钮类型：福利来(fllqb)等钱包的未解锁红包可能只有 URL
    按钮，文字含「解锁」，若只查 callback 会漏掉，导致误领后跳转 bot 私聊
    解锁、被官方风控。"""
    raw = _raw(msg)
    if _EXHAUSTED_RE.search(raw):
        return "exhausted"
    # 正文明确未解锁提示（剔除「已解锁」后匹配，避免「已解锁」被当成未解锁）
    raw_wo_unlocked = raw.replace("已解锁", "")
    if any(kw in raw_wo_unlocked for kw in
           ("未解锁", "请先解锁", "前往解锁", "需要解锁", "去解锁")):
        return "locked"
    for row in _rows(msg):
        for btn in row.buttons:
            label = clean(btn_text(btn))
            # 剔除正向表述「已解锁」后，剩下的「解锁/锁定」才是真锁按钮
            label_wo_unlocked = label.replace("已解锁", "")
            if "解锁" in label_wo_unlocked or "锁定" in label_wo_unlocked:
                return "locked"
            # callback data 锁标记（mhblock/unlock/locked_redpacket 等）
            data = _cb_data_str(btn)
            if data and any(mk in data for mk in _LOCK_DATA_MARKERS):
                return "locked"
    return "claimable"


def parse_metadata(msg) -> dict:
    """提取金额/剩余份数/总数量/发送者昵称（与领取无关，纯展示用）。"""
    raw = _raw(msg)
    amount_text = remaining = sender = total_count = None
    m = _TOTAL_RE.search(raw)
    if m:
        num, unit = m.group(1), m.group(2)
        amount_text = f"{num} {unit}" if unit else num
    m = _REMAIN_RE.search(raw)
    if m:
        remaining = f"{m.group(1)}/{m.group(2)}"
        total_count = m.group(2)
    m = _SENDER_RE.search(raw)
    if m:
        sender = m.group(1).strip() or None
    return {"amount_text": amount_text, "remaining": remaining,
            "total_count": total_count, "sender_name": sender}


def clean(s: str) -> str:
    """剥离零宽字符/emoji/空格（按钮文字常插 \\u200d 等反爬），只留可见字符。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    out = []
    for ch in s:
        if ch in _ZERO_WIDTH:
            continue
        cat = unicodedata.category(ch)
        if cat.startswith("C") or cat == "So" or ch == " ":
            continue
        out.append(ch)
    return "".join(out)


# 反爬隐形字符（零宽 + 变体选择符）：透明剔除
_INVISIBLE = _ZERO_WIDTH + "\ufe0f\ufe0e"


def _deinvis(s: str) -> str:
    """剔除零宽/变体选择符等反爬隐形字符（保留空格/换行/emoji）。

    与 clean() 的区别：clean 面向按钮文字对比（连空格都删），本函数面向
    正文解析——钱包会把零宽字符插进「验证码」关键词或答案数字中间拆断
    匹配，这里透明剔除后再做正则/token 匹配。"""
    return "".join(ch for ch in s or "" if ch not in _INVISIBLE)


def _rows(msg):
    return getattr(getattr(msg, "reply_markup", None), "rows", None) or []


# 原生 emoji 范围（不含 keycap 组合，单独处理）
_EMOJI_RANGES = (
    (0x1F300, 0x1FAFF),   # 杂项符号、交通、动物、食物、活动、物体、符号
    (0x2600, 0x27BF),     # 杂项符号、装饰符号、dingbats
    (0x1F000, 0x1F2FF),   # 麻将、纸牌、方块、字母表情
    (0x1F900, 0x1F9FF),   # 补充符号和象形
)


def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    for lo, hi in _EMOJI_RANGES:
        if lo <= cp <= hi:
            return True
    return False


def extract_emojis(text: str) -> list[str]:
    """提取文本中的原生 emoji（保留 ZWJ/VS16 组合序列，按 grapheme 粗切）。"""
    out: list[str] = []
    cur = ""
    for ch in text or "":
        if _is_emoji_char(ch) or ch in ("\u200d", "\ufe0f"):
            cur += ch
        else:
            if cur:
                out.append(cur)
                cur = ""
    if cur:
        out.append(cur)
    return out


def find_tcqb_emoji_quiz(msg, text: str) -> tuple[str, list[tuple[str, bytes]]] | None:
    """汤臣钱包(tcqb) emoji 验证码：红包备注含答案 emoji，按钮是 emoji 选项。

    从按钮中收集所有 emoji 选项，再从消息文本里找出第一个出现在按钮中的 emoji 作为答案。
    返回 (答案emoji, [(按钮emoji, callback_data), ...])，无匹配返回 None。
    """
    buttons: list[tuple[str, bytes]] = []
    for row in _rows(msg):
        for btn in row.buttons:
            if btn_type(btn) != "callback":
                continue
            label = btn_text(btn).strip()
            emojis = extract_emojis(label)
            if emojis:
                # 按钮文字里第一个 emoji 作为该按钮的标识
                buttons.append((emojis[0], cb_data(btn)))
    if not buttons:
        return None

    btn_emojis = {e for e, _ in buttons}
    # 在消息全文里找第一个命中按钮集合的 emoji（通常在备注"答案"附近）
    for e in extract_emojis(text):
        if e in btn_emojis:
            return e, buttons
    return None


_EXHAUSTED_RE = re.compile(r"剩余[:：]\s*0\s*/")

# 最高规格拦截：明示陷阱词 + 测挂诱饵模板。出现即绝对不碰，
# 凌驾于所有规则之上——不领取、不通知、不广播、不打日志。
# 与验证类消息不同：无需检查是否含红包关键词，无条件拦截。
#
# 背景：测挂诱饵是群里人工发的假红包，初始态只有「🔒 领取条件 /
# 答对下方算式」等行，没有「测挂」二字；发包方等机器人上钩后才把消息
# 编辑成「本轮测挂已结束」+ 领取名单公示。因此只靠关键词会漏，必须做
# 模板级组合识别（见 is_bait_template），在抢之前就拦住。
_TRAP_KW = (
    # 明示测挂（简 / 繁 / 异体）
    "测挂", "測掛", "測挂", "测掛", "真人勿抢", "真人勿搶",
    "真人勿点", "真人勿點", "真人勿领", "真人勿領",
    "本轮测挂", "本輪測掛", "测挂已结束", "測掛已結束",
    # 事后公示 / 假到账回执：点完才出现，用于拦住同轮后续账号与编辑事件
    "无实际到账", "無實際到賬", "无實際到賬", "沒有實際到賬",
    "只记录首次选择", "只記錄首次選擇", "本轮只记录", "本輪只記錄",
    "首次作答正确", "首次作答正確", "本轮只记录首次", "本輪只記錄首次",
)

# 诱饵模板骨架（初始态固定行）。取值自实测公示模板：
#   🧧 拼手气红包 / 💵 746 USDT · 6 份 / 发放：Aaa情 / 状态：… /
#   🔒 领取条件 / · 仅限本群成员领取 / · 答对下方算式：425 + 309 = ? / 剩余：0/6
_BAIT_MARK_GROUPS = {
    "cond": ("领取条件", "領取條件"),
    "member": ("仅限本群", "僅限本群", "本群成员", "本群成員"),
    "sender": ("发放", "發放", "发包人", "發包人"),
    "quiz": ("答对", "答對", "算式", "请回答", "請回答"),
    "status": ("状态", "狀態", "本轮", "本輪"),
    "share": ("拼手气", "拼手氣"),
}


def _bait_marks(t: str) -> set[str]:
    """返回命中的骨架特征集合。先剔零宽，再剥空白/emoji 便于子串匹配。"""
    compact = clean(t)
    hits = set()
    for name, words in _BAIT_MARK_GROUPS.items():
        if any(w in compact for w in words):
            hits.add(name)
    return hits


def is_bait_template(text: str) -> bool:
    """测挂诱饵模板识别：组合特征判定，单一「答对算式」不误伤正常验证码红包。

    满足其一即判定：
      1) 「领取条件」清单 + 答题行 + （本群成员限制 或 发包人署名）
      2) 发包人署名 + 状态/本轮 + 答题行（无「领取条件」标题的变体）
      3) 「领取条件」+ 本群成员限制 + 拼手气（无算式行的变体）
    正常钱包 bot 的验证码红包（「XX 发了一个红包，验证码/算式 + 数字按钮」）
    不同时具备这些人工模板骨架，不会命中。
    """
    t = _deinvis(text or "")
    if not t:
        return False
    m = _bait_marks(t)
    if "cond" in m and "quiz" in m and (m & {"member", "sender"}):
        return True
    if "sender" in m and (m & {"status"}) and "quiz" in m:
        return True
    if "cond" in m and "member" in m and "share" in m:
        return True
    return False


def is_trap(text: str) -> bool:
    """最高规格拦截：明示陷阱词 或 测挂诱饵模板。无条件拦，凌驾所有规则。"""
    t = _deinvis(text or "")
    if not t:
        return False
    c = clean(t)
    if any(kw in t or kw in c for kw in _TRAP_KW):
        return True
    return is_bait_template(t)


# 验证类消息关键词（非红包：进群验证/人机验证/作答等）。
# 这些文案与红包互斥：消息含这些词且不含红包特征 → 是群验证/人机验证，不是红包。
# 注意：「验证码」不列入——验证码红包文案里也有「验证码」，单独命中会误伤。
# 用于避免把「请 xxx 作答 40+64=?」这类进群验证误当验证码红包点击（点错会风控）。
_VERIFICATION_KW = (
    # 精确验证短语
    "进群验证", "入群验证", "作答", "消息删除前有效",
    "人机验证", "安全验证", "请完成验证", "完成验证",
    # 入群意图（红包文案几乎不会出现）
    "入群", "进群", "加入群", "加入群组", "加入本群",
    # 验证动作（区别于「验证码」）
    "请验证", "验证以", "验证后", "验证方可", "通过验证",
    "点击验证", "按钮验证", "开始验证",
)

# 内置红包特征词（不依赖 RED_PACKET_KEYWORDS 配置，服务器可能未配置）。
# 用于区分验证消息和红包：含这些词 → 是红包，不拦截。
_RED_PACKET_HINT_KW = (
    "红包", "总金额", "领取红包", "红包雨", "发了一个",
    "发送了一个红包", "抢红包", "拆红包",
)

# 金额模式：数字 + 币种
_AMOUNT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:USDT|TRX|CNY|元|块|币|积分)")


def _has_redpacket_hint(text: str) -> bool:
    """是否有红包特征（红包关键词或金额）。用于区分验证消息和红包。"""
    t = _deinvis(text or "")
    if any(kw in t for kw in _RED_PACKET_HINT_KW):
        return True
    if _AMOUNT_RE.search(t):
        return True
    return False


def _is_verification(text: str) -> bool:
    """是否为验证类消息（进群验证/人机验证等），不是红包。

    判定口径：
    1) 有红包特征（红包词/金额/配置的红包关键词）→ 不是验证消息（是红包）
    2) 含验证类关键词 → 是验证消息

    红包特征优先：验证码红包文案里也可能出现「验证」二字（如「验证码红包」），
    只要命中红包特征就不拦截。"""
    t = _deinvis(text or "")
    # 有红包特征 → 不是验证消息
    if _has_redpacket_hint(t):
        return False
    if any(kw in t for kw in config.red_packet_keywords):
        return False
    return any(kw in t for kw in _VERIFICATION_KW)


def is_red_packet(text: str) -> bool:
    """是否为红包消息（且仍有余额可领）。
    1) 命中可配关键词（OKPay 类：发送了一个红包 / 💵总金额）
    2) 结构识别：含算式 `X op Y = ?`——验证码红包文案千变万化
    3) 结构识别：含「验证码/答案/选择/领取」任一关键词（通用验证码红包，不依赖特定 bot）
    4) 排除已领完：文本含「剩余:0/N」→ 已无余额，直接跳过"""
    t = _deinvis(text or "")
    # 最高规格：陷阱词（测挂/真人勿抢）无条件判定为非红包，凌驾所有规则
    if is_trap(t):
        return False
    # 已领完 → 不是可领红包
    if _EXHAUSTED_RE.search(t):
        return False
    # 验证类消息（进群验证/人机验证/作答等）不是红包
    if _is_verification(t):
        return False
    if any(kw in t for kw in config.red_packet_keywords):
        return True
    # 先做廉价判定：没有「=?」结束符的消息不必跑算式正则，
    # 否则超长广告文本会触发回溯扫描，卡死整个事件循环。
    if ("?" in t or "？" in t) and ("=" in t or "＝" in t) and _MATH_RE.search(t):
        return True
    # 通用验证码红包门槛：不绑定任何钱包/bot 文案
    if any(kw in t for kw in ("验证码", "答案", "请选择", "选择", "领取")):
        return True
    return False


# 非领取的通用 start 参数（bot 首页/帮助等导航链接），不应触发任何领取流程
_GENERIC_START = {"home", "start", "help", "menu", "settings", "about", "wallet"}


def extract_start(msg, keywords: list[str] | None = None) -> tuple[str, str] | None:
    """提取领取相关的 URL 按钮 → (bot_username, start_param)。

    双重过滤，防止用账号给陌生 bot 发 /start 导致 spam 风控：
    1. 按钮文字必须含直接关键词（「查看详情」「点击进入」等广告按钮一律忽略）；
    2. 过滤通用导航参数（home/help/wallet 等），bot 首页链接不当领取入口。"""
    kws = keywords or ["领取"]
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if not url:
                continue
            # 1) 按钮文字含直接关键词才认（广告按钮「立即进入」等不触发）
            if not any(kw in clean(btn_text(btn)) for kw in kws):
                continue
            parsed = urlparse(url)
            if "t.me" not in parsed.netloc and "t.me" not in parsed.path:
                continue
            start = parse_qs(parsed.query).get("start", [None])[0]
            if not start:
                continue
            if start.lower() in _GENERIC_START:
                continue
            # t.me/kkpay?start=xxx → bot_username = kkpay
            path = parsed.path.strip("/")
            bot = path.split("/")[-1] if path else ""
            return (bot, start)
    return None


# ── SnapEX 红包 ───────────────────────────────────────────────────
# 群内消息只带一个 inline URL 按钮「🧧 抢红包」，长按可复制领取链接：
#   https://t.me/snapex_game?start=hb_qzuwsggf_eratxw4d
# 点击后跳转 @snapex_game 私聊，bot 回「🧧 抢到了！…的红包：$1.15，已存入奖金余额」。
# 同群里还有 start=grp_welcome / vip、startapp=grp_zh 等导航链接，那些不是红包，
# 绝不能触发领取（否则会给导航 bot 批量发 /start，属 spam 风控）。
_SNAPEX_BOTS = {"snapex_game"}
_SNAPEX_NAV_PARAMS = {"home", "start", "help", "menu", "settings", "about",
                      "wallet", "vip", "grp_welcome", "grp_zh", "ch_zh"}
_SNAPEX_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(snapex_game)\?start=([A-Za-z0-9_\-]+)",
    re.IGNORECASE)
_SNAPEX_CLAIM_LABELS = ("抢红包", "立即抢红包", "领取红包")


def _snapex_from_url(url: str, label: str = "") -> tuple[str, str] | None:
    """单条 URL → (bot_username, start_param)；只认红包 deep link，排除导航链接。"""
    if not url:
        return None
    m = _SNAPEX_LINK_RE.search(url)
    if not m:
        return None
    bot, start = m.group(1), m.group(2)
    if not start or start.lower() in _SNAPEX_NAV_PARAMS:
        return None
    # hb_ 前缀是红包参数；否则要求按钮文字明确是「抢红包」，避免导航链接误入
    if not start.lower().startswith("hb_") and not any(
            k in clean(label) for k in _SNAPEX_CLAIM_LABELS):
        return None
    return (bot, start)


def find_snapex(msg) -> tuple[str, str] | None:
    """识别 SnapEX「抢红包」URL 按钮，或纯文本粘贴的领取链接。

    来源三处：inline URL 按钮、消息内嵌链接实体（MessageEntityTextUrl）、正文文本。
    返回 (bot_username, start_param)，供 classify 走 dm_captcha 私聊回执链路。
    """
    for row in _rows(msg):
        for btn in row.buttons:
            hit = _snapex_from_url(btn_url(btn), btn_text(btn))
            if hit:
                return hit
    for e in (getattr(msg, "entities", None) or []):
        hit = _snapex_from_url(getattr(e, "url", None))
        if hit:
            return hit
    text = _raw(msg)
    if "snapex_game" in text.lower() or "start=hb_" in text.lower():
        for m in _SNAPEX_LINK_RE.finditer(text):
            hit = _snapex_from_url(m.group(0))
            if hit:
                return hit
    return None


# ── 7C(PC7C) 万 U 红包 ───────────────────────────────────────────
# @pc7c 频道发的红包，按钮两种形态（token 固定 16 位 base64url，大小写敏感）：
#   callback data : claim:<token> / sold:<token> / count:<token>
#   URL 按钮      : https://t.me/KK7Chbbot?startapp=<token>
# 复制出来的纯文本链接也是同样形态。功能按钮 startapp=tickets 等不足 16 位，
# 正则天然过滤，不会误当红包（旧脚本曾踩过这个坑）。
_KK7_CB_RE = re.compile(
    r"^(?:claim|sold|count|open|packet|hb)[:_-]([A-Za-z0-9_-]{16})(?![_A-Za-z0-9-])",
    re.IGNORECASE)
_KK7_URL_RE = re.compile(
    r"(?:startapp|start)=([A-Za-z0-9_-]{16})(?![_A-Za-z0-9-])",
    re.IGNORECASE)
_KK7_HINT_KW = ("红包", "万u", "盛典", "7c", "pc7c")


def _kk7_is_packet_text(text: str) -> bool:
    t = (text or "").lower()
    return any(k.lower() in t for k in _KK7_HINT_KW)


def find_kk7(msg) -> str | None:
    """识别 @pc7c 的 7C 红包，返回 16 位 token（保留原始大小写，不做 lower）。

    注意：callback data 必须取原始 bytes 解码，不能走 _cb_data_str（它把
    token 转小写会破坏 base64url，导致领取失败）。
    """
    text = _raw(msg)
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn) or ""
            if "kk7chbbot" in url.lower() or "pc7c" in url.lower():
                m = _KK7_URL_RE.search(url)
                if m:
                    return m.group(1)
            data = cb_data(btn)
            if data:
                s = (data.decode("utf-8", "ignore")
                     if isinstance(data, bytes) else str(data))
                m = _KK7_CB_RE.match(s.strip())
                if m and _kk7_is_packet_text(text):
                    return m.group(1)
    for e in (getattr(msg, "entities", None) or []):
        u = getattr(e, "url", None) or ""
        if "kk7chbbot" in u.lower():
            m = _KK7_URL_RE.search(u)
            if m:
                return m.group(1)
    if "kk7chbbot" in text.lower():
        m = _KK7_URL_RE.search(text)
        if m:
            return m.group(1)
    return None


# VBiPay 红包链接：t.me/VbiPayBot?start=rp_RP...（@vbqb 群发，跳转私聊网页领取）
# 两个按钮：「立即抢红包」start=rp_XXX（领取）、「领取详情」start=rpl_XXX（详情页），
# 优先取 rp_ 领取链接。
_VBIPAY_LINK_RE = re.compile(
    r"t\.me/VbiPayBot\?start=(rpl?_[A-Za-z0-9]+)", re.IGNORECASE)

# 新版小程序卡片：t.me/<bot>(/<app>)?startapp=<base64>
# 按钮 URL 是 t.me/VbiPayBot/vpay?startapp=...；从按钮「复制链接」贴成纯文本时，
# 也可能是不带 /vpay 的 t.me/VbiPayBot?startapp=... 或 tg://resolve?domain=...&startapp=...
# payload 解码后为 /activity/tg-red-packet/(claim|detail)?no=RP...
_TME_STARTAPP_RE = re.compile(
    r"t\.me/([A-Za-z0-9_]+)(?:/[A-Za-z0-9_]+)?\?startapp=([A-Za-z0-9_\-]+)",
    re.IGNORECASE)
_TG_STARTAPP_RE = re.compile(
    r"tg://resolve\?[^\s]*startapp=([A-Za-z0-9_\-]+)", re.IGNORECASE)


def _vb_startapp_to_param(payload: str) -> str | None:
    """startapp base64 解码 → 提取红包单号 → 转成旧版 rp_/rpl_ 领取参数（下游不变）。

    只认解码出 VBiPay 红包页（tg-red-packet）的 payload，不会误伤其它 bot 的 startapp；
    detail 页 → rpl_（详情），claim 页 → rp_（领取）。"""
    try:
        pad = payload + "=" * (-len(payload) % 4)
        path = base64.urlsafe_b64decode(pad).decode("utf-8", "replace")
    except Exception:
        return None
    if "tg-red-packet" not in path:
        return None
    m = re.search(r"[?&]no=([A-Za-z0-9]+)", path)
    if not m:
        return None
    prefix = "rpl_" if "/detail" in path else "rp_"
    return prefix + m.group(1)


def _vb_collect(text: str, found: list) -> None:
    """收集 VBiPay 红包参数：旧版 ?start=、新版 startapp
    （按钮 URL / 从按钮复制出来的纯文本链接 / tg:// 形式全部覆盖）。"""
    # WebView buttons may carry the wallet URL; Telegram's copy-link UI
    # exposes a different t.me startapp URL. Recognize both representations.
    for raw in re.findall(r"https://mobile\.vbipay\.com/[^\s<>\"']+", text, re.I):
        parsed = urlparse(raw)
        if (parsed.hostname == "mobile.vbipay.com" and parsed.port in (None, 443)
                and parsed.path in ("/activity/tg-red-packet/claim",
                                    "/activity/tg-red-packet/detail")):
            number = parse_qs(parsed.query).get("no", [""])[0]
            if re.fullmatch(r"[A-Za-z0-9]+", number):
                prefix = "rpl_" if parsed.path.endswith("/detail") else "rp_"
                found.append(("VbiPayBot", prefix + number))
    for p in _VBIPAY_LINK_RE.findall(text):
        found.append(("VbiPayBot", p))
    for _bot, pl in _TME_STARTAPP_RE.findall(text):
        sp = _vb_startapp_to_param(pl)
        if sp:
            found.append(("VbiPayBot", sp))
    for pl in _TG_STARTAPP_RE.findall(text):
        sp = _vb_startapp_to_param(pl)
        if sp:
            found.append(("VbiPayBot", sp))


def find_vbipay(msg) -> tuple[str, str] | None:
    """识别 VBiPay 红包消息 → (bot_username, start_param)。

    @vbqb 发的红包带 t.me/VbiPayBot?start=rp_/rpl_ 跳转链接（按钮或纯文本），
    不看按钮关键词，按链接特征直接识别（host+start 前缀足够特异，无误伤）。
    所有来源的匹配汇总后优先返回 rp_ 领取参数。"""
    found: list[tuple[str, str]] = []
    # 1) URL 按钮
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if url:
                _vb_collect(url, found)
    # 2) 文本内嵌链接实体（MessageEntityTextUrl）
    for e in getattr(msg, "entities", None) or []:
        url = getattr(e, "url", None)
        if url:
            _vb_collect(url, found)
    # 3) 纯文本 URL
    _vb_collect(_raw(msg), found)
    if not found:
        return None
    for f in found:
        if not f[1].lower().startswith("rpl_"):
            return f
    return found[0]


# ── UCG 幸运箱红包（群消息卡片按钮 → MainWebView 主小程序）─────────────
# 群消息形态（用户模板 2026-12-02 实盘，群 @cubtiu88888 消息 281230）：
#   🧧 UC 大放送 🧧
#   NO.x 发了个 xxxx USDT 的拼手气红包
#   按钮：[🧧 领取红包 (已领/总数)] → https://t.me/ucgame?startapp=grab-redpacket_<红包ID>
#         [立即游戏]                → https://t.me/ucgame?start=888    ← 干扰项，绝不领
#   隐藏按钮：[🧧] → callback data=b"noop"                              ← 干扰项
# 领取链路（core/claimers/ucg.py）：
#   RequestMainWebViewRequest(peer/bot=ucgame, start_param=grab-redpacket_<ID>)
#   → ucg.gaip.chk01.net/?tgWebAppStartParam=...#tgWebAppData=...
#   → /grab-redpacket 页面点中央幸运箱 .redpacket-card.clickable
#   → POST /api/bot/grabRedPacket（code=0 → data.amount）→ 金额填入 .packet-amount
# 实盘要点（2026-12-02 探查）：页面是【繁体】「UCG 幸運紅包 / 好運已到帳」，
#   且「好運已到帳」是点击前就存在的常驻文案（金额为空），不能拿来判成功；
#   唯一可靠成功信号是 grabRedPacket 的 code=0 或 .packet-amount 出现数字。
# 关键红线：必须从群消息「领取红包」卡片按钮触发（只认 inline URL 按钮），
#   不接受把 t.me 链接复制成纯文本 / 普通网页打开；?start=888 与 noop 一律排除。
_UCG_BOT = "ucgame"
_UCG_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/ucgame\?startapp=(grab-redpacket_[A-Za-z0-9_\-]+)",
    re.IGNORECASE)
_UCG_HINT_KW = ("红包", "UC 大放送", "UC大放送", "领取", "USDT")
_UCG_LABEL_KW = ("领取红包", "领取", "抢红包")


def find_ucg(msg) -> tuple[str, str] | None:
    """识别 UCG 幸运箱红包 → (bot_username, start_param)。

    只认群消息的 inline URL 按钮（卡片按钮），且按钮文字带领取意图、
    URL 的 startapp 以 grab-redpacket_ 开头。纯文本粘贴链接 / 蓝色文字超链 /
    ?start=888「立即游戏」/ callback=noop 隐藏按钮一律不认 —— 模板要求
    「必须从群消息领取红包卡片按钮触发，不允许把 t.me 链接复制成普通网页打开」。
    """
    text = _raw(msg)
    if not any(k in text for k in _UCG_HINT_KW):
        return None
    for row in _rows(msg):
        for btn in row.buttons:
            label = clean(btn_text(btn))
            if not any(k in label for k in _UCG_LABEL_KW):
                continue
            url = btn_url(btn)
            if not url:
                continue
            m = _UCG_URL_RE.search(str(url))
            if m:
                return (_UCG_BOT, m.group(1))
    return None


# ── 天子娱乐 0597 TZ Mini App 红包 ──────────────────────────────────
# 固定入口：t.me/TZ0597HBbot/tzfl?startapp=<base64(issueNumber,bot_id)>
# 群里「【点击这里领取红包】」做成蓝色文字超链 MessageEntityTextUrl。
# 领取链路（core/claimers/tz.py）：
#   RequestWebViewRequest(url=完整链接) → 返回带 tgWebAppStartParam 的签名 URL
#   → 浏览器打开 → 关两层提示 → 点 .floatingEffect 悬浮红包 → 点「开/Open」
# 关键：必须把「完整链接」作为 url 传给 RequestWebViewRequest；改成
#   start_param= 或 RequestMainWebView 都会丢掉本次红包入口（实盘验证）。
_TZ_BOT = "TZ0597HBbot"
_TZ_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/TZ0597HBbot/tzfl\?startapp=([A-Za-z0-9_\-]+=*)",
    re.IGNORECASE)
_TZ_HINT_KW = ("红包", "领取", "抢红包")


def _tz_from_url(url) -> str | None:
    """单条 URL → 规范化完整红包链接（供 RequestWebViewRequest.url）。"""
    if not url:
        return None
    m = _TZ_URL_RE.search(str(url))
    if not m:
        return None
    return f"https://t.me/{_TZ_BOT}/tzfl?startapp={m.group(1)}"


def find_tz(msg) -> str | None:
    """识别天子娱乐 0597 TZ Mini App 红包 → 完整红包链接。

    来源三处：MessageEntityTextUrl（蓝色文字超链，主形态）、inline URL 按钮、
    纯文本粘贴。要求正文含红包/领取关键词，避免导航链接误入。
    形态（bot 名 + /tzfl 路径 + startapp）足够特异，不会与 VBiPay 的
    /vpay?startapp=、超链验证的 ?start= 串线。
    """
    text = _raw(msg)
    if not any(k in text for k in _TZ_HINT_KW):
        return None
    # 1) 蓝色文字超链（MessageEntityTextUrl）
    for e in getattr(msg, "entities", None) or []:
        hit = _tz_from_url(getattr(e, "url", None))
        if hit:
            return hit
    # 2) inline URL 按钮：文字须带领取意图
    for row in _rows(msg):
        for btn in row.buttons:
            label = btn_text(btn)
            if not any(k in clean(label) for k in ("领取", "红包", "抢")):
                continue
            hit = _tz_from_url(btn_url(btn))
            if hit:
                return hit
    # 3) 纯文本粘贴的链接
    m = _TZ_URL_RE.search(text)
    return _tz_from_url(m.group(0)) if m else None


# ── 超链验证红包（蓝色文字超链 → bot 私聊数字验证码按钮题）─────────
# 群里把「点击领取流水红包」做成 MessageEntityTextUrl：
#   https://t.me/xhft?start=rp361_10369459
# 点击后跳 bot 私聊，bot 回「请选择正确的验证码 7216 领取红包」+ 数字按钮。
# 只有少数几个 bot 是这种玩法：控制台填 bot 数字 ID 白名单后生效
# （白名单见 core/link_verify_policy.py，热读，无需重启）。
_LINK_VERIFY_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,32})\?start=([A-Za-z0-9_\-]{2,80})",
    re.IGNORECASE)
# 已有专属链路的 bot，不能被超链验证抢走（SnapEX / VBiPay / 7C / PPay / 已知钱包）
_LINK_VERIFY_EXCLUDE_BOTS = (
    {u.lower() for u in WALLET_USERNAMES}
    | {"snapex_game", "vbipaybot", "kk7chbbot", "ucgame"}
    | set(WEBAPP_BOTS)
)
_LINK_VERIFY_NAV = (set(_GENERIC_START) | {"vip", "grp_welcome", "grp_zh",
                                          "ch_zh", "ref", "invite", "share"})
_LINK_VERIFY_HINT_KW = ("红包", "领取", "抢红包")


def _link_verify_from_url(url, label: str = "") -> tuple[str, str] | None:
    """单条 URL → (bot_username, start_param)；排除已知专属 bot 与导航参数。"""
    if not url:
        return None
    m = _LINK_VERIFY_URL_RE.search(str(url))
    if not m:
        return None
    bot, start = m.group(1), m.group(2)
    if bot.lower() in _LINK_VERIFY_EXCLUDE_BOTS:
        return None
    if start.lower() in _LINK_VERIFY_NAV:
        return None
    return (bot, start)


def find_link_verify(msg) -> tuple[str, str] | None:
    """识别「文字超链 → bot 私聊验证码题」红包，返回 (bot_username, start_param)。

    来源三处：MessageEntityTextUrl（蓝色文字超链，主形态）、inline URL 按钮、
    纯文本粘贴的链接。要求正文含红包/领取关键词，避免把导航链接当红包。
    """
    text = _raw(msg)
    if not any(k in text for k in _LINK_VERIFY_HINT_KW):
        return None
    # 1) 蓝色文字超链（MessageEntityTextUrl）
    for e in getattr(msg, "entities", None) or []:
        hit = _link_verify_from_url(getattr(e, "url", None))
        if hit:
            return hit
    # 2) inline URL 按钮：按钮文字须带领取意图，避免「官方财务」等导航按钮误入
    for row in _rows(msg):
        for btn in row.buttons:
            label = btn_text(btn)
            if not any(k in clean(label) for k in ("领取", "红包", "抢")):
                continue
            hit = _link_verify_from_url(btn_url(btn), label)
            if hit:
                return hit
    # 3) 纯文本粘贴的链接
    for m in _LINK_VERIFY_URL_RE.finditer(text):
        hit = _link_verify_from_url(m.group(0))
        if hit:
            return hit
    return None


def link_verify_enabled() -> bool:
    """控制台是否配置了 bot 数字 ID 白名单；未配置时整条链路不动作。"""
    try:
        from . import link_verify_policy
        return link_verify_policy.has_any()
    except Exception:
        return False


def _label_is_lock(text: str) -> bool:
    """按钮文字是否锁/解锁类。

    「已解锁」是解锁完成的正向表述（如「已解锁，立即领取」），必须先剔除
    再做「解锁/锁定」子串匹配，否则解锁完成的红包被当成锁按钮跳过。"""
    t = text.replace("已解锁", "")
    return "解锁" in t or "锁定" in t


def has_direct_keyword_button(msg, keywords: list[str] | None = None) -> bool:
    """是否存在含指定关键词的按钮（不返回 data，仅做门控判断）。

    用于放宽 is_red_packet 门槛：消息正文不含红包关键词、但按钮含「领取」时，
    仍应进入 direct 判定链路，避免漏识别。
    检查所有按钮类型（callback/URL/WebView 等）：门控只判断「像不像红包」，
    具体领取方式由 classify 后续分支决定，不影响安全性。"""
    kws = keywords or ["领取"]
    for row in _rows(msg):
        for btn in row.buttons:
            text = clean(btn_text(btn))
            if not text or _label_is_lock(text):
                continue
            if any(kw in text for kw in kws):
                return True
    return False


def find_direct_claim(msg, keywords: list[str] | None = None) -> bytes | None:
    """含指定关键词的 callback 按钮 → 直接领取（子串匹配，兼容各类钱包的隐藏字符/emoji）。

    另兼容「按钮文案不带领取关键词」的钱包：这类 bot 的领取按钮叫「🧧 抢红包」，
    callback data 带固定前缀（如世信/飞投系的 GRAB_Grp*），按 data 前缀识别。

    排除锁定按钮：fllqb 的「🧧解锁后领取，管理叫解锁是⚠️诈骗」含「领取」却是锁按钮
    （data=mhblock...），文字锁类（剔除「已解锁」后含「解锁/锁定」）或 data 命中
    锁标记一律跳过。

    注意：本函数只看按钮文字，不校验钱包来源；钱包校验由调用方（classify）负责，
    避免广告 bot 的「领取优惠」按钮被误点。"""
    kws = keywords or ["领取"]
    for row in _rows(msg):
        for btn in row.buttons:
            if btn_type(btn) != "callback":
                continue
            text = clean(btn_text(btn))
            if _label_is_lock(text):
                continue
            data = _cb_data_str(btn)
            if data and (data.startswith(("mhblock", "unlock", "locked_"))
                         or any(mk in data for mk in _LOCK_DATA_MARKERS)):
                continue
            if data and data.startswith(CLAIM_DATA_PREFIXES):
                return cb_data(btn)
            if any(kw in text for kw in kws):
                return cb_data(btn)
    return None


def _is_lock_button(btn) -> bool:
    """是否锁定/解锁类按钮（文字或 data 命中锁标记，文字先剔除「已解锁」）。"""
    if _label_is_lock(clean(btn_text(btn))):
        return True
    data = _cb_data_str(btn)
    if data and (data.startswith(("mhblock", "unlock", "locked_"))
                 or any(mk in data for mk in _LOCK_DATA_MARKERS)):
        return True
    return False


def find_webview_button(msg, keywords: list[str] | None = None) -> str | None:
    """inline WebView（小程序）按钮，且按钮文字含直接关键词 → 返回其 URL。

    关键词不命中不触发（防误开广告小程序）；按钮类型判断走兼容层。"""
    kws = keywords or ["领取"]
    for row in _rows(msg):
        for btn in row.buttons:
            if btn_type(btn) != "webview":
                continue
            if not any(kw in clean(btn_text(btn)) for kw in kws):
                continue
            url = btn_url(btn)
            if url:
                return url
    return None


def detect_bot_username(msg) -> str | None:
    """万能领取辅助：红包消息的来源 bot 用户名（via_bot 优先，URL 按钮兜底）。"""
    via = getattr(msg, "via_bot", None)
    if via and getattr(via, "username", None):
        return via.username
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if not url:
                continue
            parsed = urlparse(url)
            if "t.me" not in parsed.netloc and "t.me" not in parsed.path:
                continue
            path = parsed.path.strip("/")
            bot = path.split("/")[0] if path else ""
            if bot and not bot.startswith("$"):
                return bot
    return None


def claim_link(msg, rp=None, keywords: list[str] | None = None) -> str | None:
    """提取红包领取入口的直连链接（可复制，直接点开领取）。

    仅返回真正带 URL 的入口：
    - webapp 红包：WebView / start 参数拼出的 t.me 链接
    - 福利来：startapp 链接
    - 普通按钮红包（callback）没有 URL，返回 None
    """
    if rp is not None:
        wv = getattr(rp, "webview_url", None)
        if wv:
            return wv
        bot = getattr(rp, "webapp_bot", None)
        start = getattr(rp, "start_param", None)
        if bot and start:
            return f"https://t.me/{bot}?start={start}"
        startapp = getattr(rp, "fulilai_startapp", None)
        if startapp:
            if bot:
                return f"https://t.me/{bot}?startapp={startapp}"
            if msg is not None:
                for row in _rows(msg):
                    for btn in row.buttons:
                        url = btn_url(btn)
                        if url and f"startapp={startapp}" in url:
                            return url
    if msg is None:
        return None
    # SnapEX「抢红包」按钮长按可复制领取链接；纯文本粘贴时也能还原成直连
    sn = find_snapex(msg)
    if sn:
        bot, start = sn
        return f"https://t.me/{bot}?start={start}"

    kws = keywords or ["领取"]
    wv = find_webview_button(msg, kws)
    if wv:
        return wv
    info = extract_start(msg, kws)
    if info:
        bot, start = info
        return f"https://t.me/{bot}?start={start}"
    # 兜底：按钮链接里带 startapp 且文案含领取关键词（部分网页红包）
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if not url or "startapp=" not in url:
                continue
            label = clean(btn_text(btn))
            if any(k in label for k in kws):
                return url
    return None


def _has_quiz_buttons(msg) -> bool:
    """是否有多个非领取 callback 按钮（验证码选项）。"""
    count = 0
    for row in _rows(msg):
        for btn in row.buttons:
            if btn_type(btn) == "callback":
                label = clean(btn_text(btn)).strip()
                if label and "领取" not in label:
                    count += 1
    return count >= 2


# 设置类 callback data 关键词：红包卡片上的币种/参数设置按钮，不是验证码选项。
# 典型：rpg 卡片带 USDT/CNY/JIBA 按钮，data=game--setBetCurrency--usdt，
# 按钮文字是短字母 → 会被误当验证码答案，点下去只返回「✅ 更改成功」。
_SETTING_CB_KW = ("setbetcurrency", "setcurrency", "betcurrency", "setbet",
                  "setamount", "setmoney", "setparam", "setconfig", "settings")


def _is_setting_callback(data) -> bool:
    """callback data 是否为设置类动作（切换币种/改参数），而非领取/答题选项。"""
    if not data:
        return False
    try:
        s = data.decode("utf-8", "ignore").lower()
    except Exception:
        s = str(data).lower()
    return any(k in s for k in _SETTING_CB_KW)


def _collect_quiz_buttons(msg) -> list[tuple[str, bytes]]:
    buttons: list[tuple[str, bytes]] = []
    for row in _rows(msg):
        for btn in row.buttons:
            if btn_type(btn) != "callback":
                continue
            label = clean(btn_text(btn)).strip()
            if not label or "领取" in label:
                continue
            # 设置类回调（币种切换等）不是验证码选项：点下去只会「✅ 更改成功」
            if _is_setting_callback(cb_data(btn)):
                continue
            buttons.append((label, cb_data(btn)))
    return buttons


# 验证码答案提取关键词（按优先级，越靠前优先级越高）。
# 分隔符类 [\s:：是]*：冒号/空格/「是」均常见；文本已先过 _deinvis 剔零宽反爬。
_ANSWER_PATTERNS = [
    r"验证码[\s:：是为]{0,4}([0-9A-Za-z]+)",
    r"答案为[\s:：是为]{0,4}([0-9A-Za-z]+)",
    r"答案[\s:：是为]{0,4}([0-9A-Za-z]+)",
    r"请选择[\s:：是为]{0,4}([0-9A-Za-z]+)",
    r"选择[\s:：是为]{0,4}([0-9A-Za-z]+)",
]


# 币种/功能词按钮不是验证码选项（USDT/TRX 这类下注币种选择按钮）
_OPTION_STOPWORDS = {
    "USDT", "USDC", "TRX", "CNY", "BTC", "ETH", "SOL", "BNB", "DOGE",
    "TRC20", "ERC20", "USDTTRC20", "USD", "RMB",
}


def _looks_like_option(label: str) -> bool:
    """按钮是否像验证码选项（纯数字/短字母/emoji 单字），而非 bot 菜单按钮。

    菜单按钮（「查看余额」「最近投注」「查看流水」）归一化后为空，
    不应被当作验证码选项，否则会把菜单消息误判成验证码红包。"""
    raw = (label or "").strip()
    if not raw:
        return False
    n = normalize_operand(raw)
    if n and 1 <= len(n) <= 12 and n.upper() not in _OPTION_STOPWORDS:
        return True
    # emoji / 短符号选项（答案是表情的验证码红包）；中文菜单一律排除
    if len(raw) <= 4 and raw.upper() not in _OPTION_STOPWORDS \
            and not any("\u4e00" <= ch <= "\u9fff" for ch in raw):
        return True
    return False


def _buttons_look_like_options(buttons: list[tuple[str, bytes]]) -> bool:
    return any(_looks_like_option(label) for label, _ in buttons)


# 元数据行关键词：这些行里的数字是金额/份数/流水，不是验证码答案
_META_LINE_RE = re.compile(
    r"总金额|金额|剩余|流水|输赢|有效期|发送了一个红包|邀请|会员|加群|群组")
# 行内元数据片段：「剩余 3/10」「剩余：6272」等
_META_INLINE_RE = re.compile(r"剩余[:：]?\s*\d+(?:\s*/\s*\d+)?")
# 行内「数字+币种」：1000 USDT / 1,000.5 KKCOIN
_AMOUNT_INLINE_RE = re.compile(r"\d+(?:[.,]\d+)*\s*[A-Za-z]{2,10}\b")


def _answer_tokens(text: str) -> list[str]:
    """把文本切成候选答案 token：可归一化为字母/数字的连续字符段。

    按字符级归一化切分（而非 re.split [^0-9A-Za-z]），花式 Unicode
    数字/字母（𝟨𝟤𝟩𝟤、🅰 等）不会被当分隔符拆散；中文/标点/emoji 是分隔。
    零宽反爬字符透明跳过（不切分），防答案数字被拆断。"""
    tokens, buf = [], []
    for ch in text or "":
        if ch in _INVISIBLE:
            continue
        if normalize_char(ch):
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf = []
    if buf:
        tokens.append("".join(buf))
    return tokens


def _strip_metadata(text: str) -> str:
    """剔除金额/剩余/流水等元数据片段，只留可能含验证码答案的文本。

    数字/混合按钮反推答案专用：避免把「总金额 1000」「剩余 3/10」
    「流水 5000」里的数字误当验证码答案点错按钮。"""
    kept = [ln for ln in (text or "").splitlines()
            if not _META_LINE_RE.search(ln)]
    out = "\n".join(kept)
    out = _META_INLINE_RE.sub("", out)
    out = _AMOUNT_INLINE_RE.sub("", out)
    return out


def _has_quiz_button_set(msg) -> bool:
    """是否有 ≥3 个短字母数字 callback 按钮（验证码选项特征）。

    仅用于把「纯验证码文案」（正文无红包关键词）消息放进识别流程；
    识别失败不会点击任何按钮，只会打 🔍 日志，无广告误点风险。"""
    count = 0
    for row in _rows(msg):
        for btn in row.buttons:
            if btn_type(btn) != "callback":
                continue
            if _is_setting_callback(cb_data(btn)):
                continue
            label = clean(btn_text(btn)).strip()
            if not label or "领取" in label:
                continue
            n = normalize_operand(label)
            if 2 <= len(n) <= 12:
                count += 1
    return count >= 3


def find_captcha_quiz(msg, decoded_text: str | None = None) -> tuple[str, list[tuple[str, bytes]]] | None:
    """验证码红包：文本含算式或明文验证码 + callback 按钮（数字或字母选项）。
    decoded_text: 已解码 custom emoji 后的文本（可选，未提供则用 raw_text）。
    返回 (算式文本或明文答案, [(按钮标签, callback_data), ...]) 或 None。

    三层识别（任一命中即可，全部失败返回 None）：
    1) 算式 X op Y = ?（数字或字母操作数）
    2) 关键词引导的明文答案：验证码/答案/请选择/选择/为： ABC
    3) 按钮反推：答案直接写在消息里，token 与按钮归一化后相等。
       字母/数字/字母数字混合按钮（6272、hsns、gYhB 等四选一至十二选一）
       均支持；数字/混合先剔除金额等元数据再匹配，防点错按钮
    文本先过 _deinvis 剔零宽反爬——钱包会把零宽字符插进「验证码」
    关键词或答案中间（验​证码：6‌272）拆断匹配，这里透明剔除后再匹配。"""
    text = _deinvis(decoded_text or getattr(msg, "text", None)
                   or getattr(msg, "raw_text", None) or "")
    buttons = _collect_quiz_buttons(msg)
    if not buttons:
        return None
    # 按钮必须是选项形态（数字/短字母/emoji），否则是 bot 菜单
    #（「查看余额」「最近投注」「查看流水」等），不是验证码红包 → 不识别、不领取
    if not _buttons_look_like_options(buttons):
        return None

    # 1) 算式 X op Y = ?
    m = _MATH_RE.search(text)
    if m:
        return (m.group(0), buttons)

    # 2) 关键词引导的明文答案（字母或数字）
    for pat in _ANSWER_PATTERNS:
        m2 = re.search(pat, text)
        if m2:
            return (m2.group(1), buttons)

    # 3) 按钮反推：答案直接写在消息里（无算式、无引导关键词），
    #    文本 token 与按钮标签归一化后完全相等即答案。
    #    - 纯字母按钮：直接匹配（字母 token 不会与金额混淆）
    #    - 数字/字母数字混合按钮（如 6272/hsns/gYhB 四选一）：先剔除
    #      金额/剩余/流水等元数据片段再匹配；纯数字 token 需 ≥3 位
    #      （避免 2 位散数误中）；≥3 个选项才启用（防广告误点）
    btn_kind = buttons_are_digit([l for l, _ in buttons])
    if btn_kind is False or len(buttons) >= 3:
        # 归一化按钮标签，构造 {norm: (原label, data)} 表
        btn_norm: dict[str, tuple[str, bytes]] = {}
        for label, data in buttons:
            n = normalize_operand(label).upper()
            if n and n not in btn_norm:
                btn_norm[n] = (label, data)
        hay = text if btn_kind is False else _strip_metadata(text)
        for tok in _answer_tokens(hay):
            n = normalize_operand(tok).upper()
            if not n or n not in btn_norm:
                continue
            if n.isdigit() and len(n) < 3:
                continue
            return (n, buttons)

    return None


def find_fulilai(msg) -> tuple[str, str] | None:
    """福利来红包：按钮 URL 含 fllqb + startapp=... → 返回 (startapp 完整参数, 红包标识)。
    URL 格式有两代：
    - 旧: ...startapp=botId=xxx_page=captcha_hash=<hex>     → id_key='hash'
    - 新: ...startapp=botId=xxx_page=captcha_dataId=<digits> → id_key='dataId'
    返回 (startapp_raw, packet_id) 供 claimer 用。

    未解锁防护（避免误领后跳转 bot 私聊解锁被风控）：
    1. URL 按钮文字含「解锁」（剔除「已解锁」后）或「锁定」→ 跳过
    2. URL 参数含 unlock/locked 标记 → 跳过
    3. 消息正文含「未解锁/请先解锁/前往解锁」等 → 跳过"""
    raw = _raw(msg)
    raw_wo_unlocked = raw.replace("已解锁", "")
    body_locked = any(kw in raw_wo_unlocked for kw in
                      ("未解锁", "请先解锁", "前往解锁", "需要解锁", "去解锁"))
    for row in _rows(msg):
        for btn in row.buttons:
            url = btn_url(btn)
            if not url or "fllqb" not in url or "startapp=" not in url:
                continue
            # 未解锁红包：按钮文字含「解锁」→ 跳过（等解锁编辑事件）
            label = clean(btn_text(btn))
            if "解锁" in label.replace("已解锁", "") or "锁定" in label:
                continue
            # 正文含未解锁提示 → 跳过
            if body_locked:
                continue
            # URL 里带 unlock/locked 标记的也跳过
            low = url.lower()
            if "unlock" in low or "locked" in low:
                continue
            # 提取 startapp= 后面的整串参数
            m_sa = re.search(r"startapp=([^&\s]+)", url)
            if not m_sa:
                continue
            startapp = m_sa.group(1)
            # 从 startapp 中提取红包标识（hash 或 dataId，取最后一个 key=value）
            for pattern in (r"hash=([a-f0-9]+)", r"dataId=(\d+)"):
                m_id = re.search(pattern, startapp)
                if m_id:
                    return (startapp, m_id.group(1))
    return None


@dataclass
class RedPacket:
    kind: str                          # 'direct'|'captcha'|'dm_captcha'|'webapp'|'fulilai'|'link_verify'|'locked'
    # ── 识别维度（所有 kind 通用，供通知/汇总展示）──
    wallet: str = "unknown"            # 'okpay'|'kkpay'|'wlqb'|'dlqb'|'fllqb'|'unknown'
    state: str = "claimable"           # 'claimable'|'locked'|'exhausted'
    conditions: list[str] = field(default_factory=list)  # ['premium','group:28圈',...]
    amount_text: str | None = None     # "200 CNY"
    remaining: str | None = None       # "20/20"
    total_count: str | None = None     # "20"（总份数，取自剩余分母）
    sender_name: str | None = None     # "雨"
    # ── 领取载荷（按 kind 取用）──
    direct_data: bytes | None = None   # kind=direct
    start_param: str | None = None     # kind=webapp / dm_captcha
    webview_url: str | None = None     # kind=webapp：红包消息自带的 WebView 按钮直连 URL
    webapp_bot: str | None = None      # kind=webapp / dm_captcha: bot username
    captcha_expr: str | None = None    # kind=captcha / dm_captcha: 算式原文
    captcha_buttons: list = field(default_factory=list)  # kind=captcha: [(label, data)]
    emoji_answer: str | None = None    # kind=captcha(tcqb): 备注里的答案 emoji，直接匹配按钮
    needs_emoji_decode: bool = False   # captcha 中含自定义 emoji，需要异步解码
    fulilai_hash: str | None = None    # kind=fulilai: 红包标识（hash 或 dataId）
    fulilai_startapp: str | None = None  # kind=fulilai: startapp 完整参数
    group_text: str | None = None    # kind=ppay: 群消息原文（提取口令用）
    passphrase: str | None = None    # kind=ppay: 已提取的口令


def _expr_line(text: str) -> str | None:
    """提取表达式行：最后一个含 = ? 的行。"""
    for line in reversed(text.split("\n")):
        if "= ?" in line or "= ？" in line:
            return line.strip()
    return None


def _has_custom_emoji_in_expr(msg) -> bool:
    """表达式行内是否含 Custom Emoji（而非装饰性）。"""
    from telethon.tl.types import MessageEntityCustomEmoji
    raw = getattr(msg, "raw_text", None) or ""
    expr_line = _expr_line(raw)
    if not expr_line:
        return False
    entities = getattr(msg, "entities", None) or []
    # 定位表达式行在 raw_text 中的位置
    line_start = raw.rfind(expr_line)
    if line_start < 0:
        return False
    line_end = line_start + len(expr_line)
    # UTF-16 偏移量计算
    utf16_pos = 0
    char_to_utf16: list[int] = []
    for ch in raw:
        char_to_utf16.append(utf16_pos)
        utf16_pos += 2 if ord(ch) > 0xFFFF else 1
    start_u16 = char_to_utf16[line_start] if line_start < len(char_to_utf16) else utf16_pos
    end_u16 = char_to_utf16[line_end] if line_end < len(char_to_utf16) else utf16_pos
    return any(
        isinstance(e, MessageEntityCustomEmoji) and start_u16 <= e.offset < end_u16
        for e in entities
    )


def classify(msg, direct_keywords: list[str] | None = None,
             decoded_text: str | None = None,
             wallet_whitelist: set[str] | None = None) -> RedPacket | None:
    """把消息分类为红包并附带完整识别上下文。
    返回 None 仅当：非红包 / 已领完 / 无可识别按钮。
    locked（未解锁）会返回 kind='locked' 的 RedPacket（只通知不领取）。

    统一门槛（所有钱包一视同仁，无放行白名单）：
    - 门控：正文命中红包关键词，或按钮文字含「直接关键词」。
      钱包 bot 的余额通知、系统消息等按钮不含关键词 → 完全忽略。
    - 点击：按钮文字含「直接关键词」才点；「领取红包🧧」点、「余额💰」不点。
      按钮文字特殊时看 🔍 未识别日志里的 buttons= 再补充关键词。
    领取分类优先级：direct > captcha > fulilai > webapp(vweb--) > dm_captcha(其余 URL)。"""
    text = decoded_text or getattr(msg, "text", None) or getattr(msg, "raw_text", None) or ""
    # UCG 幸运箱红包：强特征（ucgame?startapp=grab-redpacket_ + 领取红包卡片按钮）
    # 命中即返回，放在所有门控之前 —— 避免被「立即游戏」?start=888 的
    # dm_captcha、隐藏 noop callback 按钮的 direct 分类、或陷阱词/验证门控吃掉。
    ucg = find_ucg(msg)
    if ucg:
        if is_trap(text):
            return None
        if detect_state(msg) == "exhausted":
            return None
        meta = parse_metadata(msg)
        rp = RedPacket("ucg", start_param=ucg[1], webapp_bot=ucg[0])
        rp.wallet = "ucg"
        rp.state = "claimable"
        rp.conditions = parse_conditions(msg)
        rp.amount_text = meta["amount_text"]
        rp.remaining = meta["remaining"]
        rp.total_count = meta["total_count"]
        rp.sender_name = meta["sender_name"]
        return rp
    # 天子娱乐 TZ Mini App 红包：强特征（TZ0597HBbot/tzfl?startapp=）命中即返回，
    # 放在所有门控之前——蓝色文字超链消息没有 reply_markup，会被下面
    # 「无按钮」门控吃掉；参考 7C 的强特征前置。仅保留最高规格陷阱词防护
    # （测挂模板），避免误抢。bot/路径/startapp 三重特异，不与其它链路串线。
    tz = find_tz(msg)
    if tz:
        if is_trap(text):
            return None
        if detect_state(msg) == "exhausted":
            return None
        meta = parse_metadata(msg)
        rp = RedPacket("tz", webview_url=tz, webapp_bot=_TZ_BOT)
        rp.wallet = "tz"
        rp.state = "claimable"
        rp.conditions = parse_conditions(msg)
        rp.amount_text = meta["amount_text"]
        rp.remaining = meta["remaining"]
        rp.total_count = meta["total_count"]
        rp.sender_name = meta["sender_name"]
        return rp
    # 超链验证红包（文字超链 → bot 私聊数字验证码按钮题）：只有控制台配置了
    # bot 白名单才识别；作为**兜底**链路放在最后，保证 direct / captcha /
    # 7C / SnapEX / VBiPay / PPay 等已有链路优先，且仍受陷阱词门控约束。
    lv = find_link_verify(msg) if link_verify_enabled() else None
    # 7C 专用链路优先：强特征（KK7Chbbot + 16 位 token，或 claim:<token> + 红包词）
    # 命中即返回，避免通用陷阱词 / 验证门控 /「无按钮」门控把频道红包吃掉
    # （SnapEX 当初就是这样被判成「未解锁红包」只广播不领取）。
    k7 = find_kk7(msg)
    if k7:
        if detect_state(msg) == "exhausted":
            return None
        meta = parse_metadata(msg)
        rp = RedPacket("kk7", start_param=k7, webapp_bot="KK7Chbbot")
        rp.wallet = "kk7"
        rp.state = "claimable"
        rp.conditions = parse_conditions(msg)
        rp.amount_text = meta["amount_text"]
        rp.remaining = meta["remaining"]
        rp.total_count = meta["total_count"]
        rp.sender_name = meta["sender_name"]
        return rp
    sn = find_snapex(msg)
    # 纯文本链接没有 reply_markup：把 VBiPay / SnapEX 红包按钮的 link 复制出来
    # 发到群里时就是这种形态，同样要领取 —— 先用链接识别兜底，不能被「无按钮」门控吃掉
    # （超链验证红包的蓝色文字超链同样没有 reply_markup）
    if (not getattr(msg, "reply_markup", None)
            and not find_vbipay(msg) and not sn and not lv):
        return None

    # 最高规格：陷阱词（测挂/真人勿抢）直接跳过，凌驾所有规则，不领取/不通知/不广播
    if is_trap(text):
        return None

    # 验证类消息（进群验证/人机验证/作答等）不是红包：即使有算式+选项按钮也直接跳过，
    # 避免误点群验证导致账号被风控。红包关键词优先（验证码红包含「红包」不拦）。
    if _is_verification(text):
        return None

    # 统一门控（不做钱包放行：已知钱包的余额/系统消息等非红包一律不进流程）。
    # 验证码选项特征（≥3 个短字母数字按钮）也放行进识别——识别失败只会打
    # 🔍 日志、不会点击，无广告误点风险；纯验证码文案（正文无红包关键词）靠它进流程。
    if not (is_red_packet(text) or has_direct_keyword_button(msg, direct_keywords)
            or _has_quiz_button_set(msg) or find_vbipay(msg) or sn or lv):
        return None

    # 识别维度：钱包 / 状态 / 条件 / 元数据（与具体领取方式无关，全 kind 共用）
    wallet = detect_wallet(msg, wallet_whitelist)

    state = detect_state(msg)
    conditions = parse_conditions(msg)
    meta = parse_metadata(msg)

    def _wrap(rp: RedPacket) -> RedPacket:
        rp.wallet = wallet
        rp.state = state
        rp.conditions = conditions
        rp.amount_text = meta["amount_text"]
        rp.remaining = meta["remaining"]
        rp.total_count = meta["total_count"]
        rp.sender_name = meta["sender_name"]
        return rp

    # 已领完 → 无事可做
    if state == "exhausted":
        return None

    # 3.65) SnapEX「抢红包」URL 按钮：此前 wallet=unknown + 按钮不含「领取」→
    #    classify 返回 None，grabber 把「rp is None + 正文含红包 + 有按钮」一律
    #    当成「未解锁红包」只广播不领取。这里在 locked 判定之前拦截，
    #    走 dm_captcha 私聊回执链路（/start hb_xxx → bot 回「抢到了…$X」）。
    if sn:
        bot, start = sn
        rp = _wrap(RedPacket("dm_captcha", start_param=start, webapp_bot=bot))
        rp.wallet = "snapex"
        rp.state = "claimable"
        return rp

    # 未解锁 → 只通知不领取（等解锁后的编辑事件再领）
    if state == "locked":
        return _wrap(RedPacket("locked", state="locked"))

    # 1) KPay 红包：envelope_verify_（六固定槽位）/ envelope_receive_（先验证后领取），
    #    需 @kpay 私聊真人验证。必须在 direct 之前判定：receive 按钮文字就叫「领取红包」，
    #    否则会被关键词直点吞掉，把「请前往验证」误当领取成功。
    from .claimers.kpay import is_kpay_packet
    kpay_buttons = is_kpay_packet(msg)
    if kpay_buttons:
        return _wrap(RedPacket("kpay", captcha_buttons=kpay_buttons))

    # 2) 直接领取：callback 按钮文字含直接关键词 → 点击（关键词不命中一律不点）
    data = find_direct_claim(msg, direct_keywords)
    if data:
        return _wrap(RedPacket("direct", direct_data=data))

    # 2) 窗口验证码（群内算式或明文验证码 + callback 选项按钮）
    quiz = find_captcha_quiz(msg, decoded_text)
    if quiz:
        from core.charset import solve_expr
        expr, buttons = quiz
        if solve_expr(expr) is not None:
            return _wrap(RedPacket("captcha", captcha_expr=expr, captcha_buttons=buttons))
        # 解不出 → 检查表达式行是否含 Custom Emoji
        if not decoded_text and _has_custom_emoji_in_expr(msg):
            return _wrap(RedPacket("captcha", captcha_buttons=buttons, needs_emoji_decode=True))
        return _wrap(RedPacket("captcha", captcha_expr=expr, captcha_buttons=buttons))

    # 2.5) 汤臣钱包(tcqb) emoji 验证码：备注含答案 emoji，按钮是 emoji 选项
    if wallet == "tcqb":
        eq = find_tcqb_emoji_quiz(msg, text)
        if eq:
            answer_emoji, buttons = eq
            return _wrap(RedPacket("captcha", captcha_buttons=buttons, emoji_answer=answer_emoji))

    # 3) 福利来红包（fllqb URL，startapp + hash/dataId，与 ?start= 不同）
    fll = find_fulilai(msg)
    if fll:
        startapp, packet_id = fll
        return _wrap(RedPacket("fulilai", fulilai_hash=packet_id,
                               fulilai_startapp=startapp,
                               webapp_bot=detect_bot_username(msg)))

    # 3.5) VBiPay 红包：t.me/VbiPayBot?start=rpl_ 跳转链接（按钮/文本链接均可），
    #    跳转私聊后 WebView 网页点「领取」，无验证码。放在通用 URL 按钮之前拦截。
    vb = find_vbipay(msg)
    if vb:
        bot, start = vb
        rp = _wrap(RedPacket("vbipay", start_param=start, webapp_bot=bot))
        rp.wallet = "vbipay"  # 纯文本链接时 detect_wallet 识别不到，这里固定钱包标识
        return rp

    # 3.6) PPay 红包：t.me/ppay?start=xxx → 私聊口令 / miniapp 人机验证。
    #    必须在通用 WebView / URL 分支之前拦截，否则会落到 webapp/dm_captcha 走错流程。
    if wallet == "ppay":
        start_info = extract_start(msg, direct_keywords)
        if not start_info:
            # startapp= 形态（部分钱包不用 start 而用 startapp）
            for row in _rows(msg):
                for btn in row.buttons:
                    url = btn_url(btn)
                    if not url:
                        continue
                    parsed = urlparse(url)
                    if "t.me" not in parsed.netloc and "t.me" not in parsed.path:
                        continue
                    q = parse_qs(parsed.query)
                    param = (q.get("start") or q.get("startapp") or [None])[0]
                    bot = parsed.path.strip("/").split("/")[-1] if parsed.path.strip("/") else ""
                    if param and bot:
                        start_info = (bot, param)
                        break
                if start_info:
                    break
        if start_info:
            bot, start = start_info
            from .claimers.ppay import extract_passphrase
            return _wrap(RedPacket("ppay", start_param=start, webapp_bot=bot,
                                   group_text=text,
                                   passphrase=extract_passphrase(text)))

    # 4) WebView（小程序）按钮直连：文字含直接关键词 + 已知钱包才触发，
    #    不经过 /start 省一步往返；广告小程序（未知钱包）一律不开
    if wallet != "unknown":
        wv_url = find_webview_button(msg, direct_keywords)
        if wv_url:
            bot = detect_bot_username(msg)
            if bot:
                return _wrap(RedPacket("webapp", webview_url=wv_url, webapp_bot=bot))

    # 5) URL 按钮（t.me/bot?start=xxx）：按钮含关键词 + 已知钱包 bot 才发起领取。
    #    反 spam 关键：广告消息正文常带「红包」+ start 链接诱饵，若无钱包校验会
    #    用账号批量给陌生 bot 发 /start → 账号被 Telegram 风控（链接打不开）。
    #    start_param 以 vweb-- 开头即网页验证（okpay/kkpay/dlqb 共用 vweb 协议），
    #    其余按私信验证。新钱包红包先看 🔍 日志，把 bot 加入 WALLET_BOTS 后生效。
    if wallet != "unknown":
        start_info = extract_start(msg, direct_keywords)
        if start_info:
            bot, start = start_info
            expr_m = _MATH_RE.search(text)
            if start.startswith("vweb--") or bot.lower() in WEBAPP_BOTS:
                return _wrap(RedPacket("webapp", start_param=start, webapp_bot=bot))
            return _wrap(RedPacket("dm_captcha", start_param=start, webapp_bot=bot,
                                   captcha_expr=expr_m.group(0) if expr_m else None))

    # 6) 超链验证红包（兜底）：正文蓝色文字超链 t.me/<bot>?start=xxx，
    #    点进去 bot 私聊出「请选择正确的验证码 7216」+ 数字按钮。
    #    只在前面所有已知链路都没命中时走这里；控制台 bot 白名单在
    #    core/link_verify_policy.py 与领取器里做硬校验。
    if lv:
        rp = _wrap(RedPacket("link_verify", start_param=lv[1], webapp_bot=lv[0]))
        rp.wallet = "link_verify"
        rp.state = "claimable"
        return rp
    return None