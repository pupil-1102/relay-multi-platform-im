from __future__ import annotations

"""Read-only judge guard.

Relay has no role model, so the operator account handed to a reviewer can
otherwise rewrite platform credentials, unbind identities, change the password
or delete conversations. ``READONLY_MODE`` + ``READONLY_MODE_ACCOUNT`` blocks
exactly those endpoints for that one account and leaves everything else alone.
"""

from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.services.readonly_guard import _is_blocked

JUDGE = "judge@relay.local"
OWNER = "owner@relay.local"
PW = "Judge12345"


def test_blocked_matrix():
    """Destructive/credential routes are blocked; read and send routes are not."""
    blocked = [
        ("PUT", "/api/platforms/feishu/config"),
        ("DELETE", "/api/platforms/feishu/config"),
        ("DELETE", "/api/auth/accounts/feishu"),
        ("POST", "/api/auth/password"),
        ("POST", "/api/auth/logout"),
        ("DELETE", "/api/conversations/abc123"),
        ("POST", "/api/auth/register"),
    ]
    allowed = [
        ("GET", "/api/conversations"),
        ("GET", "/api/platforms/config"),
        ("GET", "/api/platforms/health"),
        ("GET", "/api/people"),
        ("GET", "/api/files"),
        ("GET", "/api/health"),
        ("POST", "/api/conversations/abc123/send"),
        ("POST", "/api/tasks"),
        ("POST", "/api/auth/login"),
        # The admin/demo account may create and edit auto-reply rules.
        ("POST", "/api/auto-reply/rules"),
        ("PUT", "/api/auto-reply/rules/abc"),
        ("DELETE", "/api/auto-reply/rules/abc"),
        ("POST", "/api/auto-reply/assets"),
    ]
    for method, path in blocked:
        assert _is_blocked(method, path) is True, f"{method} {path} should be blocked"
    for method, path in allowed:
        assert _is_blocked(method, path) is False, f"{method} {path} should be allowed"


def test_block_matcher_is_method_sensitive():
    """A GET on the config route must stay readable even though PUT is blocked."""
    assert _is_blocked("GET", "/api/platforms/feishu/config") is False
    assert _is_blocked("PUT", "/api/platforms/feishu/config") is True


def _settings(tmp_path: Path, readonly: bool, account: str = JUDGE) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}",
        data_dir=tmp_path,
        file_dir=tmp_path / "files",
        frontend_dist=tmp_path / "dist",
        seed_demo=True,
        demo_mode=True,
        dev_login=True,
        mock_latency_ms=0,
        allow_registration=True,
        readonly_mode=readonly,
        readonly_mode_account=account,
    )


async def _register(app, email: str) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://relay.test"
    ) as c:
        r = await c.post("/api/auth/register", json={"email": email, "password": PW})
        assert r.status_code in (200, 201), r.text


async def _login(app, email: str) -> httpx.AsyncClient:
    """Return a client already holding this account's session cookie."""
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://relay.test"
    )
    r = await client.post("/api/auth/login", json={"email": email, "password": PW})
    assert r.status_code == 200, r.text
    return client


@pytest_asyncio.fixture
async def guarded_app(tmp_path: Path):
    app = create_app(_settings(tmp_path, readonly=True))
    async with LifespanManager(app):
        await _register(app, JUDGE)
        await _register(app, OWNER)
        yield app


@pytest.mark.asyncio
async def test_judge_is_read_only_but_can_browse(guarded_app):
    judge = await _login(guarded_app, JUDGE)
    try:
        for path in ("/api/conversations", "/api/platforms/config", "/api/health"):
            r = await judge.get(path)
            assert r.status_code == 200, f"{path} -> {r.status_code} {r.text}"

        r = await judge.put(
            "/api/platforms/feishu/config", json={"enabled": False, "values": {}}
        )
        assert r.status_code == 403, r.text
        assert "受限评审" in r.json()["detail"]

        r = await judge.delete("/api/auth/accounts/feishu")
        assert r.status_code == 403, r.text
    finally:
        await judge.aclose()


@pytest.mark.asyncio
async def test_owner_account_is_never_restricted(guarded_app):
    """The guard must target one account only, never everyone."""
    owner = await _login(guarded_app, OWNER)
    try:
        r = await owner.put(
            "/api/platforms/feishu/config", json={"enabled": False, "values": {}}
        )
        assert r.status_code != 403, r.text
    finally:
        await owner.aclose()


@pytest.mark.asyncio
async def test_judge_can_edit_auto_reply_rules(guarded_app):
    """The admin/demo account keeps create/edit/delete over auto-reply rules."""
    judge = await _login(guarded_app, JUDGE)
    try:
        created = await judge.post(
            "/api/auto-reply/rules",
            json={
                "name": "评审可编辑规则",
                "platform": "feishu",
                "match_type": "keyword",
                "keywords": "你好",
                "reply_text": "收到",
                "enabled": True,
            },
        )
        assert created.status_code == 201, created.text
        rule_id = created.json()["id"]

        updated = await judge.put(
            f"/api/auto-reply/rules/{rule_id}",
            json={
                "name": "评审改过的规则",
                "platform": "feishu",
                "match_type": "any",
                "keywords": "",
                "reply_text": "改好了",
                "enabled": False,
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["name"] == "评审改过的规则"

        deleted = await judge.delete(f"/api/auto-reply/rules/{rule_id}")
        assert deleted.status_code == 200, deleted.text
    finally:
        await judge.aclose()


@pytest.mark.asyncio
async def test_guard_disabled_leaves_everything_open(tmp_path: Path):
    app = create_app(_settings(tmp_path, readonly=False))
    async with LifespanManager(app):
        await _register(app, JUDGE)
        judge = await _login(app, JUDGE)
        try:
            r = await judge.put(
                "/api/platforms/feishu/config", json={"enabled": False, "values": {}}
            )
            assert r.status_code != 403, r.text
        finally:
            await judge.aclose()
