"""Call the wallet's already loaded client without copying its credentials.

The page owns initData, its login state, signing, encryption and verification.
Only red-packet data needed to confirm this account's result leaves the page.
"""
import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re


@dataclass(frozen=True)
class ApiOutcome:
    state: str
    amount: str | None = None
    currency: str | None = None
    code: int | None = None
    reason: str | None = None
    claim_ms: float | None = None
    receipt_ms: float | None = None
    diagnostic: dict | None = None


# The module was imported and executed by the normal wallet detail page first.
# Resolve exports by their endpoint, so renamed/minified export names fail closed.
CALL_JS = r"""async ({operation, packetNo}) => {
  if (location.protocol !== 'https:' || location.hostname !== 'mobile.vbipay.com')
    return {state:'unavailable',reason:'wrong_origin'};
  const entry = performance.getEntriesByType('resource').find(x => {
    try { const u=new URL(x.name); return u.origin===location.origin &&
      /^\/assets\/js\/tgRedPacket-[\w-]+\.js$/.test(u.pathname); } catch { return false; }
  });
  if (!entry) return {state:'unavailable',reason:'module_not_ready'};
  let module;
  try { module=await import(entry.name); }
  catch { return {state:'unavailable',reason:'module_load_failed'}; }
  const prefix='/asset/v2/redPacket/tg/';
  const find=op=>Object.values(module).find(fn=>typeof fn==='function' &&
    fn.toString().includes(prefix+op));
  const detail=find('detail'), claim=find('claim'), info=find('info');
  if (!detail || (operation!=='detail' && (!info || !claim)))
    return {state:'unavailable',reason:'exports_changed'};
  const safe=d=>({state:'detail', amount:String(d?.myClaimedAmount ?? ''),
    currency:typeof d?.currencyCode==='string'?d.currencyCode:(typeof d?.currency==='string'?d.currency:''),
    known:!!d && Object.prototype.hasOwnProperty.call(d,'myClaimedAmount')});
  let claimMs=null, receiptStart=null;
  const diag={stage:'info',claim_resolved:false};
  window.__vbApiDiagnostic=diag;
  try {
    if (operation==='detail') return safe(await detail({redPacketNo:packetNo}));
    // Match the official claim page: info is valid before any receipt exists.
    // Reuse only the same packet's very recent read-only preflight, once.
    const cached=window.__vbApiPreflight;
    delete window.__vbApiPreflight;
    const packet=(operation==='claim' && cached?.number===packetNo &&
      performance.now()-cached.at>=0 && performance.now()-cached.at<1000)
      ?cached.packet:await info({redPacketNo:packetNo});
    if (!packet || !['0','1','2'].includes(packet.activeStatus) ||
        !['0','1'].includes(packet.myClaimedStatus))
      return {state:'unavailable',reason:'info_schema_changed'};
    if (packet.myClaimedStatus==='1') {
      const receipt=safe(await detail({redPacketNo:packetNo}));
      return {...receipt,state:'already_claimed'};
    }
    if (packet.activeStatus!=='0') return {state:'closed',reason:
      packet.activeStatus==='2'?'expired':'finished'};
    if (operation==='preflight') {
      window.__vbApiPreflight={number:packetNo,at:performance.now(),packet:{
        activeStatus:packet.activeStatus,myClaimedStatus:packet.myClaimedStatus}};
      return {state:'ready'};
    }
    // This is the ordinary client call. Its interceptor supplies mandatory
    // authentication, signing, encryption and verification, including retries
    // only as implemented by the wallet itself. No validation header is forged.
    diag.stage='claim';
    const claimStart=performance.now();
    try {
      const response=await claim({redPacketNo:packetNo});
      diag.claim_resolved=true;
      diag.claim_response_type=response===null?'null':typeof response;
      diag.claim_response_code=Number.isInteger(response?.code)?response.code:null;
    }
    finally { claimMs=performance.now()-claimStart; diag.claim_finished_at=Date.now(); }
    diag.stage='receipt';
    receiptStart=performance.now();
    const after=safe(await detail({redPacketNo:packetNo}));
    diag.receipt_known=after.known;
    diag.receipt_positive=Number(after.amount)>0;
    diag.stage='receipt_checked';
    if (after.known && Number(after.amount)>0) return {...after,state:'claimed',claim_ms:claimMs,receipt_ms:performance.now()-receiptStart};
    return {state:'unconfirmed',reason:after.known?'receipt_not_positive':'receipt_field_missing',claim_ms:claimMs,receipt_ms:performance.now()-receiptStart};
  } catch (error) {
    // Do not return headers, response bodies, tokens or initData to Python.
    const code=Number.isInteger(error?.code)?error.code:null;
    const status=Number.isInteger(error?.status)?error.status:null;
    return {claim_ms:claimMs,receipt_ms:receiptStart===null?null:performance.now()-receiptStart,state:status===401?'login_required':'rejected',code,reason:
      status===401?'login_expired':(error?.data?.chatUsername?'membership_required':'official_client_rejected')};
  }
}"""


class VbipayApiBridge:
    def __init__(self, page):
        self.page = page

    @staticmethod
    def _packet(number):
        if not re.fullmatch(r"RP[A-Za-z0-9]{1,80}", number):
            raise ValueError('Invalid VBiPay packet number')
        return number

    async def detail(self, number):
        """Read only. Never calls the claim export."""
        number = self._packet(number)
        return await asyncio.wait_for(self.page.evaluate(
            CALL_JS, {'operation': 'detail', 'packetNo': number}), 12)

    async def preflight(self, number, timeout=10):
        """Bounded readiness wait; only read APIs, never a claim."""
        number = self._packet(number)
        async with asyncio.timeout(timeout):
            while True:
                data = await asyncio.wait_for(self.page.evaluate(
                    CALL_JS, {'operation': 'preflight', 'packetNo': number}), 5)
                if data.get('reason') != 'module_not_ready':
                    return data
                await asyncio.sleep(.1)

    async def claim(self, number, solve_challenge):
        """One claim; the normal wallet SDK still enforces verification.

        A timeout is unconfirmed. Do not fall back to another submit path.
        solve_challenge must use the existing normal browser verification flow.
        """
        number = self._packet(number)
        task = asyncio.create_task(self.page.evaluate(
            CALL_JS, {'operation': 'claim', 'packetNo': number}))
        probe_timeouts = 0
        async def watch_verification():
            nonlocal probe_timeouts
            while not task.done():
                try:
                    await asyncio.wait_for(solve_challenge(self.page), 25)
                except TimeoutError:
                    # A stalled browser probe/solver is not a claim rejection.
                    # Keep the one submitted request alive, within its deadline.
                    probe_timeouts += 1
                await asyncio.sleep(.15)
        watcher = asyncio.create_task(watch_verification())
        try:
            async with asyncio.timeout(35):
                while not task.done():
                    done, _ = await asyncio.wait({task, watcher},
                        timeout=.1, return_when=asyncio.FIRST_COMPLETED)
                    if watcher in done:
                        await watcher  # surface real errors; never silently spin
                    if task in done:
                        break
                data = await task
        except TimeoutError:
            return ApiOutcome('unconfirmed', reason='claim_deadline_exceeded',
                              diagnostic={'probe_timeouts':probe_timeouts})
        finally:
            for pending in (watcher, task):
                if not pending.done():
                    pending.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(watcher, task, return_exceptions=True), 2)
            except TimeoutError:
                pass
        amount = data.get('amount')
        if data.get('state') in ('claimed', 'already_claimed'):
            try:
                if not Decimal(amount).is_finite() or Decimal(amount) <= 0:
                    data.update(state='unconfirmed',reason='invalid_receipt_amount')
            except (InvalidOperation, TypeError):
                data.update(state='unconfirmed',reason='invalid_receipt_amount')
        try:
            diagnostic = await asyncio.wait_for(self.page.evaluate('window.__vbApiDiagnostic || {}'), 2)
        except TimeoutError:
            diagnostic = {'diagnostic_read_timeout':True}
        diagnostic['probe_timeouts'] = probe_timeouts
        return ApiOutcome(data.get('state', 'unconfirmed'), amount,
                          data.get('currency'), data.get('code'), data.get('reason'),
                          data.get('claim_ms'), data.get('receipt_ms'), diagnostic)


async def run_api_strategy(claimer, page, tm, number, detail_only=False):
    """Default API path; never hands an ambiguous submission to UI or bot."""
    import time
    bridge = VbipayApiBridge(page)
    tm['challenge_failed'] = True  # automatic retries must not double-submit
    tm['strategy'] = 'vbipay_api'
    grace = 0.0
    async def verify(p):
        nonlocal grace
        if time.monotonic() < grace:
            return
        from core.claimers.vbipay import _SLIDER_VISIBLE_JS
        if await asyncio.wait_for(p.evaluate(_SLIDER_VISIBLE_JS), 2):
            claimer._mark(tm, 'api_verification')
            verdict = await asyncio.wait_for(claimer._solve_slider(p, tm), 20)
            if verdict is True:
                grace = time.monotonic() + 1
    try:
        async with asyncio.timeout(30):
            claimer._mark(tm, 'api_preflight')
            info = await bridge.preflight(number, timeout=10)
            if info.get('state') != 'ready':
                tm['fail_reason'] = '接口前置检查: ' + str(info.get('state')) + '/' + str(info.get('reason'))
                return False, tm['fail_reason']
            if detail_only:
                tm['fail_reason'] = '详情链接不提交领取'
                return False, tm['fail_reason']
            tm['clicked'] = time.time()  # prohibit bot/UI fallback
            claimer._mark(tm, 'api_submit')
            outcome = await bridge.claim(number, verify)
            if outcome.diagnostic:
                tm.setdefault('lines', []).append({'tag':'api_diagnostic','output':__import__('json').dumps(outcome.diagnostic,ensure_ascii=False)})
            # claim_ms ends at the official claim response, before receipt query.
            if outcome.claim_ms is not None:
                tm['api_claim_ms'] = outcome.claim_ms
                tm['api_receipt_ms'] = outcome.receipt_ms
                # The bridge also performs a read-only info request first. Use
                # the receipt boundary to include that setup in total duration.
                tm['api_end'] = time.time() - (outcome.receipt_ms or 0) / 1000
                exact_end = (outcome.diagnostic or {}).get('claim_finished_at')
                if (isinstance(exact_end, (int, float)) and
                        tm.get('detect', 0) <= exact_end / 1000 <= time.time()):
                    tm['api_end'] = exact_end / 1000
                tm['amount'] = tm['api_end']  # existing web log timing endpoint
            if outcome.state == 'claimed':
                claimer._mark(tm, 'api_success')
                return True, f'成功领取 {outcome.amount} {outcome.currency or ""}，已存入余额'
            tm['fail_reason'] = '接口领取: ' + outcome.state + '/' + str(outcome.reason) + '/code=' + str(outcome.code)
            return False, tm['fail_reason']
    except TimeoutError:
        tm['fail_reason'] = '接口超时，结果未确认，禁止重复提交'
        return False, tm['fail_reason']
    except Exception as error:
        tm['fail_reason'] = '接口异常: ' + type(error).__name__ + '，禁止重复提交'
        return False, tm['fail_reason']
    finally:
        tm.setdefault('amount', time.time())
        tm.setdefault('api_end', tm['amount'])
        tm['api_total_ms'] = round((tm['api_end'] - tm.get('detect', tm['api_end'])) * 1000)
        import logging
        logging.getLogger('core.vbipay').info(
            'VBiPay API 领取耗时=%sms 接口处理=%sms 到账核对=%sms 结果=%s',
            tm['api_total_ms'], tm.get('api_claim_ms'), tm.get('api_receipt_ms'),
            tm.get('fail_reason') or 'confirmed')


ROLLOUT_FILE = '/opt/ngzy-plus-config/vbipay-api-accounts.json'


def api_enabled(client):
    """Explicit server-local allowlist; missing/invalid configuration stays on UI."""
    import json
    from pathlib import Path
    try:
        data = json.loads(Path(ROLLOUT_FILE).read_text())
        allowed = data.get('telegram_user_ids', [])
        return (isinstance(allowed, list) and
                getattr(client, '_self_id', None) in allowed and
                all(type(value) is int for value in allowed))
    except (OSError, ValueError, TypeError, AttributeError):
        return False
