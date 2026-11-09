import json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from core.group_limits import check_group_limit

class GroupLimitTests(unittest.TestCase):
    def test_group_currency_owner_and_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'rules.json';p.write_text(json.dumps({'rules':[{'chat_id':-123,'owner_id':None,'min_total':1601}]}))
            with patch('core.group_limits.CONFIG_PATH',str(p)):
                run=SimpleNamespace(settings_owner_id=None)
                for text in ['1600 USDT','1600.99 KKCOIN','1,600 CNY','0.5 XYZ']:
                    self.assertIsNotNone(check_group_limit(-123,SimpleNamespace(amount_text=text),run))
                for text in ['1601 USDT','1601 KKCOIN','2000 XYZ']:
                    self.assertIsNone(check_group_limit(-123,SimpleNamespace(amount_text=text),run))
                self.assertIsNone(check_group_limit(-124,SimpleNamespace(amount_text='1 USDT'),run))
                self.assertIsNone(check_group_limit(-123,SimpleNamespace(amount_text='1 USDT'),SimpleNamespace(settings_owner_id=2)))
                self.assertIsNotNone(check_group_limit(-123,SimpleNamespace(amount_text=None),run))


    def test_strict_wallet_and_currency_before_group_floor(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'rules.json'
            p.write_text(json.dumps({'rules':[], 'owner_policies':[{
                'owner_id':None,'allowed_wallets':['kkpay','okpay'],'allowed_currencies':['USDT']}]}))
            with patch('core.group_limits.CONFIG_PATH',str(p)):
                run=SimpleNamespace(settings_owner_id=None)
                for wallet in ['kkpay','okpay']:
                    self.assertIsNone(check_group_limit(-123,SimpleNamespace(wallet=wallet,amount_text='2000 USDT'),run))
                    for currency in ['KKCOIN','JIBA','CNY',None]:
                        self.assertIsNotNone(check_group_limit(-123,SimpleNamespace(wallet=wallet,amount_text='2000 '+(currency or '')),run))
                for wallet in ['vbipay','kpay','unknown']:
                    self.assertIsNotNone(check_group_limit(-123,SimpleNamespace(wallet=wallet,amount_text='2000 USDT'),run))
                self.assertIsNone(check_group_limit(-123,SimpleNamespace(wallet='kpay',amount_text='1 KKCOIN'),SimpleNamespace(settings_owner_id=3)))


    def test_wallet_restriction_scoped_to_one_group(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'rules.json'
            p.write_text(json.dumps({'rules':[{'chat_id':-123,'owner_id':None,'min_total':1601}],
                'owner_policies':[{'chat_id':-123,'owner_id':None,
                'allowed_wallets':['kkpay','okpay'],'allowed_currencies':['USDT']}]}))
            with patch('core.group_limits.CONFIG_PATH',str(p)):
                run=SimpleNamespace(settings_owner_id=None)
                for wallet,currency in [('vbipay','USDT'),('kkpay','KKCOIN'),('unknown','USDT')]:
                    rp=SimpleNamespace(wallet=wallet,amount_text='2000 '+currency)
                    self.assertIsNotNone(check_group_limit(-123,rp,run))
                    self.assertIsNone(check_group_limit(-124,rp,run))
                self.assertIsNone(check_group_limit(-123,SimpleNamespace(wallet='okpay',amount_text='1601 USDT'),run))
                self.assertIsNotNone(check_group_limit(-123,SimpleNamespace(wallet='kkpay',amount_text='1600 USDT'),run))
