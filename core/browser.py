"""浏览器后端：统一启动入口，跨平台 + 可切换反检测内核。

- backend=playwright（默认）：用 Playwright 自带 chromium。
  - 本机 macOS：设 CHROME_PATH 指向系统 Chrome；
  - 服务器 Linux：CHROME_PATH 留空 + `playwright install chromium`，headless 跑。
- backend=cloak：用 cloakbrowser（源码级反检测 Chromium，drop-in Playwright）。
  - `pip install cloakbrowser`，二进制首次自动下载；OKPay 若上反爬时启用。

返回 (browser, closer)：browser 与 Playwright 的 Browser 接口一致；closer() 释放底层资源。

并发控制：BROWSER_PAGE_CONCURRENCY 环境变量（默认 5）限制同时开的 Chromium
页面数——抢红包时多个账号并发打开 VBiPay/WebApp 页面会让 CPU 排队变慢，
这个 semaphore 让超出的请求排队等前面的领完再开，保证单个领取速度。
"""
import asyncio
import logging
import os

from .config import config

# 全局 Chromium 页面并发槽（所有网页类红包共用）
PAGE_SEMAPHORE = asyncio.Semaphore(
    int(os.environ.get("BROWSER_PAGE_CONCURRENCY", "5"))
)

log = logging.getLogger("core.browser")


async def launch_browser(chrome_path: str | None = None):
    backend = (config.browser_backend or "playwright").lower()
    headless = config.headless

    if backend == "cloak":
        # cloakbrowser 自管底层 playwright，launch_async 直接返回 Browser
        from cloakbrowser import launch_async  # type: ignore

        browser = await launch_async(headless=headless)
        log.debug("浏览器内核: cloakbrowser (反检测)")

        async def closer():
            await browser.close()

        return browser, closer

    # 默认 playwright
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    kwargs: dict = {"headless": headless}
    path = chrome_path if chrome_path is not None else config.chrome_path
    if path:  # 留空 → 用 Playwright 自带 chromium（服务器友好）
        kwargs["executable_path"] = path
    # 小内存服务器优化：限制渲染进程数/V8 堆，关掉无关后台功能，
    # 避免多账号同时开页时 OOM 导致 Page crashed
    kwargs["args"] = [
        "--disable-dev-shm-usage",
        "--disable-gpu",
        # 无 GPU 时用 SwiftShader 软件渲染 WebGL（红包页 3D 动画需要，
        # 否则页面检测到无 WebGL 会跳转官网首页）
        "--enable-unsafe-swiftshader",
        # 进一步减内存/提速：单进程省掉 50%+ 子进程开销，安全隔离对 headless 内部场景不重要
        "--single-process",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--metrics-recording-only",
        "--mute-audio",
        "--no-first-run",
        "--no-zygote",
        "--renderer-process-limit=1",
        "--disable-features=site-per-process,IsolateOrigins",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--js-flags=--max-old-space-size=64",
    ]
    try:
        browser = await pw.chromium.launch(**kwargs)
    except Exception:
        # launch 失败（如 OOM）时回收 driver 进程，避免孤儿泄漏
        await pw.stop()
        raise
    log.debug(f"浏览器内核: playwright ({'系统 Chrome' if path else '自带 chromium'}, "
              f"headless={headless})")

    async def closer():
        await browser.close()
        await pw.stop()

    return browser, closer
