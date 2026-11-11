import json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from core.filters import check_filters
from core.group_limits import check_group_limit
from core.detector import detect_wallet

class XcqbAmountTests(unittest.TestCase):
    def run_config(self,**overrides):
        return NS(**({'settings_owner_id':None,'filter_min_amounts':{'USDT':1000,'*':2000},
                    'think_filter_enabled':False}|overrides))
    def packet(self,wallet='xcqb',**kw):
        return NS(**({'wallet':wallet,'amount_text':'0.01 USDT','total_count':'10','conditions':[]}|kw))
    def test_only_xcqb_and_existing_vb_ignore_global_minimum(self):
        run=self.run_config()
        self.assertIsNone(check_filters(self.packet(),'红包',run))
        self.assertIsNone(check_filters(self.packet(amount_text='0.01 CNY'),'红包',run))
        for wallet in ['kkpay','okpay','unknown']:
            self.assertIsNotNone(check_filters(self.packet(wallet),'红包',run))
        self.assertIsNone(check_filters(self.packet('vbipay'),'红包',run))
        self.assertIsNotNone(check_filters(self.packet(),'红包',self.run_config(settings_owner_id=2)))
    def test_xcqb_still_respects_non_amount_filters(self):
        cases=[{'filter_keywords':['禁止']},{'filter_block_tokens':{'usdt'}},
          {'filter_block_wallets':{'xcqb'}},{'filter_currency_mode':'black','filter_currencies':{'USDT'}},
          {'filter_skip_conditions':{'premium'}}]
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNotNone(check_filters(self.packet(conditions=['premium']),'禁止 USDT',self.run_config(**case)))
    def test_think_floor_exempt_but_keywords_preserved(self):
        run=self.run_config(think_filter_enabled=True,think_wallet_whitelist={'xcqb'},think_min_per_packet={'xcqb':10000})
        self.assertIsNone(check_filters(self.packet(),'红包',run))
        run.filter_keywords=['禁止']
        self.assertIsNotNone(check_filters(self.packet(),'禁止',run))
    def test_group_floor_bypassed_but_wallet_policy_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'rules.json';data={'rules':[{'chat_id':-123,'owner_id':None,'min_total':1601}]};p.write_text(json.dumps(data))
            with patch('core.group_limits.CONFIG_PATH',str(p)):
                self.assertIsNone(check_group_limit(-123,self.packet(),self.run_config()))
                self.assertIsNone(check_group_limit(-123,self.packet(amount_text=None),self.run_config()))
                self.assertIsNotNone(check_group_limit(-123,self.packet('kkpay'),self.run_config()))
                data['owner_policies']=[{'chat_id':-123,'owner_id':None,'allowed_wallets':['kkpay','okpay'],'allowed_currencies':['USDT']}]
                p.write_text(json.dumps(data))
                self.assertIsNotNone(check_group_limit(-123,self.packet(),self.run_config()))
    def test_xcqb_recognition_by_username_and_exact_url(self):
        for msg in [NS(via_bot=NS(username='xcqb')),NS(sender=NS(username='XCQB')),NS(via_bot=NS(usernames=[NS(username='xcqb',active=True)])),
                    NS(reply_markup=NS(rows=[NS(buttons=[NS(url='https://t.me/xcqb?start=foo')])]))]:
            self.assertEqual(detect_wallet(msg),'xcqb')
        for msg in [NS(via_bot=NS(first_name='携诚钱包')),NS(via_bot=NS(usernames=[NS(username='xcqb',active=False)])),NS(reply_markup=NS(rows=[NS(buttons=[NS(url='https://t.me.evil.test/xcqb')])]))]:
            self.assertEqual(detect_wallet(msg),'unknown')
            self.assertEqual(detect_wallet(msg,{'xcqb'}),'unknown')
