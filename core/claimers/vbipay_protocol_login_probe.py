import asyncio,json,time
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from core.claimers.vbipay_protocol import DirectClient,ProtocolKeys

async def run_login_probe(claimer,page,tm,url):
    tm['clicked']=time.time();tm['challenge_failed']=True
    result={'state':'not_started','claim_calls':0}
    client=None
    try:
        async with asyncio.timeout(28):
            marker=Path('/opt/ngzy-plus-debug/protocol-login-probe.lock')
            try:
                with marker.open('x') as f:f.write('reserved\n')
                marker.chmod(0o600)
            except FileExistsError:
                result['state']='already_probed';return False,'协议登录检查已运行，不重复操作'
            result['stage']='browser_fingerprint'
            await asyncio.wait_for(page.wait_for_function("!!localStorage.getItem('device_fingerprint')",timeout=10000),11)
            fingerprint=await asyncio.wait_for(page.evaluate("localStorage.getItem('device_fingerprint')"),3)
            ua=await asyncio.wait_for(page.evaluate('navigator.userAgent'),3)
            cookies=await asyncio.wait_for(page.context.cookies('https://mobile.vbipay.com'),3)
            result['cf_cookie_present']=any(c['name']=='cf_clearance' for c in cookies)
            init_data=parse_qs(urlsplit(url).fragment).get('tgWebAppData',[''])[0]
            if not init_data:raise ValueError('Missing initData')
            result['fingerprint_available']=bool(fingerprint)
            result['stage']='direct_login'
            client=DirectClient(ProtocolKeys.load('/opt/ngzy-plus-config/vbipay-protocol.json'),user_agent=ua)
            for cookie in cookies:client.session.cookies.set(cookie['name'],cookie['value'],domain=cookie['domain'],path=cookie['path'])
            result.update(await client.login(init_data,fingerprint))
            result['state']='login_ok' if result.get('logged_in') else 'login_failed'
    except Exception as error:
        result['state']='probe_error';result['error_type']=type(error).__name__
    finally:
        if client:client.close()
        target=Path('/opt/ngzy-plus-debug/protocol-login-probe.json');target.write_text(json.dumps(result));target.chmod(0o600)
        tm['lines']=[{'tag':'direct_login_probe','output':json.dumps(result)}]
        tm['fail_reason']='只读协议登录检查：'+result['state']+'，未提交领取'
    return False,tm['fail_reason']
