"""Dedicated private-history query bot. Fail closed; no message/session persistence."""
import asyncio
from dataclasses import dataclass
import logging
import re
import secrets
import time
import httpx
from .chat_logs import ChatLogService, ChatLogError, parse_target
from .db import SessionLocal
from .settings_store import get_settings
from core.config import config

log=logging.getLogger('chat-log-bot')
STATUS={'state':'disabled','username':''}


def clip(text, limit=3500):
    out=[];used=0
    for ch in str(text):
        n=len(ch.encode('utf-16-le'))//2
        if used+n>limit-1:
            return ''.join(out)+'…'
        out.append(ch);used+=n
    return ''.join(out)


def admin_ids(raw):
    return {int(x) for x in re.split(r'[,\s]+',raw or '') if x.isdecimal() and 0<int(x)<2**63}


@dataclass
class Query:
    owner:int
    account:int
    target:str
    offset:int=0
    keyword:str=''
    message_id:int=0


class QueryBot:
    def __init__(self, service, send, allowed, authorize=None):
        self.service=service;self.send=send;self.allowed=set(allowed)
        self.authorize=authorize
        self.tokens={};self.forms={}

    def remember(self, query):
        now=time.monotonic()
        self.tokens={k:v for k,v in self.tokens.items() if v[0]>now}
        if len(self.tokens)>=1000:self.tokens.pop(next(iter(self.tokens)))
        key=secrets.token_urlsafe(12);self.tokens[key]=(now+600,query)
        return key

    async def say(self,uid,text,buttons=None):
        data={'chat_id':uid,'text':clip(text),'disable_web_page_preview':True}
        if buttons:data['reply_markup']={'inline_keyboard':buttons}
        await asyncio.wait_for(self.send('sendMessage',**data),15)

    async def accounts(self,uid,page=0):
        rows=await self.service.accounts();page=max(0,page)
        start=page*10
        buttons=[[{'text':clip(('🟢 ' if a['connected'] else '⚪ ')+a['name']+f" · #{a['id']}",60),
                   'callback_data':f"cl:s:{a['id']}"}] for a in rows[start:start+10]]
        nav=[]
        if page:nav.append({'text':'上一页账号','callback_data':f'cl:a:{page-1}'})
        if start+10<len(rows):nav.append({'text':'下一页账号','callback_data':f'cl:a:{page+1}'})
        if nav:buttons.append(nav)
        await self.say(uid,'选择要查询的已登录账号。\n也可发送：/logs 账号编号 @bot或联系人 [关键词]',buttons)

    async def select(self,uid,account):
        self.forms[uid]=(time.monotonic()+600,account)
        rows=await self.service.dialogs(account)
        buttons=[]
        for row in rows:
            key=self.remember(Query(uid,account,row['target']))
            buttons.append([{'text':clip(('🤖 ' if row['bot'] else '👤 ')+row['name'],60),
                             'callback_data':'cl:p:'+key}])
        await self.say(uid,'选择最近私聊，或直接发送对方 @用户名 / Telegram ID。\n输入格式也支持：@用户名 关键词\n/cancel 取消。',buttons)

    async def show(self,uid,q):
        # Recheck owner and account access for every page/full-message read.
        if q.owner!=uid:raise ChatLogError('查询已失效，请重新选择。')
        result=await self.service.messages(q.account,q.target,offset=q.offset,
                    keyword=q.keyword,message_id=q.message_id or None)
        header=f"账号 #{q.account} · {result['title']}\n时间：北京时间"
        if q.keyword:header+='\n关键词：'+q.keyword
        if not result['messages']:
            await self.say(uid,header+'\n\n没有找到对应记录。');return
        if q.message_id:
            message=result['messages'][0]
            text=message['text'];prefix=header+'\n'+message['time']+' '+('发出' if message['out'] else '收到')+'\n\n'
            # Full text is sent in bounded parts, no logs or disk export.
            while text:
                part=clip(text,3000);consumed=len(part)-(1 if part.endswith('…') and part!=text else 0)
                await self.say(uid,prefix+part)
                text=text[max(1,consumed):];prefix='续：\n'
            return
        lines=[header];buttons=[]
        for message in reversed(result['messages']):
            lines.append(f"\n#{message['id']} {message['time']} {'发出' if message['out'] else '收到'}\n"+clip(message['text'],230))
            key=self.remember(Query(uid,q.account,result['target'],message_id=message['id']))
            buttons.append([{'text':f"查看消息 #{message['id']} 全文",'callback_data':'cl:p:'+key}])
        nav=[]
        if result['next_offset']:
            key=self.remember(Query(uid,q.account,result['target'],result['next_offset'],q.keyword))
            nav.append({'text':'更早记录','callback_data':'cl:p:'+key})
        key=self.remember(Query(uid,q.account,result['target'],keyword=q.keyword))
        nav.append({'text':'刷新最新','callback_data':'cl:p:'+key})
        buttons.append(nav);buttons.append([{'text':'切换账号','callback_data':'cl:a:0'}])
        await self.say(uid,'\n'.join(lines),buttons)

    async def handle(self,update):
        cb=update.get('callback_query');msg=cb.get('message',{}) if cb else update.get('message',{})
        sender=(cb or msg).get('from',{}).get('id');chat=msg.get('chat',{})
        # No queries or replies for unauthorized users, groups or forged callbacks.
        if sender not in self.allowed or chat.get('type')!='private' or chat.get('id')!=sender:return
        try:
            if self.authorize and not await asyncio.wait_for(self.authorize(sender),5):return
            async with asyncio.timeout(40):
                if cb:
                    await asyncio.wait_for(self.send('answerCallbackQuery',callback_query_id=cb['id']),10)
                    data=cb.get('data','')
                    if data.startswith('cl:a:'):await self.accounts(sender,int(data[5:]));return
                    if data.startswith('cl:s:'):await self.select(sender,int(data[5:]));return
                    if data.startswith('cl:p:'):
                        saved=self.tokens.get(data[5:])
                        if not saved or saved[0]<time.monotonic() or saved[1].owner!=sender:
                            raise ChatLogError('查询已过期，请重新发送 /logs。')
                        await self.show(sender,saved[1]);return
                    return
                text=(msg.get('text') or '').strip()
                command=text.split(maxsplit=1)[0].split('@')[0] if text else ''
                if command in ('/start','/logs','/accounts'):
                    args=text.split(maxsplit=3)
                    if command=='/logs' and len(args)>=3:
                        account=int(args[1]);target=args[2];parse_target(target)
                        await self.show(sender,Query(sender,account,target,keyword=args[3] if len(args)>3 else ''))
                    else:await self.accounts(sender)
                    return
                if command=='/cancel':self.forms.pop(sender,None);await self.say(sender,'已取消。');return
                form=self.forms.get(sender)
                if form and form[0]>=time.monotonic() and text and not text.startswith('/'):
                    parts=text.split(maxsplit=1);parse_target(parts[0])
                    await self.show(sender,Query(sender,form[1],parts[0],keyword=parts[1] if len(parts)>1 else ''))
                else:await self.say(sender,'发送 /logs 选择账号并查询 bot 或个人私聊。')
        except ChatLogError as e:await self.say(sender,str(e))
        except (ValueError,TypeError):await self.say(sender,'格式不正确。例：/logs 1 @SomeBot 关键词')
        except TimeoutError:await self.say(sender,'查询超时，请稍后重试。')
        except Exception:
            # Do not log exception text, request URLs, chat contents or bot tokens.
            log.warning('私聊查询未完成')
            await self.say(sender,'查询失败，请确认账号已连接且目标在该账号中可访问。')


async def configuration():
    async with SessionLocal() as s:d=await get_settings(s,None)
    return d


async def run():
    offset=0;current=None;controller=None
    while True:
        try:
            d=await configuration()
            token=d.get('chat_log_bot_token','');allowed=admin_ids(d.get('chat_log_bot_admin_ids',''))
            if d.get('chat_log_bot_enabled')!='1' or not token or not allowed:
                STATUS.update(state='disabled',username='');await asyncio.sleep(10);continue
            if token in {config.marketing_bot_token,config.notify_bot_token,d.get('notify_bot_token')}:
                STATUS.update(state='token_conflict',username='');await asyncio.sleep(10);continue
            async with httpx.AsyncClient(timeout=35) as http:
                async def call(method,**payload):
                    response=await http.post(f'https://api.telegram.org/bot{token}/{method}',json=payload)
                    data=response.json()
                    if not data.get('ok'):raise RuntimeError('Bot API request failed')
                    return data
                signature=(token,tuple(sorted(allowed)))
                if signature!=current:
                    me=await asyncio.wait_for(call('getMe'),15)
                    webhook=await asyncio.wait_for(call('getWebhookInfo'),15)
                    if webhook.get('result',{}).get('url'):
                        STATUS.update(state='webhook_conflict',username='');await asyncio.sleep(10);continue
                    offset=0
                    async def authorize(uid):
                        latest=await configuration()
                        return (latest.get('chat_log_bot_enabled')=='1' and
                            latest.get('chat_log_bot_token')==token and
                            uid in admin_ids(latest.get('chat_log_bot_admin_ids','')))
                    controller=QueryBot(ChatLogService(),call,allowed,authorize=authorize);current=signature
                    STATUS.update(state='running',username=me['result'].get('username',''))
                # Each HTTP context is new; refresh the sender used by the controller.
                controller.send=call
                updates=await asyncio.wait_for(call('getUpdates',offset=offset,timeout=5,
                    allowed_updates=['message','callback_query']),15)
                for update in updates.get('result',[]):
                    await controller.handle(update)
                    offset=update['update_id']+1
        except asyncio.CancelledError:raise
        except Exception:
            STATUS.update(state='connection_error')
            log.warning('查询机器人连接失败，将重试')
            await asyncio.sleep(5)
