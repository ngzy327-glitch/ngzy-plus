"""Bounded direct-HTTP experiment; credentials never leave its browser/process."""
import asyncio
from decimal import Decimal, InvalidOperation
from .vbipay_protocol import ProtocolError
import json
import time


class ChallengeError(ValueError):
    pass


CAPTCHA_INIT = r'''({sceneId,prefix,region}) => {
  window.__vbDirectCaptcha={token:null,error:false};
  let mount=document.getElementById('vb-direct-captcha');
  if(!mount){mount=document.createElement('div');mount.id='vb-direct-captcha';document.body.appendChild(mount);}
  window.AliyunCaptchaConfig={region,prefix};
  window.initAliyunCaptcha({SceneId:sceneId,mode:'popup',element:'#vb-direct-captcha',
    getInstance:instance=>{window.__vbDirectCaptchaInstance=instance;if(typeof instance.show==='function')instance.show();},
    onSuccess:d=>{const v=d?.captchaVerifyParam;
      if(typeof v==='string'&&v)window.__vbDirectCaptcha.token=v;
      else if(v&&typeof v==='object')window.__vbDirectCaptcha.token=JSON.stringify(v);
      else window.__vbDirectCaptcha.error=true;},
    onError:()=>{window.__vbDirectCaptcha.error=true;}});
}'''


def challenge_metadata(response):
    data = response.get('data')
    if not isinstance(data, dict):
        return {}
    return {k:v for k in ('challengeMethod','sceneId','prefix','region','scene')
            if isinstance((v:=data.get(k)), str) and len(v) <= 256}


async def solve_challenge(page, challenge, solve_slider):
    if challenge.get('challengeMethod') != 'aliyun':
        raise ChallengeError('unsupported_challenge_method')
    if not all(challenge.get(k) for k in ('sceneId','prefix','region')):
        raise ChallengeError('incomplete_challenge_configuration')
    async with asyncio.timeout(30):
        await asyncio.wait_for(page.evaluate(
            '(c)=>window.AliyunCaptchaConfig={region:c.region,prefix:c.prefix}',challenge), 3)
        loaded = await asyncio.wait_for(page.evaluate("typeof window.initAliyunCaptcha==='function'"), 3)
        if not loaded:
            await asyncio.wait_for(page.add_script_tag(url=
                'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js'), 8)
        await asyncio.wait_for(page.evaluate(CAPTCHA_INIT, challenge), 3)
        from core.claimers.vbipay import _SLIDER_VISIBLE_JS
        while True:
            state = await asyncio.wait_for(page.evaluate('window.__vbDirectCaptcha'), 3)
            if state and state.get('token'):
                return state['token']
            if state and state.get('error'):
                raise ChallengeError('captcha_sdk_error')
            if await asyncio.wait_for(page.evaluate(_SLIDER_VISIBLE_JS), 3):
                await asyncio.wait_for(solve_slider(page), 20)
            await asyncio.sleep(.1)


async def run_claim(client, number, *, profile='provided', page=None, slider=None):
    result = {'state':'unconfirmed','stage':'detail','captcha_obtained':False,'claim_calls':0}
    started = time.monotonic()
    try:
        # Read first. Never replay an existing receipt as a new claim.
        detail = await client.detail(number, profile)
        data = detail.get('data',detail)
        own = data.get('myClaimedAmount') if isinstance(data,dict) else None
        if own is not None and Decimal(str(own)) > 0:
            return dict(result,state='already_claimed',amount=str(own))
        if detail.get('http_status'):
            return dict(result,state='detail_http_rejected',http_status=detail['http_status'])
        result['stage'] = 'claim'
        result['claim_calls'] += 1
        response = await client.claim(number,profile=profile)
        result['first_code'] = response.get('code')
        if response.get('http_status'):
            return dict(result,state='claim_http_rejected',http_status=response['http_status'])
        if str(response.get('code')) == '100004':
            metadata = challenge_metadata(response)
            result['challenge'] = metadata
            if page is None or slider is None:
                return dict(result,state='verification_required')
            result['stage'] = 'captcha'
            token = await solve_challenge(page,metadata,slider)
            result['captcha_obtained'] = True
            # One continuation only, after an explicit verification-required response.
            result['stage'] = 'claim_continuation'
            result['claim_calls'] += 1
            response = await client.claim(number,profile=profile,captcha=token)
        result['claim_ms'] = round((time.monotonic()-started)*1000)
        result['final_code'] = response.get('code')
        result['stage'] = 'receipt'
        receipt_start = time.monotonic()
        detail = await client.detail(number,profile)
        result['receipt_ms'] = round((time.monotonic()-receipt_start)*1000)
        data = detail.get('data',detail)
        if isinstance(data,dict):
            amount = Decimal(str(data.get('myClaimedAmount','0')))
            if amount.is_finite() and amount > 0:
                return dict(result,state='claimed',amount=str(amount),currency=data.get('currencyCode'))
        return result
    except ChallengeError as e:
        return dict(result,state='unconfirmed',error=str(e))
    except (ValueError,InvalidOperation,TimeoutError,ProtocolError) as e:
        return dict(result,state='unconfirmed',error=type(e).__name__)
    finally:
        # Never persist full responses, initData, cookies or captcha parameters.
        if page is not None:
            try:
                await asyncio.wait_for(page.evaluate('delete window.__vbDirectCaptcha; delete window.__vbDirectCaptchaInstance'), 2)
            except Exception:
                pass
