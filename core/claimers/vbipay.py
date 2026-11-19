"""VBiPay: signed WebView fast path, bot fallback and bounded page state machine.

Only explicit receipt text confirms success. Version notices are dismissed;
expired login state requests fresh Telegram initData. Verification is bounded
and unknown challenge types fail explicitly instead of clicking blindly.
"""
import asyncio
import base64
import json
import logging
import math
import random
import re
import time

from urllib.parse import urlsplit, parse_qs

from telethon import events
from telethon.tl import functions, types

from core.browser import PAGE_SEMAPHORE
from core.buttons import btn_type, btn_url
from .base import ClaimResult, derive_error_reason
from .vbipay_icon import ICON_CHALLENGE_RE, solve_icon_order

log = logging.getLogger("core.vbipay")

# 页面/回执里的金额：数字 + 币种（U/USDT/CNY/TRX 等）
_AMOUNT_RE = re.compile(r"([\d]+\.?\d*)\s*(USDT|TRX|CNY|U|RMB|元)", re.IGNORECASE)
# 领取前置条件：页面要求先关注该频道，否则不发放红包
_VB_REQUIRED_CHANNEL = "vbqb_hub"
# 滑块通过后 SDK 是「隐藏」拼图元素而非移除，count()>0 会被残留元素骗到——必须按可见性判断
_SLIDER_VISIBLE_JS = ("() => [...document.querySelectorAll('#aliyunCaptcha-img')]"
                      ".some(e => { if (e.offsetWidth <= 0 || e.offsetHeight <= 0) return false;"
                      " const cs = getComputedStyle(e);"
                      " if (cs.visibility === 'hidden' || cs.display === 'none') return false;"
                      " return e.complete && e.naturalWidth > 0; })")


# VBiPay 专用 Playwright driver（与 core.browser._shared_pw 隔离：
# 主 driver 挂 70+ 常驻浏览器，指令 stall 时独立启动的浏览器会被拖死）
_vb_pw = None
_vb_pw_lock: asyncio.Lock | None = None

# 指纹实现版本：改 core/fingerprint.py 的算法后 +1，旧实例缓存自动作废
_FP_BUILD = 3

# 单次领取的总预算（含排队等锁）：任何阶段卡死都必须在此时间内自愈复位，
# 绝不影响下一个红包。常量化以便回归测试用打小值验证卡死恢复。
_CLAIM_TOTAL_S = 75
_CLAIM_INNER_S = 70


async def _vbipay_pw():
    global _vb_pw, _vb_pw_lock
    if _vb_pw_lock is None:
        _vb_pw_lock = asyncio.Lock()
    async with _vb_pw_lock:
        if _vb_pw is None:
            from playwright.async_api import async_playwright
            _vb_pw = await async_playwright().start()
        return _vb_pw


def _find_slider_gap(bg, piece):
    """阿里云拼图缺口检测（bg/piece 为已解码的 cv2 图像数组）。
    主：轮廓形状匹配 matchShapes（缺口外形=拼图块剪影，不受背景亮度影响，
    亮色天空背景也不会找错）；兜底：列亮度分段（暗背景图有效）。
    返回 (拼图块应移动的自然像素位移, 调试串)；失败 (None, 原因)。
    cv2/numpy 懒加载（仅滑块出现时才引入，省常驻内存）。"""
    import numpy as np
    import cv2
    if (bg is None or piece is None or piece.ndim != 3
            or piece.shape[2] != 4):
        return None, "图片解码失败"
    a = piece[:, :, 3]
    amask = (a > 30).astype(np.uint8) * 255
    cnts, _ = cv2.findContours(amask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None, "拼图块无透明通道"
    pc = max(cnts, key=cv2.contourArea)
    px0, py0, pw, ph = cv2.boundingRect(pc)

    # 主：背景 Canny 边缘 → 找尺寸相近轮廓 → matchShapes 比形状。
    # 雪山/湖面等低对比亮背景 Canny 会漏边，加 CLAHE 增强后再多跑两档阈值。
    gray = cv2.cvtColor(bg[:, :, :3], cv2.COLOR_BGR2GRAY)
    try:
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gray)
    except Exception:
        clahe = gray
    bestc = None
    band_best = None  # 缺口纵向必与拼图块一致（SDK 只做水平位移），带内候选放宽形状分
    for src, t1, t2 in ((gray, 40, 120), (clahe, 20, 60), (clahe, 10, 35)):
        edges = cv2.Canny(src, t1, t2)
        edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        cnts2, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for c2 in cnts2:
            x, y, w, h = cv2.boundingRect(c2)
            if abs(w - pw) <= 18 and abs(h - ph) <= 18 and x > 30:
                d = cv2.matchShapes(pc, c2, cv2.CONTOURS_MATCH_I1, 0)
                if bestc is None or d < bestc[0]:
                    bestc = (d, x, y, w, h)
                if (abs(y - py0) <= 8 and abs(w - pw) <= 14 and abs(h - ph) <= 14
                        and (band_best is None or d < band_best[0])):
                    band_best = (d, x, y, w, h)
        if bestc and bestc[0] < 0.12:
            break
    if bestc and bestc[0] < 0.2:
        d, gx, gy, gw, gh = bestc
        return float(gx - px0), f"形状匹配 d={d:.3f} gap=({gx},{gy},{gw},{gh})"
    # 断边导致形状分偏高：带内（y 与拼图块对齐）候选放宽到 0.65 仍可采信
    # （实测 122524 真缺口 d=0.449 位置精准，被 0.2 阈值误杀）
    if band_best and band_best[0] < 0.65:
        d, gx, gy, gw, gh = band_best
        return float(gx - px0), f"形状匹配(带内宽松) d={d:.3f} gap=({gx},{gy},{gw},{gh})"

    # 兜底2：模板匹配——拼图块边缘在背景边缘图上滑动，找最相似位置。
    # 比 matchShapes 更鲁棒（不依赖完整轮廓提取），适合 Canny 把凹槽
    # 打碎成多段、形状匹配失败的场景。
    try:
        piece_gray = cv2.cvtColor(piece[:, :, :3], cv2.COLOR_BGR2GRAY)
        piece_edges = cv2.Canny(piece_gray, 40, 120)
        piece_edges[amask == 0] = 0  # 只保留拼图块区域边缘
        template = piece_edges[py0:py0 + ph, px0:px0 + pw]
        edges_g = cv2.morphologyEx(cv2.Canny(clahe, 20, 60), cv2.MORPH_CLOSE,
                                   np.ones((3, 3), np.uint8))
        res = cv2.matchTemplate(edges_g, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        # 与形状匹配一致的 x>30 过滤：缺口必在左起 30px 之后，
        # 否则会把拼图块的「初始位置」误当缺口（实测 x=2 原地空拖被判 fail）
        if max_val > 0.25 and max_loc[0] > 30:
            return float(max_loc[0] - px0), f"模板匹配 val={max_val:.3f} x={max_loc[0]}"
    except Exception as _e:
        pass

    # 亮度法兜底已废弃：实测零胜率（亮段经常只是背景高光/缺口左半，
    # 中点公式系统性偏位，到位也被 SDK 拒）。匹配不上就换图，不瞎拖。
    return None, (f"形状分不足(best d={bestc[0]:.3f})" if bestc else "无轮廓候选")


def _dump_gap_debug(bg, piece, dbg):
    """缺口检测失败时留存现场图到 /tmp/vbipay_gap_debug（保留最近 40 张），
    便于事后归因区分「过渡渲染半帧 / 图片加载错误 / 算法不适配」。"""
    try:
        import cv2
        import os
        import time as _t
        d = "/tmp/vbipay_gap_debug"
        os.makedirs(d, exist_ok=True)
        ts = _t.strftime("%m%d_%H%M%S")
        if bg is not None:
            cv2.imwrite(f"{d}/{ts}_bg.png", bg)
        if piece is not None:
            cv2.imwrite(f"{d}/{ts}_piece.png", piece)
        with open(f"{d}/{ts}_reason.txt", "w", encoding="utf-8") as f:
            f.write(dbg)
        for old in sorted(os.listdir(d))[:-45]:
            try:
                os.remove(os.path.join(d, old))
            except OSError:
                pass
    except Exception:
        pass


def _fetch_img_bytes(src: str, ua: str = "Mozilla/5.0"):
    """从 img.src 取图字节：data: 直接解码；http(s) 由服务端直连 CDN 拉取。
    （验证失败刷新后图片会变成跨域 URL，canvas 回读会被污染，须走网络取。）
    ua 传本账号指纹 UA：与页内请求特征一致，避免 CDN 侧 UA 分裂。"""
    try:
        if src.startswith("data:"):
            return base64.b64decode(src.split(",", 1)[1])
        if src.startswith("http"):
            import urllib.request
            req = urllib.request.Request(src, headers={"User-Agent": ua})
            return urllib.request.urlopen(req, timeout=8).read()
    except Exception:
        return None
    return None


# —— 千问视觉兜底（复用 webapp 的 VISION_* 配置）——
# 只在 OpenCV/文本规则连败后触发，正常路径零开销；任何失败都降级回原有逻辑。
_ai_client = None
_ai_client_tried = False


def _ai_vision_client():
    global _ai_client, _ai_client_tried
    if _ai_client is not None or _ai_client_tried:
        return _ai_client
    _ai_client_tried = True
    from core.config import config
    if not getattr(config, "vision_api_key", ""):
        return None
    try:
        from openai import AsyncOpenAI
    except ImportError:
        return None
    _ai_client = AsyncOpenAI(api_key=config.vision_api_key,
                             base_url=config.vision_base_url, timeout=12.0)
    return _ai_client


async def _ai_ask(image_png: bytes, prompt: str) -> dict | None:
    """调千问视觉模型，返回解析出的 JSON dict；任何失败返回 None（调用方降级）。"""
    client = _ai_vision_client()
    if client is None:
        return None
    from core.config import config
    b64 = base64.b64encode(image_png).decode()
    try:
        resp = await client.chat.completions.create(
            model=config.vision_model,
            messages=[{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": prompt}]}],
            max_tokens=120, temperature=0.0,
            extra_body={"enable_thinking": False})
        text = resp.choices[0].message.content or ""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
        m = re.search(r"\{.*\}", text, re.DOTALL)
        return json.loads(m.group()) if m else None
    except Exception as e:
        log.info(f"🤖 千问调用失败: {type(e).__name__}: {e}")
        return None


_AI_GAP_PROMPT = (
    "这是滑块验证码的背景图（宽{w}px 高{h}px），图上叠加了红色竖直标尺线，"
    "每20像素一条，顶部有红色大号数字标注该线x坐标。\n"
    "左侧那个清晰的拼图块是待拖动的图块本体，不是缺口，请忽略。\n"
    "请找到背景中另一个拼图形状的空白凹口（白色半透明、边缘有阴影），"
    "读出该凹口**左边缘**最接近的标尺线x坐标。\n"
    "只输出JSON：{{\"x\": 数字}}；无法确定输出{{\"x\": -1}}。")


def _piece_origin(piece):
    """拼图块 alpha 包围盒 (px0, py0, pw, ph)；无效返回 None。"""
    import numpy as np
    import cv2
    if piece is None or piece.ndim != 3 or piece.shape[2] != 4:
        return None
    amask = (piece[:, :, 3] > 30).astype(np.uint8) * 255
    cnts, _ = cv2.findContours(amask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    return cv2.boundingRect(max(cnts, key=cv2.contourArea))


async def _ai_find_gap(bg, px0: int, pw: int):
    """OpenCV 连败后的千问兜底：背景图叠加标尺线后问缺口左边缘 x。
    返回自然像素位移（gx - px0）或 None。闭环校正可容忍 ±60px 初值误差，
    所以 AI 只需大致定位（实测误差 4~14px，一条闭环即收敛）。"""
    import cv2
    h, w = bg.shape[:2]
    ann = bg[:, :, :3].copy()
    for x in range(20, w, 20):
        cv2.line(ann, (x, 0), (x, h), (0, 0, 255), 1)
        # 大号数字：实测小字（0.28）模型读不准会反复输出同一坐标
        cv2.putText(ann, str(x), (max(0, x - 11), 16),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 255), 1)
    ok, buf = cv2.imencode(".png", ann)
    if not ok:
        return None
    t0 = time.time()
    data = await _ai_ask(buf.tobytes(), _AI_GAP_PROMPT.format(w=w, h=h))
    if not data:
        return None
    try:
        gx = int(float(data.get("x", -1)))
    except (TypeError, ValueError):
        return None
    if not (30 < gx <= w - pw):
        log.info(f"🤖 千问缺口坐标不可信: x={gx}（图宽{w}，拼图宽{pw}）")
        return None
    log.info(f"🤖 千问兜底: 缺口左缘 x={gx}（耗时 {time.time() - t0:.1f}s）")
    return float(gx - px0)


_AI_PAGE_PROMPT = (
    "这是 VBiPay 钱包红包领取页的手机截图（宽{w} 高{h}像素，坐标与图像像素一致）。\n"
    "判断页面状态，只输出 JSON（四选一）：\n"
    "{{\"action\":\"claim\",\"x\":数字,\"y\":数字}} — 有可点击的领取红包按钮"
    "（如「点击开启/開/领取红包」），给按钮中心坐标\n"
    "{{\"action\":\"dismiss\",\"x\":数字,\"y\":数字}} — 有版本更新/公告/弹窗遮挡，"
    "给关闭控件（×/稍后再说/我知道了）中心坐标\n"
    "{{\"action\":\"terminal\",\"note\":\"一句话原因\"}} — 红包已抢完/已过期/已领取过\n"
    "{{\"action\":\"unknown\"}} — 无法判断或页面仍在加载")


async def _ai_page_judge(page):
    """观测静默期的千问页面裁判：识别规则未覆盖的按钮/更新弹窗/终态。
    返回 (action, x, y, note) 或 None。"""
    try:
        shot = await asyncio.wait_for(page.screenshot(), 3)
    except Exception:
        return None
    vp = page.viewport_size or {"width": 420, "height": 780}
    data = await _ai_ask(shot, _AI_PAGE_PROMPT.format(w=vp["width"], h=vp["height"]))
    if not data:
        return None
    action = str(data.get("action", ""))
    note = str(data.get("note", ""))[:80]
    try:
        x = int(float(data.get("x", 0)))
        y = int(float(data.get("y", 0)))
    except (TypeError, ValueError):
        x = y = 0
    if action in ("claim", "dismiss"):
        if not (0 < x < vp["width"] and 0 < y < vp["height"]):
            return None
    elif action != "terminal":
        return None
    return action, x, y, note


# 领取按钮渲染瞬间自动点击（MutationObserver，<50ms），不等 Python 轮询。
# 点击后置 window.__vbAutoClicked，驱动循环读取并计入 tm["clicked"]，
# 保证详情页防误报等基于 clicked 的判定语义不变。
_AUTO_CLICK_JS = """() => {
  if (window.__vbAutoClickArmed) return;
  window.__vbAutoClickArmed = true;
  const RE = /^(点击开启|點擊開啟|開|开|抢红包|搶紅包|领取红包|領取紅包|领取|領取)$/;
  const scan = () => {
    if (window.__vbAutoClicked) return;
    for (const e of document.querySelectorAll('button,[role="button"],a,div,span')) {
      if (!e.offsetWidth || !e.offsetHeight) continue;
      const t = (e.textContent || '').trim();
      if (t.length > 4 || !RE.test(t)) continue;
      const cs = getComputedStyle(e);
      if (cs.visibility === 'hidden' || cs.display === 'none'
          || cs.pointerEvents === 'none') continue;
      window.__vbAutoClicked = Date.now();
      e.click();
      return;
    }
  };
  new MutationObserver(scan).observe(document.documentElement,
    {childList: true, subtree: true});
  scan();
}"""

# 单轮观测合并为一次 evaluate：正文 + 滑块可见性 + 自动点击标记，
# 省掉每轮 2-3 次独立 RPC 往返（极速路径每 100ms 一轮，开销可观）。
_OBSERVE_JS = """() => {
  const t = document.body ? document.body.innerText : '';
  const vis = e => { if (!e || e.offsetWidth <= 0 || e.offsetHeight <= 0) return false;
    const cs = getComputedStyle(e);
    if (cs.visibility === 'hidden' || cs.display === 'none') return false;
    return e.complete && e.naturalWidth > 0; };
  const sl = [...document.querySelectorAll('#aliyunCaptcha-img')].some(vis);
  return JSON.stringify({t: t.slice(0, 3000), s: sl,
                         c: window.__vbAutoClicked || 0});
}"""


# 页面加载前注入 Telegram WebApp 桥接模拟：SPA 会检测 window.Telegram.WebApp，
# 裸浏览器没有该对象会降级渲染成官网首页。initData 从 URL hash 的 tgWebAppData 解析。
_TG_WEBAPP_EMULATE_JS = """() => {
  try {
    const m = window.location.hash.match(/tgWebAppData=([^&]*)/);
    const initData = m ? decodeURIComponent(m[1]) : '';
    const qs = new URLSearchParams(initData);
    let user = null;
    try { user = JSON.parse(qs.get('user') || 'null'); } catch (e) {}
    const vp = { setText(){}, show(){}, hide(){}, onClick(){}, offClick(){},
                 enable(){}, disable(){}, showProgress(){}, hideProgress(){} };
    window.Telegram = { WebApp: {
      initData: initData,
      initDataUnsafe: {
        query_id: qs.get('query_id'), user: user,
        start_param: qs.get('start_param') || new URLSearchParams(window.location.hash.slice(1)).get('tgWebAppStartParam'),
        auth_date: Number(qs.get('auth_date') || 0),
        signature: qs.get('signature') || '',
        hash: qs.get('hash') || '',
      },
      version: '9.6', platform: 'android', colorScheme: 'light',
      themeParams: {}, isExpanded: true, isActive: true,
      viewportHeight: window.innerHeight, viewportStableHeight: window.innerHeight,
      headerColor: '#ffffff', backgroundColor: '#ffffff',
      isClosingConfirmationEnabled: false,
      ready(){}, expand(){}, close(){}, confirm(){},
      enableClosingConfirmation(){}, disableClosingConfirmation(){},
      setHeaderColor(){}, setBackgroundColor(){},
      openLink(u){ window.open(u, '_blank'); },
      openTelegramLink(u){}, openInvoice(u, cb){ if (cb) cb({status: 'cancelled'}); },
      showPopup(){}, showAlert(m){ console.log('alert', m); }, showConfirm(m, cb){ if (cb) cb(true); },
      requestWriteAccess(cb){ if (cb) cb(true); },
      requestContact(cb){ if (cb) cb(false); },
      MainButton: vp, BackButton: { show(){}, hide(){}, onClick(){}, offClick(){} },
      SettingsButton: { show(){}, hide(){}, onClick(){}, offClick(){} },
      HapticFeedback: { impactOccurred(){}, notificationOccurred(){}, selectionChanged(){} },
      CloudStorage: { setItem(k,v,cb){ if (cb) cb(null,true); },
                      getItem(k,cb){ if (cb) cb(null,''); },
                      getItems(k,cb){ if (cb) cb(null,{}); },
                      removeItem(k,cb){ if (cb) cb(null,true); },
                      getKeys(cb){ if (cb) cb(null,[]); } },
    }};
    // 原生客户端桥接（telegram-web-app.js 会检测）
    window.TelegramWebviewProxy = { postEvent(){}, };
    // VBiPay App 内嵌 webview 桥接存根（页面环境检测 ze()||Le() 用）
    window.flutter_inappwebview = { callHandler(){ return Promise.resolve(null); } };
  } catch (e) { console.error('tg-emulate error', e); }
}"""


def _load_fingerprint(key: str):
    """取账号指纹档案。core.fingerprint 单独改过时按 mtime 自刷新：
    claimers 热重载只重执行本文件，sys.modules 里旧的 fingerprint 模块
    不会自动失效，不加这层就得重启进程才能生效。"""
    try:
        import importlib
        import pathlib

        import core.fingerprint as fpm

        mtime = pathlib.Path(fpm.__file__).stat().st_mtime
        if getattr(fpm, "_FP_MTIME", None) != mtime:
            fpm = importlib.reload(fpm)
            fpm._FP_MTIME = mtime
        return fpm.profile_for_key(key)
    except Exception:
        from core.fingerprint import profile_for_key
        return profile_for_key(key)


class VbipayClaimer:
    """VBiPay 网页领取器。极速路径复用调度方预启动的账号浏览器
    （webapp 同款模式，省 ~2s 冷启动）；共享浏览器掉线或建 context
    失败时回退独立启动 Chromium（见 _do_claim_page）。"""

    def __init__(self, client, browser):
        self.client = client
        self.browser = browser
        # 同一账号串行：事件按 bot_id 过滤，但浏览器页/DM 回执仍可能串包
        self._claim_lock = asyncio.Lock()
        # 关注状态缓存：已确认关注后不再每次领取都查一遍（省一次 API 往返）
        self._follow_ok = False
        # 共享浏览器半死（is_connected 报活但调用挂起）时置位：
        # 进程内不再尝试复用，直接独立启动（实测挂起 40s 耗尽全部预算）
        self._shared_browser_bad = False
        # 本账号的稳定浏览器指纹（惰性派生，见 _fingerprint）
        self._fp = None

    def _fingerprint(self) -> dict:
        """本账号的稳定指纹档案：以 Telethon 会话串为种子确定性派生，
        同账号跨重启不变、不同账号互异（指纹隔离，拆散设备集群特征）。
        热重载是就地补丁旧类，旧实例没有 _fp 属性，走 getattr 兜底重建。"""
        fp = getattr(self, "_fp", None)
        # 指纹实现版本：升级后旧实例的缓存自动作废并重算（热重载不改实例属性）
        if fp is None or getattr(self, "_fp_build", None) != _FP_BUILD:
            key = ""
            try:
                saved = self.client.session.save()
                if isinstance(saved, str):
                    key = saved
            except Exception:
                pass
            if not key:
                # 测试/异常场景：退化为对象标识（同进程内稳定即可）
                key = f"anon:{id(self.client)}"
            fp = _load_fingerprint(key)
            log.info("VBiPay 指纹档案: %s", fp["label"])
            self._fp = fp
            self._fp_build = _FP_BUILD
        return fp

    @staticmethod
    def _mark(tm: dict, stage: str):
        tm["step"] = stage
        trace = tm.setdefault("trace", [])
        if not trace or trace[-1]["stage"] != stage:
            trace.append({"stage": stage, "elapsed_ms": max(0, int(
                (time.time() - tm.get("detect", time.time())) * 1000))})
        # Deliberately omit URLs, initData, page text and account credentials.
        log.info("VBiPay stage=%s", stage)

    async def claim(self, start_param: str, tm: dict,
                    bot_username: str = "VbiPayBot") -> ClaimResult:
        tm["mode"] = "vbipay"
        tm["trace"] = []
        self._mark(tm, "queue_account")
        for key in ("clicked", "claim_clicks", "challenge_failed", "fail_reason", "slider_debug"):
            tm.pop(key, None)
        # Includes lock acquisition: queued packets must not wait indefinitely.
        try:
            async with asyncio.timeout(_CLAIM_TOTAL_S):
                async with self._claim_lock:
                    return await asyncio.wait_for(
                        self._claim_locked(start_param, tm, bot_username),
                        _CLAIM_INNER_S)
        except TimeoutError:
            last = tm.get("step", "unknown")
            self._mark(tm, "timeout")
            tm["fail_reason"] = f"领取超时（最后阶段: {last}，未确认到账）"
            return ClaimResult(False, winner="vbipay", retryable=True,
                               error_reason=tm["fail_reason"])
        finally:
            # 无论成功/失败/卡死超时，锁都已随上下文释放、页面资源已在
            # _do_claim_page 的 finally 清理——账号回到可领状态等下一个红包
            log.info("VBiPay 本次领取结束已复位，等待下一个红包（step=%s）",
                     tm.get("step", "unknown"))

    async def _claim_locked(self, start_param: str, tm: dict,
                            bot_username: str) -> ClaimResult:
        try:
            self._mark(tm, "resolve_bot")
            # bot 实体（InputPeer+access_hash）长期有效：按用户名缓存，
            # 省掉每次领取一次 TG API 往返（实测 ~0.2-0.4s）
            bot = getattr(self, "_bot_ent", None)
            if bot is None or getattr(self, "_bot_ent_name", None) != bot_username:
                bot = await asyncio.wait_for(
                    self.client.get_input_entity(bot_username), 10)
                self._bot_ent, self._bot_ent_name = bot, bot_username
            # Direct signed link is the fast path for both normalized startapp forms.
            packet = re.fullmatch(r"(rp_|rpl_)([A-Za-z0-9]+)", start_param)
            if packet:
                self._mark(tm, "direct_link")
                web_url = ("https://mobile.vbipay.com/activity/tg-red-packet/"
                           + ("detail" if packet[1] == "rpl_" else "claim")
                           + "?no=" + packet[2])
            else:
                web_url = await asyncio.wait_for(self._bot_webview(bot, start_param), 12)
            ok, text = await asyncio.wait_for(self._open_and_claim(bot, web_url, tm), 50)
            # A receipt captured after verification wins over a stale SDK failure.
            # Do not submit a second request when the page already confirms funds.
            if (not ok and self._success(text) and not self._terminal(text)
                    and (tm.get("clicked")
                         or not (packet and packet[1] == "rpl_")
                         or self._first_person_receipt(text))):
                # rpl_ 详情页：名单中的他人成功记录不算本人到账，
                # 须本人点击过或第一人称回执才可追认
                ok = True
                tm.pop("challenge_failed", None)
                tm.pop("slider_debug", None)
            # Some legacy /start links only work via the bot-provided WebView.
            # Never submit a second claim after a click or an explicit terminal result.
            if (packet and not ok and not tm.get("clicked")
                    and not self._terminal(text) and not tm.get("challenge_failed")):
                web_url = await asyncio.wait_for(self._bot_webview(bot, start_param), 12)
                ok, text = await asyncio.wait_for(self._open_and_claim(bot, web_url, tm), 45)
            tm["output"] = text[:200]
            if ok:
                tm.pop("fail_reason", None)
                self._mark(tm, "success")
                tm["amount"] = tm.get("api_end", time.time())
                return ClaimResult(True, self._extract_amount(text), "vbipay", retryable=False)
            reason = tm.get("fail_reason") or derive_error_reason(text) or "未确认领取结果"
            tm["fail_reason"] = reason
            if not self._terminal(text) and not tm.get("challenge_failed"):
                # 结果不明：下次领取重新核实关注状态，避免被踢/退订后
                # _follow_ok 缓存过期导致页面静默拒发且无法归因
                self._follow_ok = False
            # A click, a detail page or another recipient's amount is never proof of success.
            return ClaimResult(False, winner="vbipay",
                               retryable=not (self._terminal(text) or tm.get("challenge_failed")),
                               error_reason=reason)
        except TimeoutError:
            last = tm.get("step", "unknown")
            self._mark(tm, "timeout")
            tm["fail_reason"] = f"领取超时（最后阶段: {last}，未确认到账）"
            return ClaimResult(False, winner="vbipay", retryable=True,
                               error_reason=tm["fail_reason"])
        except Exception as exc:
            # Exception strings and WebView URLs may contain signed Telegram credentials.
            log.warning("VBiPay 领取异常: %s", type(exc).__name__)
            tm["fail_reason"] = "领取连接失败（未确认到账）"
            return ClaimResult(False, winner="vbipay", retryable=True,
                               error_reason=tm["fail_reason"])

    async def _bot_webview(self, bot, start_param: str) -> str:
        """Listen before /start; only accept a new button for the requested packet."""
        from core.buttons import iter_buttons
        future = asyncio.get_running_loop().create_future()
        packet_id = start_param.split("_", 1)[-1]
        async def receive(ev):
            for button in iter_buttons(ev.message):
                url = btn_url(button)
                if btn_type(button) in ("webview", "simplewebview", "url") and url:
                    parts = urlsplit(url)
                    if (parts.scheme == "https" and
                            (parts.hostname or "").endswith(".vbipay.com") and
                            packet_id in parse_qs(parts.query).get("no", [])):
                        if not future.done():
                            future.set_result(url)
        builders = (events.NewMessage(from_users=bot), events.MessageEdited(from_users=bot))
        for builder in builders:
            self.client.add_event_handler(receive, builder)
        try:
            await asyncio.wait_for(self.client.send_message(bot, f"/start {start_param}"), 8)
            return await asyncio.wait_for(future, 8)
        finally:
            self.client.remove_event_handler(receive)
            if not future.done():
                future.cancel()

    @staticmethod
    def _terminal(text: str) -> bool:
        # Scope expiration to the packet: version/login warnings also say "expired".
        return bool(re.search(
            r"手慢了|已[抢搶]光|被[抢搶]光|已[领領]完|被[领領]完|已[抢搶]完|"
            r"来晚了|來晚了|已[领領]取过|已領取過|"
            r"(?:红包|紅包).{0,8}(?:过期|過期|结束|結束)|"
            r"^(?:已过期|已過期|未抢到|未搶到)$", text.strip()))

    @staticmethod
    def _success(text: str) -> bool:
        return bool(re.search(r"领取成功|領取成功|已存入|成功领取|成功領取", text))

    @staticmethod
    def _first_person_receipt(text: str) -> bool:
        """第一人称回执（「恭喜您」「您已领取」等）：名单里的他人记录不带主语，
        可用来区分详情页名单与本人的到账确认。"""
        return bool(re.search(
            r"恭喜|您.{0,8}(领取|領取|存入)|你.{0,8}(领取|領取|存入)", text))

    async def _ensure_follow(self) -> None:
        """确保账号已关注 @vbqb_hub：未关注则加入（页面明确要求关注后才发放）。"""
        if self._follow_ok:
            return
        try:
            ent = await asyncio.wait_for(
                self.client.get_entity(_VB_REQUIRED_CHANNEL), timeout=15)
        except Exception as e:
            log.warning(f"VBiPay 解析频道 @{_VB_REQUIRED_CHANNEL} 失败: {e}")
            return
        try:
            await asyncio.wait_for(self.client(functions.channels.GetParticipantRequest(
                channel=ent, participant="me")), timeout=15)
            self._follow_ok = True
            return  # 已关注
        except Exception:
            pass
        try:
            await asyncio.wait_for(self.client(
                functions.channels.JoinChannelRequest(channel=ent)), timeout=15)
            self._follow_ok = True
            log.info(f"VBiPay 已关注 @{_VB_REQUIRED_CHANNEL}（领取前置条件）")
        except Exception as e:
            log.warning(f"VBiPay 关注 @{_VB_REQUIRED_CHANNEL} 失败: {e}")

    async def _open_and_claim(self, bot_entity, webview_url: str, tm: dict) -> tuple[bool, str]:
        """关注前置 → RequestWebView → 打开领取页 → 等「领取」按钮 → 点击 → 等金额结果。"""
        tm["entry_url"] = webview_url
        self._mark(tm, "ensure_follow")
        await asyncio.wait_for(self._ensure_follow(), 20)
        self._mark(tm, "sign_webview")
        # 签名（TG API 往返 ~0.4s）与页面准备（建 ctx/page ~0.3-1s）并行：
        # 签名任务先起飞，_do_claim_page 在 goto 前才等它
        sign_task = asyncio.create_task(self._signed_url(bot_entity, webview_url))
        # 全局并发槽：多个账号同时抢时排队，避免 Chromium 并发过多 CPU 排队变慢
        # 拿槽带超时 + 临界区总超时：playwright transport 断开会让调用永久挂起，
        # 槽位泄漏后全链路无声堵死；超时 cancel 确保槽位释放、有日志可查。
        self._mark(tm, "queue_browser")
        try:
            await asyncio.wait_for(PAGE_SEMAPHORE.acquire(), timeout=8)
        except asyncio.TimeoutError:
            sign_task.cancel()
            log.error("VBiPay 页面并发槽 8s 未释放（疑似泄漏），本次放弃")
            return False, "页面并发槽耗尽"
        try:
            return await asyncio.wait_for(
                self._do_claim_page(bot_entity, sign_task, tm), timeout=50)
        except asyncio.TimeoutError:
            last = tm.get("step", "unknown")
            last_page = tm.get("last_page") or ""
            tm["fail_reason"] = f"页面操作超时（最后阶段: {last}）"
            self._mark(tm, "timeout")
            log.error("VBiPay 页面操作总超时（阶段=%s 页面=%r），已释放并发槽",
                      last, last_page[:80])
            # 带上最后观测到的页面内容：超时不再只留一句「总超时」无法归因
            return False, last_page or "页面操作总超时"
        finally:
            PAGE_SEMAPHORE.release()
            # 页面准备失败导致签名任务没人等：取回异常避免「never retrieved」告警
            if not sign_task.done():
                sign_task.cancel()
            elif not sign_task.cancelled():
                sign_task.exception()

    async def _signed_url(self, bot, url: str) -> str:
        parsed = urlsplit(url)
        numbers = parse_qs(parsed.query).get("no", [])
        if numbers and parsed.path in ("/activity/tg-red-packet/claim",
                                       "/activity/tg-red-packet/detail"):
            # Telegram resolves the app's CURRENT origin. Signing a guessed
            # mobile.vbipay.com URL succeeds even when that hostname is stale.
            payload = base64.urlsafe_b64encode(
                (parsed.path + "?no=" + numbers[0]).encode()).decode().rstrip("=")
            for attempt in range(2):
                app = getattr(self, "_bot_app", None)
                if app is None:
                    response = await asyncio.wait_for(self.client(
                        functions.messages.GetBotAppRequest(
                            app=types.InputBotAppShortName(bot_id=bot, short_name="vpay"),
                            hash=0)), 8)
                    app = response.app
                    self._bot_app = app
                try:
                    response = await asyncio.wait_for(self.client(
                        functions.messages.RequestAppWebViewRequest(
                            peer=bot, app=types.InputBotAppID(id=app.id, access_hash=app.access_hash),
                            platform="android", start_param=payload, write_allowed=False)), 10)
                    return response.url
                except Exception:
                    # 缓存的 BotApp access_hash 可能已失效（小程序更新）：
                    # 清缓存重取一次再签，避免持续「打开领取页失败」直到进程重启
                    self._bot_app = None
                    if attempt == 1:
                        raise
        response = await asyncio.wait_for(self.client(functions.messages.RequestWebViewRequest(
            peer=bot, bot=bot, url=url, platform="android")), 10)
        return response.url

    async def _launch_claim_browser(self):
        # 专用 driver：主共享 driver 挂着全部账号的常驻浏览器，
        # 其 transport stall 会传染 launch/new_context（实测建页面卡死），
        # VBiPay 独立启动走自己的 Playwright 实例，物理隔离。
        global _vb_pw
        from core.browser import config
        kwargs = {"headless": config.headless, "args": [
            "--disable-dev-shm-usage", "--disable-gpu", "--enable-unsafe-swiftshader"]}
        if config.chrome_path:
            kwargs["executable_path"] = config.chrome_path
        last = None
        for _attempt in range(2):
            try:
                driver = await asyncio.wait_for(_vbipay_pw(), 5)
                # Single-process Chromium cannot reliably destroy/recreate isolated
                # contexts. Keep driver sharing, but bound this browser to one claim.
                return await asyncio.wait_for(driver.chromium.launch(**kwargs), 12)
            except Exception as e:
                # driver 进程可能已死（TargetClosedError）：缓存的 _vb_pw 不做死活检查，
                # 销毁重建一次再试（实测共享浏览器掉线后回退路径 0.08s 秒崩）
                last = e
                log.warning("VBiPay 独立浏览器启动失败(%s: %s)，重建 driver 重试",
                            type(e).__name__, str(e)[:60])
                try:
                    if _vb_pw is not None:
                        await asyncio.wait_for(_vb_pw.stop(), 3)
                except Exception:
                    pass
                _vb_pw = None
        raise last

    async def _do_claim_page(self, bot_entity, sign_task, tm: dict) -> tuple[bool, str]:
        self._mark(tm, "create_page")
        # 极速路径：复用调度方预启动的账号浏览器（webapp 同款模式），
        # 省掉每次领取 ~2s 的 Chromium 冷启动；掉线则回退独立启动一次。
        browser = getattr(self, "browser", None)
        # getattr 兜底：热重载是就地补丁旧类、不重建实例，
        # 旧实例没有 __init__ 新增的属性（runner.py 热重载机制）
        own_browser = (getattr(self, "_shared_browser_bad", False)
                       or browser is None
                       or not getattr(browser, "is_connected", lambda: False)())
        if own_browser:
            browser = await asyncio.wait_for(self._launch_claim_browser(), 12)
        # 指纹隔离：每账号一套稳定互异的 UA/视口/屏幕/时区/UA-CH 请求头
        fp = self._fingerprint()
        # context 保温复用：上一单的 ctx 留着（HTTP 缓存/TLS 会话/cookie 全热），
        # 本次只需 new_page（~0.1s），页面加载直接命中缓存——这是
        # 「页面加载→点击」从 ~4s 压到 ~2s 的关键。ctx 失效则重建。
        ctx = getattr(self, "_warm_ctx", None)
        page = None
        if ctx is not None:
            try:
                page = await asyncio.wait_for(ctx.new_page(), 3)
            except Exception:
                log.warning("VBiPay 保温 context 已失效，重建")
                self._warm_ctx = None
                self._warm_browser = None
                ctx = None
        if ctx is None:
            try:
                # 共享浏览器挂起不会抛异常只会干等：4s 快速失败换兜底，
                # 8s 慢失败会把 40s 总预算耗光（实测 create_page 卡死两次）
                ctx = await asyncio.wait_for(
                    browser.new_context(**fp["context"]),
                    8 if own_browser else 4)
            except Exception:
                if own_browser:
                    raise
                # 共享浏览器 context 创建失败/挂起：进程内永久回退独立启动
                self._shared_browser_bad = True
                log.warning("VBiPay 共享浏览器不可用，本次起改用独立 Chromium")
                browser = await asyncio.wait_for(self._launch_claim_browser(), 12)
                own_browser = True
                ctx = await asyncio.wait_for(
                    browser.new_context(**fp["context"]), 8)
            self._warm_ctx = ctx
            self._warm_browser = browser if own_browser else None
        try:
            if page is None:
                page = await asyncio.wait_for(ctx.new_page(), 8)
            page.set_default_timeout(1200)
            # 拦截字体/媒体/统计请求：2 核机器上省下载与排版时间，
            # 领取页与阿里盾 SDK 必需的图/脚本/XHR 全部放行
            async def _block_noise(route):
                try:
                    if route.request.resource_type in ("font", "media"):
                        return await route.abort()
                    u = route.request.url
                    if any(k in u for k in ("umeng", "cnzz", "google-analytics",
                                            "googletagmanager", "/log.gif", "beacon")):
                        return await route.abort()
                except Exception:
                    pass
                # fallback 而非 continue_：测试环境在更底层注册了 mock 路由，
                # continue_ 会绕过它直连真实网络导致离线测试拿不到页面
                return await route.fallback()
            try:
                await asyncio.wait_for(page.route("**/*", _block_noise), 3)
            except Exception:
                pass
            from core.claimers import vbipay_api
            import importlib
            api_module = importlib.reload(vbipay_api)
            use_api = api_module.api_enabled(self.client)
            # add_init_script expects executable code, not an uncalled arrow function.
            # 指纹伪装（WebGL/Canvas/UA-CH/navigator）必须在页面任何脚本之前注入
            await asyncio.wait_for(page.add_init_script(
                fp["init_js"] + "\n(" + _TG_WEBAPP_EMULATE_JS + ")();\n("
                + ("() => {}" if use_api else _AUTO_CLICK_JS) + ")();"), 5)
            # Keep images, scripts and wallet APIs intact; SDK challenges need them.
            # 签名任务与本页准备并行起跑，到导航前才等它（省串行 ~0.4s）
            try:
                url = await asyncio.wait_for(asyncio.shield(sign_task), 20)
            except Exception as e:
                log.warning("VBiPay RequestWebView 失败: %s", type(e).__name__)
                tm["fail_reason"] = "打开领取页失败"
                return False, ""
            tm["webview"] = time.time()
            tm.setdefault("start_sent", tm["webview"])
            # @telegram-apps/sdk 环境检测要求 hash 里有完整启动参数
            if "#tgWebAppData=" in url:
                if "tgWebAppVersion=" not in url:
                    url += "&tgWebAppVersion=8.0&tgWebAppPlatform=android"
                if "tgWebAppThemeParams=" not in url:
                    url += ("&tgWebAppThemeParams=%7B%22bg_color%22%3A%22%23ffffff%22"
                            "%2C%22text_color%22%3A%22%23000000%22%7D")
            self._mark(tm, "navigate")
            await asyncio.wait_for(page.goto(url, wait_until="commit", timeout=10000), 11)
            if not use_api:
                return await asyncio.wait_for(self._drive_page(page, bot_entity, url, tm), 42)
            run_api_strategy = api_module.run_api_strategy
            number = parse_qs(urlsplit(tm.get('entry_url', '')).query).get('no', [''])[0]
            return await asyncio.wait_for(run_api_strategy(
                self, page, tm, number,
                detail_only=urlsplit(tm.get('entry_url', '')).path.endswith('/detail')), 32)
        finally:
            # 页面必关；context/浏览器保温留给下一单（缓存/TLS/cookie 复用）
            try:
                await asyncio.wait_for(page.close(), 3)
            except Exception:
                pass
            # 后台预热：立刻用保温 ctx 加载一次领取站静态资源，
            # 下一单的页面 boot 直接命中热缓存。失败静默，不占领取预算。
            warm = getattr(self, "_warm_ctx", None)
            if warm is not None and tm.get("entry_url"):
                try:
                    asyncio.get_running_loop().create_task(
                        self._prewarm(warm, tm["entry_url"]))
                except Exception:
                    pass

    async def _prewarm(self, ctx, entry_url):
        """领取结束后后台预热保温 context：重开领取站页面，
        让 JS/CSS chunk、TLS 会话、HTTP 缓存保持热态——下一单页面 boot
        直接命中缓存（冷启动 ~4s → 热缓存 ~1.5-2s）。失败静默。"""
        try:
            base = "https://mobile.vbipay.com/activity/tg-red-packet/claim"
            no = parse_qs(urlsplit((entry_url or "").split("#")[0]).query).get(
                "no", [""])[0]
            url = base + ("?no=" + no if no else "")
            async with asyncio.timeout(15):
                p = await asyncio.wait_for(ctx.new_page(), 5)
                try:
                    await asyncio.wait_for(
                        p.goto(url, wait_until="domcontentloaded",
                               timeout=10000), 12)
                    await asyncio.sleep(2.5)  # 等懒加载 chunk 也落地
                finally:
                    try:
                        await asyncio.wait_for(p.close(), 3)
                    except Exception:
                        pass
        except Exception:
            pass

    async def _drive_page(self, page, bot, signed_url: str, tm: dict) -> tuple[bool, str]:
        """Observe → dismiss warning / reauthenticate / verify / claim → confirm.

        No fixed five-second captcha probe on the normal no-challenge path.
        Clicks are edge-triggered: do not spam a button while submission is pending.
        """
        self._mark(tm, "observe_page")
        # 详情页（rpl_）含领取名单：未点击且非第一人称的「成功领取」字样
        # 只是他人记录，不能当本次到账回执
        is_detail = urlsplit(signed_url.split("#")[0]).path.endswith("/detail")
        refreshes = 0
        rounds = 0
        last_click = 0.0
        last_label = None
        verification_grace_until = 0.0
        eval_fails = 0
        idle = 0
        detail_hits = 0
        while True:
            try:
                obs = json.loads(await asyncio.wait_for(
                    page.evaluate(_OBSERVE_JS), 3))
                text, slider = obs.get("t", ""), bool(obs.get("s"))
                eval_fails = 0
            except Exception:
                obs, text, slider = {}, "", False
                eval_fails += 1
                if eval_fails in (5, 30):
                    log.warning("VBiPay 页面观测 evaluate 连续失败 x%d", eval_fails)
            # 留存最后观测：超时/静默时供日志与 DB 归因（09:40 实测 32s 全静默）
            tm["last_page"] = text[:300]
            # JS 自动点击与驱动循环点击同权：计入 clicked，保持防重复提交语义
            if obs.get("c") and not tm.get("clicked"):
                tm["clicked"] = time.time()
                tm["submit"] = tm["clicked"]
                self._mark(tm, "submit")
            if re.search(r"登录.{0,8}(失效|过期)|登入.{0,8}(失效|過期)|登录状态已失效", text):
                if refreshes >= 2:
                    tm["fail_reason"] = "登录状态刷新后仍失效"
                    return False, text
                self._mark(tm, "refresh_login")
                refreshes += 1
                # Reloading the same signed URL can reuse an expired initData.
                fresh_url = await asyncio.wait_for(self._signed_url(bot, tm.get("entry_url", signed_url.split('#')[0])), 11)
                await asyncio.wait_for(page.goto(fresh_url, wait_until="commit", timeout=10000), 11)
                last_label = None
                continue
            if re.search(r"网页.{0,8}(失效|过期)|網頁.{0,8}(失效|過期)|最新版本|新版本", text):
                self._mark(tm, "dismiss_notice")
                if await asyncio.wait_for(self._dismiss_notice(page), 3):
                    await asyncio.sleep(0.08)
                    continue
                # Don't interpret popup expiration as a packet expiration.
                await asyncio.sleep(0.1)
                continue
            if self._success(text):
                if (is_detail and not tm.get("clicked")
                        and not self._first_person_receipt(text)):
                    # 详情页名单上的他人成功记录：继续观察，等按钮或终态
                    await asyncio.sleep(0.1)
                    continue
                # The SPA may render the receipt before the amount. Briefly wait
                # for its amount without weakening the success criterion.
                for _ in range(4):
                    if self._extract_amount(text):
                        break
                    await asyncio.sleep(0.1)
                    refreshed = await asyncio.wait_for(self._body_text(page), 3)
                    if self._success(refreshed):
                        text = refreshed
                self._mark(tm, "success")
                return True, text
            if self._terminal(text):
                self._mark(tm, "packet_terminal")
                return False, text
            # 已领过/已抢完的页面只剩「查看领取详情」：本次未点击过即终态，
            # 快速退出（连续 3 轮确认，避开 SPA 渲染中间态）；
            # 点击过则可能是本人领取后的页面跳转，继续等成功回执
            if not tm.get("clicked") and re.search(r"查看[领領]取详情|查看[领領]取詳情", text):
                detail_hits += 1
                if detail_hits >= 3:
                    tm["fail_reason"] = "红包已领取过或已抢完"
                    self._mark(tm, "packet_terminal")
                    return False, text
            else:
                detail_hits = 0
            # 图标顺序点击验证：DOM 编号 + 千问视觉读顺序 + 拟人依次点击。
            # 与滑块可任意顺序叠加，各自独立计数，共用验证总轮次上限。
            if ICON_CHALLENGE_RE.search(text):
                if time.monotonic() < verification_grace_until:
                    await asyncio.sleep(0.1)
                    continue
                rounds += 1
                if rounds > 6:
                    tm["challenge_failed"] = True
                    tm["fail_reason"] = "连续验证超过6轮（滑块/图标叠加）"
                    return False, text
                self._mark(tm, "icon_challenge")
                try:
                    passed = await asyncio.wait_for(
                        solve_icon_order(page, tm, _ai_ask, self._mark), 22)
                except Exception as e:
                    log.warning("图标顺序验证异常: %s", type(e).__name__)
                    passed = False
                if passed:
                    last_label = None
                    verification_grace_until = time.monotonic() + 0.6
                    self._mark(tm, "verified")
                    await asyncio.sleep(0.1)
                    continue
                tm["challenge_failed"] = True
                tm["fail_reason"] = "图标顺序验证未通过"
                return False, await asyncio.wait_for(self._body_text(page), 3)
            if slider and time.monotonic() < verification_grace_until:
                await asyncio.sleep(0.1)
                continue
            if slider:
                rounds += 1
                if rounds > 3:
                    tm["challenge_failed"] = True
                    tm["fail_reason"] = "连续验证超过3轮"
                    return False, text
                self._mark(tm, "slider")
                passed = await asyncio.wait_for(self._solve_slider(page, tm), 25)
                if passed is None:
                    last_label = None
                    continue
                if passed is not True:
                    tm["challenge_failed"] = True
                    tm["fail_reason"] = "滑块验证未通过"
                    return False, await asyncio.wait_for(self._body_text(page), 3)
                last_label = None
                verification_grace_until = time.monotonic() + 0.6
                self._mark(tm, "verified")
                # Do not click through an actually visible challenge; reobserve first.
                await asyncio.sleep(0.1)
                continue
            button = page.get_by_text(re.compile(r"^(?:点击开启|點擊開啟|開|开|抢红包|搶紅包|领取红包|領取紅包|领取|領取)$")).filter(visible=True).first
            if await asyncio.wait_for(button.count(), 3):
                label = await asyncio.wait_for(button.inner_text(), 3)
                now = time.monotonic()
                # One repeat is allowed after a delay for SDK initialization races.
                clicks = tm.setdefault("claim_clicks", 0)
                if label != last_label or (clicks < 2 and now - last_click > 2):
                    try:
                        await asyncio.wait_for(button.click(timeout=700), 1)
                    except Exception:
                        await asyncio.sleep(0.08)
                        continue
                    tm["clicked"] = time.time()
                    tm["submit"] = tm["clicked"]
                    self._mark(tm, "submit")
                    tm["claim_clicks"] = clicks + 1
                    last_label, last_click = label, now
                    self._mark(tm, "confirm")
            idle += 1
            if idle % 50 == 0:
                # 静默观测心跳：页面白屏/未渲染/被风控页拦截时日志完全无迹可查
                log.info("VBiPay 观测 %.0fs: slider=%s clicked=%s 正文=%r",
                         idle * 0.1, slider, bool(tm.get("clicked")), text[:80])
            # 规则无法识别的页面（改版/更新通知/意外弹窗）：10s 起每 15s 请千问裁判。
            # 仅在未点击领取前启用——点击后等回执走原有逻辑，避免 AI 误点
            if not tm.get("clicked") and idle >= 100 and (idle - 100) % 150 == 0:
                judged = await asyncio.wait_for(_ai_page_judge(page), 16)
                if judged:
                    action, jx, jy, note = judged
                    log.info(f"🤖 千问页面裁判: {action} ({jx},{jy}) {note}")
                    if action == "claim":
                        try:
                            await asyncio.wait_for(page.mouse.click(jx, jy), 2)
                            tm["clicked"] = time.time()
                            tm["submit"] = tm["clicked"]
                            self._mark(tm, "submit")
                            tm["claim_clicks"] = tm.setdefault("claim_clicks", 0) + 1
                        except Exception:
                            pass
                    elif action == "dismiss":
                        # 关更新/公告弹窗，不计入 clicked（不影响防误报语义）
                        try:
                            await asyncio.wait_for(page.mouse.click(jx, jy), 2)
                        except Exception:
                            pass
                    elif action == "terminal":
                        tm["fail_reason"] = note or "页面终态（千问判定）"
                        self._mark(tm, "packet_terminal")
                        return False, text
            await asyncio.sleep(0.1)

    async def _dismiss_notice(self, page) -> bool:
        # Restrict close controls to visible popup/dialog containers; never click
        # an arbitrary [class*=close] in the wallet or reload the version notice.
        popup = page.locator(
            '[role="dialog"], .van-popup, .van-dialog, .el-dialog, .ant-modal, '
            '.uni-popup, .uni-modal, .popup, .modal').filter(
                has_text=re.compile(r"网页|網頁|版本" )).filter(visible=True).last
        if not await asyncio.wait_for(popup.count(), 2):
            return False
        close = popup.locator(
            '.van-popup__close-icon, [aria-label="关闭"], [aria-label="Close"], '
            '[aria-label="close"], .close, .close-icon, [class*="close-icon"]').or_(
                popup.get_by_text(re.compile(r"^[×✕✖✗叉]$"))).filter(visible=True).first
        if not await asyncio.wait_for(close.count(), 2):
            # Some mobile layouts put the X below the popup as a sibling.
            sibling = popup.locator('..').get_by_text(
                re.compile(r"^[×✕✖✗叉]$")).filter(visible=True).first
            if not await asyncio.wait_for(sibling.count(), 2):
                return False
            box = await asyncio.wait_for(popup.bounding_box(), 2)
            x_box = await asyncio.wait_for(sibling.bounding_box(), 2)
            if not (box and x_box and
                    0 <= x_box['y'] - box['y'] - box['height'] <= 120 and
                    abs(x_box['x'] + x_box['width'] / 2 -
                        box['x'] - box['width'] / 2) < box['width'] / 2):
                return False
            close = sibling
        try:
            await asyncio.wait_for(close.click(timeout=500), 1)
            return True
        except Exception:
            return False

    async def _close_version_popup(self, page):
        await asyncio.wait_for(self._dismiss_notice(page), 3)

    @staticmethod
    async def _read_piece_left(page) -> float:
        # 用位置矩形差值读拼图实际视觉位移：SDK 有的实例走 style.left、
        # 有的走 transform（实测 style.left 恒为 0 但拼图确实在动）——rect 两者通吃
        try:
            return await asyncio.wait_for(page.evaluate(
                "() => { const vis = e => { if (!e || e.offsetWidth <= 0"
                " || e.offsetHeight <= 0) return false;"
                " const cs = getComputedStyle(e);"
                " return cs.visibility !== 'hidden' && cs.display !== 'none'; };"
                " let pz = null, bg = null;"
                " for (const e of document.querySelectorAll('#aliyunCaptcha-puzzle'))"
                "   if (vis(e)) { pz = e; break; }"
                " for (const e of document.querySelectorAll('#aliyunCaptcha-img'))"
                "   if (vis(e)) { bg = e; break; }"
                " if (!pz || !bg) return 0;"
                " return pz.getBoundingClientRect().x - bg.getBoundingClientRect().x; }"), 3)
        except Exception:
            return 0.0

    @staticmethod
    async def _slider_move(page, hx, hy, from_x, to_x):
        """拟人拖拽轨迹（对抗行为检测，实测标准 ease-out 被阿里云盾识别）：
        前快后慢的非对称变速 + 低频正弦手颤 + 偶发 1-2px 回退 +
        长距离先过冲 4-12px 再回调（真人最显著特征）。
        轨迹形状不变、节奏压缩：CDP mouse.move 本身有 ~10ms 往返，
        实际事件间隔仍落在真人快滑区间（15-30ms/step，全程 0.3-0.5s）。"""
        dist = to_x - from_x
        if abs(dist) < 1:
            return
        steps = max(5, min(18, int(abs(dist) / 10)))
        overshoot = random.uniform(4, 12) if dist > 60 else 0.0
        pts = []
        for i in range(1, steps + 1):
            t = i / steps
            # 前 70% 走完约 90% 路程，末端明显减速（指数 2.2 比 2.0 更前倾）
            pts.append(from_x + (dist + overshoot) * (1 - (1 - t) ** 2.2))
        if overshoot:
            back = max(2, steps // 4)
            for i in range(1, back + 1):
                pts.append(from_x + dist + overshoot * (1 - i / back))
        n = len(pts)
        for i, cur in enumerate(pts):
            jx = math.sin(i * 0.9) * 0.8
            jy = math.sin(i * 1.3) * random.uniform(0.6, 1.6)
            if 2 < i < n - 2 and random.random() < 0.08:
                cur -= random.uniform(1, 2)  # 偶发微回退
            await asyncio.wait_for(page.mouse.move(hx + cur + jx, hy + jy), 3)
            # 末端步进间隔拉长，模拟到位前的减速确认
            await asyncio.sleep(random.uniform(0.005, 0.016)
                                * (1.5 if i > n * 0.7 else 1.0))

    @staticmethod
    async def _approach_handle(page, hx, hy):
        """拖拽前从手柄左上方随机位置曲线滑入：真人不会瞬移到滑块中心。"""
        sx, sy = hx - random.uniform(80, 200), hy + random.uniform(-60, 30)
        for i in range(1, 4):
            t = i / 3
            await asyncio.wait_for(page.mouse.move(
                sx + (hx - sx) * (1 - (1 - t) ** 2),
                sy + (hy - sy) * t + math.sin(t * 3) * 2), 3)
            await asyncio.sleep(random.uniform(0.005, 0.012))

    async def _solve_slider(self, page, tm: dict):
        """滑块出现则求解。True=通过 / False=出现但失败 / None=未出现（直接出结果）。"""
        await asyncio.wait_for(self._close_version_popup(page), 3)
        # 等 SDK 渲染图片：轮询就绪即走（固定 0.8s 纯浪费）
        for _ in range(16):
            try:
                if await asyncio.wait_for(page.evaluate(
                        "() => { const vis = e => e && e.offsetWidth > 0"
                        " && e.offsetHeight > 0;"
                        " const bg = [...document.querySelectorAll('#aliyunCaptcha-img')]"
                        "   .find(vis);"
                        " const pz = [...document.querySelectorAll('#aliyunCaptcha-puzzle')]"
                        "   .find(vis);"
                        " return !!(bg && pz && bg.complete && bg.naturalWidth"
                        "   && pz.complete && pz.naturalWidth); }"), 3):
                    break
            except Exception:
                pass
            await asyncio.sleep(0.1)

        need_refresh = False
        det_retried = False
        ai_tried = False  # 每题只兜底一次（OpenCV 连败后），避免每题都付 AI 延迟
        attempt = 0        # 只统计「换题重来」次数；等半帧/同题重拍不计入
        slider_no = 0
        blank_waits = 0
        shot_fails = 0
        while attempt < 4:
            if need_refresh:
                # 仅在题目渲染完整但检测/验证失败时才刷新换题；
                # 元素未就绪时不点（点击会重置图片加载，越点越慢，越刷越不就绪）
                try:
                    old_src = await asyncio.wait_for(page.evaluate(
                        "() => (document.querySelector('#aliyunCaptcha-img')||{}).src || ''"), 3)
                    await asyncio.wait_for(page.click("#aliyunCaptcha-btn-refresh", timeout=2000), 3)
                    for _ in range(24):
                        await asyncio.sleep(0.1)
                        cur = await asyncio.wait_for(page.evaluate(
                            "() => (document.querySelector('#aliyunCaptcha-img')||{}).src || ''"), 3)
                        if cur and cur != old_src:
                            break
                except Exception:
                    pass
                det_retried = False  # 新题允许先同题重拍一次再判死
                ai_tried = False     # 新题恢复一次千问兜底机会

            geom = None
            for _ in range(20):  # 最多等 1.6s（80ms 密轮询）：SDK 正常 <1s 渲染
                try:
                    geom = await asyncio.wait_for(page.evaluate("""() => {
                      const pick = sel => [...document.querySelectorAll(sel)]
                        .find(e => { if (e.offsetWidth <= 0 || e.offsetHeight <= 0) return false;
                          const cs = getComputedStyle(e);
                          return cs.visibility !== 'hidden' && cs.display !== 'none'; });
                      const bg = pick('#aliyunCaptcha-img');
                      const pz = pick('#aliyunCaptcha-puzzle');
                      const sl = pick('#aliyunCaptcha-sliding-slider');
                      if (!bg || !pz || !sl) return null;
                      if (!bg.complete || !bg.naturalWidth
                          || !pz.complete || !pz.naturalWidth) return null;
                      const r = el => { const q = el.getBoundingClientRect();
                        return {x: q.x, y: q.y, w: q.width, h: q.height}; };
                      const bgR = r(bg), slR = r(sl);
                      if (bgR.w < 50 || bgR.h < 30 || slR.w < 10) return null;
                      return {pzSrc: pz.src, bgRect: bgR, slRect: slR,
                              naturalW: bg.naturalWidth, naturalH: bg.naturalHeight};
                    }"""), 3)
                except Exception:
                    geom = None
                if geom:
                    break
                await asyncio.sleep(0.08)
            if not geom:
                if not await asyncio.wait_for(page.evaluate(_SLIDER_VISIBLE_JS), 3):
                    return None
                try:
                    diag = await asyncio.wait_for(page.evaluate(
                        """() => { const o = {};
                          for (const s of ['#aliyunCaptcha-img','#aliyunCaptcha-puzzle',
                                           '#aliyunCaptcha-sliding-slider']) {
                            const e = [...document.querySelectorAll(s)]
                              .find(x => x.offsetWidth > 0 && x.offsetHeight > 0);
                            o[s.slice(1)] = e ? (e.complete === false ? '加载中' : 'OK') : '无可见元素';
                          } return JSON.stringify(o); }"""), 3)
                except Exception:
                    diag = "eval失败"
                log.info(f"🧩 滑块元素未就绪: {diag}")

                attempt += 1
                continue

            import numpy as np
            import cv2
            # 背景用截图（合成器输出，含缺口覆盖层，免疫跨域 canvas 污染）；
            # 拼图用 src 直取（保留 alpha，data:/URL 均可）
            clip = geom["bgRect"]
            # 截图与拼图网络取图并行，省一次串行往返（各带独立超时）
            shot_r, piece_bytes = await asyncio.gather(
                asyncio.wait_for(page.screenshot(
                    clip={"x": clip["x"], "y": clip["y"],
                          "width": clip["w"], "height": clip["h"]}), 3),
                asyncio.wait_for(asyncio.to_thread(
                    _fetch_img_bytes, geom["pzSrc"],
                    self._fingerprint()["context"]["user_agent"]), 9),
                return_exceptions=True)
            if isinstance(shot_r, Exception):
                log.info(f"🧩 滑块背景截图失败: {shot_r}")
                shot_fails += 1
                if shot_fails >= 3:
                    attempt += 1
                    shot_fails = 0
                continue
            shot = shot_r
            if isinstance(piece_bytes, Exception):
                piece_bytes = None
            bg = cv2.imdecode(np.frombuffer(shot, np.uint8), cv2.IMREAD_UNCHANGED)
            bg = cv2.resize(bg, (geom["naturalW"], geom["naturalH"]),
                            interpolation=cv2.INTER_AREA)
            piece = (cv2.imdecode(np.frombuffer(piece_bytes, np.uint8),
                                  cv2.IMREAD_UNCHANGED) if piece_bytes else None)

            # 题目淡入动画的半渲染帧：整图发白、几乎没有边缘，
            # 此时检测必然失败，等一拍重拍即可（实测半帧 p5-p95≤37，真帧 ≥149）
            if bg is not None and bg.ndim == 3:
                _g = cv2.cvtColor(bg[:, :, :3], cv2.COLOR_BGR2GRAY)
                if float(np.percentile(_g, 95) - np.percentile(_g, 5)) < 60 \
                        and blank_waits < 3:
                    blank_waits += 1
                    log.info("🧩 画面仍在淡入（近白半帧），等一拍重拍")
                    await asyncio.sleep(0.35)
                    continue

            move_natural, dbg = _find_slider_gap(bg, piece)
            log.info(f"🧩 缺口检测: {dbg}")
            if move_natural is None:
                _dump_gap_debug(bg, piece, dbg)
                if not det_retried:
                    # 重考/刷新后的新题可能仍在过渡渲染（截图抓到半帧），
                    # 同题稍候重拍一次再判死，避免误刷掉本可解的题
                    det_retried = True
                    log.info("🧩 同题重拍一次再判（排除过渡渲染半帧）")
                    await asyncio.sleep(0.6)
                    continue
                if not ai_tried:
                    # OpenCV 连败：千问视觉兜底一次再决定换题（闭环校正兜底精度）
                    ai_tried = True
                    box = _piece_origin(piece)
                    if box:
                        try:
                            mv = await asyncio.wait_for(
                                _ai_find_gap(bg, box[0], box[2]), 15)
                        except Exception:
                            mv = None
                        if mv is not None:
                            move_natural = mv
                            log.info(f"🧩 采用千问兜底位移 {mv:.0f}px")
                        else:
                            log.info("🧩 千问兜底未识别，换题")
                if move_natural is None:
                    need_refresh = True
                    attempt += 1
                    continue
            target_piece = move_natural * geom["bgRect"]["w"] / geom["naturalW"]
            hx = geom["slRect"]["x"] + geom["slRect"]["w"] / 2
            hy = geom["slRect"]["y"] + geom["slRect"]["h"] / 2

            # 直接按下开拖：加速曲线下起步 12px 拼图只动 ~1px，任何"跟手自检"都会误报，
            # 而松手会触发 SDK 验证失败并刷新题目——绝不在中途松手。
            await asyncio.wait_for(self._approach_handle(page, hx, hy), 3)
            await asyncio.wait_for(page.mouse.move(hx + random.uniform(-1, 1),
                                  hy + random.uniform(-1, 1)), 3)
            await asyncio.wait_for(page.mouse.down(), 3)
            await asyncio.sleep(random.uniform(0.06, 0.12))  # 握住停顿
            # 等 SDK 拖拽监听器就绪：挂载晚于图片渲染，按早了拼图是死的。
            # 按住不放试动 +10px，手柄实际位置跟上才算活；最多等 ~1.4s。
            sl_x0 = geom["slRect"]["x"]
            alive = False
            for _w in range(10):
                await asyncio.wait_for(page.mouse.move(hx + 10, hy + random.uniform(-1, 1), steps=2), 3)
                await asyncio.sleep(0.06)
                try:
                    sl_x = await asyncio.wait_for(page.evaluate(
                        "() => { const vis = e => { if (!e || e.offsetWidth <= 0"
                        " || e.offsetHeight <= 0) return false;"
                        " const cs = getComputedStyle(e);"
                        " return cs.visibility !== 'hidden' && cs.display !== 'none'; };"
                        " for (const e of document.querySelectorAll('#aliyunCaptcha-sliding-slider'))"
                        "   if (vis(e)) return e.getBoundingClientRect().x; return -1; }"), 3)
                except Exception:
                    sl_x = -1
                if sl_x >= 0 and sl_x - sl_x0 >= 6:
                    alive = True
                    break
            if not alive:
                log.info("🧩 拖拽监听器未就绪（手柄不跟手），放弃本题刷新换图")
                try:
                    await asyncio.wait_for(page.mouse.up(), 3)
                except Exception:
                    pass
                need_refresh = True
                continue
            # 模型一击 + 闭环微调：手柄→拼图是加速曲线，实测拟合 拼图≈0.0113×手柄^1.8
            # （40→8.8 / 80→28.9 / 160→103.2 / 248.7→237.4 全中）。先按模型反解一击到位，
            # 模型若有偏差由闭环微调兜底，兼顾速度与精度。
            def _piece2handle(piece: float) -> float:
                return (max(piece, 1.0) / 0.01135) ** (1 / 1.8)

            cur = 10.0
            p = await asyncio.wait_for(self._read_piece_left(page), 3)
            popup_retried = False
            for _step in range(8):
                d = target_piece - p
                # 实测 SDK 判定严苛：历史通过样本误差全部 ≤2px，差 -4.8px 判负。
                # 远端不再放宽（曾 tol=5.0 在 差=-4.8px 处直接释放，被判 fail）。
                tol = 2.0
                log.info(f"🧩 闭环 step{_step}: 手柄={cur:.1f} 拼图={p:.1f} 差={d:.1f}")
                if abs(d) <= tol:
                    break
                if _step == 0:
                    nxt = min(geom["bgRect"]["w"] - geom["slRect"]["w"],
                              _piece2handle(target_piece))
                else:
                    # 修正步要除以局部斜率：曲线越靠右越陡（250 处斜率≈1.7），
                    # 直接把拼图差当手柄位移会在远端缺口来回过冲
                    slope = max(0.5, 0.01135 * 1.8 * max(cur, 1.0) ** 0.8)
                    nxt = max(0.0, min(geom["bgRect"]["w"] - geom["slRect"]["w"],
                                       cur + max(-60.0, min(60.0, d / slope))))
                await asyncio.wait_for(self._slider_move(page, hx, hy, cur, nxt), 3)
                cur = nxt
                await asyncio.sleep(random.uniform(0.02, 0.04))
                p = await asyncio.wait_for(self._read_piece_left(page), 3)
                # 手柄动了拼图纹丝不动 → 多半被版本弹窗遮罩吃了事件，补关一次
                if cur > 60 and p < 1 and not popup_retried:
                    popup_retried = True
                    log.info("🧩 拼图未跟随，检查是否有版本弹窗遮挡")
                    await asyncio.wait_for(self._close_version_popup(page), 3)
                    p = await asyncio.wait_for(self._read_piece_left(page), 3)
                    if p < 1:
                        diag = await asyncio.wait_for(page.evaluate(
                            "() => [...document.querySelectorAll('#aliyunCaptcha-puzzle')]"
                            ".map(e => ({v: e.offsetWidth > 0, l: e.style.left,"
                            " vis: getComputedStyle(e).visibility}))"), 3)
                        log.info(f"🧩 拼图元素诊断: {diag}")
            else:
                log.info(f"🧩 闭环未收敛: 拼图={p:.1f} 目标={target_piece:.1f}")
            log.info(f"🧩 释放: 手柄x={cur:.1f} 拼图={p:.1f} 目标={target_piece:.1f} 步数={_step + 1}")
            await asyncio.sleep(random.uniform(0.03, 0.07))
            await asyncio.wait_for(page.mouse.up(), 3)

            verdict = None
            for _vi in range(24):
                # 前 0.5s 密轮询（多数判定在释放后 0.3s 内返回），之后降频
                await asyncio.sleep(0.06 if _vi < 6 else 0.2)
                try:
                    if not await asyncio.wait_for(page.evaluate(_SLIDER_VISIBLE_JS), 3):
                        verdict = "pass"  # 滑块 UI 消失或隐藏（通过后 SDK 只隐藏不移除）
                        break
                except Exception:
                    pass
                txt = await asyncio.wait_for(self._body_text(page), 3)
                if "验证失败" in txt or "请重试" in txt:
                    verdict = "fail"
                    break
                if "验证通过" in txt or "验证成功" in txt:
                    verdict = "pass"
                    break
            slider_no += 1
            log.info(f"🧩 第 {slider_no} 次滑块结果: {verdict}")
            if verdict == "pass":
                return True
            need_refresh = True
            attempt += 1
        tm["slider_debug"] = True
        return False

    @staticmethod
    async def _body_text(page) -> str:
        try:
            return await asyncio.wait_for(page.evaluate("() => document.body ? document.body.innerText : ''"), 3)
        except Exception:
            return ""

    @staticmethod
    def _extract_amount(text: str) -> str | None:
        m = _AMOUNT_RE.search(text or "")
        if not m:
            return None
        unit = m.group(2)
        return f"{m.group(1)} {'USDT' if unit.upper() == 'U' else unit.upper()}"
