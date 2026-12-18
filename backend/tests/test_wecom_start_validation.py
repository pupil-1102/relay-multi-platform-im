"""WeCom conversation start must reject display names before sending.

Regression: picking a WeCom contact and sending produced
`errcode=93006 invalid chatid` only at send time, because the start endpoint
passed a display name straight through as the chat id. Validation now catches it
with an actionable message.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from backend.app.api.conversations import _validate_start_handle


@pytest.mark.parametrize("handle", ["测试壬", "张 三", ""])
def test_wecom_display_names_are_rejected_early(handle):
    with pytest.raises(HTTPException) as excinfo:
        _validate_start_handle("wecom", handle)
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail


@pytest.mark.parametrize(
    "handle",
    [
        "TestUserA",
        "TestUserB",
        "woswjTestAAcL-7D4sGgPo_igiObks3Xg",
        "zhangsan",
    ],
)
def test_wecom_ids_are_accepted(handle):
    _validate_start_handle("wecom", handle)  # must not raise


def test_wecom_rejection_explains_what_to_use():
    """The message must name the fix, not just say 'invalid'."""
    with pytest.raises(HTTPException) as excinfo:
        _validate_start_handle("wecom", "测试壬")
    detail = str(excinfo.value.detail)
    assert "userid" in detail or "chatid" in detail
    assert "测试壬" in detail, "must quote the offending value"


def test_feishu_rule_still_applies():
    with pytest.raises(HTTPException):
        _validate_start_handle("feishu", "13800138000")
    _validate_start_handle("feishu", "ou_test0000000000000000000000000006")
    _validate_start_handle("feishu", "a@b.com")


def test_dingtalk_is_left_alone():
    """DingTalk resolves name -> chat id elsewhere, so it must not be blocked."""
    _validate_start_handle("dingtalk", "00000000000000000001")
    _validate_start_handle("dingtalk", "cidnIdbr4AUxA63Zwl5GVtefw==")
    _validate_start_handle("dingtalk", "郑微")
