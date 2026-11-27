"""按「来源 bot」设置红包总金额下限（server-local 配置，全局生效）。

配置文件 /opt/ngzy-plus-config/bot-amount-limits.json，格式：
{"rules": [{"bot_id": 8964592069, "username": "wuer",
            "chat_ids": [-1003943399267], "min_total": 3000,
            "on_unknown": "skip"}]}

命中规则后：总金额 < min_total → 跳过；总金额 ≥ min_total → 放行；
完全拿不到金额 → 由 on_unknown（allow/skip）决定；未命中任何规则 → 放行。

来源识别（任一命中即可）：via_bot_id / 发送者 user_id / via_bot 或
sender 的 username / 正文里的 @username / 规则显式配置的 chat_ids。
chat_ids 是必要兜底：群里首发红包常由 bot 以匿名/频道身份发出，
sender、via_bot、from_id 全为空，只能靠群 ID 定位来源。

金额来源（按优先级）：
  1. rp.amount_text（detector 解析出的「总金额」）
  2. 当前消息原文「总金额：X」/「单个红包金额：X」兜底解析
  3. 本群最近一次总金额记忆（按 msg_id 精确关联编辑消息，按 chat_id 兜底）

第 3 步是关键：红包雨 bot 把金额写在**首发消息**里，随后把消息编辑成
「点击抢红包 / 窗口验证码」形态再触发领取，编辑后的消息不含金额行，
首发消息本身又常因 rp=None 在过滤链之前就 return。因此 grabber 在拿到
任何消息正文时都会调用 remember_amount() 记住金额，后续消息（即使正文
无金额）沿用。记忆按 chat_id 落盘持久化，服务重启后首波红包仍能判定。
"""
import json
import os
import re
import time
from pathlib import Path

from core.filters import parse_amount

# 「总金额：8,888.00」/「单个红包金额：0.10」：rp.amount_text 为空时从原文兜底
# 提取（先去零宽反爬字符）。@wuer 红包雨两种写法都出现过，必须都认。
# 只认这几种明确前缀，不用泛化「金额」，避免误取「充值金额」「最低金额」等。
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_TOTAL_TEXT_RE = re.compile(
    r"(?:总金额|单个红包金额|单个金额|红包金额)[:：]?\s*([\d,]+(?:\.\d+)?)")

CONFIG_PATH = "/opt/ngzy-plus-config/bot-amount-limits.json"
MEMORY_PATH = "/opt/ngzy-plus-config/.bot-amount-memory.json"

# 金额记忆：按 (chat_id, msg_id) 精确关联编辑消息，按 chat_id 兜底同群最近一波
_AMOUNT_MEM_TTL = 1800.0
_by_msg: dict[tuple[int, int], tuple[float, float]] = {}
_by_chat: dict[int, tuple[float, float]] = {}
_last_save = 0.0
_loaded = False


def _load_memory() -> None:
    """进程启动时恢复上次落盘的群金额记忆（过滤已过期的）。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        data = json.loads(Path(MEMORY_PATH).read_text())
        now = time.time()
        for k, v in (data.get("by_chat") or {}).items():
            try:
                val, ts = float(v[0]), float(v[1])
            except (TypeError, ValueError, IndexError):
                continue
            if now - ts <= _AMOUNT_MEM_TTL:
                _by_chat[int(k)] = (val, ts)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def _save_memory(force: bool = False) -> None:
    """原子落盘，按 2 秒节流（该群消息量极大，不能每条都写）。"""
    global _last_save
    now = time.time()
    if not force and now - _last_save < 2.0:
        return
    _last_save = now
    try:
        payload = {"by_chat": {str(k): list(v) for k, v in _by_chat.items()}}
        tmp = MEMORY_PATH + ".tmp"
        Path(tmp).write_text(json.dumps(payload))
        os.replace(tmp, MEMORY_PATH)
    except OSError:
        pass


def _source_ids(msg) -> set[int]:
    ids: set[int] = set()
    for raw in (getattr(msg, "via_bot_id", None),
                getattr(getattr(msg, "from_id", None), "user_id", None)):
        if not raw:
            continue
        try:
            ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    return ids


def _source_names(msg, rp) -> set[str]:
    names: set[str] = set()
    for entity in (getattr(msg, "via_bot", None), getattr(msg, "sender", None)):
        u = (getattr(entity, "username", None) or "").lstrip("@").lower()
        if u:
            names.add(u)
    w = (getattr(rp, "wallet", None) or "").lower()
    if w and w != "unknown":
        names.add(w)
    return names


def _matches(rule: dict, ids: set[int], names: set[str], text_l: str,
             chat_id=None) -> bool:
    try:
        bid = int(rule.get("bot_id") or 0)
    except (TypeError, ValueError):
        bid = 0
    if bid and bid in ids:
        return True
    uname = str(rule.get("username") or "").lstrip("@").lower()
    if uname and (uname in names or ("@" + uname) in text_l):
        return True
    # 群 ID 兜底：频道/匿名消息常常 sender、via_bot、from_id 全为空
    cids = rule.get("chat_ids") or []
    if chat_id is not None and any(str(c) == str(chat_id) for c in cids):
        return True
    return False


def _amount_from_text(text: str):
    """原文兜底：去零宽字符后提取红包金额，返回 (数值, 币种) 或 (None, None)。"""
    m = _TOTAL_TEXT_RE.search(_ZERO_WIDTH_RE.sub("", text or ""))
    if not m:
        return None, None
    return parse_amount(m.group(1))


def _gc(now: float, force: bool = False) -> None:
    """清理过期记忆，避免长跑进程无限增长；消息量大，按阈值节流。"""
    if not force and len(_by_msg) < 512:
        return
    for store in (_by_msg, _by_chat):
        for k in [k for k, (_, ts) in store.items()
                  if now - ts > _AMOUNT_MEM_TTL]:
            store.pop(k, None)


def remember_amount(chat_id, msg_id, text: str) -> None:
    """红包首发消息含金额就记住，供后续编辑/回执消息沿用。

    由 grabber 在 classify 之前调用：首发红包消息即使被判「未识别红包」
    提前 return，金额也已经入缓存，不会丢。
    只在文本同时带红包特征时才记，避免群聊里随口一句「总金额：100」污染缓存。
    """
    if not text or not any(k in text for k in ("红包", "剩余", "点击抢", "领取")):
        return
    value, _ = _amount_from_text(text)
    if value is None:
        return
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return
    now = time.time()
    _load_memory()
    _by_chat[cid] = (value, now)
    try:
        _by_msg[(cid, int(msg_id))] = (value, now)
    except (TypeError, ValueError):
        pass
    _gc(now)
    _save_memory()


def reset_memory() -> None:
    """测试用：清空金额记忆并重置落盘状态。"""
    global _loaded, _last_save
    _by_msg.clear()
    _by_chat.clear()
    _loaded = False
    _last_save = 0.0


def _mem_amount(chat_id, msg_id):
    _load_memory()
    now = time.time()
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return None
    hit = None
    if msg_id is not None:
        try:
            hit = _by_msg.get((cid, int(msg_id)))
        except (TypeError, ValueError):
            hit = None
    if hit and now - hit[1] <= _AMOUNT_MEM_TTL:
        return hit[0]
    hit = _by_chat.get(cid)
    if hit and now - hit[1] <= _AMOUNT_MEM_TTL:
        return hit[0]
    return None


def check_bot_limit(msg, rp, run, text: str = ""):
    """返回跳过原因（中文），None=放行。run 保留参数位以便日后按 owner 细化。"""
    path = Path(CONFIG_PATH)
    if not path.exists():
        return None
    try:
        rules = json.loads(path.read_text()).get("rules", [])
    except (OSError, ValueError, TypeError, AttributeError):
        return "来源 bot 金额策略配置异常，暂停领取"
    if not rules:
        return None

    chat_id = getattr(msg, "chat_id", None)
    ids = _source_ids(msg)
    names = _source_names(msg, rp)
    text_l = (text or "").lower()
    hit = next((r for r in rules if isinstance(r, dict)
                and _matches(r, ids, names, text_l, chat_id)), None)
    if hit is None:
        return None

    try:
        limit = float(hit.get("min_total") or 0)
    except (TypeError, ValueError):
        return "来源 bot 金额策略配置异常，暂停领取"
    if not 0 < limit < float("inf"):
        return None  # 0 / 非法值 = 不设限

    value, currency = parse_amount(getattr(rp, "amount_text", None))
    if value is None:
        value, currency = _amount_from_text(text)
    if value is None:
        # 编辑/回执消息常无金额行 → 沿用本群首发消息记住的总金额
        value = _mem_amount(chat_id, getattr(msg, "id", None))
        currency = None
    if value is None:
        # 完全拿不到金额：默认保守跳过（宁可不抢也不放过小包），
        # 可配 on_unknown=allow 放行。正常流程下首发消息已把金额写入缓存，
        # 不会走到这里。
        if str(hit.get("on_unknown", "skip")).lower() == "allow":
            return None
        return f"来源 bot 金额策略：无法识别总金额，跳过（下限 {limit:g}）"
    if value < limit:
        return (f"来源 bot 金额策略：总金额 {value:g}{currency or ''} "
                f"低于 {limit:g}")
    return None
