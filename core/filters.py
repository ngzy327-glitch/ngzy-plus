"""领取策略过滤：关键词 / 币种 / 金额 / 条件 四道闸。

与账号身份无关，检测侧全局判定一次（grabber 早期去重之后），
命中即整体跳过：不分发领取、不进广播频道、不消耗重试次数。

设计原则：**识别不出的信息不拦**（金额/币种解析失败时放行，宁可多抢不误杀）。
配置来源：Web 系统配置（DB），经 RunConfig 下发，保存后热更新。
"""
import logging
import re

from core.detector import CONDITION_LABELS, clean

log = logging.getLogger("core.filters")

# 金额文本 → (数值, 币种)。币种只认 ASCII 字母（与 detector._TOTAL_RE 口径一致）
_AMOUNT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*([A-Za-z]+)?")

# 任意币种兜底规则的 key（金额下限表里用）
ANY_CURRENCY = "*"

# 币种别名归一：红包文案常写 8.88U / 8.88RMB，配置表里是 USDT / CNY
_CURRENCY_ALIASES = {
    "U": "USDT",
    "TETHER": "USDT",
    "USDTTRC20": "USDT",
    "RMB": "CNY",
    "YUAN": "CNY",
}


def parse_amount(amount_text: str | None) -> tuple[float | None, str | None]:
    """'1,000.5 KKCOIN' → (1000.5, 'KKCOIN')；'200' → (200.0, None)；解析失败 → (None, None)。"""
    if not amount_text:
        return None, None
    m = _AMOUNT_RE.search(amount_text)
    if not m:
        return None, None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None, None
    currency = (m.group(2) or "").upper() or None
    if currency:
        currency = _CURRENCY_ALIASES.get(currency, currency)
    return value, currency


def per_packet_amount(value: float | None, count_text: str | None) -> float | None:
    """总金额 ÷ 份数得到单个红包金额；任一解析不出 → None。"""
    if value is None:
        return None
    try:
        count = int(str(count_text).strip())
    except (TypeError, ValueError):
        return None
    if count <= 0:
        return None
    return value / count


def check_filters(rp, text: str, run) -> str | None:
    """按 RunConfig 中的领取策略检查红包。返回跳过原因（中文），None=放行。

    rp:   detector.RedPacket（用 amount_text / conditions / wallet）
    text: 消息文本（关键词/币种关键词匹配用）
    run:  RunConfig（filter_* 字段）
    """
    # Administrator VBiPay bypasses claim filters only.
    if (getattr(rp, 'wallet', None) == 'vbipay' and
            getattr(run, 'settings_owner_id', None) is None):
        return None

    # ── 思考红包独立策略：命中白名单钱包 → 完全绕过下方所有主策略，
    #    只按「单个红包金额」下限判断（总金额 ÷ 份数），低于门槛才跳过。
    #    解析不出金额/份数 → 放行（沿用"识别不出不拦"原则）。
    think_on = bool(getattr(run, "think_filter_enabled", False))
    think_wallets: set = getattr(run, "think_wallet_whitelist", None) or set()
    wallet = getattr(rp, "wallet", None)
    # 金额豁免：
    #   ppay —— 完全不设限（该钱包有 0.01 兜底包，文案也常不带总金额），
    #           不受 owner 影响，子账户同样豁免；关键词/币种/条件/黑名单照常生效。
    #   xcqb —— 仅主账户豁免金额（沿用原策略）。
    ppay_amount_exempt = wallet == "ppay"
    xcqb_amount_exempt = wallet == "xcqb" and getattr(run, "settings_owner_id", None) is None
    amount_exempt = ppay_amount_exempt or xcqb_amount_exempt
    # KPay 红包按 kind 直接归入思考红包（群内红包由用户转发，via_bot 常识别不出钱包名）
    think_key = None
    if wallet and wallet in think_wallets:
        think_key = wallet
    elif getattr(rp, "kind", "") == "kpay" and "kpay" in think_wallets:
        think_key = "kpay"
    if think_on and think_key and not amount_exempt:
        value, _ = parse_amount(getattr(rp, "amount_text", None))
        per = per_packet_amount(value, getattr(rp, "total_count", None))
        limits: dict = getattr(run, "think_min_per_packet", None) or {}
        limit = limits.get(think_key)
        if per is not None and limit is not None and per < float(limit):
            return f"思考红包：单包 {per:g} 低于 {float(limit):g}"
        return None

    # 0) 钱包黑名单：按已识别的钱包直接拦（最稳，不依赖文案/金额解析）
    block_wallets: set = getattr(run, "filter_block_wallets", None) or set()
    if wallet and wallet in block_wallets:
        from core.detector import WALLET_LABELS
        return f"钱包 {WALLET_LABELS.get(wallet, wallet)} 在黑名单"

    # 1) 关键词黑名单：原文 + 去反爬清洗后双重子串匹配
    keywords: list[str] = getattr(run, "filter_keywords", None) or []
    if keywords:
        raw = text or ""
        cleaned = clean(raw)
        for kw in keywords:
            k = (kw or "").strip()
            if not k:
                continue
            ck = clean(k)
            if k in raw or (ck and ck in cleaned):
                return f"命中关键词「{k}」"

    # 1.5) 币种/代币关键词黑名单：扫描整条消息文本（独立于金额解析，
    #      避免备注里的金额干扰币种识别）。大小写不敏感，去反爬清洗后子串匹配。
    block_tokens: set = getattr(run, "filter_block_tokens", None) or set()
    if block_tokens:
        raw = (text or "").lower()
        cleaned = clean(text or "").lower()
        for tok in block_tokens:
            t = (tok or "").strip().lower()
            if not t:
                continue
            ct = clean(t)
            if t in raw or (ct and ct in cleaned):
                return f"命中币种关键词「{t}」"

    value, currency = parse_amount(getattr(rp, "amount_text", None))

    # 2) 币种白/黑名单（未识别出币种 → 不拦）
    mode: str = getattr(run, "filter_currency_mode", "off") or "off"
    cur_set: set = getattr(run, "filter_currencies", None) or set()
    if currency and mode != "off" and cur_set:
        if mode == "white" and currency not in cur_set:
            return f"币种 {currency} 不在白名单"
        if mode == "black" and currency in cur_set:
            return f"币种 {currency} 在黑名单"

    # 3) 金额下限：按币种查规则，没有则用 '*' 兜底（未识别出金额 → 不拦）
    #    只按红包「总金额」判定，不做单包平均；币种未识别时低于所有门槛才跳过。
    #    VBiPay 独立门槛（vbipay_min_amount，0=不限）：其监控文案金额格式是
    #    「发了个 30.00 USDT 的拼手气红包」，不带「总金额」标签，通用解析
    #    拿不到值，须从消息文本单独提取；解析不出金额 → 不拦。
    mins: dict = getattr(run, "filter_min_amounts", None) or {}
    if wallet == "vbipay":
        try:
            vmin = float(getattr(run, "vbipay_min_amount", 0) or 0)
        except (TypeError, ValueError):
            vmin = 0.0
        if vmin > 0:
            v = value
            if v is None:
                m = re.search(r"发了个\s*([\d,]+(?:\.\d+)?)\s*([A-Za-z]+)",
                              text or "")
                if m:
                    try:
                        v = float(m.group(1).replace(",", ""))
                    except ValueError:
                        v = None
            if v is not None and v < vmin:
                return f"VBiPay 总金额 {v:g} 低于下限 {vmin:g}"
    elif not amount_exempt and value is not None and mins:
        limit = mins.get(currency) if currency else None
        if limit is None:
            limit = mins.get(ANY_CURRENCY)
        if limit is None:
            nums = [float(v) for v in mins.values() if isinstance(v, (int, float))]
            limit = min(nums) if nums else None
        if limit is not None and value < float(limit):
            unit = currency or ""
            return f"总金额 {value:g}{unit} 低于下限 {float(limit):g}"

    # 4) 条件红包：含勾选类型的领取条件即跳过（premium/group/user/turnover/winloss）
    skip_conds: set = getattr(run, "filter_skip_conditions", None) or set()
    if skip_conds:
        for cond in (getattr(rp, "conditions", None) or []):
            base = cond.split(":", 1)[0]
            if base in skip_conds:
                return f"含「{CONDITION_LABELS.get(base, base)}」条件"
    return None
