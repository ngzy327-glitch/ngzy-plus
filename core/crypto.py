"""Session 对称加密：AES-256-GCM。

密钥来自 SESSION_ENCRYPT_KEY（64 位 hex 或 base64）。
未配置密钥时透传明文（开发模式）。
密文格式：``ENC:`` + base64(nonce[12] + ciphertext + tag[16])。
未加密的 session 不以 ``ENC:`` 开头，解密时原样返回（向后兼容旧明文数据）。
"""

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "ENC:"
_NONCE_LEN = 12
_KEY_LEN = 32


def _get_key() -> bytes | None:
    """解析加密密钥。

    支持三种写法：64 位 hex、32 字节的 base64、任意字符串（SHA-256 派生）。
    这样配置里填一个普通口令也能正常工作，不会因格式不合法而崩。
    """
    from .config import config
    raw = (config.session_encrypt_key or "").strip()
    if not raw:
        return None

    key: bytes | None = None
    if len(raw) == _KEY_LEN * 2:
        try:
            key = bytes.fromhex(raw)
        except ValueError:
            key = None
    if key is None:
        try:
            decoded = base64.b64decode(raw, validate=True)
        except Exception:
            decoded = b""
        if len(decoded) == _KEY_LEN:
            key = decoded
    if key is None:
        key = hashlib.sha256(raw.encode()).digest()
    return key


def encrypt_session(plain: str) -> str:
    """加密 session 字符串。key 未配置时原样返回。"""
    key = _get_key()
    if key is None:
        return plain
    nonce = os.urandom(_NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plain.encode(), None)
    return PREFIX + base64.b64encode(nonce + ct).decode()


def decrypt_session(cipher: str | None) -> str | None:
    """解密 session 字符串。不以 ``ENC:`` 开头的原样返回（兼容旧明文）。"""
    if not cipher:
        return cipher
    if not cipher.startswith(PREFIX):
        return cipher
    key = _get_key()
    if key is None:
        raise ValueError("数据库中存在加密 session，但 SESSION_ENCRYPT_KEY 未配置")
    raw = base64.b64decode(cipher[len(PREFIX):])
    nonce, sealed = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
    return AESGCM(key).decrypt(nonce, sealed, None).decode()
