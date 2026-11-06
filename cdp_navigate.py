#!/usr/bin/env python3
"""Connect to proxied target via CDP, navigate, and extract IP."""
import json
import websocket
import time

CDP_WS = "ws://127.0.0.1:8088/v1/cdp/devtools/browser/7933e019-6511-433a-9322-ead5755c7cd5"
TARGET_ID = "4B35A4A3F9C704EDD468FE0A584574DC"

def cdp_call(ws, method, params=None, msg_id=None):
    if msg_id is None:
        msg_id = cdp_call._id
        cdp_call._id += 1
    msg = {"id": msg_id, "method": method}
    if params:
        msg["params"] = params
    ws.send(json.dumps(msg))
    while True:
        resp = json.loads(ws.recv())
        if resp.get("id") == msg_id:
            return resp
cdp_call._id = 1

def main():
    browser_ws = websocket.create_connection(CDP_WS, timeout=10)
    
    # Attach to the target
    resp = cdp_call(browser_ws, "Target.attachToTarget", {
        "targetId": TARGET_ID,
        "flatten": True
    })
    if "error" in resp:
        print(f"Error attaching: {resp['error']}")
        return
    
    session_id = resp["result"]["sessionId"]
    print(f"Attached. Session: {session_id}")
    
    # Now we need to send commands with sessionId
    def session_call(method, params=None):
        msg_id = cdp_call._id
        cdp_call._id += 1
        msg = {"id": msg_id, "method": method, "sessionId": session_id}
        if params:
            msg["params"] = params
        browser_ws.send(json.dumps(msg))
        while True:
            resp = json.loads(browser_ws.recv())
            if resp.get("id") == msg_id:
                return resp
    
    # Enable Page and Runtime
    session_call("Page.enable")
    session_call("Runtime.enable")
    
    # Navigate to ifconfig.me
    print("Navigating to ifconfig.me...")
    resp = session_call("Page.navigate", {"url": "https://ifconfig.me/ip"})
    print(f"Navigate resp: {resp}")
    
    # Wait for load
    time.sleep(3)
    
    # Get the IP
    resp = session_call("Runtime.evaluate", {
        "expression": "document.body.innerText.trim()",
        "returnByValue": True
    })
    print(f"IP result: {resp}")
    
    browser_ws.close()

if __name__ == "__main__":
    main()
