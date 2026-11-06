#!/usr/bin/env python3
"""Navigate proxied target to muse.ai and dump page content."""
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
    cdp_call(browser_ws, "DOM.enable", session_id=sid)
    
    print("Navigating to muse.ai...")
    resp = cdp_call(browser_ws, "Page.navigate", {"url": "https://muse.ai"}, session_id=sid)
    print(f"Navigate: {resp}")
    
    # Wait for page load
    time.sleep(8)
    
    # Get page text content
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": "document.body.innerText.slice(0, 2000)",
        "returnByValue": True
    }, session_id=sid)
    text_val = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"\n=== PAGE TEXT ===\n{text_val}")
    
    # Get all input fields and buttons
    resp = cdp_call(browser_ws, "Runtime.evaluate", {
        "expression": """
        JSON.stringify({
            inputs: Array.from(document.querySelectorAll('input')).map(i => ({
                type: i.type, name: i.name, id: i.id, 
                placeholder: i.placeholder, className: i.className.slice(0,50)
            })),
            buttons: Array.from(document.querySelectorAll('button')).map(b => ({
                text: b.innerText.slice(0,50), type: b.type, className: b.className.slice(0,50)
            }))
        })
        """,
        "returnByValue": True
    }, session_id=sid)
    form_info = resp.get("result", {}).get("result", {}).get("value", "")
    print(f"\n=== FORM INFO ===\n{form_info}")
    
    browser_ws.close()

if __name__ == "__main__":
    main()
