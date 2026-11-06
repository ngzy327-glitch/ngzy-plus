"""Offline regression tests; no Telegram sessions or wallet requests are used."""
import asyncio
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from playwright.async_api import async_playwright
from core.claimers.vbipay import VbipayClaimer, _TG_WEBAPP_EMULATE_JS, _find_slider_gap
from core.detector import _vb_startapp_to_param


class PageFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(executable_path='/usr/bin/chromium')
        self.page = await self.browser.new_page()
        self.claimer = VbipayClaimer(None, self.browser)
        self.tm = {}

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()

    async def drive(self, timeout=3):
        return await asyncio.wait_for(self.claimer._drive_page(
            self.page, None, 'https://mobile.vbipay.com/claim#old', self.tm), timeout)

    async def test_popup_close_then_claim(self):
        await self.page.set_content('''<div role="dialog">🔔 当前网页已失效，请刷新
        <button onclick="this.parentElement.remove()">×</button></div>
        <button onclick="document.body.innerHTML='领取成功 2 USDT'">抢红包</button>''')
        ok, text = await self.drive()
        self.assertTrue(ok)
        self.assertEqual(self.claimer._extract_amount(text), '2 USDT')

    async def test_close_control_below_popup(self):
        await self.page.set_content('''<section style="width:300px">
        <div role="dialog" style="height:100px">网页失效，请刷新</div>
        <button style="margin-left:135px" onclick="this.parentElement.remove()">×</button>
        </section><button onclick="document.body.innerHTML='领取成功'">開</button>''')
        self.assertTrue((await self.drive())[0])

    async def test_failed_slider_is_not_a_claim(self):
        await self.page.set_content('<img id="aliyunCaptcha-img" style="width:200px;height:100px">')
        await self.page.evaluate("document.querySelector('img').src='data:image/svg+xml,<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"200\" height=\"100\"/>'")
        await self.page.wait_for_function('document.querySelector("img").naturalWidth > 0')
        self.claimer._solve_slider = AsyncMock(return_value=False)
        self.assertFalse((await self.drive())[0])
        self.assertTrue(self.tm['challenge_failed'])
        self.assertNotIn('clicked',self.tm)

    async def test_expired_login_gets_fresh_signature(self):
        await self.page.set_content('登录状态已失效')
        self.claimer._signed_url = AsyncMock(return_value='https://mobile.vbipay.com/fresh#new')
        await self.page.route('**/fresh', lambda r:r.fulfill(content_type='text/html; charset=utf-8',body='领取成功 1 USDT'))
        self.assertTrue((await self.drive())[0])
        self.claimer._signed_url.assert_awaited_once()

    async def test_refresh_is_bounded(self):
        await self.page.set_content('登录状态已失效')
        self.claimer._signed_url = AsyncMock(return_value='https://mobile.vbipay.com/fresh')
        await self.page.route('**/fresh', lambda r:r.fulfill(content_type='text/html; charset=utf-8',body='登录状态已失效'))
        self.assertFalse((await self.drive())[0])
        self.assertEqual(self.claimer._signed_url.await_count, 2)

    async def test_all_claim_labels(self):
        for label in ('開','领取红包','抢红包','點擊開啟','领取'):
            with self.subTest(label=label):
                self.tm = {}
                await self.page.set_content(f'<button onclick="document.body.innerHTML=\'领取成功\'">{label}</button>')
                self.assertTrue((await self.drive())[0])

    async def test_after_verification_must_click_claim(self):
        image='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII='
        await self.page.set_content(f'<img id="aliyunCaptcha-img" src="{image}" style="width:200px;height:100px">')
        await self.page.wait_for_function("document.querySelector('img').complete")
        async def verify(page, tm):
            await page.set_content('<button onclick="document.body.innerHTML=\'领取成功 3 USDT\'">领取红包</button>')
            return True
        self.claimer._solve_slider = AsyncMock(side_effect=verify)
        self.assertTrue((await self.drive())[0])
        self.claimer._solve_slider.assert_awaited_once()
        self.assertEqual(self.tm['claim_clicks'], 1)

    async def test_unknown_challenge_fails_explicitly(self):
        await self.page.set_content('请按顺序点击图标 <button>领取红包</button>')
        self.assertFalse((await self.drive())[0])
        self.assertTrue(self.tm['challenge_failed'])
        self.assertNotIn('clicked', self.tm)

    async def test_click_and_details_are_not_success(self):
        for body in ('领取详情 手气最佳 100 USDT', '<button>领取红包</button>'):
            await self.page.set_content(body)
            with self.assertRaises(TimeoutError):
                await self.drive(timeout=.4)

    async def test_packet_expired(self):
        await self.page.set_content('红包已过期')
        self.assertFalse((await self.drive())[0])
        self.assertNotIn('clicked',self.tm)

    async def test_bridge_executes_before_page_scripts(self):
        await self.page.add_init_script('('+_TG_WEBAPP_EMULATE_JS+')();')
        await self.page.route('**/bridge',lambda r:r.fulfill(content_type='text/html',body='<p>bridge</p>'))
        await self.page.goto('https://mobile.vbipay.com/bridge#tgWebAppData=user%3D%257B%2522id%2522%253A7%257D')
        self.assertEqual(await self.page.evaluate('Telegram.WebApp.initDataUnsafe.user.id'),7)

    async def test_real_context_flow_and_cleanup(self):
        # Exercises the same context creation and init-script path as production.
        original=self.browser.new_context
        contexts=[]
        async def context(**kwargs):
            ctx=await original(**kwargs)
            contexts.append(ctx)
            await ctx.route('**/packet',lambda r:r.fulfill(content_type='text/html; charset=utf-8',body='<script>document.write(Telegram.WebApp ? "领取成功" : "FAIL")</script>'))
            return ctx
        self.browser.new_context=context
        ok, _=await self.claimer._do_claim_page(None,'https://mobile.vbipay.com/packet',self.tm)
        self.assertTrue(ok)
        self.assertEqual(contexts[0].pages,[])


class LogicTests(unittest.TestCase):
    def test_startapp_formats(self):
        for path,expected in [('claim','rp_RP123'),('detail','rpl_RP123')]:
            payload=base64.urlsafe_b64encode(f'/activity/tg-red-packet/{path}?no=RP123'.encode()).decode().rstrip('=')
            self.assertEqual(_vb_startapp_to_param(payload),expected)

    def test_terminal_scope(self):
        for text in ('网页已过期','登录状态已过期','手气最佳 12 USDT','领取红包'):
            self.assertFalse(VbipayClaimer._terminal(text))
            self.assertFalse(VbipayClaimer._success(text))
        for text in ('红包已过期','已抢光','已领取过','红包已结束'):
            self.assertTrue(VbipayClaimer._terminal(text))

    def test_gap_detection_synthetic_image(self):
        import cv2
        import numpy as np
        bg=np.full((150,300,3),180,np.uint8)
        piece=np.zeros((150,300,4),np.uint8)
        shape=np.array([[10,45],[30,45],[30,35],[45,35],[45,45],[60,45],
                        [60,85],[45,85],[45,95],[30,95],[30,85],[10,85]])
        cv2.fillPoly(piece,[shape],(80,80,80,255))
        cv2.fillPoly(bg,[shape+[150,0]],(30,30,30))
        distance,_=_find_slider_gap(bg,piece)
        self.assertAlmostEqual(distance,150,delta=2)

    def test_missing_alpha_does_not_crash(self):
        import numpy as np
        bg=np.zeros((100,200,3),dtype=np.uint8)
        self.assertIsNone(_find_slider_gap(bg,bg)[0])


class ClaimTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_optimistic_success_after_click(self):
        client=SimpleNamespace(get_input_entity=AsyncMock(return_value=object()))
        claimer=VbipayClaimer(client,None)
        async def page(bot,url,tm):
            tm['clicked']=1
            return False,'领取详情 10 USDT'
        claimer._open_and_claim=AsyncMock(side_effect=page)
        claimer._bot_webview=AsyncMock()
        result=await claimer.claim('rp_RP123',{})
        self.assertFalse(result.ok)
        claimer._bot_webview.assert_not_awaited()

    async def test_legacy_fallback_before_any_click(self):
        client=SimpleNamespace(get_input_entity=AsyncMock(return_value=object()))
        claimer=VbipayClaimer(client,None)
        claimer._open_and_claim=AsyncMock(side_effect=[(False,''),(True,'领取成功 1 USDT')])
        claimer._bot_webview=AsyncMock(return_value='https://mobile.vbipay.com/claim?no=RP123')
        result=await claimer.claim('rp_RP123',{})
        self.assertTrue(result.ok)
        claimer._bot_webview.assert_awaited_once()

    async def test_bot_reply_correlates_packet_and_accepts_edits(self):
        from core.buttons import btn_type
        handler = None
        builders=[]
        def register(callback,builder):
            nonlocal handler
            handler=callback
            builders.append(builder)
        def message(url):
            button=type('KeyboardButtonWebView',(),{'url':url})()
            return SimpleNamespace(message=SimpleNamespace(reply_markup=SimpleNamespace(
                rows=[SimpleNamespace(buttons=[button])])))
        async def send(bot,text):
            await handler(message('https://mobile.vbipay.com/claim?no=RP999'))
            await handler(message('https://mobile.vbipay.com/claim?no=RP123'))
        client=SimpleNamespace(add_event_handler=register,
                               remove_event_handler=lambda cb:None,
                               send_message=AsyncMock(side_effect=send))
        claimer=VbipayClaimer(client,None)
        self.assertEqual(await claimer._bot_webview('VbiPayBot','rp_RP123'),
                         'https://mobile.vbipay.com/claim?no=RP123')
        self.assertEqual(len(builders),2)

    async def test_cancel_releases_claim_lock(self):
        client=SimpleNamespace(get_input_entity=AsyncMock(side_effect=lambda _:asyncio.sleep(10)))
        claimer=VbipayClaimer(client,None)
        claimer._claim_locked=AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await claimer.claim('rp_RP123',{})
        self.assertFalse(claimer._claim_lock.locked())
