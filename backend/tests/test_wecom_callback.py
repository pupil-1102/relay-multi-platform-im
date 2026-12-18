"""WeCom callback endpoint: URL verification handshake and message push.

This exists because the WeCom console refuses to accept a 企业可信IP entry until
either a trusted domain or a "接收消息服务器 URL" has been validated. Without it
the operator cannot get past that prerequisite, and every app API stays blocked
with 60020.

The crypto is the part worth pinning: a wrong signature must be rejected, and
the echostr echo must be the plaintext (not the ciphertext).
"""
from __future__ import annotations

import base64
import hashlib

import pytest

from backend.app.services import wecom_callback

AES_KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")  # 43 chars
TOKEN = "test-token"
CORP = "wwtestcorpid"


def _sign(timestamp: str, nonce: str, encrypt: str) -> str:
    parts = sorted([TOKEN, timestamp, nonce, encrypt])
    return hashlib.sha1("".join(parts).encode()).hexdigest()


def test_signature_round_trip():
    sig = wecom_callback.signature(TOKEN, "1700000000", "abc", "XYZ")
    assert sig == _sign("1700000000", "abc", "XYZ")
    assert len(sig) == 40


def test_encrypt_then_decrypt_round_trip():
    enc = wecom_callback.encrypt("<xml><Content>hi</Content></xml>", AES_KEY, CORP)
    message, receive_id = wecom_callback.decrypt(enc, AES_KEY)
    assert message == "<xml><Content>hi</Content></xml>"
    assert receive_id == CORP


def test_verify_rejects_a_bad_signature():
    enc = wecom_callback.encrypt("hello", AES_KEY, CORP)
    with pytest.raises(wecom_callback.WeComCryptoError):
        wecom_callback.verify(
            token=TOKEN, aes_key=AES_KEY, corp_id=CORP,
            msg_signature="deadbeef", timestamp="1700000000", nonce="n", encrypt=enc,
        )


def test_verify_rejects_a_wrong_receive_id():
    enc = wecom_callback.encrypt("hello", AES_KEY, "wwanother")
    sig = wecom_callback.signature(TOKEN, "1700000000", "n", enc)
    with pytest.raises(wecom_callback.WeComCryptoError):
        wecom_callback.verify(
            token=TOKEN, aes_key=AES_KEY, corp_id=CORP,
            msg_signature=sig, timestamp="1700000000", nonce="n", encrypt=enc,
        )


def test_verify_returns_the_plaintext():
    enc = wecom_callback.encrypt("the-echostr-plaintext", AES_KEY, CORP)
    sig = wecom_callback.signature(TOKEN, "1700000000", "n", enc)
    out = wecom_callback.verify(
        token=TOKEN, aes_key=AES_KEY, corp_id=CORP,
        msg_signature=sig, timestamp="1700000000", nonce="n", encrypt=enc,
    )
    assert out == "the-echostr-plaintext"


def test_verify_requires_token_and_aes_key():
    with pytest.raises(wecom_callback.WeComCryptoError):
        wecom_callback.verify(
            token="", aes_key="", corp_id=CORP,
            msg_signature="x", timestamp="1", nonce="n", encrypt="e",
        )


def test_parse_xml_fields_handles_cdata():
    xml = (
        "<xml><ToUserName><![CDATA[ww123]]></ToUserName>"
        "<MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[hello]]></Content></xml>"
    )
    fields = wecom_callback.parse_xml_fields(xml)
    assert fields["ToUserName"] == "ww123"
    assert fields["MsgType"] == "text"
    assert fields["Content"] == "hello"


def test_timestamp_window_rejects_stale():
    assert wecom_callback.timestamp_ok("1700000000", now=1700000100)
    assert not wecom_callback.timestamp_ok("1700000000", now=1700009999)
    assert not wecom_callback.timestamp_ok("not-a-number", now=1700000100)


def test_wrong_aes_key_length_is_rejected():
    bad = base64.b64encode(b"short").decode().rstrip("=")
    with pytest.raises(wecom_callback.WeComCryptoError):
        wecom_callback.decrypt("AAAA", bad)
