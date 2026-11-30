#!/usr/bin/env python3
"""7C 红包 Mini App 后端 API 封装 (kk7ch.top)。

逆向自 kk7ch.top/static/app.js + verification.js。
关键点：
  - 请求必须带 Origin/Referer/X-Device-Id，否则返回「请求来源无效」
  - init_data 传 Telegram WebApp.initData 原始串（user 字段 URL 编码，不二次解码）
  - 认证用 session.token（Bearer）
"""
import json
import urllib.request
import urllib.parse as up

BASE = "https://kk7ch.top"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"


class KK7API:
    def __init__(self, device_id):
        self.device = device_id
        self.token = None

    def _headers(self, auth=False):
        h = {
            "Content-Type": "application/json",
            "Origin": BASE,
            "Referer": BASE + "/",
            "X-Device-Id": self.device,
            "User-Agent": UA,
        }
        if auth and self.token:
            h["Authorization"] = "Bearer " + self.token
        return h

    def _req(self, path, data=None, auth=False, timeout=20):
        method = "GET" if data is None else "POST"
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(BASE + path, data=body, headers=self._headers(auth), method=method)
        try:
            r = urllib.request.urlopen(req, timeout=timeout)
            return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            except Exception:
                return e.code, {"error": str(e)}
        except Exception as e:
            return 0, {"error": str(e)}

    # ---- 公开接口 ----
    def bootstrap(self):
        return self._req("/api/bootstrap")

    def preview(self, packet_id):
        return self._req("/api/preview?packet=" + up.quote(packet_id))

    # ---- 领取流程 ----
    def entry(self, packet_id, init_data, ticket="", lookup=False):
        """排队进入。返回 {ready, ticket, ended, position} 或 error。"""
        return self._req("/api/entry", {
            "packet_id": packet_id,
            "platform": "android",
            "init_data": init_data,
            "ticket": ticket,
            "lookup": lookup,
        })

    def session(self, packet_id, init_data, entry_ticket):
        """建立会话，返回 session.token。"""
        st, r = self._req("/api/session", {
            "packet_id": packet_id,
            "platform": "android",
            "init_data": init_data,
            "entry_ticket": entry_ticket,
        })
        if st == 200:
            self.token = r.get("token") or (r.get("session") or {}).get("token")
        return st, r

    def me(self):
        return self._req("/api/me", auth=True)

    def membership(self):
        return self._req("/api/membership", auth=True)

    def packet(self, packet_id):
        return self._req("/api/packet?id=" + up.quote(packet_id), auth=True)

    # ---- 验证码 ----
    def verification_challenge(self):
        return self._req("/api/verification/challenge", {}, auth=True)

    def verification_audio(self, challenge):
        """返回音频 bytes。"""
        req = urllib.request.Request(
            f"{BASE}/api/verification/audio?challenge={up.quote(challenge)}",
            headers=self._headers(auth=True), method="GET")
        r = urllib.request.urlopen(req, timeout=20)
        return r.read()

    def verification_answer(self, challenge, answer):
        return self._req("/api/verification/answer", {"challenge": challenge, "answer": answer}, auth=True)

    # ---- 领取 ----
    def claim(self, captcha_token):
        return self._req("/api/claim", {"captcha_token": captcha_token}, auth=True)


if __name__ == "__main__":
    import sys
    api = KK7API("a1b2c3d4e5f678901234567890abcdef12345678")
    print("bootstrap:", api.bootstrap())
    if len(sys.argv) > 1:
        print("preview:", api.preview(sys.argv[1]))
