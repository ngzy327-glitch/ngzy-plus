#!/usr/bin/env python3
"""Isolated protocol probe. Never changes the running service or prints credentials."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.claimers.vbipay_protocol import DirectClient, ProtocolKeys, ProtocolError, DEFAULT_USER_AGENT
from core.claimers.vbipay_protocol_flow import run_claim


async def main(args):
    keys = ProtocolKeys.load(args.protocol_file)
    from Crypto.PublicKey import RSA
    print(json.dumps({'stage':'crypto_import','request_key_bits':RSA.import_key(keys.public_key).size_in_bits(),
        'response_key_bits':RSA.import_key(keys.private_key).size_in_bits()}),flush=True)
    page = browser = pw = None
    client = None
    try:
        if args.webview_url_file:
            url = Path(args.webview_url_file).read_text().strip()
            parsed = urlsplit(url)
            if parsed.scheme!='https' or parsed.hostname!='mobile.vbipay.com':
                raise ProtocolError('Unexpected WebView origin')
            init_data = parse_qs(parsed.fragment).get('tgWebAppData',[''])[0]
            from playwright.async_api import async_playwright
            from core.claimers.vbipay import _TG_WEBAPP_EMULATE_JS, VbipayClaimer, _FP_BUILD
            pw = await asyncio.wait_for(async_playwright().start(),10)
            options = {'headless':not args.headed}
            if args.chrome:options['executable_path']=args.chrome
            if args.proxy:options['proxy']={'server':args.proxy}
            browser = await asyncio.wait_for(pw.chromium.launch(**options),15)
            context = await asyncio.wait_for(browser.new_context(locale='zh-CN',timezone_id='Asia/Shanghai',user_agent=DEFAULT_USER_AGENT,is_mobile=True,has_touch=True,viewport={'width':390,'height':844}),5)
            page = await asyncio.wait_for(context.new_page(),5)
            await asyncio.wait_for(page.add_init_script('('+_TG_WEBAPP_EMULATE_JS+')()'),3)
            await asyncio.wait_for(page.goto(url,wait_until='domcontentloaded',timeout=20000),22)
            await asyncio.wait_for(page.wait_for_function("!!localStorage.getItem('device_fingerprint')",timeout=15000),16)
            fingerprint = await asyncio.wait_for(page.evaluate("localStorage.getItem('device_fingerprint')"),3)
            ua = await asyncio.wait_for(page.evaluate('navigator.userAgent'),3)
            client = DirectClient(keys,proxy=args.proxy,user_agent=ua)
            for cookie in await asyncio.wait_for(context.cookies('https://mobile.vbipay.com'),3):
                client.session.cookies.set(cookie['name'],cookie['value'],domain=cookie['domain'],path=cookie['path'])
            # Reuse existing browser-only verification code; no Telegram client/session copy.
            solver = VbipayClaimer(None,None)
            solver._fp_build = _FP_BUILD
            solver._fp = {'context':{'user_agent':ua}}
            async def slider(p):
                return await asyncio.wait_for(solver._solve_slider(p,{}),22)
        else:
            init_data = Path(args.initdata_file).read_text().strip()
            fingerprint = Path(args.fingerprint_file).read_text().strip()
            client = DirectClient(keys,proxy=args.proxy)
            slider = None
        if not init_data:
            raise ProtocolError('Missing initData')
        login = await client.login(init_data,fingerprint)
        print(json.dumps({'stage':'login',**login}),flush=True)
        if not login['logged_in'] or args.action=='login':
            return
        if args.action=='detail':
            d = await client.detail(args.redno,args.profile)
            data = d.get('data',d)
            print(json.dumps({'stage':'detail','code':d.get('code'),'http_status':d.get('http_status'),
                'own_amount':data.get('myClaimedAmount') if isinstance(data,dict) else None}),flush=True)
            return
        result = await run_claim(client,args.redno,profile=args.profile,page=page,slider=slider)
        print(json.dumps({'stage':'result',**result},ensure_ascii=False),flush=True)
    except Exception as error:
        print(json.dumps({'stage':'error','error_type':type(error).__name__}),flush=True)
        raise SystemExit(1)
    finally:
        if client:client.close()
        if browser:
            try:await asyncio.wait_for(browser.close(),5)
            except Exception:pass
        if pw:
            try:await asyncio.wait_for(pw.stop(),5)
            except Exception:pass


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--protocol-file',required=True)
    p.add_argument('--action',choices=['login','detail','claim'],default='detail')
    p.add_argument('--profile',choices=['provided','tg'],default='provided')
    p.add_argument('--redno',required=True)
    p.add_argument('--webview-url-file')
    p.add_argument('--initdata-file')
    p.add_argument('--fingerprint-file')
    p.add_argument('--proxy')
    p.add_argument('--chrome')
    p.add_argument('--headed',action='store_true')
    args=p.parse_args()
    if not args.webview_url_file and not (args.initdata_file and args.fingerprint_file):
        p.error('Provide a WebView URL file or initData + fingerprint files')
    asyncio.run(main(args))
