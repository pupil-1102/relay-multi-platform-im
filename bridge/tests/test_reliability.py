"""Timeouts, async offloading and health responsiveness under load."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from support import TOKEN, TOKEN_HEADER, assert_envelope

from bridge.app.config import ConfigError, Settings
from bridge.app.drivers.mock import MockDriver


class SlowReadDriver(MockDriver):
    async def list_messages(self, **kwargs):  # noqa: ANN003
        await asyncio.sleep(0.5)
        return await super().list_messages(**kwargs)


class SlowWriteDriver(MockDriver):
    async def send_text(self, **kwargs):  # noqa: ANN003
        await asyncio.sleep(0.5)
        return await super().send_text(**kwargs)

    async def send_file(self, **kwargs):  # noqa: ANN003
        await asyncio.sleep(0.5)
        return await super().send_file(**kwargs)


def test_read_timeout_maps_to_client_not_running(client_factory, db_path, auth):
    settings = Settings(token=TOKEN, db_path=db_path, read_timeout=0.05)
    client = client_factory(
        settings=settings, driver=SlowReadDriver(db_path=db_path)
    )
    started = time.monotonic()
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    elapsed = time.monotonic() - started
    assert response.status_code == 503, response.text
    assert_envelope(response.json(), code="client_not_running", retryable=True)
    assert elapsed < 1.0, f"读超时没有及时返回: {elapsed:.2f}s"


def test_write_timeout_maps_to_send_failed(client_factory, db_path, auth):
    settings = Settings(token=TOKEN, db_path=db_path, write_timeout=0.05)
    client = client_factory(
        settings=settings, driver=SlowWriteDriver(db_path=db_path)
    )
    started = time.monotonic()
    response = client.post(
        "/v1/send",
        headers=auth,
        json={"chat_id": "zhangsan", "chat_type": "direct", "text": "超时"},
    )
    elapsed = time.monotonic() - started
    assert response.status_code == 502, response.text
    assert_envelope(response.json(), code="send_failed", retryable=False)
    assert elapsed < 1.0, f"写超时没有及时返回: {elapsed:.2f}s"


def test_timeouts_are_configurable_from_environment():
    settings = Settings.from_env(
        {
            "BRIDGE_TOKEN": "t",
            "BRIDGE_READ_TIMEOUT": "0.5",
            "BRIDGE_WRITE_TIMEOUT": "1.5",
        }
    )
    assert settings.read_timeout == 0.5
    assert settings.write_timeout == 1.5


@pytest.mark.parametrize(
    "overrides",
    [
        {"BRIDGE_READ_TIMEOUT": "0"},
        {"BRIDGE_READ_TIMEOUT": "abc"},
        {"BRIDGE_WRITE_TIMEOUT": "-1"},
        {"BRIDGE_MAX_DOWNLOAD_BYTES": "0"},
        {"BRIDGE_RETENTION_DAYS": "-1"},
    ],
)
def test_invalid_timeouts_and_limits_are_rejected(overrides):
    env = {"BRIDGE_TOKEN": "t", **overrides}
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_health_p95_stays_low_during_concurrent_message_reads(
    client_factory, monkeypatch
):
    """Slow registry work must not block the event loop (asyncio.to_thread)."""
    client = client_factory()
    app = client.app
    service = app.state.service
    original_resolve = service._registry.resolve

    def slow_resolve(**kwargs):  # noqa: ANN003
        time.sleep(0.15)
        return original_resolve(**kwargs)

    monkeypatch.setattr(service._registry, "resolve", slow_resolve)
    auth = {TOKEN_HEADER: TOKEN}

    async def scenario() -> list[float]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://bridge.test", timeout=10.0
        ) as async_client:

            async def hammer() -> None:
                for _ in range(3):
                    response = await async_client.get(
                        "/v1/messages",
                        headers=auth,
                        params={"chat_id": "zhangsan", "limit": 50},
                    )
                    assert response.status_code == 200, response.text

            tasks = [asyncio.create_task(hammer()) for _ in range(6)]
            await asyncio.sleep(0.03)
            latencies: list[float] = []
            for _ in range(15):
                started = time.perf_counter()
                response = await async_client.get("/v1/health", headers=auth)
                latencies.append((time.perf_counter() - started) * 1000.0)
                assert response.status_code == 200
                await asyncio.sleep(0.005)
            await asyncio.gather(*tasks)
            return sorted(latencies)

    latencies = asyncio.run(scenario())
    p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)]
    assert p95 < 100.0, f"/v1/health p95={p95:.1f}ms 超过 100ms"
