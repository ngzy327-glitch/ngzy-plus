#!/usr/bin/env python3
"""Load muse.ai, fill email with React-compatible method, click Continue."""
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
    cdp_sync(browser_ws, "Log.enable", session_id=sid)
    
    print(f"Target: {target_id}")
    cdp_send(browser_ws, "Page.navigate", {"url": "https://muse.ai/"}, session_id=sid)
    
    network_events = []
    start = time.time()
    while time.time() - start < 12:
        try:
            browser_ws.settimeout(0.5)
            msg = json.loads(browser_ws.recv())
        except websocket.WebSocketTimeoutException:
            continue
        
        m = msg.get("method", "")
        if m == "Fetch.requestPaused":
            params = msg["params"]
            req_id = params["requestId"]
            url = params["request"]["url"]
            if url.rstrip("/") in ("https://muse.ai", "https://muse.ai/"):
                cdp_send(browser_ws, "Fetch.fulfillRequest", {
                    "requestId": req_id, "responseCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
                    "body": html_b64
                }, session_id=sid)
            else:
                cdp_send(browser_ws, "Fetch.continueRequest", {"requestId": req_id}, session_id=sid)
        elif m == "Network.responseReceived":
            url = msg["params"]["response"]["url"]
            status = msg["params"]["response"]["status"]
            if status >= 400 or "vesta" in url or "hatch" in url:
                network_events.append(f"{status} {url[:80]}")
        elif m == "Log.entryAdded":
            entry = msg["params"]["entry"]
            if entry["level"] in ("error", "warning"):
                network_events.append(f"LOG[{entry['level']}]: {entry['text'][:120]}")
    
    print(f"Network/Log events ({len(network_events)}):")
    for e in network_events[:20]:
        print(f"  {e}")
    
    # Wait for React hydration
    time.sleep(3)
    
    # Fill email using React-compatible method
    print(f"\nFilling email with native setter: {TEST_EMAIL}")
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": f"""
        (function() {{
            const input = document.querySelector('input[aria-label="Mobile number or email"]');
            if (!input) return 'NO_INPUT';
            const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            nativeSetter.call(input, '{TEST_EMAIL}');
            input.dispatchEvent(new Event('input', {{bubbles: true}}));
            input.dispatchEvent(new Event('change', {{bubbles: true}}));
            return 'value=' + input.value;
        }})()
        """,
        "returnByValue": True
    }, session_id=sid)
    print(f"Fill: {resp.get('result',{}).get('result',{}).get('value')}")
    
    # Click Continue
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": """
        (function() {
            const btn = Array.from(document.querySelectorAll('button')).find(b => b.innerText.trim() === 'Continue');
            if (!btn) return 'NO_BTN';
            btn.click();
            return 'CLICKED';
        })()
        """,
        "returnByValue": True
    }, session_id=sid)
    print(f"Click: {resp.get('result',{}).get('result',{}).get('value')}")
    
    # Capture network events after click
    print("\nListening for API response...")
    events_after = []
    start = time.time()
    while time.time() - start < 8:
        try:
            browser_ws.settimeout(0.5)
            msg = json.loads(browser_ws.recv())
        except websocket.WebSocketTimeoutException:
            continue
        m = msg.get("method", "")
        if m == "Network.responseReceived":
            url = msg["params"]["response"]["url"]
            status = msg["params"]["response"]["status"]
            events_after.append(f"{status} {url[:100]}")
        elif m == "Log.entryAdded":
            entry = msg["params"]["entry"]
            if entry["level"] in ("error", "warning"):
                events_after.append(f"LOG: {entry['text'][:150]}")
    
    print(f"Events after click ({len(events_after)}):")
    for e in events_after[:15]:
        print(f"  {e}")
    
    # Check page state
    resp = cdp_sync(browser_ws, "Runtime.evaluate", {
        "expression": "document.body.innerText.slice(0, 300)",
        "returnByValue": True
    }, session_id=sid)
    print(f"\nPage: {resp.get('result',{}).get('result',{}).get('value','')[:250]}")
    
    print(f"\nTARGET_ID={target_id}")
    browser_ws.close()

if __name__ == "__main__":
    main()
