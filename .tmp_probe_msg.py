import asyncio
import os
import sys

from sqlalchemy import text
from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

from backend.db import SessionLocal
from core.crypto import decrypt_session

LINK_USER = os.environ.get("PROBE_GROUP", "dwgq")
MSG_ID = int(os.environ.get("PROBE_MSG", "856"))
ACCOUNT_ID = int(os.environ.get("PROBE_ACC", "1"))


async def main():
    async with SessionLocal() as s:
        row = (
            await s.execute(
                text(
                    "select id, name, session_string from accounts "
                    "where id = :aid and session_string is not null"
                ),
                {"aid": ACCOUNT_ID},
            )
        ).first()
    if row is None:
        print("账号不存在或无 session")
        return
    print("使用账号:", row[0], row[1])

    client = TelegramClient(
        StringSession(decrypt_session(row[2])),
        int(os.environ["API_ID"]),
        os.environ["API_HASH"],
    )
    await client.connect()
    if not await client.is_user_authorized():
        print("session 未授权")
        return

    try:
        res = await client(functions.contacts.ResolveUsernameRequest(username=LINK_USER))
        ch = res.chats[0]
        print(
            "群:", getattr(ch, "title", None),
            "| left:", getattr(ch, "left", None),
            "| megagroup:", getattr(ch, "megagroup", None),
            "| join_request:", getattr(ch, "join_request", None),
            "| participants:", getattr(ch, "participants_count", None),
        )
    except Exception as e:
        print("resolve 失败:", type(e).__name__, e)
        await client.disconnect()
        return

    try:
        full = await client(functions.channels.GetFullChannelRequest(ch))
        print("full.join_request:", getattr(full.full_chat, "join_request", None))
    except Exception as e:
        print("GetFullChannel 失败:", type(e).__name__, e)

    try:
        hist = await client(
            functions.messages.GetHistoryRequest(
                peer=ch, offset_id=0, offset_date=None, add_offset=0, limit=15,
                max_id=0, min_id=0, hash=0,
            )
        )
        print("getHistory 条数:", len(hist.messages))
        for m in hist.messages[:10]:
            print("   id=", m.id, "| ", (m.message or "")[:60].replace("\n", " / "))
    except Exception as e:
        print("getHistory 失败:", type(e).__name__, e)

    try:
        msgs = await client(
            functions.channels.GetMessagesRequest(
                channel=ch, id=[types.InputMessageID(id=MSG_ID)]
            )
        )
        for m in msgs.messages:
            if isinstance(m, types.MessageEmpty):
                print("结果: MessageEmpty（服务端拒绝返回内容）")
                continue
            print("文本:", (m.message or "")[:200])
            rm = m.reply_markup
            if rm:
                for r in rm.rows:
                    for b in r.buttons:
                        info = b.to_dict()
                        print("   BTN:", b.__class__.__name__, info)
                        data = (info.get("type") or {}).get("data")
                        if data:
                            try:
                                ans = await client(
                                    functions.messages.GetBotCallbackAnswerRequest(
                                        peer=ch, msg_id=m.id, data=data
                                    )
                                )
                                print(
                                    "   → 回调 message=", getattr(ans, "message", None),
                                    "| url=", getattr(ans, "url", None),
                                    "| alert=", getattr(ans, "alert", None),
                                )
                            except Exception as e:
                                print("   → 回调异常:", type(e).__name__, e)
    except Exception as e:
        print("读消息失败:", type(e).__name__, e)

    await client.disconnect()


asyncio.run(main())
