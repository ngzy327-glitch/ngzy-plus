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
        self.claimer._launch_claim_browser=AsyncMock(return_value=self.browser)
        self.browser.new_context=context
        url_fut=asyncio.get_running_loop().create_future()
        url_fut.set_result('https://mobile.vbipay.com/packet')
        ok, _=await self.claimer._do_claim_page(None,url_fut,self.tm)
        self.assertTrue(ok)
        self.assertEqual(contexts[0].pages,[])

    async def test_warm_context_reused(self):
        # 保温 context：第二次领取不再 new_context（省 ~0.5-1s），页面仍关净
        original=self.browser.new_context
        calls=[]
        async def context(**kwargs):
            ctx=await original(**kwargs)
            calls.append(ctx)
            await ctx.route('**/packet',lambda r:r.fulfill(content_type='text/html; charset=utf-8',body='<script>document.write(Telegram.WebApp ? "领取成功" : "FAIL")</script>'))
            return ctx
        self.claimer._launch_claim_browser=AsyncMock(return_value=self.browser)
        self.browser.new_context=context
        for _ in range(2):
            tm={}  # 无 entry_url：不触发后台预热
            fut=asyncio.get_running_loop().create_future()
            fut.set_result('https://mobile.vbipay.com/packet')
            ok,_=await self.claimer._do_claim_page(None,fut,tm)
            self.assertTrue(ok)
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0].pages,[])
        self.claimer._warm_ctx=None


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


class WebButtonTests(unittest.TestCase):
    def test_actual_webview_address_and_telegram_link(self):
        from core.detector import classify
        for path,prefix in [('claim','rp_'),('detail','rpl_')]:
            button=SimpleNamespace(text='立即抢红包',
                url=f'https://mobile.vbipay.com/activity/tg-red-packet/{path}?no=RP123')
            msg=SimpleNamespace(text='1.50 USDT 的普通红包，剩余红包个数3/3',
                raw_text='',entities=[],via_bot_id=None,from_id=None,
                reply_markup=SimpleNamespace(rows=[SimpleNamespace(buttons=[button])]))
            result=classify(msg)
            self.assertIsNotNone(result)
            self.assertEqual(result.kind,'vbipay')
            self.assertEqual(result.start_param,prefix+'RP123')

    def test_unrelated_host_and_path_not_matched(self):
        from core.detector import find_vbipay
        for url in ('https://mobile.vbipay.com.evil.test/activity/tg-red-packet/claim?no=RP123',
                    'https://mobile.vbipay.com/unrelated?no=RP123'):
            self.assertIsNone(find_vbipay(SimpleNamespace(
                text=url,raw_text=url,entities=[],reply_markup=None)))


class ProbeRouteTests(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.routers import reclaim
        from backend.auth import get_current_user
        self.module=reclaim
        app=FastAPI();app.include_router(reclaim.router)
        self.app=app
        app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(is_admin=True)
        self.client=TestClient(app)
        self.url='https://mobile.vbipay.com/activity/tg-red-packet/claim?no=RP123'

    def test_only_selected_existing_account_claims(self):
        import asyncio
        from unittest.mock import patch
        from core.claimers.base import ClaimResult
        claimer=SimpleNamespace(_claim_lock=asyncio.Lock(),
            claim=AsyncMock(return_value=ClaimResult(True,'1 USDT','vbipay',False)))
        g=SimpleNamespace(run=SimpleNamespace(claim_enabled=True,vbipay_accounts={1,10},
                modules={'vbipay':True}),_vbipay=claimer,
                _ensure_browser=AsyncMock(return_value=True),_emit_webapp_log=AsyncMock())
        with patch.object(self.module.runner,'grabber',return_value=g) as grabber, \
             patch.object(self.module.runner,'is_connected',return_value=True), \
             patch.object(self.module.runner,'reclaim_latest',new=AsyncMock()) as mass:
            r=self.client.post('/api/reclaim/vbipay',json={'account_id':1,'url':self.url})
        self.assertEqual(r.status_code,200,r.text)
        self.assertTrue(r.json()['ok'])
        grabber.assert_called_once_with(1)
        claimer.claim.assert_awaited_once()
        mass.assert_not_awaited()
        g._emit_webapp_log.assert_awaited_once()

    def test_rejects_excluded_account_before_browser(self):
        from unittest.mock import patch
        g=SimpleNamespace(run=SimpleNamespace(claim_enabled=True,vbipay_accounts={1,10}),
                          _ensure_browser=AsyncMock())
        with patch.object(self.module.runner,'grabber',return_value=g), \
             patch.object(self.module.runner,'is_connected',return_value=True):
            r=self.client.post('/api/reclaim/vbipay',json={'account_id':68,'url':self.url})
        self.assertEqual(r.status_code,409)
        g._ensure_browser.assert_not_awaited()

    def test_non_admin_and_foreign_urls_rejected(self):
        from backend.auth import get_current_user
        for url in ('https://evil.test/packet',
                    'https://mobile.vbipay.com:8080/activity/tg-red-packet/claim?no=RP123'):
            self.assertEqual(self.client.post('/api/reclaim/vbipay',
                json={'account_id':1,'url':url}).status_code,400)
        self.app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(is_admin=False)
        self.assertEqual(self.client.post('/api/reclaim/vbipay',
            json={'account_id':1,'url':self.url}).status_code,403)


class StageTraceTests(unittest.TestCase):
    def test_ordered_trace_contains_no_urls_or_credentials(self):
        import time
        tm={'detect':time.time()}
        for stage in ('navigate','slider','submit','confirm','success'):
            VbipayClaimer._mark(tm,stage)
        self.assertEqual(tm['step'],'success')
        self.assertEqual([x['stage'] for x in tm['trace']],
                         ['navigate','slider','submit','confirm','success'])
        self.assertTrue(all(set(x)=={'stage','elapsed_ms'} for x in tm['trace']))


class BrowserInitializationTests(unittest.IsolatedAsyncioTestCase):
    def make_grabber(self):
        from core.grabber import OKPayGrabber
        g=OKPayGrabber.__new__(OKPayGrabber)
        g.run=SimpleNamespace(modules={'webapp':False,'vbipay':True},
            vbipay_accounts={1,10},account_id=1,chrome_path='')
        g._browser_lock=asyncio.Lock()
        g._browser=None;g._browser_close=None;g._webapp=None;g._vbipay=None
        g.client=object()
        return g

    async def test_concurrent_initialization_creates_one_browser(self):
        from unittest.mock import patch
        g=self.make_grabber()
        browser=SimpleNamespace(is_connected=lambda:True)
        launch=AsyncMock(return_value=(browser,AsyncMock()))
        with patch('core.grabber.launch_browser',launch):
            results=await asyncio.gather(g._ensure_browser(),g._ensure_browser())
        self.assertEqual(results,[True,True])
        launch.assert_awaited_once()
        self.assertIs(g._vbipay.browser,browser)

    async def test_excluded_account_does_not_launch_browser(self):
        from unittest.mock import patch
        g=self.make_grabber();g.run.account_id=68
        with patch('core.grabber.launch_browser',new=AsyncMock()) as launch:
            self.assertTrue(await g._ensure_browser())
            launch.assert_not_awaited()
        self.assertIsNone(g._vbipay)

    async def test_slow_notifications_do_not_block_browser_initialization(self):
        g=self.make_grabber()
        started=asyncio.Event()
        async def notify(*args):
            started.set()
            await asyncio.Future()
        g._ensure_browser=AsyncMock(return_value=True)
        g.notifier=SimpleNamespace(bind=notify)
        g.me=None
        task=asyncio.create_task(g._async_init())
        await asyncio.wait_for(started.wait(),1)
        g._ensure_browser.assert_awaited_once()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task


class MiniAppResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_registered_app_origin_and_packet_payload(self):
        from telethon.tl import functions
        requests=[]
        async def rpc(request):
            requests.append(request)
            if isinstance(request,functions.messages.GetBotAppRequest):
                return SimpleNamespace(app=SimpleNamespace(id=17,access_hash=23))
            return SimpleNamespace(url='https://current-wallet.example/claim#signed')
        client=AsyncMock(side_effect=rpc)
        claimer=VbipayClaimer(client,None)
        url=await claimer._signed_url(object(),
            'https://mobile.vbipay.com/activity/tg-red-packet/claim?no=RP123')
        self.assertEqual(url,'https://current-wallet.example/claim#signed')
        self.assertIsInstance(requests[1],functions.messages.RequestAppWebViewRequest)
        raw=requests[1].start_param
        self.assertEqual(base64.urlsafe_b64decode(raw+'='*(-len(raw)%4)).decode(),
                         '/activity/tg-red-packet/claim?no=RP123')
        self.assertFalse(requests[1].write_allowed)
        await claimer._signed_url(object(),
            'https://mobile.vbipay.com/activity/tg-red-packet/detail?no=RP456')
        self.assertEqual(sum(isinstance(r,functions.messages.GetBotAppRequest) for r in requests),1)


class SliderFadeTests(PageFlowTests):
    async def test_passed_slider_fade_does_not_start_second_solver(self):
        image='data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"/>'
        await self.page.set_content('<img id="aliyunCaptcha-img" style="width:200px;height:100px">')
        await self.page.locator('img').evaluate('(e,src)=>e.src=src',image)
        await self.page.wait_for_function('document.querySelector("img").naturalWidth > 0')
        async def solve(page,tm):
            await page.evaluate('''() => {
              const b=document.createElement('button');b.textContent='领取红包';
              b.onclick=()=>document.body.innerHTML='领取成功 1 USDT';
              document.body.appendChild(b);
              setTimeout(()=>document.querySelector('img').style.display='none',350);
            }''')
            return True
        self.claimer._solve_slider=AsyncMock(side_effect=solve)
        self.assertTrue((await self.drive())[0])
        self.claimer._solve_slider.assert_awaited_once()


class ReceiptReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_overrides_stale_slider_failure_without_retry(self):
        client=SimpleNamespace(get_input_entity=AsyncMock(return_value=object()))
        claimer=VbipayClaimer(client,None)
        receipt='0.500\nUSDT\n领取成功, 已存入余额\n小蒲\n0.500 USDT'
        async def page(bot,url,tm):
            tm['challenge_failed']=True
            tm['fail_reason']='滑块验证未通过'
            return False,receipt
        claimer._open_and_claim=AsyncMock(side_effect=page)
        claimer._bot_webview=AsyncMock()
        tm={}
        result=await claimer.claim('rp_RP123',tm)
        self.assertTrue(result.ok)
        self.assertEqual(result.amount,'0.500 USDT')
        self.assertNotIn('fail_reason',tm)
        claimer._bot_webview.assert_not_awaited()


class FingerprintTests(unittest.TestCase):
    def test_stable_and_distinct(self):
        from core.fingerprint import profile_for_key
        a1 = profile_for_key('account-a')
        a2 = profile_for_key('account-a')
        b = profile_for_key('account-b')
        # 同账号跨调用完全一致（稳定设备画像）
        self.assertEqual(a1, a2)
        # 不同账号 UA 互异
        self.assertNotEqual(a1['context']['user_agent'],
                            b['context']['user_agent'])
        # context 参数必须是 playwright 接受的完整结构
        ctx = a1['context']
        for key in ('viewport', 'device_scale_factor', 'screen', 'is_mobile',
                    'has_touch', 'locale', 'timezone_id', 'user_agent',
                    'extra_http_headers'):
            self.assertIn(key, ctx)
        self.assertTrue(ctx['is_mobile'] and ctx['has_touch'])
        # init_js 含 WebGL/Canvas/UA-CH 伪装锚点
        for anchor in ('37445', '37446', 'getImageData', 'toDataURL',
                       'userAgentData', 'hardwareConcurrency'):
            self.assertIn(anchor, a1['init_js'])

    def test_pool_coverage(self):
        from core.fingerprint import profile_for_key
        # 76 个账号应覆盖设备池大部分型号（集群特征被拆散）
        uas = {profile_for_key(f'acc-{i}')['context']['user_agent']
               for i in range(76)}
        self.assertGreaterEqual(len(uas), 8)
        # 同账号指纹种子不含可逆账号信息（标签无会话串）
        self.assertNotIn('acc-0', profile_for_key('acc-0')['label'])


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_stuck_claim_self_recovers(self):
        """领取卡死在任意阶段：必须在总预算内超时返回、锁释放、
        账号立即可以处理下一个红包（不得把卡死传染给后续领取）。"""
        import time as _time
        import core.claimers.vbipay as vb
        claimer = VbipayClaimer(None, None)

        async def hang(*a, **k):
            await asyncio.sleep(60)  # 模拟页面/SDK 永久挂起
        claimer._claim_locked = hang
        old_total, old_inner = vb._CLAIM_TOTAL_S, vb._CLAIM_INNER_S
        vb._CLAIM_TOTAL_S, vb._CLAIM_INNER_S = 0.3, 0.25
        try:
            t0 = _time.monotonic()
            r = await claimer.claim('rp_STUCK', {})
            self.assertLess(_time.monotonic() - t0, 2)
            self.assertFalse(r.ok)
            self.assertIn('超时', r.error_reason)
            # 账号锁必须已释放（泄漏则下一个红包永远排队）
            self.assertFalse(claimer._claim_lock.locked())
            # 紧接着的下一个红包能立即进入处理（同样快速超时而非死等）
            t1 = _time.monotonic()
            r2 = await claimer.claim('rp_NEXT', {})
            self.assertLess(_time.monotonic() - t1, 2)
            self.assertFalse(r2.ok)
        finally:
            vb._CLAIM_TOTAL_S, vb._CLAIM_INNER_S = old_total, old_inner


class VbipayMinAmountFilterTests(unittest.TestCase):
    """check_filters 对 vbipay 的独立金额下限（文案格式「发了个 X USDT」）。"""
    def _run(self, min_amount):
        from core.config import RunConfig
        return RunConfig(api_id=0, api_hash='', session=None,
                         vision_api_key='', vision_base_url='',
                         vision_model='', vision_models=[], vision_providers=[],
                         max_attempts=1, notify_bot_token='', chrome_path='',
                         monitor_bot_token='', monitor_usernames=set(),
                         modules={}, vbipay_min_amount=min_amount)

    def _rp(self):
        from core.detector import RedPacket
        return RedPacket("vbipay", wallet="vbipay")

    def test_below_threshold_skipped(self):
        from core.filters import check_filters
        text = "VbiPay 发了个 30.00 USDT 的拼手气红包，剩余红包个数 200/200"
        reason = check_filters(self._rp(), text, self._run(1000))
        self.assertIn("低于下限", reason)

    def test_above_threshold_passes(self):
        from core.filters import check_filters
        text = "VbiPay 发了个 1500.00 USDT 的拼手气红包，剩余红包个数 200/200"
        self.assertIsNone(check_filters(self._rp(), text, self._run(1000)))

    def test_zero_threshold_unrestricted(self):
        from core.filters import check_filters
        text = "VbiPay 发了个 0.01 USDT 的拼手气红包"
        self.assertIsNone(check_filters(self._rp(), text, self._run(0)))

    def test_unparseable_amount_passes(self):
        from core.filters import check_filters
        self.assertIsNone(check_filters(self._rp(), "红包来啦", self._run(1000)))

    def test_other_wallets_unaffected(self):
        from core.filters import check_filters
        from core.detector import RedPacket
        rp = RedPacket("webapp", wallet="okpay")
        text = "VbiPay 发了个 30.00 USDT 的拼手气红包"
        # okpay 不受 vbipay 专属门槛约束（通用 mins 为空 → 放行）
        self.assertIsNone(check_filters(rp, text, self._run(1000)))
