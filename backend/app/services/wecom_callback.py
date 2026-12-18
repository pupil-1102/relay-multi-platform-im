"""WeCom (企业微信) callback endpoint — URL verification + message ingestion.

Why this exists: a self-built WeCom app refuses to accept a "企业可信IP" entry
until it has either a trusted domain or a "接收消息服务器 URL" configured. An
unverified tenant may use an IP-form URL, which is exactly our situation
(203.0.113.10, no domain). Without this endpoint the operator can never get past
the WeCom console's prerequisite, so the app-level APIs stay blocked with 60020.

Protocol (https://developer.work.weixin.qq.com/document/path/90238):

* WeCom sends GET with msg_signature/timestamp/nonce/echostr to validate the URL.
  We must decrypt echostr and echo the plaintext.
* Message pushes arrive as POST with the same signature parameters and an XML
  body whose <Encrypt> field holds the ciphertext.

Crypto (WXBizMsgCrypt):
  key = base64(EncodingAESKey + "=")      # 43 chars -> 32 bytes
  AES-256-CBC, IV = key[:16]
  plaintext = random(16) || uint32be(len(msg)) || msg || receiveid
  signature = sha1(sorted([token, timestamp, nonce, encrypt]))
"""
from __future__ import annotations

import base64
import hashlib
import struct
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

BLOCK_SIZE = 32


class WeComCryptoError(Exception):
    """Signature mismatch or undecodable ciphertext — always a 4xx for the caller."""


def _key(aes_key: str) -> bytes:
    padded = aes_key + "=" * (-len(aes_key) % 4)
    raw = base64.b64decode(padded)
    if len(raw) != 32:
        raise WeComCryptoError(f"EncodingAESKey 解码后应为 32 字节，实际 {len(raw)}")
    return raw


def signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    """sha1 over the three params plus the ciphertext, sorted."""
    parts = sorted([token or "", timestamp or "", nonce or "", encrypt or ""])
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


def _unpad(data: bytes) -> bytes:
    pad = data[-1] if data else 0
    if pad < 1 or pad > BLOCK_SIZE or pad > len(data):
        raise WeComCryptoError(f"PKCS#7 填充值非法: {pad}")
    if data[-pad:] != bytes([pad]) * pad:
        raise WeComCryptoError("PKCS#7 填充字节不一致")
    return data[:-pad]


def decrypt(encrypt: str, aes_key: str) -> tuple[str, str]:
    """Decrypt one ciphertext; returns ``(message, receive_id)``."""
    try:
        ciphertext = base64.b64decode(encrypt)
    except Exception as exc:  # noqa: BLE001
        raise WeComCryptoError("密文不是合法 base64") from exc
    if not ciphertext or len(ciphertext) % 16:
        raise WeComCryptoError("密文长度不合法")

    key = _key(aes_key)
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    decryptor = cipher.decryptor()
    try:
        plain = decryptor.update(ciphertext) + decryptor.finalize()
    except Exception as exc:  # noqa: BLE001
        raise WeComCryptoError("AES 解密失败") from exc

    plain = _unpad(plain)
    if len(plain) < 20:
        raise WeComCryptoError("解密结果过短")
    (msg_len,) = struct.unpack(">I", plain[16:20])
    if msg_len < 0 or 20 + msg_len > len(plain):
        raise WeComCryptoError("消息长度字段与实际不符")
    message = plain[20 : 20 + msg_len].decode("utf-8", "replace")
    receive_id = plain[20 + msg_len :].decode("utf-8", "replace")
    return message, receive_id


def verify(
    *,
    token: str,
    aes_key: str,
    corp_id: str,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    encrypt: str,
) -> str:
    """Check the signature and return the decrypted payload.

    ``corp_id`` must match the decrypted receiveid, otherwise a message meant for
    another tenant could be replayed into this one.
    """
    if not token or not aes_key:
        raise WeComCryptoError("企微回调未配置 Token / EncodingAESKey")
    expected = signature(token, timestamp, nonce, encrypt)
    if not msg_signature or expected != msg_signature:
        raise WeComCryptoError("msg_signature 校验失败")
    message, receive_id = decrypt(encrypt, aes_key)
    if corp_id and receive_id and receive_id != corp_id:
        raise WeComCryptoError("receiveid 与 CorpID 不一致")
    return message


def parse_xml_fields(text: str) -> dict[str, str]:
    """Pull the handful of flat fields a WeCom callback carries.

    A regex scan rather than ElementTree: the payload is small and flat, and a
    full XML parser would be the first place a crafted body could do damage.

    The outer ``<xml>`` wrapper must be stripped first, otherwise the pattern
    matches the whole document as one field named ``xml``.
    """
    import re

    inner = re.sub(r"^\s*<xml>|</xml>\s*$", "", text, flags=re.S)
    fields: dict[str, str] = {}
    for match in re.finditer(
        r"<(\w+)>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</\1>", inner, re.S
    ):
        fields[match.group(1)] = match.group(2)
    return fields


def encrypt(message: str, aes_key: str, receive_id: str = "", random16: bytes | None = None) -> str:
    """Encrypt one payload (the inverse of :func:`decrypt`).

    Only used by tests and by an operator self-check tool; the real callback
    path only ever decrypts.
    """
    key = _key(aes_key)
    body = message.encode("utf-8")
    prefix = random16 if random16 is not None else b"0" * 16
    if len(prefix) != 16:
        raise WeComCryptoError("random 前缀必须是 16 字节")
    raw = prefix + struct.pack(">I", len(body)) + body + receive_id.encode("utf-8")
    pad = BLOCK_SIZE - (len(raw) % BLOCK_SIZE)
    raw = raw + bytes([pad]) * pad
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    encryptor = cipher.encryptor()
    return base64.b64encode(encryptor.update(raw) + encryptor.finalize()).decode("ascii")


def timestamp_ok(timestamp: str, *, window: int = 300, now: float | None = None) -> bool:
    """Reject stale callbacks to narrow the replay window."""
    try:
        value = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = now if now is not None else time.time()
    return abs(current - value) <= window
