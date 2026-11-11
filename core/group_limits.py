"""Server-local, owner-scoped group amount floors; applied before global filters."""
import json
from pathlib import Path
from core.filters import parse_amount

CONFIG_PATH = '/opt/ngzy-plus-config/group-amount-limits.json'


def check_group_limit(chat_id, rp, run):
    # VBiPay-only exemption; never broadens any other wallet's group policy.
    if (getattr(rp, 'wallet', None) == 'vbipay' and
            getattr(run, 'settings_owner_id', None) is None):
        return None
    path = Path(CONFIG_PATH)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        owner = getattr(run, 'settings_owner_id', None)
        for policy in data.get('owner_policies', []):
            if (policy.get('owner_id') != owner or
                    ('chat_id' in policy and str(policy['chat_id']) != str(chat_id))):
                continue
            if getattr(rp, 'wallet', None) not in policy['allowed_wallets']:
                return '领取白名单：仅允许指定钱包，来源不匹配或未知'
            _, currency = parse_amount(getattr(rp, 'amount_text', None))
            if currency not in policy['allowed_currencies']:
                return '领取白名单：币种不匹配或无法识别'
        rules = data['rules']
        for rule in rules:
            if (str(rule['chat_id']) != str(chat_id) or
                    rule.get('owner_id') != getattr(run, 'settings_owner_id', None)):
                continue
            if (getattr(rp, 'wallet', None) == 'ppay' or
                    (getattr(rp, 'wallet', None) == 'xcqb' and owner is None)):
                continue  # Amount exemption only; owner wallet/currency policy above still applies.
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
