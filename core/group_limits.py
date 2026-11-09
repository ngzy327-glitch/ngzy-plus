"""Server-local, owner-scoped group amount floors; applied before global filters."""
import json
from pathlib import Path
from core.filters import parse_amount

CONFIG_PATH = '/opt/ngzy-plus-config/group-amount-limits.json'


def check_group_limit(chat_id, rp, run):
    path = Path(CONFIG_PATH)
    if not path.exists():
        return None
    try:
        rules = json.loads(path.read_text())['rules']
        for rule in rules:
            if (str(rule['chat_id']) != str(chat_id) or
                    rule.get('owner_id') != getattr(run, 'settings_owner_id', None)):
                continue
            limit = float(rule['min_total'])
            if not 0 < limit < float('inf'):
                raise ValueError('Invalid group floor')
            value, currency = parse_amount(getattr(rp, 'amount_text', None))
            if value is None:
                return '群金额策略：无法识别红包总金额，跳过'
            if value < limit:
                return f'群金额策略：总金额 {value:g}{currency or ""} 低于 {limit:g}'
        return None
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        # A broken policy must not silently permit low-value claims.
        return '群金额策略配置异常，暂停领取'
