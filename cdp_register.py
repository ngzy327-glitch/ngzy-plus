#!/usr/bin/env python3
"""Load muse.ai, fill email, click Continue, capture API response."""
import json
import websocket
import time
import base64

CDP_WS = "ws://127.0.0.1:8088/v1/cdp/devtools/browser/7933e019-6511-433a-9322-ead5755c7cd5"
TEST_EMAIL = "test_user_12345@example.com"

def cdp_send(ws, method, params=None, msg_id=None, session_id=None):
    if msg_id is None:
        msg_id = cdp_send._id
        cdp_send._id += 1
    msg = {"id": msg_id, "method": method}
    if params:
        msg["params"] = params
    if session_id:
        msg["sessionId"] = session_id
    ws.send(json.dumps(msg))
    return msg_id

def cdp_sync(ws, method, params=None, session_id=None, timeout=10):
    mid = cdp_send(ws, method, params, session_id=session_id)
    ws.settimeout(timeout)
    while True:
        resp = json.loads(ws.recv())
        if resp.get("id") == mid:
            return resp
cdp_send._id = 1

def main():
    with open("/tmp/muse_page.html", "rb") as f:
        html = f.read()
    html_b64 = base64.b64encode(html).decode()
    
    browser_ws = websocket.create_connection(CDP_WS, timeout=30)
    
    resp = cdp_sync(browser_ws, "Target.createBrowserContext", {"proxyServer": "127.0.0.1:18080"})
    ctx_id = resp["result"]["browserContextId"]
    
    resp = cdp_sync(browser_ws, "Target.createTarget", {"url": "about:blank", "browserContextId": ctx_id})
    target_id = resp["result"]["targetId"]
    
    resp = cdp_sync(browser_ws, "Target.attachToTarget", {"targetId": target_id, "flatten": True})
    sid = resp["result"]["sessionId"]
    
    cdp_sync(browser_ws, "Page.enable", session_id=sid)
    cdp_sync(browser_ws, "Runtime.enable", session_id=sid)
    cdp_sync(browser_ws, "Network.enable", session_id=sid)
    cdp_sync(browser_ws, "Fetch.enable", session_id=sid)
    
    print(f"Target: {target_id}")
    
    # Navigate
    cdp_send(browser_ws, "Page.navigate", {"url": "https://muse.ai/"}, session_id=sid)
    
    # Handle Fetch events
    start = time.time()
    while time.time() - start < 10:
        try:
            browser_ws.settimeout(1)
            msg = json.loads(browser_ws.recv())
        except websocket.WebSocketTimeoutException:
            continue
        if msg.get("method") == "Fetch.requestPaused":
            params = msg["params"]
            req_id = params["requestId"]
            url = params["request"]["url"]
            if url.rstrip("/") in ("https://muse.ai", "https://muse.ai/"):
                cdp_send(browser_ws, "Fetch.fulfillRequest", {
                    "requestId": req_id, "responseCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
                    "body": html_b64
                }, session_id=sid)
                print(f"[fetch] Served main doc")
            else:
                cdp_send(browser_ws, "Fetch.continueRequest", {"requestId": req_id}, session_id=sid)
    
    # Wait for JS to load and hydrate
    print("Waiting for page hydration...")
    time.sleep(5)
    
    # Check if input is ready
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": "document.querySelector('input[aria-label=\"Mobile number or email\"]') ? 'READY' : 'NOT_READY'",
        "returnByValue": True
    }, session_id=sid)
    print(f"Input status: {resp.get('result',{}).get('result',{}).get('value')}")
    
    # Fill email
    print(f"Filling email: {TEST_EMAIL}")
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": f"""
        const input = document.querySelector('input[aria-label="Mobile number or email"]');
        if (input) {{
            input.focus();
            input.value = '{TEST_EMAIL}';
            input.dispatchEvent(new Event('input', {{bubbles: true}}));
            input.dispatchEvent(new Event('change', {{bubbles: true}}));
            'FILLED: ' + input.value;
        }} else {{
            'NO_INPUT';
        }}
        """,
        "returnByValue": True
    }, session_id=sid)
    print(f"Fill result: {resp.get('result',{}).get('result',{}).get('value')}")
    
    # Find and click Continue button
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": """
        const buttons = Array.from(document.querySelectorAll('button'));
        const continueBtn = buttons.find(b => b.innerText.trim() === 'Continue');
        if (continueBtn) {
            continueBtn.click();
            'CLICKED Continue';
        } else {
            'NO_CONTINUE_BTN. Buttons: ' + buttons.map(b => b.innerText.trim()).join(',');
        }
        """,
        "returnByValue": True
    }, session_id=sid)
    print(f"Click result: {resp.get('result',{}).get('result',{}).get('value')}")
    
    # Wait for API response
    print("Waiting for response...")
    time.sleep(5)
    
    # Check page state
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": "document.body.innerText.slice(0, 500)",
        "returnByValue": True
    }, session_id=sid)
    txt = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Page text: {txt[:400]}")
    
    # Check console for errors
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": "window.__lastError || 'no error captured'",
        "returnByValue": True
    }, session_id=sid)
    
    print(f"\nTARGET_ID={target_id}")
    browser_ws.close()

if __name__ == "__main__":
    main()
