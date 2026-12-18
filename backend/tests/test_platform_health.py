"""Feature B: cross-platform channel health pre-check.

The load-bearing assertions are:

* the payload always carries all three platform keys (the UI strip is mounted on
  every page and must never have to special-case a missing platform);
* ``needs_reauth`` follows the same rule as the existing ``/api/platforms/status``
  — including a token that is past its expiry while ``status`` still says
  ``connected``;
* a warm dws cache costs **zero** subprocesses, which is the constraint the
  previous hardening round put on the send path;
* a probe that explodes still yields HTTP 200.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.models import PlatformAccount, User
from backend.app.services.platform_health import build_health, unknown_health


async def _owner(session) -> User:
    return await session.scalar(select(User).where(User.email == "demo@relay.local"))


def _enable_channels(app, *, dws: bool = False) -> None:
    """Turn the channels on for the app under test.

    ``conftest`` builds ``Settings`` with the platform switches at their
    defaults (all off), so the health endpoint would otherwise report every
    channel as ``disabled``. Mutating ``app.state.settings`` is what the running
    app reads, so this makes the fixture match the deployment the tests describe.

    Note the app under test runs in demo mode, where the registry holds
    ``MockAdapter`` instances. Those have no ``dws_auth_state``, and an enabled
    channel with no running runner reports ``configured`` (contract: warning
    ``channel_starting``). Tests that need a specific channel state therefore
    override ``runners.status`` instead of relying on the demo defaults.
    """
    settings = app.state.settings
    settings.feishu_enabled = True
    settings.dingtalk_enabled = True
    settings.wecom_enabled = False
    settings.dingtalk_dws_enabled = dws


def _force_channel_status(app, monkeypatch, status: dict[str, dict[str, str]]) -> None:
    monkeypatch.setattr(type(app.state.runners), "status", lambda self: status)


_RUNNING = {
    "feishu": {"state": "running", "detail": "长连接线程已启动"},
    "dingtalk": {"state": "running", "detail": "钉钉 Stream 线程已启动"},
    "wecom": {"state": "disabled", "detail": "未启用"},
}


def _use_real_dingtalk(app, monkeypatch):
    """Swap the demo-mode MockAdapter for the real DingTalkAdapter.

    The dws rules live on ``DingTalkAdapter.dws_auth_state``; the demo registry
    holds a ``MockAdapter`` that has no such method, so the dws tests would only
    ever exercise the "adapter cannot report" fallback. Installing the real
    adapter (with a fake command, never spawned because the cache is warm) is
    what makes these assertions mean something.
    """
    from backend.app.platform.dingtalk import DingTalkAdapter

    real = DingTalkAdapter(app.state.settings)
    monkeypatch.setitem(app.state.adapters._adapters, "dingtalk", real)
    return real


# The demo user is bound to ``demo_user_lin`` (services/auth.py), which is not a
# real dws account. The module-level resolver is injected so the health strip
# never spawns ``dws profile list`` for it.
DEMO_DINGTALK_USER = "demo_user_lin"
TEST_PROFILE = f"dingTestCorp0000000000000000000000:{DEMO_DINGTALK_USER}"


def _stub_profile(monkeypatch):
    async def _fake_resolve(settings, user_id):  # noqa: ANN001
        return f"dingTestCorp0000000000000000000000:{user_id}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", _fake_resolve
    )


# --- payload shape ---------------------------------------------------------


async def test_health_requires_login(client):
    response = await client.get("/api/platforms/health")
    assert response.status_code == 401
    assert response.json()["detail"] == "请先登录"


async def test_health_has_all_three_platforms(auth_client):
    response = await auth_client.get("/api/platforms/health")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"checked_at", "overall", "platforms"}
    assert set(body["platforms"]) == {"feishu", "dingtalk", "wecom"}
    assert body["overall"] in {"ok", "degraded", "error", "unknown"}
    assert body["checked_at"].endswith("Z")

    for platform, row in body["platforms"].items():
        assert set(row) == {
            "channel",
            "channel_detail",
            "account",
            "dws",
            "level",
            "reasons",
            "remediation",
        }
        assert row["level"] in {"ok", "warning", "error"}
        assert isinstance(row["reasons"], list)
        assert set(row["remediation"]) == {"message", "command", "url"}
        # Every row must explain itself in words the user can act on.
        assert row["remediation"]["message"].strip()
        if row["account"] is not None:
            assert set(row["account"]) == {
                "status",
                "expires_at",
                "expires_in_seconds",
                "needs_reauth",
            }
        if platform != "dingtalk":
            assert row["dws"] is None


async def test_health_does_not_leak_tokens(auth_client):
    response = await auth_client.get("/api/platforms/health")
    assert response.status_code == 200
    assert "access_token" not in response.text
    assert "refresh_token" not in response.text


async def test_existing_platforms_status_shape_is_untouched(auth_client):
    """Feature B must not have widened the pre-existing endpoint."""
    response = await auth_client.get("/api/platforms/status")
    assert response.status_code == 200
    allowed = {"platform", "status", "expires_at", "needs_reauth"}
    for row in response.json()["accounts"]:
        assert set(row) == allowed


# --- account / token rules -------------------------------------------------


async def test_health_flags_expired_token_even_when_status_says_connected(
    auth_client, app, monkeypatch
):
    """``status`` can lag behind reality; the expiry timestamp must win."""
    _enable_channels(app)
    _force_channel_status(app, monkeypatch, _RUNNING)
    async with app.state.db.session() as session:
        owner = await _owner(session)
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == owner.id, PlatformAccount.platform == "feishu"
            )
        )
        account.status = "connected"
        account.token_expires_at = datetime.now(UTC) - timedelta(minutes=30)
        await session.commit()

    response = await auth_client.get("/api/platforms/health")
    row = response.json()["platforms"]["feishu"]
    assert row["account"]["needs_reauth"] is True
    assert row["account"]["expires_in_seconds"] < 0
    assert "user_token_expired" in row["reasons"]
    assert row["level"] == "error"
    assert row["remediation"]["url"] == "/api/auth/feishu/start"
    # Feishu re-authorises through OAuth, not the dws CLI: `dws auth login` takes
    # --profile/--recommend/--intl only (no --platform), so handing a Feishu user
    # a dws command would be a command that cannot work. The url is the action.
    assert row["remediation"]["command"] is None


async def test_health_reports_token_expiring_soon_as_warning(auth_client, app, monkeypatch):
    _enable_channels(app)
    _force_channel_status(app, monkeypatch, _RUNNING)
    async with app.state.db.session() as session:
        owner = await _owner(session)
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == owner.id, PlatformAccount.platform == "feishu"
            )
        )
        account.status = "connected"
        account.token_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        await session.commit()

    response = await auth_client.get("/api/platforms/health")
    row = response.json()["platforms"]["feishu"]
    assert row["account"]["needs_reauth"] is False
    assert "token_expiring_soon" in row["reasons"]
    assert row["level"] == "warning"
    assert "分钟后过期" in row["remediation"]["message"]


async def test_health_reports_healthy_account_as_ok(auth_client, app, monkeypatch):
    _enable_channels(app)
    _force_channel_status(app, monkeypatch, _RUNNING)
    async with app.state.db.session() as session:
        owner = await _owner(session)
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == owner.id, PlatformAccount.platform == "feishu"
            )
        )
        account.status = "connected"
        account.token_expires_at = datetime.now(UTC) + timedelta(hours=3)
        await session.commit()

    response = await auth_client.get("/api/platforms/health")
    row = response.json()["platforms"]["feishu"]
    assert row["level"] == "ok"
    assert row["reasons"] == []
    assert row["remediation"]["message"].endswith("运行正常。")


# --- dws cache: the "no subprocess per request" rule ------------------------


async def test_dws_cache_hit_does_not_spawn_a_subprocess(auth_client, app, monkeypatch):
    """Three back-to-back requests with a warm cache must not probe at all.

    This is the regression the contract calls out: a health strip polled by the
    UI would otherwise start a ``dws`` child process on every tick.

    The cache is keyed by profile, so the warm entry is written under the
    profile this user's DingTalk userId resolves to. The profile resolver is
    injected (it reads ``dws profile list``), and ``create_subprocess_exec`` is
    made to explode: a warm cache must spawn neither.
    """
    _enable_channels(app, dws=True)
    adapter = _use_real_dingtalk(app, monkeypatch)
    _stub_profile(monkeypatch)
    import time as _time

    adapter._dws_auth_ok[TEST_PROFILE] = True
    adapter._dws_auth_checked_at[TEST_PROFILE] = _time.monotonic()
    adapter._dws_auth_wall_at[TEST_PROFILE] = datetime.now(UTC)

    calls = {"count": 0}

    async def _explode(*args, **kwargs):  # pragma: no cover - must not run
        calls["count"] += 1
        raise AssertionError("a warm cache must not start dws")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _explode)

    for _ in range(3):
        response = await auth_client.get("/api/platforms/health")
        assert response.status_code == 200

    assert calls["count"] == 0


async def test_dws_state_reports_cached_flag_and_stable_checked_at(
    auth_client, app, monkeypatch
):
    import time as _time

    _enable_channels(app, dws=True)
    adapter = _use_real_dingtalk(app, monkeypatch)
    _stub_profile(monkeypatch)
    probed_at = datetime.now(UTC) - timedelta(seconds=20)
    adapter._dws_auth_ok[TEST_PROFILE] = True
    adapter._dws_auth_checked_at[TEST_PROFILE] = _time.monotonic()
    adapter._dws_auth_wall_at[TEST_PROFILE] = probed_at

    first = (await auth_client.get("/api/platforms/health")).json()["platforms"]["dingtalk"]
    assert first["dws"]["state"] == "ok"
    assert first["dws"]["cached"] is True
    assert first["dws"]["checked_at"].endswith("Z")
    assert first["dws"]["age_seconds"] >= 20

    second = (await auth_client.get("/api/platforms/health")).json()["platforms"]["dingtalk"]
    # The probe timestamp belongs to the original probe, not to this request.
    assert second["dws"]["checked_at"] == first["dws"]["checked_at"]
    assert second["dws"]["age_seconds"] >= first["dws"]["age_seconds"]


async def test_dws_state_age_is_never_negative_after_a_fresh_probe(
    auth_client, app, monkeypatch
):
    """Regression: a probe that just ran must report age 0, not -1.

    ``_ensure_dws_auth`` stamps ``_dws_auth_wall_at`` *after* ``dws_auth_state``
    captured its own ``wall_now``, so the naive difference is negative. A
    negative age renders as a nonsense countdown in the health strip.
    """
    _enable_channels(app, dws=True)
    adapter = _use_real_dingtalk(app, monkeypatch)
    _stub_profile(monkeypatch)
    # Cold cache: this request performs a probe. Force it to conclude "ok" so
    # we take the fresh-probe branch, which is the one that used to go negative.
    adapter._dws_auth_ok.clear()
    adapter._dws_auth_checked_at.clear()
    adapter._dws_auth_wall_at.clear()

    async def _fake_ensure(user_id) -> str:  # noqa: ANN001
        import time as _time

        adapter._dws_auth_ok[TEST_PROFILE] = True
        adapter._dws_auth_checked_at[TEST_PROFILE] = _time.monotonic()
        adapter._dws_auth_wall_at[TEST_PROFILE] = datetime.now(UTC)
        return TEST_PROFILE

    monkeypatch.setattr(
        type(adapter), "_ensure_dws_auth", lambda self, user_id: _fake_ensure(user_id)
    )

    state = await adapter.dws_auth_state(DEMO_DINGTALK_USER)
    assert state["state"] == "ok"
    assert state["cached"] is False
    assert state["age_seconds"] is not None
    assert state["age_seconds"] >= 0, state


async def test_dws_state_without_a_bound_account_is_unknown(auth_client, app, monkeypatch):
    """No DingTalk account bound -> ``unknown``, and it must never be cached.

    Probing without a profile would report ``currentProfile`` (somebody else's
    state); failing instead would leave the strip permanently red. ``unknown``
    is the honest answer.
    """
    _enable_channels(app, dws=True)
    adapter = _use_real_dingtalk(app, monkeypatch)

    state = await adapter.dws_auth_state(None)
    assert state["state"] == "unknown"
    assert state["cached"] is False
    # Nothing may be written to the cache for a state that depends on neither
    # dws output nor time.
    assert adapter._dws_auth_ok == {}
    assert adapter._dws_auth_checked_at == {}
    assert adapter._dws_auth_wall_at == {}


async def test_dws_not_logged_in_is_reported_as_error(auth_client, app, monkeypatch):
    import time as _time

    _enable_channels(app, dws=True)
    adapter = _use_real_dingtalk(app, monkeypatch)
    _stub_profile(monkeypatch)
    adapter._dws_auth_ok[TEST_PROFILE] = False
    adapter._dws_auth_checked_at[TEST_PROFILE] = _time.monotonic()
    adapter._dws_auth_wall_at[TEST_PROFILE] = datetime.now(UTC)

    response = await auth_client.get("/api/platforms/health")
    row = response.json()["platforms"]["dingtalk"]
    assert row["dws"]["state"] == "not_logged_in"
    assert "dws_not_logged_in" in row["reasons"]
    assert row["level"] == "error"
    # A browser user cannot run a command on the server: the primary action is
    # the dws QR panel, and the command stays as the admin fallback.
    assert row["remediation"]["url"] == "/settings#dws-scan"
    assert "平台配置" in row["remediation"]["message"]
    assert row["remediation"]["command"] == (
        "dws auth login --profile <corpId:userId> --recommend"
    )


# --- degradation -----------------------------------------------------------


async def test_probe_failure_still_returns_200_with_all_platforms(
    auth_client, app, monkeypatch
):
    """A broken probe degrades the strip; it must never blank it out."""

    def _boom(self):  # noqa: ANN001
        raise RuntimeError("runner registry exploded")

    monkeypatch.setattr(type(app.state.runners), "status", _boom)

    response = await auth_client.get("/api/platforms/health")
    assert response.status_code == 200
    body = response.json()
    assert body["overall"] == "unknown"
    assert set(body["platforms"]) == {"feishu", "dingtalk", "wecom"}
    for row in body["platforms"].values():
        assert row["channel"] == "unknown"
        assert row["reasons"] == ["probe_failed"]
        assert row["account"] is None
        assert row["dws"] is None


# --- pure builder unit tests ------------------------------------------------


def _settings(**overrides):
    class _S:
        feishu_enabled = True
        dingtalk_enabled = True
        wecom_enabled = False
        dingtalk_dws_enabled = True

    for key, value in overrides.items():
        setattr(_S, key, value)
    return _S()


def _account(platform: str, *, status: str, expires_at):
    class _A:
        pass

    account = _A()
    account.platform = platform
    account.status = status
    account.token_expires_at = expires_at
    return account


def test_build_health_marks_overall_error_when_any_platform_errors():
    now = datetime.now(UTC)
    health = build_health(
        user=None,
        settings=_settings(),
        runners_status={
            "feishu": {"state": "running", "detail": "ok"},
            "dingtalk": {"state": "running", "detail": "ok"},
            "wecom": {"state": "disabled", "detail": "未启用"},
        },
        accounts=[_account("feishu", status="expired", expires_at=None)],
        dws_state=None,
        now=now,
    )
    assert health["overall"] == "error"
    assert health["platforms"]["feishu"]["level"] == "error"
    assert "user_token_expired" in health["platforms"]["feishu"]["reasons"]


def test_build_health_marks_overall_degraded_for_warnings_only():
    now = datetime.now(UTC)
    health = build_health(
        user=None,
        settings=_settings(),
        runners_status={
            "feishu": {"state": "reconnecting", "detail": "重连中"},
            "dingtalk": {"state": "running", "detail": "ok"},
            "wecom": {"state": "disabled", "detail": "未启用"},
        },
        accounts=[
            _account("feishu", status="connected", expires_at=now + timedelta(hours=2)),
            _account("dingtalk", status="connected", expires_at=now + timedelta(hours=2)),
        ],
        dws_state=None,
        now=now,
    )
    assert health["platforms"]["feishu"]["level"] == "warning"
    assert "channel_reconnecting" in health["platforms"]["feishu"]["reasons"]
    assert health["overall"] == "degraded"


def test_build_health_disabled_platform_is_ok_not_warning():
    now = datetime.now(UTC)
    health = build_health(
        user=None,
        settings=_settings(),
        runners_status={
            "feishu": {"state": "disabled", "detail": "未启用"},
            "dingtalk": {"state": "disabled", "detail": "未启用"},
            "wecom": {"state": "disabled", "detail": "未启用"},
        },
        accounts=[],
        dws_state=None,
        now=now,
    )
    for platform in ("feishu", "dingtalk", "wecom"):
        row = health["platforms"][platform]
        assert row["level"] == "ok"
        assert row["reasons"] == []
        assert "未启用" in row["remediation"]["message"]
    assert health["overall"] == "ok"


def test_build_health_missing_account_on_enabled_channel_warns():
    now = datetime.now(UTC)
    health = build_health(
        user=None,
        settings=_settings(),
        runners_status={
            "feishu": {"state": "running", "detail": "ok"},
            "dingtalk": {"state": "running", "detail": "ok"},
            "wecom": {"state": "disabled", "detail": "未启用"},
        },
        accounts=[],
        dws_state=None,
        now=now,
    )
    assert "account_missing" in health["platforms"]["feishu"]["reasons"]
    assert health["platforms"]["feishu"]["level"] == "warning"


def test_build_health_dws_error_and_unknown_levels():
    now = datetime.now(UTC)
    base = dict(
        user=None,
        settings=_settings(),
        runners_status={
            "feishu": {"state": "disabled", "detail": "未启用"},
            "dingtalk": {"state": "running", "detail": "ok"},
            "wecom": {"state": "disabled", "detail": "未启用"},
        },
        accounts=[
            _account("dingtalk", status="connected", expires_at=now + timedelta(hours=2))
        ],
        now=now,
    )
    errored = build_health(
        dws_state={"state": "error", "detail": "找不到 dws", "checked_at": None,
                   "cached": False, "age_seconds": None},
        **base,
    )
    assert errored["platforms"]["dingtalk"]["level"] == "error"
    assert "dws_error" in errored["platforms"]["dingtalk"]["reasons"]
    assert errored["platforms"]["dingtalk"]["remediation"]["command"] == "dws --version"

    unknown = build_health(
        dws_state={"state": "unknown", "detail": "超时", "checked_at": None,
                   "cached": False, "age_seconds": None},
        **base,
    )
    assert unknown["platforms"]["dingtalk"]["level"] == "warning"
    assert "dws_unknown" in unknown["platforms"]["dingtalk"]["reasons"]


def test_unknown_health_shape():
    body = unknown_health()
    assert body["overall"] == "unknown"
    assert set(body["platforms"]) == {"feishu", "dingtalk", "wecom"}
    for row in body["platforms"].values():
        assert row["reasons"] == ["probe_failed"]
        assert row["remediation"]["message"]


# --- remediation commands must be executable as pasted ----------------------


class _Settings:
    """Minimal stand-in so the pure builder can be tested without an app."""

    def __init__(self, config_dir: str | None) -> None:
        self.dingtalk_dws_config_dir = config_dir
        self.dingtalk_dws_enabled = True
        self.wecom_personal_enabled = False


_RUNNING_ALL = {
    "feishu": {"state": "running", "detail": "ok"},
    "dingtalk": {"state": "running", "detail": "ok"},
    "wecom": {"state": "running", "detail": "ok"},
}

_DWS_DEAD = {
    "state": "not_logged_in",
    "detail": "未登录",
    "checked_at": None,
    "cached": True,
    "age_seconds": 1,
}


def _health_with(tmp_path, config_dir: str | None):
    return build_health(
        user=None,
        settings=_Settings(config_dir),
        runners_status=dict(_RUNNING_ALL),
        accounts=[],
        dws_state=dict(_DWS_DEAD),
    )


def test_dws_login_command_carries_the_config_dir(tmp_path):
    """Without DWS_CONFIG_DIR the copied command logs into dws's default profile.

    `dws auth login` then prints a success message while the running Relay keeps
    reading a directory nothing wrote to — the operator believes the channel is
    fixed and it is not.

    Since the public deployment, the primary repair action for a browser user is
    the dws QR panel (url), because they cannot run a command on the server. The
    command is kept as the admin fallback and must still carry the config dir.
    """
    body = _health_with(tmp_path, r"D:\relay-workspace\.dws")
    row = body["platforms"]["dingtalk"]["remediation"]
    cmd = row["command"]
    assert "DWS_CONFIG_DIR" in cmd
    assert r"D:\relay-workspace\.dws" in cmd
    assert "auth login" in cmd
    # The browser user is sent to the QR panel, not handed a shell command.
    assert row["url"] == "/settings#dws-scan"
    msg = row["message"]
    assert "平台配置" in msg


def test_dws_login_command_omits_the_prefix_when_no_config_dir(tmp_path):
    body = _health_with(tmp_path, None)
    cmd = body["platforms"]["dingtalk"]["remediation"]["command"]
    assert cmd == "dws auth login --profile <corpId:userId> --recommend"
    assert "DWS_CONFIG_DIR" not in cmd


def test_expired_and_expiring_reasons_emit_the_full_login_command(tmp_path):
    """``user_token_expired`` / ``token_expiring_soon`` used to hand out a bare
    ``auth login --recommend``.

    That omits ``DWS_CONFIG_DIR`` (so the login lands in the default directory
    Relay does not read) and omits ``--profile`` (so the CLI's
    ``currentProfile`` moves to the new account — verified on this host).
    """
    from backend.app.services.platform_health import _remediation

    for reason in ("user_token_expired", "token_expiring_soon"):
        row = _remediation(
            "dingtalk",
            [reason],
            channel="running",
            channel_detail="",
            expires_in_seconds=600,
            dws_detail=None,
            dws_config_dir=r"D:\relay-workspace\.dws",
            dws_command=r"D:\tools\dws.exe",
        )
        command = row["command"] or ""
        assert "DWS_CONFIG_DIR" in command, f"{reason}: {command}"
        assert "--profile <corpId:userId>" in command, f"{reason}: {command}"
        assert "auth login" in command, f"{reason}: {command}"


def test_expired_reason_without_config_dir_still_carries_the_profile(tmp_path):
    from backend.app.services.platform_health import _remediation

    row = _remediation(
        "dingtalk",
        ["user_token_expired"],
        channel="running",
        channel_detail="",
        expires_in_seconds=None,
        dws_detail=None,
        dws_config_dir=None,
        dws_command=None,
    )
    assert "--profile <corpId:userId>" in (row["command"] or "")


def test_feishu_and_wecom_never_get_a_dws_command(tmp_path):
    """`dws auth login` accepts --profile/--recommend/--intl, not --platform.

    Feishu and WeCom re-authorise through OAuth, so their fix action is the url.
    """
    for platform in ("feishu", "wecom"):
        row = build_health(
            user=None,
            settings=_Settings(r"D:\relay-workspace\.dws"),
            runners_status=dict(_RUNNING_ALL),
            accounts=[],
            dws_state=None,
        )["platforms"][platform]
        # no reasons configured for them here, so simply assert the command
        # table does not hand out a dws command for these platforms
        from backend.app.services.platform_health import _REAUTH_COMMAND

        assert _REAUTH_COMMAND[platform] is None
        assert row["remediation"]["command"] is None

