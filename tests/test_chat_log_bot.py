import asyncio,time,unittest
from unittest.mock import AsyncMock,Mock,patch
from types import SimpleNamespace as NS
from backend.chat_log_bot import QueryBot,Query,clip,admin_ids
from backend.chat_logs import ChatLogService,ChatLogError,parse_target


def msg(uid=100,text='/logs',chat_type='private',chat_id=None):
    return {'message':{'from':{'id':uid},'chat':{'type':chat_type,'id':uid if chat_id is None else chat_id},'text':text}}
def callback(key,uid=100):
    return {'callback_query':{'id':'cb','from':{'id':uid},'data':key,
        'message':{'chat':{'type':'private','id':uid}}}}

def service():
    return NS(accounts=AsyncMock(return_value=[{'id':1,'name':'主账号','connected':True}]),
        dialogs=AsyncMock(return_value=[{'target':'42','name':'客服Bot','bot':True}]),
        messages=AsyncMock(return_value={'title':'客服Bot','target':'42','messages':[
            {'id':30,'time':'11-10 10:00:00','out':False,'text':'消息30'},
            {'id':29,'time':'11-10 09:59:00','out':True,'text':'消息29'}], 'next_offset':29}))

class Helpers(unittest.TestCase):
    def test_unicode_limit_and_target_validation(self):
        self.assertLessEqual(len(clip('😀'*4000).encode('utf-16-le'))//2,3500)
        self.assertEqual(parse_target('@SomeBot'),'SomeBot')
        self.assertEqual(parse_target('42'),42)
        for invalid in ['-100123','https://t.me/bot','+123456','a b','0']:
            with self.assertRaises(ChatLogError):parse_target(invalid)
        self.assertEqual(admin_ids('100, 200\n-1 abc'),{100,200})

class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service=service();self.send=AsyncMock();self.bot=QueryBot(self.service,self.send,{100,200})
    async def test_unauthorized_and_group_cannot_read_or_reply(self):
        for update in [msg(999),msg(chat_type='group',chat_id=-123),callback('cl:s:1',999)]:
            await self.bot.handle(update)
        self.service.accounts.assert_not_awaited();self.service.dialogs.assert_not_awaited()
        self.service.messages.assert_not_awaited();self.send.assert_not_awaited()
    async def test_accounts_dialog_selection_and_private_query(self):
        await self.bot.handle(msg());self.service.accounts.assert_awaited_once()
        await self.bot.handle(callback('cl:s:1'));self.service.dialogs.assert_awaited_once_with(1)
        await self.bot.handle(msg(text='@SomeBot 订单'))
        self.service.messages.assert_awaited_once_with(1,'@SomeBot',offset=0,keyword='订单',message_id=None)
        calls=self.send.call_args_list
        self.assertTrue(any('消息30' in x.kwargs.get('text','') for x in calls))
        self.assertTrue(all(x.kwargs.get('chat_id',100)==100 for x in calls))
    async def test_cross_user_and_expired_tokens_do_not_query(self):
        key=self.bot.remember(Query(100,1,'42'))
        await self.bot.handle(callback('cl:p:'+key,200))
        self.service.messages.assert_not_awaited()
        self.bot.tokens[key]=(time.monotonic()-1,Query(100,1,'42'))
        await self.bot.handle(callback('cl:p:'+key,100))
        self.service.messages.assert_not_awaited()
    async def test_pagination_keeps_account_target_and_keyword(self):
        await self.bot.show(100,Query(100,1,'42',keyword='订单'))
        pages=[v[1] for v in self.bot.tokens.values() if v[1].offset]
        self.assertEqual(len(pages),1)
        self.assertEqual((pages[0].account,pages[0].target,pages[0].keyword),(1,'42','订单'))
        await self.bot.show(100,pages[0])
        self.assertEqual(self.service.messages.call_args.kwargs['offset'],29)
    async def test_full_text_is_chunked_and_plain_not_html(self):
        self.service.messages.return_value={'title':'联系人','target':'42','next_offset':None,
          'messages':[{'id':1,'time':'11-10 10:00','out':True,'text':'<b>隐私</b>'+'😀'*4000}]}
        await self.bot.show(100,Query(100,1,'42',message_id=1))
        self.assertGreater(self.send.await_count,1)
        for call in self.send.call_args_list:
            self.assertNotIn('parse_mode',call.kwargs)
            self.assertLessEqual(len(call.kwargs['text'].encode('utf-16-le'))//2,3500)
    async def test_account_access_rechecked_on_every_page(self):
        self.service.messages.side_effect=ChatLogError('账号无权访问')
        key=self.bot.remember(Query(100,9,'42'))
        await self.bot.handle(callback('cl:p:'+key))
        self.service.messages.assert_awaited_once()
        self.assertTrue(any('无权' in x.kwargs.get('text','') for x in self.send.call_args_list))

class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_reject_nonowned_account_before_live_client(self):
        session=NS(execute=AsyncMock(return_value=NS(scalar_one_or_none=lambda:None)))
        context=AsyncMock();context.__aenter__.return_value=session
        with patch('backend.chat_logs.SessionLocal',return_value=context),patch('backend.chat_logs.runner') as runner:
            with self.assertRaises(ChatLogError):await ChatLogService()._client(42)
            runner.grabber.assert_not_called()
            query=str(session.execute.call_args.args[0])
            self.assertIn('owner_id',query);self.assertIn('is_admin',query)
    async def test_group_entity_rejected_before_history_read(self):
        from telethon.tl.types import Chat
        client=NS(get_entity=AsyncMock(return_value=Chat(id=1,title='群',photo=None,participants_count=1,date=None,version=1)),get_messages=AsyncMock())
        provider=ChatLogService();provider._client=AsyncMock(return_value=client)
        with self.assertRaises(ChatLogError):await provider.messages(1,'SomeGroup')
        client.get_messages.assert_not_awaited()

class SettingsSecurityTests(unittest.TestCase):
    def test_bot_token_never_returned_to_admin_and_hidden_from_subuser(self):
        from backend.routers.settings import _mask
        d={'chat_log_bot_token':'PRIVATE_TOKEN','chat_log_bot_admin_ids':'100','chat_log_bot_enabled':'1'}
        self.assertEqual(_mask(d,NS(is_admin=True))['chat_log_bot_token'],'***')
        self.assertFalse(any(k.startswith('chat_log_bot_') for k in _mask(d,NS(is_admin=False))))
        self.assertEqual(d['chat_log_bot_token'],'PRIVATE_TOKEN')


class SettingsWriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_subuser_cannot_configure_query_bot(self):
        from backend.routers.settings import write_settings
        from backend.schemas import SettingsUpdate
        from fastapi import HTTPException
        with patch('backend.routers.settings.ensure_settings_seed',AsyncMock()),patch('backend.routers.settings.update_settings',AsyncMock()) as save:
            with self.assertRaises(HTTPException) as error:
                await write_settings(SettingsUpdate(chat_log_bot_enabled='1'),NS(is_admin=False,id=2),object())
            self.assertEqual(error.exception.status_code,403);save.assert_not_awaited()
    async def test_enable_requires_admin_id_and_independent_token(self):
        from backend.routers.settings import write_settings
        from backend.schemas import SettingsUpdate
        from fastapi import HTTPException
        current={'chat_log_bot_token':'','chat_log_bot_admin_ids':'','chat_log_bot_enabled':'0'}
        with patch('backend.routers.settings.ensure_settings_seed',AsyncMock()),patch('backend.routers.settings.get_settings',AsyncMock(return_value=current)),patch('backend.routers.settings.update_settings',AsyncMock()) as save:
            with self.assertRaises(HTTPException):
                await write_settings(SettingsUpdate(chat_log_bot_enabled='1'),NS(is_admin=True,id=1),object())
            save.assert_not_awaited()
    async def test_auth_revocation_prevents_cached_query(self):
        s=service();send=AsyncMock();authorize=AsyncMock(return_value=False)
        bot=QueryBot(s,send,{100},authorize=authorize)
        key=bot.remember(Query(100,1,'42'))
        await bot.handle(callback('cl:p:'+key))
        s.messages.assert_not_awaited();send.assert_not_awaited();authorize.assert_awaited_once_with(100)
