#!/usr/bin/env python3
"""
Connect to Chrome CDP, create a browser context with US proxy (127.0.0.1:8888),
and open a new page in that context. Returns the target ID.
"""
import json
import websocket
import sys

CDP_WS = "ws://127.0.0.1:8088/v1/cdp/devtools/browser/7933e019-6511-433a-9322-ead5755c7cd5"
PROXY = "127.0.0.1:18080"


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
    ws = websocket.create_connection(CDP_WS, timeout=10)
    
    # Create browser context with proxy
    print(f"[cdp] Creating browser context with proxy {PROXY}...")
    resp = cdp_call(ws, "Target.createBrowserContext", {
        "proxyServer": PROXY,
        "proxyBypassList": ""
    })
    if "error" in resp:
        print(f"[cdp] Error: {resp['error']}")
        # Try without proxyBypassList
        resp = cdp_call(ws, "Target.createBrowserContext", {
            "proxyServer": PROXY
        })
        if "error" in resp:
            print(f"[cdp] Error2: {resp['error']}")
            ws.close()
            return
    
    context_id = resp["result"]["browserContextId"]
    print(f"[cdp] Browser context created: {context_id}")
    
    # Create a target (page) in this context
    print("[cdp] Creating page in proxied context...")
    resp = cdp_call(ws, "Target.createTarget", {
        "url": "about:blank",
        "browserContextId": context_id
    })
    if "error" in resp:
        print(f"[cdp] Error creating target: {resp['error']}")
        ws.close()
        return
    
    target_id = resp["result"]["targetId"]
    print(f"[cdp] Target created: {target_id}")
    print(f"[cdp] CONTEXT_ID={context_id}")
    print(f"[cdp] TARGET_ID={target_id}")
    
    ws.close()


if __name__ == "__main__":
    main()
