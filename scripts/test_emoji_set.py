"""测试 emoji 包拉取逻辑：根据 short_name 获取所有 custom emoji 的 doc_id + alt + 缩略图。

用法：
  cd /opt/fasi-hongbao && set -a && source .env && set +a && .venv/bin/python /tmp/test_emoji_set.py FlowersFontEmoji
"""
import asyncio
import base64
import os
import sys

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.types import (
    DocumentAttributeCustomEmoji,
    DocumentAttributeSticker,
    InputStickerSetShortName,
)

from core.config import config
from core.crypto import decrypt_session
from backend.db import SessionLocal
from backend.models import Account


async def main():
    if len(sys.argv) < 2:
        print("用法: test_emoji_set.py <short_name>")
        sys.exit(1)

    short_name = sys.argv[1]
    api_id = config.api_id
    api_hash = config.api_hash

    # 从 DB 取一个已登录账号的 session
    async with SessionLocal() as s:
        account = (await s.execute(
            __import__("sqlalchemy").select(Account).where(
                Account.session_string.isnot(None)
            ).limit(1)
        )).scalar_one_or_none()
    if not account:
        print("没有可用的已登录账号", file=sys.stderr)
        sys.exit(1)

    session = decrypt_session(account.session_string)
    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.connect()

    try:
        result = await client(GetStickerSetRequest(
            stickerset=InputStickerSetShortName(short_name=short_name)
        ))
        docs = result.documents if hasattr(result, "documents") else []
        print(f"emoji 包: {short_name}，共 {len(docs)} 个 emoji\n")

        for i, doc in enumerate(docs):
            alt = ""
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, (DocumentAttributeSticker, DocumentAttributeCustomEmoji)):
                    alt = getattr(attr, "alt", "") or alt
            thumb_b64 = ""
            try:
                thumb = await client.download_media(doc, file=bytes, thumb=-1)
                if thumb:
                    thumb_b64 = base64.b64encode(thumb).decode()[:40] + "..."
            except Exception as e:
                thumb_b64 = f"ERR:{e}"
            print(f"[{i+1}] doc_id={doc.id}  alt={alt!r}  thumb={thumb_b64}")
    except Exception as e:
        print(f"拉取失败: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
