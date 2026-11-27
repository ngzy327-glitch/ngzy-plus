"""按「来源 bot」设置红包总金额下限（server-local 配置，全局生效）。

配置文件 /opt/ngzy-plus-config/bot-amount-limits.json，格式：
{"rules": [{"bot_id": 8964592069, "username": "wuer", "min_total": 3000}]}

命中规则后：总金额 < min_total → 跳过；总金额解析不出 → 跳过（避免绕过门槛）；
未命中任何规则 → 放行，不影响其他 bot、其他群、其他钱包。
识别来源用三条线索（任一命中即可）：via_bot_id / 发送者 user_id /
via_bot 或 sender 的 username，以及消息正文里的 @username。
"""
import json
from pathlib import Path

from core.filters import parse_amount

CONFIG_PATH = "/opt/ngzy-plus-config/bot-amount-limits.json"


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


def _matches(rule: dict, ids: set[int], names: set[str], text_l: str) -> bool:
    try:
        bid = int(rule.get("bot_id") or 0)
    except (TypeError, ValueError):
        bid = 0
    if bid and bid in ids:
        return True
    uname = str(rule.get("username") or "").lstrip("@").lower()
    if not uname:
        return False
    return uname in names or ("@" + uname) in text_l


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

    ids = _source_ids(msg)
    names = _source_names(msg, rp)
    text_l = (text or "").lower()
    hit = next((r for r in rules if isinstance(r, dict)
                and _matches(r, ids, names, text_l)), None)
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
        return f"来源 bot 金额策略：无法识别总金额，跳过（下限 {limit:g}）"
    if value < limit:
        return (f"来源 bot 金额策略：总金额 {value:g}{currency or ''} "
                f"低于 {limit:g}")
    return None
