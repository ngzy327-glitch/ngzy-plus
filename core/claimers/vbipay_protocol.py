"""Opt-in direct VBiPay transport. Protocol keys and account credentials stay local."""
import asyncio
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import string
from urllib.parse import urlsplit


class ProtocolError(RuntimeError):
    pass


@dataclass
class ProtocolKeys:
    sign_key: bytes
    public_key: str
    private_key: str

    @classmethod
    def load(cls, path):
        from pathlib import Path
        p = Path(path)
        if p.stat().st_mode & 0o077:
            raise ProtocolError('Protocol file must have mode 0600')
        d = json.loads(p.read_text())
        return cls(base64.b64decode(d['sign_key_b64'], validate=True),
                   d['rsa_public'], d['rsa_private'])


def normalize_url(path):
    import re
    return re.sub(r'^/[^/?#]+', '', path) or '/'


def signature(key, method, path, timestamp, nonce, body):
    raw = f'{method.upper()}\n{normalize_url(path)}\n{timestamp}\n{nonce}\n{body}\n'
    return base64.b64encode(hmac.new(key, raw.encode(), hashlib.sha256).digest()).decode()


def encrypt_body(body, public_key):
    from Crypto.Cipher import AES, PKCS1_v1_5
    from Crypto.PublicKey import RSA
    from Crypto.Util.Padding import pad
    key = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32)).encode()
    encrypted_key = PKCS1_v1_5.new(RSA.import_key(public_key)).encrypt(base64.b64encode(key))
    encrypted_body = AES.new(key, AES.MODE_ECB).encrypt(pad(body.encode(), 16))
    return base64.b64encode(encrypted_body).decode(), base64.b64encode(encrypted_key).decode()


def decrypt_body(body, encrypted_key, private_key):
    from Crypto.Cipher import AES, PKCS1_v1_5
    from Crypto.PublicKey import RSA
    from Crypto.Util.Padding import unpad
    try:
        sentinel = secrets.token_bytes(48)
        encoded_key = PKCS1_v1_5.new(RSA.import_key(private_key)).decrypt(
            base64.b64decode(encrypted_key, validate=True), sentinel)
        if encoded_key == sentinel:
            raise ValueError()
        key = base64.b64decode(encoded_key, validate=True)
        if len(key) != 32:
            raise ValueError()
        return unpad(AES.new(key, AES.MODE_ECB).decrypt(
            base64.b64decode(body, validate=True)), 16).decode()
    except (ValueError, TypeError, UnicodeError) as e:
        raise ProtocolError('Response decryption failed') from e


DEFAULT_USER_AGENT = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1')


class DirectClient:
    BASE = 'https://mobile.vbipay.com/api'

    def __init__(self, keys, *, proxy=None, user_agent=None):
        import requests
        self.keys = keys
        self.session = requests.Session()
        if proxy:
            self.session.proxies.update({'http': proxy, 'https': proxy})
        self.session.headers.update({'Content-Type':'application/json', 'platform':'h5',
            'osType':'tg', 'version':'1.0.0', 'Content-Language':'zh_CN',
            'X-Timezone':'Asia/Shanghai', 'Origin':'https://mobile.vbipay.com',
            'Referer':'https://mobile.vbipay.com/'})
        self.session.headers['User-Agent'] = user_agent or DEFAULT_USER_AGENT
        self.token = None

    async def request(self, method, path, data=None, headers=None):
        import time
        if not path.startswith('/') or urlsplit(path).netloc:
            raise ProtocolError('Invalid API path')
        plain = '' if data is None else json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        ts = str(time.time_ns() // 1000000)
        nonce = ''.join(secrets.choice(string.digits + string.ascii_uppercase) for _ in range(32))
        h = {'X-Timestamp':ts, 'X-Nonce':nonce,
             'X-Signature':signature(self.keys.sign_key, method, path, ts, nonce, plain)}
        if self.token:
            h['Authorization'] = 'Bearer ' + self.token
        if headers:
            h.update(headers)
        payload = None
        if data is not None:
            payload, h['encrypt-key'] = encrypt_body(plain, self.keys.public_key)
        # No automatic retries, no insecure TLS and no redirect credential forwarding.
        try:
            response = await asyncio.wait_for(asyncio.to_thread(self.session.request,
                method, self.BASE + path, data=payload, headers=h,
                timeout=(5, 15), verify=True, allow_redirects=False), 22)
        except Exception as e:
            raise ProtocolError('Transport failed: ' + type(e).__name__) from None
        if not 200 <= response.status_code < 300:
            return {'http_status':response.status_code, 'state':'http_rejected'}
        text = response.text
        if response.headers.get('encrypt-key'):
            text = decrypt_body(text, response.headers['encrypt-key'], self.keys.private_key)
        try:
            result = json.loads(text)
        except ValueError:
            raise ProtocolError('Response is not JSON') from None
        if not isinstance(result, dict):
            raise ProtocolError('Unexpected response schema')
        return result

    async def login(self, init_data, fingerprint):
        result = await self.request('POST', '/member/v2/auth/tgMiniApp/login',
            {'initData':init_data, 'deviceFingerprint':fingerprint, 'osType':'tg'})
        data = result.get('data')
        for item in (result, data if isinstance(data, dict) else {}):
            token = item.get('access_token') or item.get('accessToken')
            if isinstance(token, str) and token:
                self.token = token
                break
        return {'logged_in':bool(self.token), 'code':result.get('code'),
                'http_status':result.get('http_status')}

    @staticmethod
    def validate_number(number):
        import re
        if not re.fullmatch(r'RP[A-Za-z0-9]{1,80}', number):
            raise ProtocolError('Invalid packet number')

    async def status(self, number):
        self.validate_number(number)
        return await self.request('GET', '/asset/v2/redPacket/status?redPacketId=' + number)

    async def detail(self, number, profile='provided'):
        self.validate_number(number)
        if profile == 'tg':
            return await self.request('POST', '/asset/v2/redPacket/tg/detail', {'redPacketNo':number})
        return await self.request('GET', '/asset/v2/redPacket/detail?redPacketId=' + number)

    async def claim(self, number, *, profile='provided', captcha=None):
        self.validate_number(number)
        headers = {'X-Captcha-Verify-Param':captcha} if captcha else None
        path = '/asset/v2/redPacket/tg/claim' if profile == 'tg' else '/asset/v2/redPacket/claim'
        body = {'redPacketNo' if profile == 'tg' else 'redPacketId':number}
        return await self.request('POST', path, body, headers=headers)

    def close(self):
        self.session.close()
