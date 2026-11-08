import asyncio
import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace
from core.claimers.vbipay_api import VbipayApiBridge


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_detail_uses_read_only_operation(self):
        page=SimpleNamespace(evaluate=AsyncMock(return_value={'state':'detail','amount':'0.500'}))
        result=await VbipayApiBridge(page).detail('RP123')
        self.assertEqual(result['amount'],'0.500')
        self.assertEqual(page.evaluate.call_args.args[1]['operation'],'detail')

    async def test_claim_requires_positive_finite_receipt(self):
        for value in ('0','-1','NaN','Infinity',None):
            with self.subTest(value=value):
                page=SimpleNamespace(evaluate=AsyncMock(return_value={'state':'claimed','amount':value}))
                result=await VbipayApiBridge(page).claim('RP123',AsyncMock())
                self.assertEqual(result.state,'unconfirmed')

    async def test_confirmed_claim_returns_only_result_fields(self):
        page=SimpleNamespace(evaluate=AsyncMock(return_value={
            'state':'claimed','amount':'0.500','currency':'USDT'}))
        result=await VbipayApiBridge(page).claim('RP123',AsyncMock())
        self.assertEqual((result.state,result.amount,result.currency),('claimed','0.500','USDT'))

    async def test_cancellation_does_not_start_another_submit(self):
        async def pending(*args):await asyncio.Future()
        page=SimpleNamespace(evaluate=AsyncMock(side_effect=pending))
        task=asyncio.create_task(VbipayApiBridge(page).claim('RP123',AsyncMock()))
        await asyncio.sleep(.02);task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        page.evaluate.assert_awaited_once()

    async def test_invalid_packet_never_reaches_browser(self):
        page=SimpleNamespace(evaluate=AsyncMock())
        with self.assertRaises(ValueError):await VbipayApiBridge(page).detail('https://example.invalid/')
        page.evaluate.assert_not_awaited()


class BrowserBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        self.pw=await async_playwright().start()
        self.browser=await self.pw.chromium.launch(executable_path='/usr/bin/chromium')
        self.page=await self.browser.new_page()
        source='''window.__moduleLoads=(window.__moduleLoads||0)+1;
        export async function g(body) {
          const endpoint='/asset/v2/redPacket/tg/detail';
          if(window.__expired) throw {status:401};
          return {myClaimedAmount:String(window.__amount||0), currencyCode:'USDT', token:'must-not-return'};
        }
        export async function i(body) {
          const endpoint='/asset/v2/redPacket/tg/info';
          if(window.__expired) throw {status:401};
          if(window.__badSchema) return {};
          return {activeStatus:window.__status||'0',
            myClaimedStatus:window.__amount && Number(window.__amount)>0?'1':'0'};
        }
        export async function f(body) {
          const endpoint='/asset/v2/redPacket/tg/claim';
          window.__claims=(window.__claims||0)+1;
          while(!window.__verified) await new Promise(r=>setTimeout(r,20));
          window.__amount=.5;
          return {amount:.5};
        }'''
        async def route(r):
            if r.request.url.endswith('.js'):
                await r.fulfill(content_type='application/javascript',body=source)
            else:
                await r.fulfill(content_type='text/html',body='''<script type="module">
                import {g} from '/assets/js/tgRedPacket-Fixture.js';
                await g({redPacketNo:'RP123'}); window.__ready=true;
                </script>''')
        await self.page.route('https://mobile.vbipay.com/**',route)
        await self.page.goto('https://mobile.vbipay.com/test')
        await self.page.wait_for_function('window.__ready === true')
        self.bridge=VbipayApiBridge(self.page)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()

    async def test_readonly_uses_cached_module_without_claim_or_credentials(self):
        result=await self.bridge.detail('RP123')
        self.assertTrue(result['known'])
        self.assertNotIn('token',result)
        self.assertEqual(await self.page.evaluate('window.__moduleLoads'),1)
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_claim_waits_for_existing_verification_handler(self):
        async def verify(page):await page.evaluate('window.__verified=true')
        outcome=await self.bridge.claim('RP123',verify)
        self.assertEqual((outcome.state,outcome.amount),('claimed','0.5'))
        self.assertEqual(await self.page.evaluate('window.__claims'),1)

    async def test_already_claimed_never_submits(self):
        await self.page.evaluate('window.__amount=.5')
        outcome=await self.bridge.claim('RP123',AsyncMock())
        self.assertEqual(outcome.state,'already_claimed')
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_expired_login_never_submits(self):
        await self.page.evaluate('window.__expired=true')
        outcome=await self.bridge.claim('RP123',AsyncMock())
        self.assertEqual(outcome.state,'login_required')
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_unknown_info_schema_never_submits(self):
        await self.page.evaluate("window.__badSchema=true")
        outcome=await self.bridge.claim('RP123',AsyncMock())
        self.assertEqual(outcome.state,'unavailable')
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_preflight_without_receipt_is_ready(self):
        result=await self.bridge.preflight('RP123')
        self.assertEqual(result,{'state':'ready'})
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_closed_packet_never_submits(self):
        for status,reason in [('1','finished'),('2','expired')]:
            await self.page.evaluate('(s)=>window.__status=s',status)
            result=await self.bridge.claim('RP123',AsyncMock())
            self.assertEqual((result.state,result.reason),('closed',reason))
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_wrong_origin_never_submits(self):
        await self.page.goto('about:blank')
        result=await self.bridge.preflight('RP123')
        self.assertEqual(result['reason'],'wrong_origin')

    async def test_preflight_waits_for_resource_loading(self):
        await self.page.evaluate("""() => {
          performance.clearResourceTimings();
          setTimeout(()=>fetch('/assets/js/tgRedPacket-Fixture.js'),250);
        }""")
        result=await self.bridge.preflight('RP123',timeout=2)
        self.assertEqual(result['state'],'ready')
        self.assertIsNone(await self.page.evaluate('window.__claims'))

    async def test_preflight_timeout_never_submits(self):
        await self.page.evaluate('performance.clearResourceTimings()')
        with self.assertRaises(TimeoutError):
            await self.bridge.preflight('RP123',timeout=.2)
        self.assertIsNone(await self.page.evaluate('window.__claims'))
