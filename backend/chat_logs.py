"""Read private history through existing live clients, with account ownership checks."""
import asyncio
import re
from datetime import timezone
from zoneinfo import ZoneInfo
from sqlalchemy import or_, select
from telethon.tl.types import User as TelegramUser
from .db import SessionLocal
from .models import Account, User
from .runner import runner


class ChatLogError(Exception):
    pass


def admin_account_scope():
    return or_(Account.owner_id.is_(None),
               Account.owner_id.in_(select(User.id).where(User.is_admin.is_(True))))


def parse_target(raw):
    raw = (raw or '').strip()
    if raw.isdecimal() and 0 < int(raw) < 2**63:
        return int(raw)
    name = raw.lstrip('@')
    if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', name):
        return name
    raise ChatLogError('请输入 @用户名 或对方的正整数 Telegram ID。')


class ChatLogService:
    async def accounts(self):
        async with SessionLocal() as s:
            rows = (await s.execute(select(Account.id, Account.name).where(
                admin_account_scope()).order_by(Account.id))).all()
        return [{'id':r.id, 'name':r.name or f'账号{r.id}',
                 'connected':runner.is_connected(r.id)} for r in rows]

    async def _client(self, account_id):
        async with SessionLocal() as s:
            allowed = (await s.execute(select(Account.id).where(
                Account.id == account_id, admin_account_scope()))).scalar_one_or_none()
        if allowed is None:
            raise ChatLogError('账号不存在或不属于当前管理员。')
        g = runner.grabber(account_id)
        if g is None or not runner.is_connected(account_id):
            raise ChatLogError('该账号未连接，请先在控制台启动账号。')
        return g.client

    async def dialogs(self, account_id):
        client = await self._client(account_id)
        dialogs = await asyncio.wait_for(client.get_dialogs(limit=100), 12)
        return [{'target':str(d.entity.id), 'name':d.name or str(d.entity.id),
                 'bot':bool(d.entity.bot)} for d in dialogs if isinstance(d.entity, TelegramUser)][:20]

    async def _peer(self, client, target):
        try:
            peer = await asyncio.wait_for(client.get_entity(parse_target(target)), 8)
        except (ValueError, TypeError):
            raise ChatLogError('该账号无法找到此联系人。请从最近私聊列表选择，或使用正确用户名。') from None
        if not isinstance(peer, TelegramUser):
            raise ChatLogError('这里只查询 bot 或个人私聊，不支持群或频道。')
        return peer

    async def messages(self, account_id, target, *, offset=0, keyword='', message_id=None):
        client = await self._client(account_id)
        peer = await self._peer(client,target)
        if message_id:
            row = await asyncio.wait_for(client.get_messages(peer,ids=int(message_id)), 12)
            rows = [row] if row else []
            more = False
        else:
            options = {'limit':11, 'offset_id':max(0,int(offset))}
            if keyword:
                options['search'] = keyword[:100]
            rows = list(await asyncio.wait_for(client.get_messages(peer,**options),12))
            more = len(rows)>10
            rows = rows[:10]
        title = ' '.join(v for v in (peer.first_name,peer.last_name) if v) or peer.username or str(peer.id)
        messages=[]
        for m in rows:
            date = m.date or None
            if date and date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            messages.append({'id':m.id, 'out':bool(m.out),
                'time':date.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M:%S') if date else '',
                'text':m.message or ('[媒体消息：'+type(m.media).__name__+']' if m.media else '[空消息]')})
        return {'title':title, 'target':str(peer.id), 'messages':messages,
                'next_offset':rows[-1].id if rows and more else None}
