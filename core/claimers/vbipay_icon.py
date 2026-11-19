"""VBiPay 图标顺序点击验证：DOM 编号 + 千问视觉识别 + 拟人依次点击。

页面上「请依次点击：」后面跟的是一组图标图片（innerText 抓不到），
下方是打乱的候选图标网格。本处理器不依赖任何具体 class/DOM 结构：

1. JS 枚举所有可见的小图标元素（img/svg/canvas/背景图容器），按中心点去重编号；
2. 在整页截图上给每个图标画红框+编号，把「题目顺序」和「候选编号」一起交给千问视觉；
3. 千问输出应依次点击的编号数组 → 拟人抖动、随机间隔逐个点击 → 点「确定」；
4. 观测：验证文案消失=通过（回到主循环等回执）；出现失败文案=换题重试（最多 3 轮）；
5. 任何一步失败都把「标注截图 + DOM 摘要 + AI 返回 + 页面正文」落到
   /tmp/vbipay_icon_debug/（保留最近 30 份），供下一轮按真实 DOM 精修。

验证可叠加：处理器每轮只解一道题，通过后主循环继续观测，
再出现图标/滑块验证时会被各自的处理分支接管。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from io import BytesIO

log = logging.getLogger("core.vbipay.icon")

# 触发图标验证的页面文案（简体/繁体/英文变体）
ICON_CHALLENGE_RE = re.compile(
    r"依次[点點]|按[顺順]序|順序點擊|顺序点击|[图圖][标標][验驗][证證]|"
    r"[点點][选選][验驗][证證]|请依次|請依次|點選圖示|点选图标|"
    r"click.{0,20}(order|sequence|icon)|icon.{0,8}order", re.I)
# 验证失败后的提示（换题重试依据）
ICON_FAIL_RE = re.compile(
    r"验证失败|驗證失敗|顺序错误|順序錯誤|请重试|請重試|点击错误|"
    r"點選錯誤|驗證有誤|验证有误|不正确|不正確", re.I)

DEBUG_DIR = "/tmp/vbipay_icon_debug"
_MAX_KEEP = 30
_MAX_ROUNDS = 3

# 枚举可见图标：尺寸过滤掉整块弹窗/按钮，只留图标本体；
# 记录 src/bg/alt/text 摘要供 prompt 辅助识别（emoji 类图标是文本节点）
_COLLECT_JS = r"""() => {
  const vis = e => {
    if (!e || e.offsetWidth <= 0 || e.offsetHeight <= 0) return false;
    const cs = getComputedStyle(e);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') return false;
    const r = e.getBoundingClientRect();
    return r.width >= 14 && r.height >= 14 && r.width <= 260 && r.height <= 260
           && r.x >= -4 && r.y >= -4;
  };
  const sel = 'img, svg, canvas, [class*="icon"], [class*="Icon"], ' +
              '[class*="img"], [class*="Img"], [style*="background-image"]';
  const nodes = [...document.querySelectorAll(sel)].filter(vis);
  const out = nodes.map(e => {
    const r = e.getBoundingClientRect(), cs = getComputedStyle(e);
    let cls = '';
    try { cls = (typeof e.className === 'string' ? e.className :
                 (e.className && e.className.baseVal) || '').slice(0, 80); } catch (x) {}
    return {
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
      cx: Math.round(r.x + r.width / 2), cy: Math.round(r.y + r.height / 2),
      tag: (e.tagName || '').toLowerCase(), cls: cls,
      src: (e.currentSrc || e.src || '').slice(0, 160),
      bg: (cs.backgroundImage || '').slice(0, 160),
      alt: (e.alt || '').slice(0, 30),
      txt: (e.textContent || '').trim().slice(0, 30)
    };
  });
  return JSON.stringify({icons: out, w: innerWidth, h: innerHeight,
                         body: (document.body ? document.body.innerText : '').slice(0, 500)});
}"""

_AI_PROMPT = (
    "这是 VBiPay 红包领取页的「图标顺序点击」验证截图（宽{w} 高{h}像素，坐标与图像像素一致）。\n"
    "截图上每个候选图标都被红色方框框住，框左上角有红色数字编号。\n"
    "页面上有「请依次点击：」提示，其后跟着一组小图标（题目区），表示要求依次点击的图标顺序；"
    "题目区的图标本身不需要点击，请忽略。\n"
    "请在其余候选图标中找出与题目顺序一致的图标，按题目顺序输出它们的编号。\n"
    "候选编号摘要（编号: 标签/文字/图片特征）：{summary}\n"
    "只输出 JSON：{\"order\":[编号,编号,...]}；无法确定输出 {\"order\":[]}。"
)


def dedupe_icons(icons: list[dict]) -> list[dict]:
    """按中心点聚类去重（div 包 img 会重复），小面积优先（内层 img 更准）。"""
    out: list[dict] = []
    for it in sorted(icons, key=lambda a: a.get("w", 0) * a.get("h", 0)):
        cx, cy = it.get("cx", 0), it.get("cy", 0)
        if any(abs(cx - b.get("cx", 0)) < 16 and abs(cy - b.get("cy", 0)) < 16
               for b in out):
            continue
        out.append(it)
    # 位置排序：从上到下、从左到右，编号稳定
    out.sort(key=lambda a: (a.get("cy", 0) // 24, a.get("cx", 0)))
    return out


def annotate(shot: bytes, icons: list[dict]) -> bytes | None:
    """整页截图上给每个图标画红框+编号，返回 PNG bytes。"""
    try:
        from PIL import Image, ImageDraw
        im = Image.open(BytesIO(shot)).convert("RGB")
        d = ImageDraw.Draw(im)
        for i, it in enumerate(icons, 1):
            x, y, w, h = it.get("x", 0), it.get("y", 0), it.get("w", 0), it.get("h", 0)
            label = str(i)
            bw = 9 * len(label) + 8
            d.rectangle([x, y, x + w, y + h], outline=(255, 0, 0), width=2)
            d.rectangle([x, y, x + bw, y + 15], fill=(220, 0, 0))
            d.text((x + 3, y + 1), label, fill=(255, 255, 255))
        buf = BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()
    except Exception as e:
        log.warning("图标验证截图标注失败: %s", type(e).__name__)
        return None


def _summary(icons: list[dict]) -> str:
    parts = []
    for i, it in enumerate(icons, 1):
        bits = [it.get("tag", ""), it.get("txt", ""), it.get("alt", "")]
        src = it.get("src") or it.get("bg") or ""
        if src and "data:" not in src:
            bits.append(src.rsplit("/", 1)[-1][:26])
        parts.append(f"{i}:{'/'.join(b for b in bits if b)[:34] or '?'}")
    return " | ".join(parts[:40])


def parse_order(data, n: int) -> list[int]:
    """AI 返回 → 合法且去重的编号列表（1-based，越界/非整数丢弃）。"""
    if not isinstance(data, dict):
        return []
    raw = data.get("order", data.get("orders", data.get("seq")))
    if isinstance(raw, str):
        raw = re.findall(r"\d+", raw)
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for v in raw:
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if 1 <= i <= n and i not in out:
            out.append(i)
    return out


async def _dump(page, icons, shot, annotated, data, text, tag):
    """留现场供下一轮按真实 DOM 精修；任何失败都调用，绝不抛出。"""
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        ts = time.strftime("%m%dT%H%M%S")
        base = f"{DEBUG_DIR}/{ts}-{tag}"
        if annotated or shot:
            with open(base + ".png", "wb") as f:
                f.write(annotated or shot)
        with open(base + ".json", "w", encoding="utf-8") as f:
            json.dump({"icons": icons, "ai": data, "text": (text or "")[:600]},
                      f, ensure_ascii=False, indent=1)
        files = sorted(os.listdir(DEBUG_DIR))
        for old in files[:-_MAX_KEEP * 2]:
            try:
                os.remove(os.path.join(DEBUG_DIR, old))
            except OSError:
                pass
        log.info("🎯 图标验证现场已留存: %s", base)
    except Exception as e:
        log.warning("图标验证现场留存失败: %s", type(e).__name__)


async def _click_sequence(page, icons: list[dict], order: list[int]):
    """拟人依次点击：坐标微抖 + 随机间隔，避免机械轨迹被判机器人。"""
    for n in order:
        it = icons[n - 1]
        x = it.get("cx", 0) + random.uniform(-3.5, 3.5)
        y = it.get("cy", 0) + random.uniform(-3.5, 3.5)
        try:
            await asyncio.wait_for(page.mouse.click(x, y), 2)
        except Exception:
            pass
        await asyncio.sleep(random.uniform(0.12, 0.28))


async def _click_confirm(page) -> bool:
    """点「确定」提交验证。优先文本精确匹配，兜底坐标/按钮。"""
    try:
        btn = page.get_by_text(
            re.compile(r"^\s*(确定|確認|確 定|确定|OK|提交|確認送出)\s*$")
        ).filter(visible=True).first
        if await asyncio.wait_for(btn.count(), 2):
            await asyncio.wait_for(btn.click(timeout=700), 1.5)
            return True
    except Exception:
        pass
    return False


async def _observe(page) -> str:
    try:
        return await asyncio.wait_for(page.evaluate(
            "() => document.body ? document.body.innerText : ''"), 3)
    except Exception:
        return ""


async def solve_icon_order(page, tm: dict, ai_ask, mark, *, rounds: int = _MAX_ROUNDS) -> bool:
    """解一道（或多道连续）图标顺序验证。True=验证消失，可继续等领取回执。"""
    for rnd in range(1, rounds + 1):
        try:
            raw = await asyncio.wait_for(page.evaluate(_COLLECT_JS), 3)
            info = json.loads(raw)
        except Exception as e:
            log.warning("图标验证 DOM 采集失败: %s", type(e).__name__)
            await _dump(page, [], b"", None, None, "", f"collect-{rnd}")
            return False
        icons = dedupe_icons(info.get("icons", []))
        body = info.get("body", "")
        if len(icons) < 2:
            # 弹窗可能还在渲染：短等后重试，别在第一帧就放弃
            if rnd < rounds:
                await asyncio.sleep(0.5)
                continue
            await _dump(page, icons, b"", None, {"error": "too_few_icons"}, body,
                        f"few-{rnd}")
            return False
        try:
            shot = await asyncio.wait_for(page.screenshot(), 3)
        except Exception:
            shot = b""
        annotated = annotate(shot, icons) if shot else None
        if not annotated:
            await _dump(page, icons, shot, None, {"error": "annotate"}, body, f"shot-{rnd}")
            return False
        prompt = (_AI_PROMPT.replace("{w}", str(info.get("w", 420)))
                            .replace("{h}", str(info.get("h", 780)))
                            .replace("{summary}", _summary(icons)))
        try:
            data = await asyncio.wait_for(ai_ask(annotated, prompt), 12)
        except Exception as e:
            log.warning("图标验证视觉识别失败: %s", type(e).__name__)
            data = None
        order = parse_order(data, len(icons))
        log.info("🎯 图标验证第%d轮: 候选%d个 AI顺序=%s", rnd, len(icons), order)
        if not order:
            await _dump(page, icons, shot, annotated, data, body, f"noorder-{rnd}")
            # 未识别出来：等页面自动换题再试，不瞎点
            await asyncio.sleep(0.6)
            continue
        mark(tm, "icon_challenge")
        await _click_sequence(page, icons, order)
        await _click_confirm(page)
        # 观测：验证消失=通过；失败文案=换题；超时=留现场
        for _ in range(14):
            await asyncio.sleep(0.25)
            text = await _observe(page)
            if ICON_FAIL_RE.search(text) and ICON_CHALLENGE_RE.search(text):
                break
            if not ICON_CHALLENGE_RE.search(text):
                mark(tm, "icon_verified")
                log.info("✅ 图标顺序验证通过（第%d轮）", rnd)
                return True
        await _dump(page, icons, shot, annotated, data, await _observe(page),
                    f"retry-{rnd}")
    return False
