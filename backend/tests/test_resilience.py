from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from backend.app.platform.base import PlatformError
from backend.app.services.resilience import PlatformGate, RateLimiter


@pytest.mark.asyncio
async def test_idempotent_call_retries_retryable_error():
    gate = PlatformGate({"feishu": 0})
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PlatformError("temporary", retryable=True)
        return "ok"

    result = await gate.idempotent("feishu", flaky)
    assert result == "ok"
    assert calls == 3


@pytest.mark.asyncio
async def test_once_does_not_retry_non_idempotent_call():
    gate = PlatformGate({"feishu": 0})
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        raise PlatformError("temporary", retryable=True)

    with pytest.raises(PlatformError):
        await gate.once("feishu", flaky)
    assert calls == 1


@pytest.mark.asyncio
async def test_non_retryable_error_is_not_retried():
    gate = PlatformGate({"feishu": 0})
    calls = 0

    async def fails():
        nonlocal calls
        calls += 1
        raise PlatformError("bad request", retryable=False)

    with pytest.raises(PlatformError):
        await gate.idempotent("feishu", fails)
    assert calls == 1


@pytest.mark.asyncio
async def test_rate_limiter_spaces_calls():
    limiter = RateLimiter(0.05)
    start = time.monotonic()
    await limiter.wait()
    await limiter.wait()
    assert time.monotonic() - start >= 0.045


# --------------------------------------------------------------------------
# P1-5: a bare TimeoutError used to escape the gate entirely.
#
# On 3.13 ``asyncio.TimeoutError is TimeoutError`` and ``str(TimeoutError())``
# is "", so it reached the service layer as a failure with an EMPTY message.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_bare_timeout_becomes_a_platform_error_with_a_message():
    """P1-5 ①: ``once`` wraps a bare TimeoutError in an actionable error."""
    gate = PlatformGate({"dingtalk": 0})

    async def times_out():
        raise TimeoutError()

    with pytest.raises(PlatformError) as exc:
        await gate.once("dingtalk", times_out)
    assert exc.value.code == "dingtalk_timeout"
    assert exc.value.retryable is True
    assert exc.value.message, "the message must never be empty"
    assert "超时" in exc.value.message


@pytest.mark.asyncio
async def test_idempotent_call_retries_a_bare_timeout():
    """P1-5 ②: a retryable timeout is retried before it surfaces."""
    gate = PlatformGate({"dingtalk": 0})
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError()
        return "ok"

    result = await gate.idempotent("dingtalk", flaky)
    assert result == "ok"
    assert calls == 2


@pytest.mark.asyncio
async def test_httpx_timeout_keeps_its_original_type():
    """P1-5: httpx timeouts are not re-wrapped (no behaviour change there)."""
    gate = PlatformGate({"feishu": 0})

    async def times_out():
        raise httpx.ConnectTimeout("boom")

    with pytest.raises(httpx.ConnectTimeout):
        await gate.once("feishu", times_out)
