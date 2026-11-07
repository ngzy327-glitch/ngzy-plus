"""按账号派生稳定且互异的手机浏览器指纹（VBiPay 反风控指纹隔离）。

全部账号共用同一 UA/视口/时区/GPU/Canvas = 风控眼里的「同一台设备集群」，
账号级软封会互相传染。本模块以账号标识为种子，为每个账号确定性派生一整套
移动端指纹：UA（机型/安卓/Chrome/Telegram 版本）、视口/物理屏/dsf、
UA-CH（userAgentData + sec-ch-ua 请求头）、WebGL vendor/renderer、
Canvas 测量噪声、connection、时区、languages。

同账号跨重启指纹不变（像一台真实在用的手机，养号友好）；
不同账号指纹互异（拆散集群特征）。零网络、零依赖，纯数据派生。
"""
import hashlib
import json

# (机型, 安卓版本, Chrome主版本, Telegram版本, css视口w, css视口h, dsf,
#  物理屏w, 物理屏h, WebGL厂商, WebGL渲染器, CPU核数, 内存GB)
# 组合均为真实在售机型的公开参数，GPU 与 SoC 对应关系属实
_DEVICES = (
    ("Pixel 7",       "13", 120, "11.4.2", 412, 892, 2.625,  1080, 2400, "Google Inc. (ARM)", "Mali-G710",       8, 8),
    ("Pixel 6a",      "13", 118, "11.2.3", 411, 891, 2.625,  1080, 2400, "Google Inc. (ARM)", "Mali-G78",        8, 6),
    ("Pixel 8",       "14", 124, "11.5.4", 412, 892, 2.625,  1080, 2400, "Google Inc. (ARM)", "Mali-G715",       8, 8),
    ("Pixel 5",       "13", 117, "11.0.4", 393, 851, 2.75,   1080, 2340, "Qualcomm",          "Adreno (TM) 620", 8, 8),
    ("SM-S918B",      "13", 121, "11.4.0", 360, 780, 3.0,    1440, 3088, "Qualcomm",          "Adreno (TM) 740", 8, 8),
    ("SM-S911B",      "13", 119, "11.3.4", 360, 780, 3.0,    1080, 2340, "Qualcomm",          "Adreno (TM) 740", 8, 8),
    ("SM-A546B",      "13", 118, "11.1.3", 360, 800, 2.8125, 1080, 2340, "ARM",               "Mali-G68",        8, 6),
    ("2210132G",      "13", 120, "11.4.2", 392, 873, 2.75,   1080, 2400, "Qualcomm",          "Adreno (TM) 740", 8, 8),
    ("2201123G",      "13", 117, "11.0.4", 392, 873, 2.75,   1080, 2400, "Qualcomm",          "Adreno (TM) 730", 8, 8),
    ("CPH2449",       "13", 122, "11.5.0", 392, 873, 2.75,   1440, 3216, "Qualcomm",          "Adreno (TM) 740", 8, 8),
    ("V2241A",        "13", 119, "11.2.3", 360, 800, 3.0,    1260, 2800, "ARM",               "Mali-G715",       8, 8),
    ("2304FPN6DG",    "13", 118, "11.1.3", 392, 873, 2.75,   1080, 2400, "Qualcomm",          "Adreno (TM) 725", 8, 6),
)

# 时区池：全部为 GMT+8（与出口 IP 偏移一致才不会穿帮），
# 名称按中文用户真实分布加权；接入代理后应改为跟随代理地理
_TZ_POOL = ("Asia/Shanghai", "Asia/Shanghai", "Asia/Shanghai",
            "Asia/Singapore", "Asia/Hong_Kong")

# UA 是 Telegram-Android（WebView），UA-CH 品牌须对应 Android WebView 而非桌面 Chrome
_SEC_CH_UA_TPL = '"Android WebView";v="{v}", "Not?A_Brand";v="24", "Chromium";v="{v}"'

# JS 注入模板：%(...)s 占位由 profile_for_key 填充（字符串一律走 json.dumps 转义）
_INIT_JS = """(() => {
  // 逐账号种子：Canvas 噪声等派生量由它确定，保证同账号跨会话指纹一致
  const SEED = %(seed)d;
  const nav = Object.getPrototypeOf(navigator);
  const def = (o, k, v) => { try {
    Object.defineProperty(o, k, {get: () => v, configurable: true}); } catch (e) {} };
  def(nav, 'hardwareConcurrency', %(cores)d);
  def(nav, 'deviceMemory', %(mem)d);
  def(nav, 'webdriver', false);
  def(nav, 'platform', 'Linux armv8l');
  def(nav, 'maxTouchPoints', 5);
  def(nav, 'languages', %(langs)s);
  const brands = %(brands)s, fullBrands = %(full_brands)s;
  const uaData = {
    brands, mobile: true, platform: 'Android',
    getHighEntropyValues: () => Promise.resolve({
      architecture: '', bitness: '', brands, fullVersionList: fullBrands,
      mobile: true, model: %(model)s, platform: 'Android',
      platformVersion: %(platform_version)s,
      uaFullVersion: %(chrome_full)s, wow64: false}),
    toJSON: () => ({brands, mobile: true, platform: 'Android'}),
  };
  def(nav, 'userAgentData', uaData);
  def(nav, 'connection', {effectiveType: '4g', rtt: %(rtt)d, downlink: %(downlink)s,
    saveData: false, type: 'wifi', ontypechange: null,
    addEventListener(){}, removeEventListener(){}, dispatchEvent: () => false});
  // WebGL：掩盖 headless 的 SwiftShader 软渲染痕迹（最硬的设备指纹之一）
  const GL_VENDOR = %(gl_vendor)s, GL_RENDERER = %(gl_renderer)s;
  const patchGL = proto => {
    if (!proto) return;
    const orig = proto.getParameter;
    proto.getParameter = function (p) {
      if (p === 37445) return GL_VENDOR;   // UNMASKED_VENDOR_WEBGL
      if (p === 37446) return GL_RENDERER; // UNMASKED_RENDERER_WEBGL
      return orig.call(this, p);
    };
  };
  patchGL(window.WebGLRenderingContext && window.WebGLRenderingContext.prototype);
  patchGL(window.WebGL2RenderingContext && window.WebGL2RenderingContext.prototype);
  // Canvas 指纹噪声：只扰动测量出口（getImageData/toDataURL），不影响绘制。
  // 关键：噪声按「种子+读取区域」确定性生成——同一 canvas 同区域重复读取
  // 结果完全一致（真机指纹是会话内稳定的，随机漂移反而更可疑）；
  // 不同账号种子不同 → toDataURL 哈希逐账号互异。
  // 手法：对区域内约 1/4 像素的红色通道翻转 LSB（±1/255 视觉不可见，
  // 但足以改变 PNG 字节与哈希；对验证码 SDK 的像素读取无影响）。
  const noiseRegion = (data, sx, sy) => {
    const n = data.length >> 2;
    // xorshift32 而非 LCG：LCG 低 2 位周期只有 4，图案会退化成 1100 循环，
    // 不同种子产生相同噪声（实测撞哈希）；xorshift 取高位散度足够。
    let s = (SEED ^ Math.imul(sx | 0, 73856093)
             ^ Math.imul(sy | 0, 19349663) ^ n) >>> 0;
    if (s === 0) s = 0x9E3779B9;
    for (let i = 0; i < n; i++) {
      s ^= s << 13; s >>>= 0;
      s ^= s >>> 17;
      s ^= s << 5; s >>>= 0;
      if (((s >>> 8) & 3) === 0) data[i * 4] ^= 1;
    }
  };
  const origGI = CanvasRenderingContext2D.prototype.getImageData;
  CanvasRenderingContext2D.prototype.getImageData = function (...a) {
    const r = origGI.apply(this, a);
    noiseRegion(r.data, a[0], a[1]); return r; };
  // toDataURL：每个 canvas 只在首次导出前扰动一次并记住，之后输出恒定。
  // 区域取整幅（上限 1024x1024）：扰动像素数足够大，跨账号图案空间才够散，
  // 否则小画布（如 8x10）只有几百种图案，不同账号会撞哈希。
  const noised = new WeakSet();
  const origTD = HTMLCanvasElement.prototype.toDataURL;
  HTMLCanvasElement.prototype.toDataURL = function (...a) {
    try {
      const ctx = this.getContext('2d');
      const w = Math.min(this.width, 1024), h = Math.min(this.height, 1024);
      if (ctx && !noised.has(this) && w > 0 && h > 0) {
        const d = origGI.call(ctx, 0, 0, w, h);
        noiseRegion(d.data, 0, 0);
        ctx.putImageData(d, 0, 0);
        noised.add(this);
      }
    } catch (e) {}
    return origTD.apply(this, a);
  };
  // headless 下 outerWidth 恒等于 innerWidth，真机外框等于 CSS 屏宽
  def(window, 'outerWidth', %(cw)d);
  def(window, 'outerHeight', %(ch)d);
})();"""


def profile_for_key(key: str) -> dict:
    """由账号标识派生指纹档案。返回:
    label   — 人类可读的设备标签（日志用，不含任何账号信息）
    context — playwright browser.new_context(**context) 直接可用
    init_js — add_init_script 注入的指纹伪装脚本
    """
    digest = hashlib.sha256(("vb-fp:" + key).encode()).digest()
    seed = int.from_bytes(digest[:4], "big")
    dev = _DEVICES[digest[4] % len(_DEVICES)]
    (model, android, chrome, tg, cw, ch, dsf,
     sw, sh, gv, gr, cores, mem) = dev
    chrome_full = f"{chrome}.0.{6099 + digest[5] * 2}.{50 + digest[6] % 150}"
    ua = (f"Mozilla/5.0 (Linux; Android {android}; {model}) "
          f"AppleWebKit/537.36 (KHTML, like Gecko) "
          f"Chrome/{chrome}.0.0.0 Mobile Safari/537.36 Telegram-Android/{tg}")
    brands = [{"brand": "Android WebView", "version": str(chrome)},
              {"brand": "Not?A_Brand", "version": "24"},
              {"brand": "Chromium", "version": str(chrome)}]
    full_brands = [{**b, "version": chrome_full} for b in brands]
    tz = _TZ_POOL[digest[7] % len(_TZ_POOL)]
    langs = ["zh-CN", "zh"] if digest[8] % 3 else ["zh-CN", "zh", "en"]
    rtt = 40 + digest[9] % 90
    downlink = round(4.5 + (digest[10] % 55) / 10, 1)
    accept_lang = "zh-CN,zh;q=0.9" + (",en;q=0.8" if "en" in langs else "")
    init_js = _INIT_JS % {
        "seed": seed, "cores": cores, "mem": mem,
        "langs": json.dumps(langs),
        "brands": json.dumps(brands),
        "full_brands": json.dumps(full_brands),
        "model": json.dumps(model),
        "platform_version": json.dumps(android + ".0.0"),
        "chrome_full": json.dumps(chrome_full),
        "rtt": rtt, "downlink": downlink,
        "gl_vendor": json.dumps(gv), "gl_renderer": json.dumps(gr),
        "cw": cw, "ch": ch,
    }
    return {
        "label": f"{model}/A{android}/Cr{chrome}/TG{tg}/{tz}",
        "context": {
            "viewport": {"width": cw, "height": ch},
            "device_scale_factor": dsf,
            "screen": {"width": sw, "height": sh},
            "is_mobile": True,
            "has_touch": True,
            "locale": "zh-CN",
            "timezone_id": tz,
            "user_agent": ua,
            "extra_http_headers": {
                "sec-ch-ua": _SEC_CH_UA_TPL.format(v=chrome),
                "sec-ch-ua-mobile": "?1",
                "sec-ch-ua-platform": '"Android"',
                "Accept-Language": accept_lang,
            },
        },
        "init_js": init_js,
    }
