"""Health strip: 30-minute token threshold + per-owner dws failures (P1-3/P1-4/P2-9).

Two behaviours are pinned here:

* ``_EXPIRING_SOON_SECONDS`` is 1800 (30 minutes), matching the UI's
  display-only ``TOKEN_WARN_SECONDS`` in ``HealthBar.tsx``. With both at the
  same threshold the strip can no longer say "全部正常" while a card says
  "1 项待处理".
* ``/api/platforms/health`` folds ``realtime.dws.owners`` into the DingTalk
  row: accounts whose per-owner dws connection is missing a binding or was
  refused by the connection cap must degrade the row (warning) and the overall
  (degraded). Only counts are emitted — no owner ids, no raw ``detail`` text
  (which can carry dws command lines / paths / Go stack traces).
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from backend.app.models import PlatformAccount, User
from backend.app.services.platform_health import (
    _EXPIRING_SOON_SECONDS,
    _summarize_dws_owners,
    build_health,
)
from backend.app.services.realtime import DwsSidecar, _LogGate

_RUNNING = {
    "feishu": {"state": "running", "detail": "ok"},
    "dingtalk": {"state": "running", "detail": "ok"},
    "wecom": {"state": "disabled", "detail": "未启用"},
}


class _Settings:
    dingtalk_dws_enabled = True
    dingtalk_dws_config_dir = r"D:\relay-workspace\.dws"
    dingtalk_dws_command = r"D:\tools\dws.exe"
    dingtalk_dws_max_connections = 3


def _account(platform: str, *, status: str = "connected", expires_at):
    class _A:
        pass

    account = _A()
    account.platform = platform
    account.status = status
    account.token_expires_at = expires_at
    return account


_DWS_OK = {
    "state": "ok",
    "detail": "",
    "checked_at": None,
    "cached": False,
    "age_seconds": 0,
}

_OWNERS_MIXED = {
    # Real per-owner states from the public walkthrough (owners with the
    # missing-binding error and the cap error, plus a healthy one).
    "owner-running": {"state": "running", "detail": "dws 长连接已启动", "events": 0},
    "owner-a": {
        "state": "error",
        "detail": "该账号未绑定钉钉身份，无法订阅个人待办事件。",
        "events": 0,
    },
    "owner-b": {
        "state": "error",
        "detail": "该账号未绑定钉钉身份，无法订阅个人待办事件。",
        "events": 0,
    },
    "owner-c": {
        "state": "unavailable",
        "detail": "待办事件不可用：dws 长连接已达上限 3 个，未为该账号建立连接。",
    },
}


def _build(**overrides: Any) -> dict[str, Any]:
    now = overrides.pop("now", datetime.now(UTC))
    accounts = overrides.pop(
        "accounts",
        [
            _account("feishu", expires_at=now + timedelta(hours=3)),
            _account("dingtalk", expires_at=now + timedelta(hours=3)),
        ],
    )
    base: dict[str, Any] = dict(
        user=None,
        settings=_Settings(),
        runners_status=_RUNNING,
        accounts=accounts,
        dws_state=dict(_DWS_OK),
        dws_owners=None,
        now=now,
    )
    base.update(overrides)
    return build_health(**base)


# --- P1-3 / P2-9: one threshold for both sides -----------------------------


def test_expiring_soon_threshold_is_30_minutes_like_the_ui():
    assert _EXPIRING_SOON_SECONDS == 1800


def test_token_expiring_in_20_minutes_is_warning_and_degrades_overall():
    now = datetime.now(UTC)
    health = _build(
        accounts=[
            _account("feishu", expires_at=now + timedelta(minutes=20)),
            _account("dingtalk", expires_at=now + timedelta(hours=3)),
        ],
        now=now,
    )
    row = health["platforms"]["feishu"]
    assert row["account"]["needs_reauth"] is False
    assert "token_expiring_soon" in row["reasons"]
    assert row["level"] == "warning"
    assert "分钟后过期" in row["remediation"]["message"]
    assert health["overall"] == "degraded"


def test_token_expiring_in_31_minutes_stays_ok():
    now = datetime.now(UTC)
    health = _build(
        accounts=[
            _account("feishu", expires_at=now + timedelta(minutes=31)),
            _account("dingtalk", expires_at=now + timedelta(hours=3)),
        ],
        now=now,
    )
    row = health["platforms"]["feishu"]
    assert row["reasons"] == []
    assert row["level"] == "ok"
    assert health["overall"] == "ok"


# --- P1-4: per-owner dws failures reach the strip --------------------------


def test_owner_missing_binding_and_cap_degrade_dingtalk_row():
    health = _build(dws_owners=_OWNERS_MIXED)
    row = health["platforms"]["dingtalk"]
    assert row["level"] == "warning"
    assert "dws_owner_profile_missing" in row["reasons"]
    assert "dws_owner_unavailable" in row["reasons"]
    # Counts are carried as readable text in reasons.
    reason_text = " ".join(r for r in row["reasons"] if isinstance(r, str))
    assert "2 个账号未绑定钉钉身份" in reason_text
    assert "1 个账号因连接数上限未建立 dws 连接" in reason_text
    assert health["overall"] == "degraded"
    # Own dws probe stays ok and separate from the owner summary.
    assert row["dws"]["state"] == "ok"
    assert row["dws"]["owners"]["total"] == 4
    assert row["dws"]["owners"]["running"] == 1
    assert row["dws"]["owners"]["missing_profile"] == 2
    assert row["dws"]["owners"]["unavailable"] == 1


def test_owner_issues_explain_the_connection_cap_and_how_to_act():
    health = _build(dws_owners=_OWNERS_MIXED)
    row = health["platforms"]["dingtalk"]
    message = row["remediation"]["message"]
    assert "未绑定钉钉身份" in message
    assert "连接数上限" in message
    assert "当前上限 3 个" in message
    assert "DINGTALK_DWS_MAX_CONNECTIONS" in message
    assert "平台配置" in message


def test_own_dws_not_logged_in_keeps_error_level_and_primary_remediation():
    health = _build(
        dws_state={
            "state": "not_logged_in",
            "detail": "dws 未登录",
            "checked_at": None,
            "cached": False,
            "age_seconds": None,
        },
        dws_owners=_OWNERS_MIXED,
    )
    row = health["platforms"]["dingtalk"]
    assert row["level"] == "error"
    assert "dws_not_logged_in" in row["reasons"]
    assert row["remediation"]["url"] == "/settings#dws-scan"
    assert "平台配置" in row["remediation"]["message"]
    # Owner counts are still surfaced alongside the primary cause.
    assert "dws_owner_unavailable" in row["reasons"]
    assert "连接数上限" in row["remediation"]["message"]
    assert health["overall"] == "error"


def test_owner_errors_do_not_leak_ids_details_or_command_lines():
    health = _build(dws_owners=_OWNERS_MIXED)
    blob = repr(health["platforms"]["dingtalk"]) + repr(health["platforms"]["dingtalk"]["remediation"])
    assert "owner-a" not in blob and "owner-c" not in blob
    assert "dws 长连接已启动" not in blob  # raw owner detail never copied
    assert r"D:\tools\dws.exe" not in blob
    assert r"D:\relay-workspace\.dws" not in blob
    # Reasons stay machine-readable codes plus human counts only.
    reasons = health["platforms"]["dingtalk"]["reasons"]
    assert all(isinstance(r, str) for r in reasons)


def test_owner_connection_error_and_reconnecting_also_warn():
    owners = {
        "o1": {"state": "error", "detail": "DWS 查询失败: runtime/cgo: SIGABRT"},
        "o2": {"state": "reconnecting", "detail": "dws 退出码 1，30s 后重连"},
    }
    health = _build(dws_owners=owners)
    row = health["platforms"]["dingtalk"]
    assert row["level"] == "warning"
    assert "dws_owner_error" in row["reasons"]
    assert "dws_owner_reconnecting" in row["reasons"]
    assert health["overall"] == "degraded"
    blob = repr(row)
    assert "runtime/cgo" not in blob
    assert "退出码" not in blob


def test_healthy_owners_or_absent_owners_do_not_degrade():
    healthy = {
        "o1": {"state": "running", "detail": "dws 长连接已启动", "events": 0},
    }
    for owners in (None, {}, healthy):
        health = _build(dws_owners=owners)
        row = health["platforms"]["dingtalk"]
        assert row["level"] == "ok", owners
        assert row["reasons"] == [], owners
        assert health["overall"] == "ok", owners


def test_summarize_owners_is_counts_only_and_ignores_garbage():
    assert _summarize_dws_owners(None) is None
    assert _summarize_dws_owners({}) is None
    summary = _summarize_dws_owners(
        {
            "a": {"state": "error", "detail": "该账号未绑定钉钉身份，无法订阅个人待办事件。"},
            "b": {"state": "unavailable", "detail": "待办事件不可用：dws 长连接已达上限 3 个"},
            "c": {"state": "error", "detail": "其他错误"},
            "d": None,
        }
    )
    assert summary == {
        "total": 3,
        "running": 0,
        "missing_profile": 1,
        "unavailable": 1,
        "error": 1,
        "reconnecting": 0,
    }


# --- endpoint wiring: reads realtime.status()["dws"]["owners"] -------------


def _enable_channels(app) -> None:
    settings = app.state.settings
    settings.feishu_enabled = True
    settings.dingtalk_enabled = True
    settings.wecom_enabled = False
    settings.dingtalk_dws_enabled = True


def _force_channel_status(app, monkeypatch, status: dict[str, dict[str, str]]) -> None:
    monkeypatch.setattr(type(app.state.runners), "status", lambda self: status)


async def _owner(session) -> User:
    from sqlalchemy import select

    return await session.scalar(select(User).where(User.email == "demo@relay.local"))


async def test_health_endpoint_reads_owner_errors_from_realtime_status(
    auth_client, app, monkeypatch
):
    _enable_channels(app)
    _force_channel_status(app, monkeypatch, _RUNNING)

    async def _fake_collect(*args, **kwargs):  # noqa: ANN002, ANN003
        return dict(_DWS_OK)

    monkeypatch.setattr(
        "backend.app.api.platform_health.collect_dws_state", _fake_collect
    )
    realtime_status = {
        "dws": {
            "state": "running",
            "detail": "4 个账号，1 个 dws 待办事件连接运行中",
            "owners": _OWNERS_MIXED,
        },
        "owners": {},
    }
    monkeypatch.setattr(
        type(app.state.realtime), "status", lambda self: realtime_status
    )

    response = await auth_client.get("/api/platforms/health")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"checked_at", "overall", "platforms"}
    assert body["overall"] == "degraded"

    row = body["platforms"]["dingtalk"]
    assert set(row) == {
        "channel",
        "channel_detail",
        "account",
        "dws",
        "level",
        "reasons",
        "remediation",
    }
    assert row["level"] == "warning"
    assert "dws_owner_profile_missing" in row["reasons"]
    assert "dws_owner_unavailable" in row["reasons"]
    assert row["dws"]["owners"]["missing_profile"] == 2
    assert row["dws"]["owners"]["unavailable"] == 1
    assert "连接数上限" in row["remediation"]["message"]
    # Non-dingtalk rows keep dws: null, and no leaks across the response.
    assert body["platforms"]["feishu"]["dws"] is None
    assert body["platforms"]["wecom"]["dws"] is None
    assert "owner-a" not in response.text
    assert "access_token" not in response.text
    assert "refresh_token" not in response.text


async def test_health_endpoint_without_realtime_owners_stays_ok(
    auth_client, app, monkeypatch
):
    """Single-operator mode: status() has no per-owner dws entries."""
    _enable_channels(app)
    _force_channel_status(app, monkeypatch, _RUNNING)

    async def _fake_collect(*args, **kwargs):  # noqa: ANN002, ANN003
        return dict(_DWS_OK)

    monkeypatch.setattr(
        "backend.app.api.platform_health.collect_dws_state", _fake_collect
    )
    # Default demo-mode RealtimeManager reports no per-owner connections.
    response = await auth_client.get("/api/platforms/health")
    assert response.status_code == 200
    body = response.json()
    row = body["platforms"]["dingtalk"]
    assert row["level"] == "ok"
    assert row["reasons"] == []
    assert body["overall"] == "ok"
    assert "owners" not in row["dws"]


# --- dws log dedup (P1-4 noise) --------------------------------------------


def test_log_gate_first_change_and_ttl():
    gate = _LogGate(ttl=300.0)
    assert gate.allow("A", now=100.0) is True
    assert gate.allow("A", now=101.0) is False
    assert gate.allow("A", now=399.0) is False
    assert gate.allow("B", now=399.5) is True  # status change logs immediately
    assert gate.allow("B", now=400.0) is False
    assert gate.allow("B", now=699.0) is False
    assert gate.allow("B", now=700.0) is True  # 300s after the last log
    gate.reset()
    assert gate.allow("B", now=700.5) is True


async def test_dws_sidecar_logs_repeated_same_error_once_and_keeps_backoff(
    monkeypatch, caplog
):
    from backend.app.config import Settings
    from backend.app.services import realtime as realtime_module

    settings = Settings(
        _env_file=None, dingtalk_dws_enabled=True, dingtalk_dws_command="dws-test"
    )
    sidecar = DwsSidecar(settings, db=None, adapters=None, bus=None)  # type: ignore[arg-type]
    sidecar._owner_id = "owner-1"
    sidecar._running = True

    async def _raise_command():
        from backend.app.platform.base import PlatformError

        raise PlatformError(
            "该账号未绑定钉钉身份，无法订阅个人待办事件。",
            code="dingtalk_dws_profile_missing_user",
        )

    monkeypatch.setattr(sidecar, "_command", _raise_command)
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 3:
            sidecar._running = False

    monkeypatch.setattr(realtime_module.asyncio, "sleep", fake_sleep)
    caplog.set_level(logging.ERROR, logger="backend.app.services.realtime")
    await sidecar._run_forever()

    # Backoff is unchanged: 3, then 30, 60 (min(max(3*2,30),300) = 30, then 60).
    assert delays == [3, 30, 60]
    messages = [r for r in caplog.records if r.name == "backend.app.services.realtime"]
    assert len(messages) == 1
    assert "DWS sidecar failed" in messages[0].getMessage()
    assert sidecar.status["state"] == "error"
