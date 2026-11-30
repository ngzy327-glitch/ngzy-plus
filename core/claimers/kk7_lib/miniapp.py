#!/usr/bin/env python3
"""通过 requestMainWebView 拿手机环境 initData。

startapp 链接 (t.me/KK7Chbbot?startapp=xxx) 对应「主 Mini App」，
必须用 messages.requestMainWebView（不是 requestWebView）。
返回的 WebView URL fragment 里含 tgWebAppData（手机平台签名 initData）。

极速版：bot 的 InputPeer/InputUser 在预热阶段缓存，红包到达时省掉
get_entity 往返，只发一次 RequestMainWebViewRequest。
"""
import json
import urllib.parse as up

from telethon import functions
from telethon.tl.types import InputUser, InputPeerUser


async def make_bot_peers(client, bot_username):
    """预热用：缓存 bot 的 InputPeerUser / InputUser。"""
    peer = await client.get_entity(bot_username)
    return (InputPeerUser(user_id=peer.id, access_hash=peer.access_hash),
            InputUser(user_id=peer.id, access_hash=peer.access_hash))


def _parse_init(r):
    u = up.urlparse(r.url)
    q = up.parse_qs(u.fragment)
    init = q.get("tgWebAppData", [""])[0]
    if not init:
        q2 = up.parse_qs(u.query)
        init = q2.get("tgWebAppData", [""])[0]

    user = {}
    for kv in init.split("&"):
        k, _, v = kv.partition("=")
        if k == "user":
            try:
                user = json.loads(up.unquote(v))
            except Exception:
                pass
    return init, user


async def get_initdata_cached(client, bot_peer, bot_input, start_param,
                              platform="android"):
    """极速路径：用缓存的 peer，一次 MTProto 往返拿 initData。"""
    r = await client(functions.messages.RequestMainWebViewRequest(
        peer=bot_peer,
        bot=bot_input,
        platform=platform,
        start_param=start_param,
        theme_params=None,
    ))
    return _parse_init(r)


async def get_initdata(client, bot_username, start_param, platform="android"):
    """兼容旧签名：返回 (init_data_str, user_dict)。"""
    bot_peer, bot_input = await make_bot_peers(client, bot_username)
    return await get_initdata_cached(client, bot_peer, bot_input,
                                     start_param, platform)


def get_packet_token_from_url(url):
    """从红包按钮 URL (t.me/KK7Chbbot?startapp=xxx) 提取 token。"""
    u = up.urlparse(url)
    q = up.parse_qs(u.query)
    return (q.get("startapp") or q.get("start") or [""])[0]
