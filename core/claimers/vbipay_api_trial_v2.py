"""Single, explicitly authorized API trial. No credentials are exported."""
import asyncio
import json
from pathlib import Path
import time
from core.claimers.vbipay_api_v2 import VbipayApiBridge


def reserve_trial():
    path=Path('/opt/ngzy-plus-debug/api-trial-third.lock')
    try:
        with path.open('x') as f:f.write('reserved\n')
        path.chmod(0o600)
        return True
    except FileExistsError:
        return False


async def run_trial(claimer,page,tm,number):
    record={'account_id':1,'packet_no':number,'state':'unconfirmed','verification_ms':0,
            'verification_rounds':0,'claim_flow_invocations':0}
    start=time.monotonic()
    bridge=VbipayApiBridge(page)
    grace=0.0
    async def verify(p):
        nonlocal grace
        if time.monotonic()<grace:return
        from core.claimers.vbipay import _SLIDER_VISIBLE_JS
        if await asyncio.wait_for(p.evaluate(_SLIDER_VISIBLE_JS),2):
            claimer._mark(tm,'api_verification')
            tick=time.monotonic();record['verification_rounds']+=1
            if record['verification_rounds']>3:
                raise RuntimeError('Verification round limit')
            try:
                verdict=await asyncio.wait_for(claimer._solve_slider(p,tm),20)
                if verdict is True:grace=time.monotonic()+1
            finally:record['verification_ms']+=int((time.monotonic()-tick)*1000)
    try:
        async with asyncio.timeout(29):
            claimer._mark(tm,'api_preflight')
            tick=time.monotonic()
            info=await bridge.preflight(number,timeout=12)
            record['preflight_state']=info.get('state')
            record['preflight_reason']=info.get('reason')
            record['preflight_code']=info.get('code')
            record['preflight_ms']=int((time.monotonic()-tick)*1000)
            if info.get('state')!='ready':
                record['state']='not_ready'
                tm['fail_reason']='接口前置检查: '+str(info.get('state'))+'/'+str(info.get('reason'))
                tm['challenge_failed']=True
                return False,tm['fail_reason']
            claimer._mark(tm,'api_submit')
            tick=time.monotonic()
            record['claim_flow_invocations']=1
            outcome=await bridge.claim(number,verify)
            record['api_ms']=int((time.monotonic()-tick)*1000)
            record.update(state=outcome.state,amount=outcome.amount,currency=outcome.currency,code=outcome.code,reason=outcome.reason)
            if outcome.state=='claimed':
                claimer._mark(tm,'api_success')
                return True,f'成功领取 {outcome.amount} {outcome.currency or ""}，已存入余额'
            if outcome.state=='already_claimed':
                tm['fail_reason']='本账号在接口提交前已经领取过该红包'
                return False,'已领取过红包'
            tm['fail_reason']='接口试运行结果: '+outcome.state+'；未重复提交'
            return False,tm['fail_reason']
    except TimeoutError:
        record['state']='unconfirmed_timeout'
        tm['fail_reason']='接口试运行超时，未确认到账；禁止重复提交'
        return False,tm['fail_reason']
    except asyncio.CancelledError:
        record['state']='unconfirmed_cancelled'
        raise
    except Exception as error:
        record['error_type']=type(error).__name__
        tm['fail_reason']='接口试运行异常，未重复提交'
        return False,tm['fail_reason']
    finally:
        record['trial_ms']=int((time.monotonic()-start)*1000)
        record['total_ms']=int((time.time()-tm.get('detect',time.time()))*1000)
        path=Path('/opt/ngzy-plus-debug/api-trial-third.json')
        path.write_text(json.dumps(record,ensure_ascii=False));path.chmod(0o600)
