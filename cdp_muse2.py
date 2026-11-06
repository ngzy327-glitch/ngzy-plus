#!/usr/bin/env python3
"""Navigate to muse.ai, try to fill email before redirect."""
import json
import websocket
import time

CDP_WS = "ws://127.0.0.1:8088/v1/cdp/devtools/browser/7933e019-6511-433a-9322-ead5755c7cd5"
TARGET_ID = "4B35A4A3F9C704EDD468FE0A584574DC"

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
    
    resp = cdp_call(browser_ws, "Target.attachToTarget", {
        "targetId": TARGET_ID, "flatten": True
    })
    sid = resp["result"]["sessionId"]
    
    cdp_call(browser_ws, "Page.enable", session_id=sid)
    cdp_call(browser_ws, "Runtime.enable", session_id=sid)
    cdp_call(browser_ws, "Network.enable", session_id=sid)
    
    # Block facebook.com to prevent redirect
    cdp_call(browser_ws, "Network.setBlockedURLs", {
        "urls": ["*facebook.com*", "*fbcdn.net*"]
    }, session_id=sid)
    
    print("Navigating to muse.ai...")
    resp = cdp_call(browser_ws, "Page.navigate", {"url": "https://muse.ai"}, session_id=sid)
    print(f"Navigate errorText: {resp.get('result', {}).get('errorText', 'none')}")
    
    # Wait a bit for page to load
    time.sleep(5)
    
    # Check current URL
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "location.href",
        "returnByValue": True
    }, session_id=sid)
    url = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Current URL: {url}")
    
    # Get page text
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "document.body.innerText.slice(0, 500)",
        "returnByValue": True
    }, session_id=sid)
    text_val = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Page text: {text_val[:300]}")
    
    # Check if the email input exists
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "document.querySelector('input[aria-label=\"Mobile number or email\"]') ? 'INPUT_FOUND' : 'NO_INPUT'",
        "returnByValue": True
    }, session_id=sid)
    found = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"Input status: {found}")
    
    browser_ws.close()

if __name__ == "__main__":
    main()
