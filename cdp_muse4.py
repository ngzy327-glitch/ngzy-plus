#!/usr/bin/env python3
"""Create proxied context, override UA, navigate to muse.ai."""
import json
import websocket
import time

CDP_WS = "ws://127.0.0.1:8088/v1/cdp/devtools/browser/7933e019-6511-433a-9322-ead5755c7cd5"

def cdp_call(ws, method, params=None, msg_id=None, session_id=None):
    if msg_id is None:
        msg_id = cdp_call._id
        cdp_call._id += 1
    msg = {"id": msg_id, "method": method}
    if params:
        msg["params"] = params
    if session_id:
        msg["sessionId"] = session_id
    ws.send(json.dumps(msg))
    while True:
        resp = json.loads(ws.recv())
        if resp.get("id") == msg_id:
            return resp
cdp_call._id = 1

def main():
    browser_ws = websocket.create_connection(CDP_WS, timeout=15)
    
    resp = cdp_call(browser_ws, "Target.createBrowserContext", {
        "proxyServer": "127.0.0.1:18080"
    })
    ctx_id = resp["result"]["browserContextId"]
    
    resp = cdp_call(browser_ws, "Target.createTarget", {
        "url": "about:blank",
        "browserContextId": ctx_id
    })
    target_id = resp["result"]["targetId"]
    
    resp = cdp_call(browser_ws, "Target.attachToTarget", {
        "targetId": target_id, "flatten": True
    })
    sid = resp["result"]["sessionId"]
    
    cdp_call(browser_ws, "Page.enable", session_id=sid)
    cdp_call(browser_ws, "Runtime.enable", session_id=sid)
    cdp_call(browser_ws, "Network.enable", session_id=sid)
    
    # Override User-Agent to avoid 307 redirect
    cdp_call(browser_ws, "Network.setUserAgentOverride", {
        "userAgent": "Mozilla/5.0"
    }, session_id=sid)
    
    # Block auth redirect domains
    cdp_call(browser_ws, "Network.setBlockedURLs", {
        "urls": ["*auth.muse.ai*", "*facebook.com*", "*fbcdn.net*"]
    }, session_id=sid)
    
    print("Navigating to muse.ai with simple UA...")
    resp = cdp_call(browser_ws, "Page.navigate", {"url": "https://muse.ai/"}, session_id=sid)
    err = resp.get("result", {}).get("errorText", "none")
    print(f"Navigate error: {err}")
    
    time.sleep(6)
    
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "location.href",
        "returnByValue": True
    }, session_id=sid)
    url = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"URL: {url}")
    
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "document.body.innerText.slice(0, 300)",
        "returnByValue": True
    }, session_id=sid)
    txt = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Text: {txt[:200]}")
    
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "document.querySelector('input[aria-label=\"Mobile number or email\"]') ? 'FOUND' : 'NOT_FOUND'",
        "returnByValue": True
    }, session_id=sid)
    found = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Input: {found}")
    
    print(f"\nTARGET_ID={target_id}")
    browser_ws.close()

if __name__ == "__main__":
    main()
