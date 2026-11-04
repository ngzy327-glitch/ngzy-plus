"""推特账号监控：轮询 Twitter syndication 嵌入时间线，把指定账号的新推文推送到监控频道。

- 数据源：syndication.twitter.com/srv/timeline-profile（Twitter 官方嵌入挂件接口，免费免 key）
- 增量推送：推文 ID 为时间有序的 snowflake，按数值水位比较，只推新推文
- 新加账号首轮只记录基线（initialized=False → True），不刷历史推文
- 置顶推文：数值比较天然免疫（旧推文 ID 小于水位，不会误推）
- 图片：从 extended_entities 中取第一张图片，用 sendPhoto 发送
"""
import asyncio
import html
import json
import logging
import os
import re

import httpx
from sqlalchemy import select

from core.config import config

from .db import SessionLocal
from .models import TwitterWatch

log = logging.getLogger("twitter-watch")

_POLL_INTERVAL = int(os.getenv("TWITTER_POLL_INTERVAL") or "300")  # 秒，默认 5 分钟

_SYNDICATION_URL = os.getenv(
    "TWITTER_SYNDICATION_URL",
    "https://syndication.twitter.com/srv/timeline-profile/screen-name/{username}")
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)


async def _fetch_tweets(username: str) -> list[dict] | None:
    """拉取某账号的时间线推文列表。失败返回 None，成功（含无推文）返回 list。"""
    url = _SYNDICATION_URL.format(username=username)
    try:
        async with httpx.AsyncClient(timeout=20.0) as http:
            r = await http.get(url, headers={"User-Agent": _UA})
            if r.status_code != 200:
                log.warning(f"@{username} syndication 返回 {r.status_code}")
                return None
            m = _NEXT_DATA_RE.search(r.text)
            if not m:
                log.warning(f"@{username} 页面无 __NEXT_DATA__（账号不存在或被限制）")
                return None
            data = json.loads(m.group(1))
            entries = (data.get("props", {}).get("pageProps", {})
                       .get("timeline", {}).get("entries", []))
            items: list[dict] = []
            for e in entries:
                if not str(e.get("entry_id", "")).startswith("tweet-"):
                    continue  # 跳过推广等非推文条目
                tw = e.get("content", {}).get("tweet") or {}
                tid = tw.get("id_str")
                if not tid:
                    continue
                media = (tw.get("extended_entities") or tw.get("entities") or {}).get("media") or []
                img = next((mm.get("media_url_https") for mm in media
                            if mm.get("type") == "photo"), None)
                items.append({
                    "id": tid,
                    "title": (tw.get("full_text") or "").strip(),
                    "link": f"https://x.com/{username}/status/{tid}",
                    "pub_date": tw.get("created_at", ""),
                    "image": img,
                })
            return items
    except Exception as e:
        log.warning(f"@{username} syndication 拉取失败: {e}")
        return None


async def _broadcast_tweet(username: str, tweet: dict) -> None:
    """把一条推文推送到监控频道（有图发图，无图发文字）。"""
    token = config.monitor_bot_token or config.notify_bot_token
    channel = config.broadcast_channel
    if not token or not channel:
        return
    text = html.escape(tweet["title"] or "（无文本）")
    if len(text) > 800:
        text = text[:800] + "…"
    caption = f"🐦 <b>@{username}</b> 发布了新推文：\n\n{text}"
    kb = {"inline_keyboard": [[{"text": "🔗 查看推文", "url": tweet["link"]}]]}
    payload = {
        "chat_id": channel,
        "caption": caption,
        "parse_mode": "HTML",
        "reply_markup": kb,
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as http:
            if tweet.get("image"):
                payload["photo"] = tweet["image"]
                r = await http.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto", json=payload)
                if r.json().get("ok"):
                    return
                # 图片发不出去（链接失效等）则降级为文字
                log.debug(f"sendPhoto 失败，降级文字: {r.text[:120]}")
            text_payload = {
                "chat_id": channel,
                "text": caption,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
                "reply_markup": kb,
            }
            await http.post(
                f"https://api.telegram.org/bot{token}/sendMessage", json=text_payload)
    except Exception as e:
        log.warning(f"推文推送失败 [@{username} {tweet['id']}]: {e}")


async def _poll_once() -> None:
    """单轮轮询：遍历监控列表，推送新推文并更新水位。"""
    async with SessionLocal() as s:
        watches = (await s.execute(select(TwitterWatch))).scalars().all()
        if not watches:
            return
        dirty = False
        for w in watches:
            items = await _fetch_tweets(w.username)
            if items is None:
                continue  # 拉取失败已记日志
            if not items:
                continue  # 账号无推文
            # 推文 ID 为 snowflake，数值越大越新；置顶推文 ID 旧，不影响
            newest_id = max(items, key=lambda it: int(it["id"]))["id"]
            if not w.initialized:
                w.last_tweet_id = newest_id
                w.initialized = True
                dirty = True
                log.info(f"@{w.username} 基线已建立（最新推文 {newest_id}），后续只推增量")
                continue
            if int(newest_id) <= int(w.last_tweet_id or 0):
                continue
            new_tweets = sorted(
                (it for it in items if int(it["id"]) > int(w.last_tweet_id or 0)),
                key=lambda it: int(it["id"]))
            for t in new_tweets[-3:]:  # 单轮最多推 3 条防刷屏
                await _broadcast_tweet(w.username, t)
                await asyncio.sleep(1)
            w.last_tweet_id = newest_id
            dirty = True
            log.info(f"@{w.username} 推送 {min(len(new_tweets), 3)} 条新推文")
        if dirty:
            await s.commit()


async def start_twitter_watch() -> None:
    """后台循环：周期性轮询所有监控账号。"""
    if not (config.monitor_bot_token or config.notify_bot_token) or not config.broadcast_channel:
        log.warning("推特监控未启动：缺少 MONITOR_BOT_TOKEN/NOTIFY_BOT_TOKEN 或 BROADCAST_CHANNEL")
        return
    log.info(f"🐦 推特监控已启动（间隔 {_POLL_INTERVAL}s，数据源 syndication）")
    # 启动后稍等片刻再首轮（等服务完全就绪）
    await asyncio.sleep(15)
    while True:
        try:
            await _poll_once()
        except Exception as e:
            log.exception(f"推特监控轮询异常: {e}")
        await asyncio.sleep(_POLL_INTERVAL)
