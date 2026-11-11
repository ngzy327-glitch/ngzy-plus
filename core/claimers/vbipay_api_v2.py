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
  try {
    if (operation==='detail') return safe(await detail({redPacketNo:packetNo}));
    // Match the official claim page: info is valid before any receipt exists.
    const packet=await info({redPacketNo:packetNo});
    if (!packet || !['0','1','2'].includes(packet.activeStatus) ||
        !['0','1'].includes(packet.myClaimedStatus))
      return {state:'unavailable',reason:'info_schema_changed'};
    if (packet.myClaimedStatus==='1') {
      const receipt=safe(await detail({redPacketNo:packetNo}));
      return {...receipt,state:'already_claimed'};
    }
    if (packet.activeStatus!=='0') return {state:'closed',reason:
      packet.activeStatus==='2'?'expired':'finished'};
    if (operation==='preflight') return {state:'ready'};
    // This is the ordinary client call. Its interceptor supplies mandatory
    // authentication, signing, encryption and verification, including retries
    // only as implemented by the wallet itself. No validation header is forged.
    await claim({redPacketNo:packetNo});
    const after=safe(await detail({redPacketNo:packetNo}));
    if (after.known && Number(after.amount)>0) return {...after,state:'claimed'};
    return {state:'unconfirmed'};
  } catch (error) {
    // Do not return headers, response bodies, tokens or initData to Python.
    const code=Number.isInteger(error?.code)?error.code:null;
    const status=Number.isInteger(error?.status)?error.status:null;
    return {state:status===401?'login_required':'rejected',code,reason:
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
        try:
            async with asyncio.timeout(35):
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=.1)
                    if done:
                        break
                    await asyncio.wait_for(solve_challenge(self.page), 25)
                data = await task
        except TimeoutError:
            return ApiOutcome('unconfirmed')
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        amount = data.get('amount')
        if data.get('state') in ('claimed', 'already_claimed'):
            try:
                if not Decimal(amount).is_finite() or Decimal(amount) <= 0:
                    return ApiOutcome('unconfirmed')
            except (InvalidOperation, TypeError):
                return ApiOutcome('unconfirmed')
        return ApiOutcome(data.get('state', 'unconfirmed'), amount,
                          data.get('currency'), data.get('code'), data.get('reason'))
