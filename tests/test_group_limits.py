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
