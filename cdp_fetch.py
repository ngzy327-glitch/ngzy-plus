#!/usr/bin/env python3
"""Use CDP Fetch to serve muse.ai HTML directly, bypassing 307 redirect."""
import json
import websocket
import time
import base64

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
    # Don't wait for response - used for events
    return msg_id
cdp_call._id = 1

def cdp_call_sync(ws, method, params=None, msg_id=None, session_id=None, timeout=10):
    if msg_id is None:
        msg_id = cdp_call._id
        cdp_call._id += 1
    msg = {"id": msg_id, "method": method}
    if params:
        msg["params"] = params
    if session_id:
        msg["sessionId"] = session_id
    ws.send(json.dumps(msg))
    ws.settimeout(timeout)
    while True:
        resp = json.loads(ws.recv())
        if resp.get("id") == msg_id:
            return resp

def main():
    # Read the pre-fetched muse.ai HTML
    with open("/tmp/muse_page.html", "rb") as f:
        html = f.read()
    html_b64 = base64.b64encode(html).decode()
    print(f"Loaded {len(html)} bytes of muse.ai HTML")
    
    browser_ws = websocket.create_connection(CDP_WS, timeout=30)
    
    resp = cdp_call_sync(browser_ws, "Target.createBrowserContext", {
        "proxyServer": "127.0.0.1:18080"
    })
    ctx_id = resp["result"]["browserContextId"]
    
    resp = cdp_call_sync(browser_ws, "Target.createTarget", {
        "url": "about:blank",
        "browserContextId": ctx_id
    })
    target_id = resp["result"]["targetId"]
    
    resp = cdp_call_sync(browser_ws, "Target.attachToTarget", {
        "targetId": target_id, "flatten": True
    })
    sid = resp["result"]["sessionId"]
    
    cdp_call_sync(browser_ws, "Page.enable", session_id=sid)
    cdp_call_sync(browser_ws, "Runtime.enable", session_id=sid)
    cdp_call_sync(browser_ws, "Network.enable", session_id=sid)
    cdp_call_sync(browser_ws, "Fetch.enable", session_id=sid)
    
    print(f"Context: {ctx_id}, Target: {target_id}, Session: {sid}")
    print("Navigating to muse.ai (Fetch will intercept)...")
    
    # Navigate - this will trigger Fetch.requestPaused
    cdp_call(browser_ws, "Page.navigate", {"url": "https://muse.ai/"}, session_id=sid)
    
    # Handle intercepted requests
    start = time.time()
    fulfilled_main = False
    while time.time() - start < 15:
        try:
            browser_ws.settimeout(2)
            msg = json.loads(browser_ws.recv())
        except websocket.WebSocketTimeoutException:
            continue
        except Exception:
            break
        
        if msg.get("method") == "Fetch.requestPaused":
            params = msg["params"]
            req_id = params["requestId"]
            req_url = params["request"]["url"]
            res_type = params.get("resourceType", "")
            
            if "muse.ai/" == req_url.rstrip("/") or req_url == "https://muse.ai/" or req_url == "https://muse.ai":
                # Main document - serve our HTML
                print(f"[fetch] Fulfilling main doc: {req_url}")
                cdp_call(browser_ws, "Fetch.fulfillRequest", {
                    "requestId": req_id,
                    "responseCode": 200,
                    "responseHeaders": [
                        {"name": "Content-Type", "value": "text/html; charset=utf-8"},
                        {"name": "Content-Length", "value": str(len(html))}
                    ],
                    "body": html_b64
                }, session_id=sid)
                fulfilled_main = True
            else:
                # Sub-resources - continue normally
                cdp_call(browser_ws, "Fetch.continueRequest", {
                    "requestId": req_id
                }, session_id=sid)
    
    time.sleep(3)
    
    # Check the page
    resp = cdp_call_sync(browser_ws, "Runtime.evaluate", {
        "expression": "location.href",
        "returnByValue": True
    }, session_id=sid)
    url = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"URL: {url}")
    
    resp = cdp_call_sync(browser_ws, "Runtime.evaluate", {
        "expression": "document.querySelector('input[aria-label=\"Mobile number or email\"]') ? 'FOUND' : 'NOT_FOUND'",
        "returnByValue": True
    }, session_id=sid)
    found = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Input: {found}")
    
    if found == "FOUND":
        # Get the input element details
        resp = cdp_call_sync(browser_ws, "Runtime.evaluate", {
            "expression": """
            JSON.stringify({
                input: document.querySelector('input[aria-label="Mobile number or email"]')?.outerHTML.slice(0, 200),
                buttons: Array.from(document.querySelectorAll('button')).map(b => b.innerText.trim()).filter(t => t)
            })
            """,
            "returnByValue": True
        }, session_id=sid)
        details = resp.get("result", {}).get("result", {}).get("value", "")
        print(f"Details: {details}")
    
    print(f"\nTARGET_ID={target_id}")
    print(f"SESSION_ID={sid}")
    browser_ws.close()

if __name__ == "__main__":
    main()
