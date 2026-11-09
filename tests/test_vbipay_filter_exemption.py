import unittest
from types import SimpleNamespace
from core.filters import check_filters
from core.group_limits import check_group_limit

class ExemptionTests(unittest.TestCase):
    def test_vbipay_only_exempt_from_all_claim_filters(self):
        run=SimpleNamespace(settings_owner_id=None,filter_block_wallets={'vbipay','kkpay'},
            filter_keywords=['禁止'],filter_block_tokens={'kkcoin'},filter_currency_mode='white',
            filter_currencies={'USDT'},filter_min_amounts={'*':1000},vbipay_min_amount=1000,
            filter_skip_conditions={'premium'})
        rp=SimpleNamespace(wallet='vbipay',amount_text='0.01 KKCOIN',conditions=['premium'])
        self.assertIsNone(check_filters(rp,'禁止 kkcoin',run))
        self.assertIsNone(check_group_limit(-1004396758074,rp,run))
        rp.wallet='kkpay'
        self.assertIsNotNone(check_filters(rp,'禁止 kkcoin',run))
        rp.wallet='vbipay';run.settings_owner_id=3
        self.assertIsNotNone(check_filters(rp,'禁止 kkcoin',run))
