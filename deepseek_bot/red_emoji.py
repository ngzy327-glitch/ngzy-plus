"""自定义 Emoji 解码器：Telegram Premium Custom Emoji → ASCII 字符。

核心洞察：KKPay 等会生成无限多的 emoji 包（doc_id / set_id 永不重复），
但相同字符的缩略图字节完全一致。因此以「缩略图 MD5」为稳定缓存键：
新 doc_id 但图片相同 → 哈希命中 → 秒级返回，无需 AI。

解码流程（按 thumb_hash 去重）：
1. 下载所有缩略图（并行，~2KB/个）→ 算 MD5
2. 按 hash 批量查 Redis/PG → 命中直接用
3. 未命中的 hash → AI 识别（并行）→ 存 Redis + PG（键=hash）

缓存键：
- emoji:hash:{md5}     → 字符（稳定，跨包共享）
- emoji:doc:{doc_id}   → 字符（同消息重复检测的快路径）
- emoji:dochash:{doc_id} → md5（纠错时反查 hash）
"""
import asyncio
import base64
import hashlib
import logging

import httpx
from telethon import TelegramClient
from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest
from telethon.tl.types import MessageEntityCustomEmoji

from deepseek_bot import red_cache as cache
from deepseek_bot.red_config import config as app_config
from core.notifier import broadcast_channel

log = logging.getLogger("core.emoji_decoder")


def _prep_image(thumb_bytes: bytes, size: int = 512) -> bytes:
    """放大缩略图并铺白底，提升 AI 识别率。"""
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(thumb_bytes)).convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        bg = bg.convert("RGB")
        if bg.size[0] < size:
            bg = bg.resize((size, size), Image.LANCZOS)
        buf = io.BytesIO()
        bg.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return thumb_bytes


async def _ai_identify(thumb_bytes: bytes, want_digit: bool | None = None,
                       vision_config: dict | None = None) -> str:
    """用视觉 AI 识别缩略图上的字母/数字。
    放大图片 + 3 次识别取多数票，提升准确率。结果会被缓存，只首次多花时间。"""
    vc = vision_config or {}
    api_key = vc.get("vision_api_key") or app_config.vision_api_key
    base_url = vc.get("vision_base_url") or app_config.vision_base_url
    model = vc.get("vision_model") or app_config.vision_model
    if not thumb_bytes or not api_key:
        return ""
    if want_digit is True:
        prompt = ("这是一个数字贴纸，上面显示一个阿拉伯数字（0 到 9）。"
                  "数字可能带有描边、发光或彩色装饰效果。"
                  "如果看到多个数字，只取最左边第一个。"
                  "如果看起来像字母，请判断它最像哪个数字。"
                  "只回答一个数字字符，不要任何其他内容。")
    elif want_digit is False:
        prompt = ("这是 Telegram 动画贴纸的一帧，上面有一个英文大写字母（A 到 Z）。"
                  "字母可能带有描边、发光或彩色装饰效果，请忽略装饰只识别字母本身。"
                  "只回答这一个字母，不要任何其他内容。")
    else:
        prompt = ("这是 Telegram 动画贴纸的一帧，上面有一个字母或数字。"
                  "字符可能带有描边、发光或彩色装饰效果，请忽略装饰只识别字符本身。"
                  "只回答一个字符，不要任何其他内容。")

    img_bytes = _prep_image(thumb_bytes)
    b64 = base64.b64encode(img_bytes).decode()

    # 限制并发为 3，避免 10 个并发请求触发 API 限流导致空结果
    sem = asyncio.Semaphore(3)

    async def _one_call() -> str:
        async with sem:
            try:
                async with httpx.AsyncClient(timeout=15) as http:
                    resp = await http.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json={
                            "model": model,
                            "max_tokens": 10,
                            "messages": [{
                                "role": "user",
                                "content": [
                                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                                    {"type": "text", "text": prompt},
                                ],
                            }],
                        },
                    )
                    if resp.status_code == 200:
                        answer = resp.json()["choices"][0]["message"]["content"].strip().upper()
                        if want_digit is True:
                            # 只取第一个数字（贴纸可能显示多个数字，取最左）
                            digs = "".join(c for c in answer if c.isdigit())
                            ch = digs[0] if digs else ""
                        elif want_digit is False:
                            ch = "".join(c for c in answer if c.isascii() and c.isalpha())
                            ch = ch[0] if ch else ""
                        else:
                            ch = "".join(c for c in answer if c.isascii() and c.isalnum())
                            ch = ch[0] if ch else ""
                        if ch:
                            return ch
                        log.debug(f"AI 回答无有效字符: {answer!r}")
                    else:
                        log.debug(f"AI HTTP {resp.status_code}: {resp.text[:80]}")
            except Exception as e:
                log.debug(f"AI 识别失败: {e}")
            return ""

    # 10 次识别：空结果不参与投票，非空结果 ≥6 次且全票一致才采纳，有分歧则放弃
    # 用户明确要求：私聊验证不能错，错一次所有流程要重新再来
    results = await asyncio.gather(*[_one_call() for _ in range(10)])
    results = [r for r in results if r]
    if len(results) < 6:
        return ""  # 有效结果不足，不可靠
    from collections import Counter
    cnt = Counter(results)
    best, n = cnt.most_common(1)[0]
    if len(cnt) == 1:
        return best  # 所有有效结果一致
    # 有任何分歧 → 不确定，返回空让上层放弃（不点按钮）
    log.info(f"🤔 emoji 识别分歧放弃: {dict(cnt)}")
    return ""


def _extract_webm_frame(webm_bytes: bytes, t: float = 0.3) -> bytes | None:
    """从 WebM 动画贴纸提取指定时间的帧（PNG）。"""
    try:
        import subprocess
        p = subprocess.run(
            ["ffmpeg", "-i", "pipe:0", "-ss", str(t), "-frames:v", "1",
             "-f", "image2", "-vcodec", "png", "pipe:1"],
            input=webm_bytes, capture_output=True, timeout=10)
        if p.returncode == 0 and p.stdout:
            return p.stdout
    except Exception as e:
        log.debug(f"ffmpeg 提取帧失败: {e}")
    return None


def _render_tgs(tgs_bytes: bytes) -> bytes | None:
    """用 lottie + cairosvg 把 TGS(Lottie) 贴纸渲染成高清 PNG。
    比 Telegram 缩略图更清晰，AI 识别率更高。"""
    try:
        import io
        from lottie.parsers.tgs import parse_tgs
        from lottie.exporters.cairo import export_svg
        import cairosvg
        anim = parse_tgs(io.BytesIO(tgs_bytes))
        svg_buf = io.StringIO()
        export_svg(anim, svg_buf)
        png = cairosvg.svg2png(bytestring=svg_buf.getvalue().encode("utf-8"),
                               output_width=512, output_height=512)
        return png
    except Exception as e:
        log.debug(f"TGS 渲染失败: {e}")
        return None


async def _download_thumb(client: TelegramClient, doc) -> tuple[int, str | None, bytes | None]:
    """下载单个缩略图并算 MD5，返回 (doc_id, hash, bytes)。
    TGS → lottie 渲染高清 PNG；WebM → 提取帧；其他 → 最大缩略图。"""
    if not doc.thumbs:
        return doc.id, None, None
    mime = getattr(doc, "mime_type", "")
    # TGS (Lottie) 动画贴纸：渲染高清 PNG
    if mime == "application/x-tgsticker":
        try:
            full = await client.download_media(doc, file=bytes)
            if full:
                png = _render_tgs(full)
                if png:
                    return doc.id, hashlib.md5(png).hexdigest(), png
        except Exception as e:
            log.debug(f"渲染 TGS {doc.id} 失败: {e}")
    # WebM 动画贴纸：下载完整文件 + 提取中间帧
    if mime == "video/webm":
        try:
            full = await client.download_media(doc, file=bytes)
            if full:
                frame = _extract_webm_frame(full, 0.3)
                if frame:
                    return doc.id, hashlib.md5(frame).hexdigest(), frame
        except Exception as e:
            log.debug(f"下载 WebM {doc.id} 失败: {e}")
    # TGS/其他：用最大的缩略图
    try:
        thumb = await client.download_media(doc, file=bytes, thumb=-1)
        if thumb:
            return doc.id, hashlib.md5(thumb).hexdigest(), thumb
    except Exception as e:
        log.debug(f"下载缩略图 {doc.id} 失败: {e}")
    return doc.id, None, None


# ── 缓存读写（按 hash） ──

async def _load_by_hash(hashes: list[str]) -> dict[str, str]:
    """Redis MGET + PG 并发查 hash → 字符。"""
    if not hashes:
        return {}
    result: dict[str, str] = {}
    hash_keys = [f"emoji:hash:{h}" for h in hashes]
    vals = await cache.mget(hash_keys)
    miss = []
    for h, v in zip(hashes, vals):
        if v:
            result[h] = v
        else:
            miss.append(h)
    if not miss:
        return result
    # PG 兜底
    from backend.db import SessionLocal
    from backend.models import EmojiMapping
    from sqlalchemy import select

    async with SessionLocal() as s:
        rows = (await s.execute(
            select(EmojiMapping).where(EmojiMapping.thumb_hash.in_(miss))
        )).scalars().all()
        for r in rows:
            result[r.thumb_hash] = r.character
            await cache.set(f"emoji:hash:{r.thumb_hash}", r.character)
    return result


async def _save_by_hash(thumb_hash: str, ch: str, set_id: int = 0,
                        set_name: str = "", doc_id: int = 0):
    """按 hash 写 Redis + PG（并发安全 upsert）。"""
    await cache.set(f"emoji:hash:{thumb_hash}", ch)
    from backend.db import SessionLocal
    from backend.models import EmojiMapping
    from sqlalchemy import select

    try:
        async with SessionLocal() as s:
            row = (await s.execute(
                select(EmojiMapping).where(EmojiMapping.thumb_hash == thumb_hash)
            )).scalar_one_or_none()
            if row:
                row.character = ch
            else:
                s.add(EmojiMapping(
                    thumb_hash=thumb_hash, set_id=set_id, set_name=set_name,
                    doc_id=doc_id, character=ch))
            await s.commit()
    except Exception:
        pass


async def decode_custom_emoji(client: TelegramClient, doc_ids: list[int],
                              want_digit: bool | None = None,
                              vision_config: dict | None = None) -> dict[int, str]:
    """批量解码 document_id → ASCII 字符（按缩略图 hash 去重，破解无限包）。
    want_digit: 由按钮类型推断的期望类型，传给 AI 提升准确率。
    vision_config: 可选的模块级视觉 API 配置覆盖。"""
    if not doc_ids:
        return {}

    result: dict[int, str] = {}
    missing: list[int] = []

    # 0) 手动映射库优先（用户校准的 doc_id → 字符，绝对准确，不走 AI）
    manual_keys = [f"emoji:manual:{d}" for d in doc_ids]
    manual_vals = await cache.mget(manual_keys)
    manual_miss: list[int] = []
    for did, val in zip(doc_ids, manual_vals):
        if val:
            result[did] = val
        else:
            manual_miss.append(did)
    if manual_miss:
        # PG 兜底查手动映射
        from backend.db import SessionLocal
        from backend.models import EmojiManualMapping
        from sqlalchemy import select
        try:
            async with SessionLocal() as s:
                rows = (await s.execute(
                    select(EmojiManualMapping).where(
                        EmojiManualMapping.doc_id.in_(manual_miss))
                )).scalars().all()
                backfill: dict[str, str] = {}
                for r in rows:
                    result[r.doc_id] = r.character
                    backfill[f"emoji:manual:{r.doc_id}"] = r.character
                if backfill:
                    await cache.mset(backfill)
        except Exception:
            pass
    # 手动映射命中的不再走后续流程
    remaining = [d for d in doc_ids if d not in result]
    if not remaining:
        return result

    # 1) doc 快路径 MGET（一次 Redis 往返取全部 doc_id 缓存）
    doc_keys = [f"emoji:doc:{d}" for d in remaining]
    cached_vals = await cache.mget(doc_keys)
    for did, val in zip(remaining, cached_vals):
        if val:
            result[did] = val
        else:
            missing.append(did)
    if not missing:
        return result

    # 2) 下载缩略图算 hash（并行）
    try:
        docs = await client(GetCustomEmojiDocumentsRequest(document_id=missing))
    except Exception as e:
        log.warning(f"获取 Custom Emoji 文档失败: {e}")
        return result
    thumbs = await asyncio.gather(*[_download_thumb(client, d) for d in docs])
    doc_hash: dict[int, str] = {}
    hash_bytes: dict[str, bytes] = {}
    dochash_kv: dict[str, str] = {}
    for did, h, b in thumbs:
        if h:
            doc_hash[did] = h
            hash_bytes[h] = b
            dochash_kv[f"emoji:dochash:{did}"] = h
    if dochash_kv:
        await cache.mset(dochash_kv)

    # 3) 按 hash 批量查缓存
    hash_map = await _load_by_hash(list(hash_bytes.keys()))

    # 4) 未命中的 hash → 先 SETNX 抢占，只有抢到的才 AI 识别（防多账号重复识别）
    ai_hashes = []
    for h in hash_bytes:
        if h in hash_map:
            continue
        locked = await cache.setnx(f"emoji:lock:{h}", "1", ex=120)
        if locked:
            ai_hashes.append(h)
        else:
            # 其他账号正在识别：高频轮询尽快拿到共享结果（总等待窗口 ~6s 不变）
            for _ in range(120):
                await asyncio.sleep(0.05)
                val = await cache.get(f"emoji:hash:{h}")
                if val:
                    hash_map[h] = val
                    break

    if ai_hashes:
        ai_results = await asyncio.gather(*[_ai_identify(hash_bytes[h], want_digit, vision_config) for h in ai_hashes])
        new_count = 0
        for h, ch in zip(ai_hashes, ai_results):
            if ch:
                hash_map[h] = ch
                await _save_by_hash(h, ch)
                new_count += 1
        if new_count:
            log.info(f"新识别 {new_count} 个字体")
            await _broadcast_new_glyphs(new_count)

    # 5) 组装 doc_id → char，并批量回填 doc 快路径
    backfill: dict[str, str] = {}
    for did, h in doc_hash.items():
        ch = hash_map.get(h)
        if ch:
            result[did] = ch
            backfill[f"emoji:doc:{did}"] = ch
    if backfill:
        await cache.mset(backfill)

    return result


async def update_mapping(doc_id: int, correct_char: str):
    """纠错后更新映射：按 doc 反查 hash，更新 hash 级映射（覆盖所有同图 emoji）。"""
    thumb_hash = await cache.get(f"emoji:dochash:{doc_id}")
    if not thumb_hash:
        log.debug(f"纠错找不到 doc {doc_id} 的 hash，跳过")
        return
    old = await cache.get(f"emoji:hash:{thumb_hash}")
    if old == correct_char:
        return
    log.info(f"纠正字体映射: {old} → {correct_char} (MD5 {thumb_hash[:8]})")
    await _save_by_hash(thumb_hash, correct_char)
    await cache.set(f"emoji:doc:{doc_id}", correct_char)
    await _broadcast_correction(old, correct_char)


async def reidentify_docs(client: TelegramClient, doc_ids: list[int],
                          want_digit: bool | None = None,
                          vision_config: dict | None = None) -> dict[int, str]:
    """验证码答错后，强制重新 AI 识别指定 doc（按 hash 更新）。"""
    if not doc_ids:
        return {}
    try:
        docs = await client(GetCustomEmojiDocumentsRequest(document_id=doc_ids))
    except Exception as e:
        log.warning(f"重新识别获取文档失败: {e}")
        return {}
    result: dict[int, str] = {}
    for doc in docs:
        _, h, b = await _download_thumb(client, doc)
        if h and b:
            ch = await _ai_identify(b, want_digit, vision_config)
            if ch:
                result[doc.id] = ch
                await _save_by_hash(h, ch, doc_id=doc.id)
                await cache.set(f"emoji:doc:{doc.id}", ch)
                await cache.set(f"emoji:dochash:{doc.id}", h)
    return result


# ── 通信频道播报 ──

async def _count_glyphs() -> int:
    """系统已识别的字体数（distinct thumb_hash）。"""
    from backend.db import SessionLocal
    from backend.models import EmojiMapping
    from sqlalchemy import func, select

    try:
        async with SessionLocal() as s:
            return (await s.execute(
                select(func.count(func.distinct(EmojiMapping.thumb_hash)))
            )).scalar() or 0
    except Exception:
        return 0


async def _broadcast_new_glyphs(count: int):
    if not app_config.broadcast_channel:
        return
    total = await _count_glyphs()
    text = f"🆕 新识别 {count} 个字体\n系统已识别 {total} 个字体"
    try:
        await broadcast_channel(app_config.notify_bot_token, app_config.broadcast_channel, text)
    except Exception as e:
        log.debug(f"字体播报失败: {e}")


async def _broadcast_correction(old: str | None, new: str):
    if not app_config.broadcast_channel:
        return
    text = f"🔧 字体纠正：{old or '?'} → {new}（按 MD5 修正）"
    try:
        await broadcast_channel(app_config.notify_bot_token, app_config.broadcast_channel, text)
    except Exception as e:
        log.debug(f"纠正播报失败: {e}")


def extract_custom_emoji_ids(msg) -> list[tuple[int, int, int]]:
    """从消息 entities 中提取 CustomEmoji: [(offset, length, document_id), ...]"""
    entities = getattr(msg, "entities", None) or []
    return [
        (e.offset, e.length, e.document_id)
        for e in entities
        if isinstance(e, MessageEntityCustomEmoji)
    ]
