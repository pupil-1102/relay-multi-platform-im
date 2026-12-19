"""The login page's reviewer hint is deployment-configured, never hardcoded.

``/api/auth/config`` exposes ``demo_login`` only when the deployment's ``.env``
provides ``DEMO_LOGIN_EMAIL`` / ``DEMO_LOGIN_PASSWORD``. The repository itself
carries no credentials. This worked in demo deployments before the
sanitisation round, and must also work in production (``DEMO_MODE=false``),
which is exactly where the reviewer card is shown with self-registration off.
"""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from backend.app.config import Settings
from backend.app.main import create_app


def _settings(tmp_path: Path, *, demo: bool, email: str = "", password: str = "") -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}",
        data_dir=tmp_path,
        file_dir=tmp_path / "files",
        frontend_dist=tmp_path / "dist",
        seed_demo=False,
        demo_mode=demo,
        dev_login=False,
        allow_registration=False,
        demo_login_email=email,
        demo_login_password=password,
    )


@pytest.mark.asyncio
async def test_demo_login_hidden_when_not_configured(tmp_path: Path):
    app = create_app(_settings(tmp_path, demo=False))
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://relay.test"
        ) as client:
            body = (await client.get("/api/auth/config")).json()
    assert body["demo_login"] is None
    assert body["allow_registration"] is False


@pytest.mark.asyncio
async def test_demo_login_returned_from_config_in_production(tmp_path: Path):
    """Production runs demo_mode=false; the hint must still come from env."""
    app = create_app(
        _settings(tmp_path, demo=False, email="reviewer@example.com", password="ReviewerPw123")
    )
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://relay.test"
        ) as client:
            body = (await client.get("/api/auth/config")).json()
    assert body["demo_mode"] is False
    assert body["demo_login"] == {
        "email": "reviewer@example.com",
        "password": "ReviewerPw123",
    }
