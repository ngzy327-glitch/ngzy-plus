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
          if(window.__receiptMissing && window.__claims) return {};
          return {myClaimedAmount:String(window.__amount||0), currencyCode:'USDT', token:'must-not-return'};
        }
        export async function i(body) {
          const endpoint='/asset/v2/redPacket/tg/info';
          window.__infos=(window.__infos||0)+1;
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

    async def test_missing_receipt_reports_exact_stage(self):
        await self.page.evaluate('window.__receiptMissing=true;window.__verified=true')
        outcome=await self.bridge.claim('RP123',AsyncMock())
        self.assertEqual(outcome.state,'unconfirmed')
        self.assertEqual(outcome.reason,'receipt_field_missing')
        self.assertTrue(outcome.diagnostic['claim_resolved'])
        self.assertFalse(outcome.diagnostic['receipt_known'])
        self.assertIsNotNone(outcome.claim_ms)
        self.assertEqual(await self.page.evaluate('window.__claims'),1)

    async def test_preflight_info_is_reused_once_for_same_packet(self):
        await self.page.evaluate('window.__verified=true')
        self.assertEqual((await self.bridge.preflight('RP123'))['state'],'ready')
        outcome=await self.bridge.claim('RP123',AsyncMock())
        self.assertEqual(outcome.state,'claimed')
        self.assertEqual(await self.page.evaluate('window.__infos'),1)
        self.assertEqual(await self.page.evaluate('window.__claims'),1)
        self.assertIsNotNone(outcome.diagnostic['claim_finished_at'])

    async def test_cached_info_not_reused_for_different_packet(self):
        await self.page.evaluate('window.__verified=true')
        await self.bridge.preflight('RP123')
        await self.bridge.claim('RP456',AsyncMock())
        self.assertEqual(await self.page.evaluate('window.__infos'),2)


class StrategyTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_time_excluded_and_no_ui_fallback(self):
        import time
        from unittest.mock import patch
        from core.claimers.vbipay_api import run_api_strategy, ApiOutcome
        bridge=SimpleNamespace(preflight=AsyncMock(return_value={'state':'ready'}),
            claim=AsyncMock(return_value=ApiOutcome('claimed','0.5','USDT',claim_ms=100,receipt_ms=500)))
        tm={'detect':time.time()-1}
        claimer=SimpleNamespace(_mark=lambda tm,stage:tm.update(step=stage))
        with patch('core.claimers.vbipay_api.VbipayApiBridge',return_value=bridge):
            ok,text=await run_api_strategy(claimer,object(),tm,'RP123')
        self.assertTrue(ok)
        self.assertLess(tm['api_total_ms'],750)
        self.assertEqual(tm['api_receipt_ms'],500)
        self.assertTrue(tm['clicked'])
        self.assertTrue(tm['challenge_failed'])
        bridge.claim.assert_awaited_once()

    async def test_preflight_failure_never_submits(self):
        from unittest.mock import patch
        from core.claimers.vbipay_api import run_api_strategy
        bridge=SimpleNamespace(preflight=AsyncMock(return_value={'state':'closed','reason':'expired'}),claim=AsyncMock())
        tm={};claimer=SimpleNamespace(_mark=lambda tm,stage:None)
        with patch('core.claimers.vbipay_api.VbipayApiBridge',return_value=bridge):
            ok,text=await run_api_strategy(claimer,object(),tm,'RP123')
        self.assertFalse(ok);bridge.claim.assert_not_awaited()
        self.assertIn('expired',text)
        self.assertTrue(tm['challenge_failed'])

    async def test_rejection_has_timing_and_no_repeat(self):
        import time
        from unittest.mock import patch
        from core.claimers.vbipay_api import run_api_strategy, ApiOutcome
        bridge=SimpleNamespace(preflight=AsyncMock(return_value={'state':'ready'}),
            claim=AsyncMock(return_value=ApiOutcome('rejected',code=60012,claim_ms=100)))
        tm={'detect':time.time()};claimer=SimpleNamespace(_mark=lambda tm,stage:None)
        with patch('core.claimers.vbipay_api.VbipayApiBridge',return_value=bridge):
            ok,text=await run_api_strategy(claimer,object(),tm,'RP123')
        self.assertFalse(ok);self.assertIn('60012',text)
        self.assertIn('api_total_ms',tm);bridge.claim.assert_awaited_once()


class RolloutTests(unittest.TestCase):
    def test_only_explicit_accounts_use_api(self):
        import tempfile,json
        from pathlib import Path
        from unittest.mock import patch
        from core.claimers.vbipay_api import api_enabled
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'rollout.json'
            with patch('core.claimers.vbipay_api.ROLLOUT_FILE',str(path)):
                self.assertFalse(api_enabled(SimpleNamespace(_self_id=100)))
                path.write_text(json.dumps({'telegram_user_ids':[100,200,300]}))
                self.assertTrue(api_enabled(SimpleNamespace(_self_id=100)))
                self.assertFalse(api_enabled(SimpleNamespace(_self_id=400)))
                self.assertFalse(api_enabled(SimpleNamespace()))
                path.write_text('{bad')
                self.assertFalse(api_enabled(SimpleNamespace(_self_id=100)))


class VerificationWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_timeout_keeps_original_claim_alive(self):
        calls=[]
        async def evaluate(js,arg=None):
            if arg:
                calls.append(arg['operation'])
                await asyncio.sleep(.25)
                return {'state':'claimed','amount':'0.5','currency':'USDT'}
            return {}
        page=SimpleNamespace(evaluate=evaluate)
        result=await VbipayApiBridge(page).claim('RP123',AsyncMock(side_effect=TimeoutError))
        self.assertEqual(result.state,'claimed')
        self.assertGreater(result.diagnostic['probe_timeouts'],0)
        self.assertEqual(calls,['claim'])

    async def test_claim_completion_does_not_wait_for_stalled_probe(self):
        import time
        async def evaluate(js,arg=None):
            if arg:
                await asyncio.sleep(.1)
                return {'state':'claimed','amount':'0.5','currency':'USDT'}
            return {}
        async def probe(page):await asyncio.Future()
        start=time.monotonic()
        result=await VbipayApiBridge(SimpleNamespace(evaluate=evaluate)).claim('RP123',probe)
        self.assertEqual(result.state,'claimed')
        self.assertLess(time.monotonic()-start,1)
