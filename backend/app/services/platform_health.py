"""Cross-platform channel health pre-check (feature B).

Aggregates three signals that already exist elsewhere and turns them into one
row per platform that the UI can render as a persistent health strip:

1. channel state  -> ``RunnerManager.status()`` (realtime runners)
2. account state  -> ``platform_accounts`` row of the signed-in user
3. dws login      -> ``DingTalkAdapter.dws_auth_state()`` (60s cache)

Nothing here probes the network or starts a subprocess on its own: the only
dws call is the adapter's cache-backed method, which is exactly the constraint
the previous hardening round established for the send path.

The module is deliberately import-light and pure-ish (``build_health`` takes
its inputs) so the rules can be unit-tested without a running app.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ..platform.base import PlatformError
from .feishu_quota import quota_guard
from .payloads import iso

PLATFORM_NAMES = {"feishu": "飞书", "dingtalk": "钉钉", "wecom": "企业微信"}
PLATFORMS = ("feishu", "dingtalk", "wecom")

# Level ordering: the aggregate is the worst row.
_LEVEL_RANK = {"ok": 0, "warning": 1, "error": 2}

_AUTH_START = {
    "feishu": "/api/auth/feishu/start",
    "dingtalk": "/api/auth/dingtalk/start",
    "wecom": "/api/auth/wecom/start",
}

# Only DingTalk's operator-identity channel is backed by the dws CLI. Feishu and
# WeCom re-authorise through OAuth, so handing their users a `dws auth login`
# command would send them to a tool that has nothing to do with their failure.
#
# ``_REAUTH_COMMAND`` no longer holds a literal for DingTalk: the two branches
# that used it now build the command through ``_dws_login_commands`` so the
# copy-pasteable line always carries ``DWS_CONFIG_DIR`` and
# ``--profile <corpId:userId>``. A bare ``auth login --recommend`` would switch
# the CLI's ``currentProfile`` to the new account (verified on this host) and
# would also log into the default directory, which Relay does not read.
_REAUTH_COMMAND = {
    "feishu": None,
    # DingTalk is resolved at call time via ``_dws_login_commands``.
    "dingtalk": None,
    "wecom": None,
}

# Prefix so the copied command is executable as-is on the host that runs Relay.
_DWS_COMMAND_PREFIX = "dws"

# A token this close to expiry is reported as a warning before it breaks.
# Kept in step with the UI's display-only escalation (HealthBar.tsx
# ``TOKEN_WARN_SECONDS = 30 * 60``): when the backend said "ok" for a token
# with 20 minutes left while the UI painted it yellow, the strip showed
# "全部正常" and "1 项待处理" at the same time.
_EXPIRING_SOON_SECONDS = 1800


def _summarize_dws_owners(owners: Any) -> dict[str, int] | None:
    """Aggregate per-owner dws connection states into counts only.

    The multi-user realtime manager starts one dws event connection per owner
    and reports their states in ``realtime.dws.owners``. Health used to look
    only at the signed-in user's own probe, so accounts that could not get a
    connection (no DingTalk binding, or the connection cap was reached) were
    invisible while the strip said "全部正常".

    Only counts leave this function. Owner ids are omitted (they are account
    identifiers) and so is every ``detail`` string: those carry dws command
    lines, local paths or Go stack traces that must not reach the browser.
    """
    if not isinstance(owners, dict) or not owners:
        return None
    summary = {
        "total": 0,
        "running": 0,
        "missing_profile": 0,
        "unavailable": 0,
        "error": 0,
        "reconnecting": 0,
    }
    for entry in owners.values():
        if not isinstance(entry, dict):
            continue
        summary["total"] += 1
        state = str(entry.get("state") or "")
        if state == "running":
            summary["running"] += 1
        elif state == "error":
            detail = str(entry.get("detail") or "")
            if "未绑定钉钉身份" in detail:
                summary["missing_profile"] += 1
            else:
                summary["error"] += 1
        elif state == "unavailable":
            summary["unavailable"] += 1
        elif state == "reconnecting":
            summary["reconnecting"] += 1
    return summary


def _owner_issue_parts(summary: dict[str, Any] | None) -> list[str]:
    """Human-readable owner issue counts, one sentence fragment per category."""
    if not summary:
        return []
    parts: list[str] = []
    if summary.get("missing_profile"):
        parts.append(
            f"{summary['missing_profile']} 个账号未绑定钉钉身份，无法订阅个人待办事件"
        )
    if summary.get("unavailable"):
        parts.append(f"{summary['unavailable']} 个账号因连接数上限未建立 dws 连接")
    if summary.get("error"):
        parts.append(f"{summary['error']} 个账号的 dws 待办事件连接出错")
    if summary.get("reconnecting"):
        parts.append(f"{summary['reconnecting']} 个账号的 dws 待办事件连接正在重连")
    return parts


def _dws_login_commands(
    config_dir: str | None, command: str | None = None
) -> tuple[str, str]:
    """Return ``(one_liner, env_exports)`` for re-logging in the dws CLI.

    ``one_liner`` is copy-pasteable in a single line so the HealthBar button can
    stay a plain "copy" action; ``env_exports`` is spelled out in the message so
    a user can see *why* the directory matters.

    ``command`` must be the configured dws executable (``DINGTALK_DWS_COMMAND``).
    It is usually an absolute path, because dws is installed per-project and is
    NOT on PATH. Emitting a bare ``dws`` produced a command the operator could
    not run at all ("running dws auth login" -> CommandNotFoundException), which
    is worse than giving no command.
    """
    exe = (command or "").strip()
    if exe and any(ch in exe for ch in " \\/"):
        # A real path (the normal case: dws ships with the project and is not on
        # PATH). Quote it so a directory with spaces still works, and use the
        # call operator because the path is a string, not a bare command.
        runner = f'& "{exe}"'
    elif exe:
        # A bare command name on PATH stays bare so it reads naturally.
        runner = exe
    else:
        runner = "dws"
    if config_dir:
        # cmd-style separator keeps it usable from PowerShell 5.1 and cmd.exe.
        # ``--profile <corpId:userId>`` is mandatory: a bare ``dws auth login``
        # switches ``currentProfile`` to the new account (verified on this
        # host), which would move every other user's calls onto it.
        one_liner = (
            f'$env:DWS_CONFIG_DIR="{config_dir}"; {runner} auth login '
            '--profile <corpId:userId> --recommend'
        )
        return one_liner, f'DWS_CONFIG_DIR="{config_dir}"'
    return f"{runner} auth login --profile <corpId:userId> --recommend", ""


def _remediation(
    platform: str,
    reasons: list[str],
    *,
    channel: str,
    channel_detail: str,
    expires_in_seconds: int | None,
    dws_detail: str | None,
    dws_config_dir: str | None = None,
    dws_command: str | None = None,
    dws_owners: dict[str, Any] | None = None,
    dws_max_connections: int | None = None,
    feishu_quota: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn the machine-readable reasons into one actionable sentence + command."""
    name = PLATFORM_NAMES[platform]
    dws_login, _dws_env = _dws_login_commands(dws_config_dir, dws_command)
    # DingTalk re-auth is the same command the dws_not_logged_in branch gives,
    # so every copyable line carries DWS_CONFIG_DIR and the full profile.
    reauth_cmd = dws_login if platform == "dingtalk" else _REAUTH_COMMAND[platform]
    if "feishu_api_quota_exhausted" in reasons:
        quota = feishu_quota or {}
        reset = str(quota.get("resets_at_local") or "次月 1 日 00:00")
        msg = (
            f"{name}本月 API 调用额度已用尽（99991403），发送、接收与个人会话同步都会失败。"
            f"免费版每月 100 万次、企业内所有自建应用共用；{reset}（北京时间）重置，"
            "或升级飞书版本提高额度。"
        )
        probe = str(quota.get("probe_at_local") or "")
        if probe:
            msg += f"个人会话轮询已暂停，下次自动探测 {probe}。"
        return {"message": msg, "command": None, "url": None}
    if "feishu_mirror_budget_paused" in reasons:
        quota = feishu_quota or {}
        reset = str(quota.get("resets_at_local") or "次月 1 日 00:00")
        used = int(quota.get("month_calls") or 0)
        budget = int(quota.get("monthly_budget") or 0)
        msg = (
            f"{name}个人会话同步已达 Relay 的月度调用预算（已用 {used} / 预算 {budget} 次），"
            f"已暂停轮询以避免耗尽企业额度；发送功能不受影响，{reset}（北京时间）自动恢复。"
            "可通过 FEISHU_API_MONTHLY_BUDGET 调整预算。"
        )
        return {"message": msg, "command": None, "url": None}
    if "user_token_expired" in reasons:
        base_msg = f"{name}用户授权已过期，本人身份的发送与镜像会失败，请重新授权。"
        if platform == "dingtalk":
            base_msg += "请点右侧重新授权；若 dws 本身也失效，再按提示扫码。"
        return {
            "message": base_msg,
            "command": reauth_cmd,
            "url": _AUTH_START[platform],
        }
    if "token_expiring_soon" in reasons:
        minutes = max(int((expires_in_seconds or 0) // 60), 0)
        base_msg = f"{name}用户授权将在 {minutes} 分钟后过期，建议尽快重新授权。"
        return {
            "message": base_msg,
            "command": reauth_cmd,
            "url": _AUTH_START[platform],
        }
    if "dws_not_logged_in" in reasons:
        # A browser user reached this deployment over the public address; they
        # cannot run a command on the server. The only repair action they have is
        # the dws QR panel in the settings page, so that is the primary link and
        # the command is kept as an admin fallback only.
        return {
            "message": (
                "钉钉 dws 授权已失效，本人身份发送与 IM 镜像不可用。"
                "请到「平台配置」页扫码重新授权。"
            ),
            "command": dws_login,
            "url": "/settings#dws-scan",
        }
    if "dws_error" in reasons:
        return {
            "message": f"钉钉 dws CLI 不可用：{dws_detail or '状态未知'}。",
            "command": "dws --version",
            "url": "/settings#dws-scan",
        }
    if "dws_unknown" in reasons:
        return {
            "message": "钉钉 dws 登录态未知，请到「平台配置」页扫码确认或重新授权。",
            # Without --profile this reports currentProfile, which may belong
            # to another user.
            "command": "dws auth status --profile <corpId:userId> --format json",
            "url": "/settings#dws-scan",
        }
    owner_codes = {
        "dws_owner_profile_missing",
        "dws_owner_unavailable",
        "dws_owner_error",
        "dws_owner_reconnecting",
    }
    if owner_codes.intersection(reasons):
        parts = _owner_issue_parts(dws_owners)
        advice: list[str] = []
        if dws_owners and dws_owners.get("missing_profile"):
            advice.append(
                "未绑定钉钉身份的账号请到「平台配置」页确认绑定，"
                "或由该账号重新扫码授权钉钉"
            )
        if dws_owners and dws_owners.get("unavailable"):
            cap = int(dws_max_connections or 0)
            cap_text = f"（当前上限 {cap} 个）" if cap > 0 else ""
            advice.append(
                f"dws 长连接已达上限{cap_text}，可在部署环境调整 "
                "DINGTALK_DWS_MAX_CONNECTIONS，或减少绑定钉钉的账号后重启通道"
            )
        if dws_owners and dws_owners.get("error"):
            advice.append("连接出错的账号请检查其钉钉登录态，必要时在「平台配置」页重新扫码")
        if dws_owners and dws_owners.get("reconnecting"):
            advice.append("正在重连的账号稍后会自动恢复")
        sentences = parts + advice
        return {
            "message": "钉钉 dws 个人待办事件连接有账号异常：" + "；".join(sentences) + "。",
            "command": None,
            "url": "/settings",
        }

    if "channel_error" in reasons:
        return {
            "message": f"{name}通道报错：{channel_detail}。",
            "command": None,
            "url": "/settings",
        }
    if "channel_reconnecting" in reasons:
        return {
            "message": f"{name}通道正在重连，稍后会自动恢复。",
            "command": None,
            "url": None,
        }
    if "channel_starting" in reasons:
        return {"message": f"{name}通道正在启动。", "command": None, "url": None}
    if "account_missing" in reasons:
        return {
            "message": f"{name}通道已启用，但当前账号尚未绑定该平台身份。",
            "command": None,
            "url": "/settings",
        }
    if channel == "disabled":
        return {
            "message": f"{name}未启用，不影响其它平台。",
            "command": None,
            "url": None,
        }
    return {"message": f"{name}运行正常。", "command": None, "url": None}


def _summarize_feishu_mirror(owners: Any, *, app_id: str = "") -> dict[str, Any] | None:
    """Reduce per-owner Feishu mirror states to counts plus the quota snapshot.

    Only counts and the quota-pause facts leave this function: owner ids and
    per-owner detail strings never reach the browser. The quota itself is a
    tenant-level fact, so one paused owner is enough to mark the whole Feishu
    row — every owner shares the same 99991403.
    """
    if not isinstance(owners, dict) or not owners:
        # No mirror rows (single-operator with no mirror running). The quota is
        # still tenant-wide and breaks sends too, so a live pause must show up
        # on the Feishu row even without a mirror to blame it on.
        quota_only = quota_guard.status(app_id) if app_id else None
        if quota_only is not None and quota_only.get("blocked"):
            return {
                "total": 0,
                "running": 0,
                "quota_exhausted": 0,
                "paused": 0,
                "error": 0,
                "quota": quota_only,
            }
        return None
    total = 0
    running = 0
    quota_exhausted = 0
    paused = 0
    error = 0
    for entry in owners.values():
        if not isinstance(entry, dict):
            continue
        mirror = entry.get("feishu_mirror")
        if not isinstance(mirror, dict):
            continue
        total += 1
        state = str(mirror.get("state") or "")
        if state == "running":
            running += 1
        elif state == "quota_exhausted":
            quota_exhausted += 1
        elif state == "paused":
            paused += 1
        elif state == "error":
            error += 1
    quota = quota_guard.status(app_id) if app_id else None
    if quota is not None and not quota.get("blocked") and not quota.get("observed_at"):
        # No live pause recorded in this process (e.g. just restarted); rely on
        # the per-owner mirror states only.
        quota = {**quota, "blocked": quota_exhausted > 0}
    return {
        "total": total,
        "running": running,
        "quota_exhausted": quota_exhausted,
        "paused": paused,
        "error": error,
        "quota": quota,
    }


def _platform_level(
    platform: str,
    *,
    channel: str,
    account: dict[str, Any] | None,
    dws: dict[str, Any] | None,
    dws_owners: dict[str, Any] | None = None,
    feishu_mirror: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Classify one platform. Later rules can only raise the level."""
    reasons: list[str] = []
    level = "ok"

    def bump(new_level: str, reason: str | None = None) -> None:
        nonlocal level
        if reason is not None:
            reasons.append(reason)
        if _LEVEL_RANK[new_level] > _LEVEL_RANK[level]:
            level = new_level

    if channel == "error":
        bump("error", "channel_error")
    elif channel == "reconnecting":
        bump("warning", "channel_reconnecting")
    elif channel in {"configured", "starting"}:
        bump("warning", "channel_starting")

    if account is None and channel != "disabled":
        bump("warning", "account_missing")

    if account is not None:
        if account["needs_reauth"]:
            bump("error", "user_token_expired")
        expires_in = account.get("expires_in_seconds")
        # ``expires_in is not None`` first: 0 means "expires right now" and must
        # count, which a truthiness test would silently drop.
        if expires_in is not None and 0 <= expires_in <= _EXPIRING_SOON_SECONDS:
            bump("warning", "token_expiring_soon")

    if platform == "dingtalk" and dws is not None:
        state = dws.get("state")
        if state == "not_logged_in":
            bump("error", "dws_not_logged_in")
        elif state == "error":
            bump("error", "dws_error")
        elif state == "unknown":
            bump("warning", "dws_unknown")

    # Feishu monthly API quota: tenant-wide, so it outranks everything else
    # for this platform (an expired token would be repaired right into the
    # same 99991403 wall). The mirror budget pause is Relay's own brake and
    # only degrades the row: sends still work.
    if platform == "feishu" and isinstance(feishu_mirror, dict):
        quota = feishu_mirror.get("quota") or {}
        if quota.get("blocked") or feishu_mirror.get("quota_exhausted"):
            bump("error", "feishu_api_quota_exhausted")
            reset = str(quota.get("resets_at_local") or "次月 1 日 00:00")
            # Human text next to the code: the health strip renders reasons
            # before remediation.message, so the reset date has to live here.
            reasons.append(
                f"免费版每月 100 万次、企业内所有自建应用共用；{reset}（北京时间）重置或升级版本"
            )
            probe = str(quota.get("probe_at_local") or "")
            if probe:
                reasons.append(f"个人会话轮询已暂停，下次自动探测 {probe}")
        elif feishu_mirror.get("paused"):
            bump("warning", "feishu_mirror_budget_paused")
            reset = str(quota.get("resets_at_local") or "次月 1 日 00:00")
            reasons.append(
                f"已用 {int(quota.get('month_calls') or 0)} / "
                f"预算 {int(quota.get('monthly_budget') or 0)} 次，{reset}（北京时间）恢复"
            )

    # Other owners' dws connections: a missing DingTalk binding or the
    # connection cap means those accounts get no personal todo events. That is
    # a degraded channel, not the signed-in user's own outage: warning only,
    # unless the row already has a stronger reason (expired own token etc.).
    if platform == "dingtalk" and isinstance(dws_owners, dict):
        if dws_owners.get("missing_profile"):
            bump("warning", "dws_owner_profile_missing")
        if dws_owners.get("unavailable"):
            bump("warning", "dws_owner_unavailable")
        if dws_owners.get("error"):
            bump("warning", "dws_owner_error")
        if dws_owners.get("reconnecting"):
            bump("warning", "dws_owner_reconnecting")
        reasons.extend(_owner_issue_parts(dws_owners))

    return level, reasons


def build_health(
    *,
    user: Any,
    settings: Any,
    runners_status: dict[str, dict[str, Any]],
    accounts: list[Any],
    dws_state: dict[str, Any] | None,
    dws_owners: dict[str, Any] | None = None,
    feishu_owners: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the health payload. Pure: no I/O, no globals.

    ``user`` and ``settings`` are part of the signature because the route hands
    over the request context in one call and both are the obvious future inputs
    (per-user scoping, per-deployment thresholds). Neither is read yet: the
    account rows already arrive pre-filtered by ``user_id``, and the only
    setting that matters — whether dws is enabled — has already decided whether
    ``dws_state`` is ``None``.

    ``dws_owners`` is the per-owner ``realtime.dws.owners`` mapping (or None
    when the realtime manager is not running in multi-user mode / has no
    per-owner connections). It is reduced to counts by
    ``_summarize_dws_owners``; owner ids and raw details never enter the
    payload.
    """
    now = now or datetime.now(UTC)
    account_by_platform = {account.platform: account for account in accounts}
    owner_summary = _summarize_dws_owners(dws_owners)
    dws_max_connections = getattr(settings, "dingtalk_dws_max_connections", None)
    feishu_mirror_summary = _summarize_feishu_mirror(
        feishu_owners,
        app_id=str(getattr(settings, "feishu_app_id", "") or ""),
    )
    if feishu_mirror_summary is not None and feishu_mirror_summary.get("quota") is not None:
        feishu_mirror_summary["quota"] = {
            **feishu_mirror_summary["quota"],
            "monthly_budget": int(getattr(settings, "feishu_api_monthly_budget", 0) or 0),
        }

    platforms: dict[str, Any] = {}
    for platform in PLATFORMS:
        entry = runners_status.get(platform) or {}
        channel = str(entry.get("state") or "disabled")
        channel_detail = str(entry.get("detail") or "")

        account_payload: dict[str, Any] | None = None
        account = account_by_platform.get(platform)
        if account is not None:
            expires_at = account.token_expires_at
            expires_in: int | None = None
            if expires_at is not None:
                expires_in = int((expires_at - now).total_seconds())
            # Must mirror api/health.py's expression exactly: status "expired"
            # OR a past timestamp. Checking only the status column hides a dead
            # token whose status was never flipped by the refresh path.
            needs_reauth = account.status == "expired" or (
                expires_at is not None and expires_at < now
            )
            account_payload = {
                "status": account.status,
                "expires_at": iso(expires_at),
                "expires_in_seconds": expires_in,
                "needs_reauth": needs_reauth,
            }

        dws_payload: dict[str, Any] | None = None
        dws_enabled = bool(getattr(settings, "dingtalk_dws_enabled", False))
        if platform == "dingtalk" and dws_enabled:
            dws_payload = dws_state
            if dws_payload is not None and owner_summary is not None:
                dws_payload = {**dws_payload, "owners": dict(owner_summary)}
        owner_issues = owner_summary if (platform == "dingtalk" and dws_enabled) else None
        # The quota is tenant-wide: it must surface even when the mirror is off,
        # because sends use the same 1,000,000 calls and fail the same way.
        feishu_issues = feishu_mirror_summary if platform == "feishu" else None

        level, reasons = _platform_level(
            platform,
            channel=channel,
            account=account_payload,
            dws=dws_payload,
            dws_owners=owner_issues,
            feishu_mirror=feishu_issues,
        )
        remediation = _remediation(
            platform,
            reasons,
            channel=channel,
            channel_detail=channel_detail,
            expires_in_seconds=(
                account_payload["expires_in_seconds"] if account_payload else None
            ),
            dws_detail=(dws_payload or {}).get("detail"),
            dws_config_dir=getattr(settings, "dingtalk_dws_config_dir", None),
            dws_command=getattr(settings, "dingtalk_dws_command", None),
            dws_owners=owner_issues,
            dws_max_connections=dws_max_connections,
            feishu_quota=(feishu_issues or {}).get("quota"),
        )
        # An owner-side warning can coexist with a different primary reason
        # (e.g. the signed-in user's own dws login is dead too). Keep the
        # primary remediation but still surface the account counts so the
        # operator can see that other accounts are waiting on the same cap.
        _preempting_reasons = {
            "user_token_expired",
            "token_expiring_soon",
            "dws_not_logged_in",
            "dws_error",
            "dws_unknown",
        }
        if owner_issues is not None and _preempting_reasons.intersection(reasons):
            extra = _owner_issue_parts(owner_issues)
            if extra:
                remediation = {
                    **remediation,
                    "message": remediation["message"].rstrip() + " 另：" + "；".join(extra) + "。",
                }
        platforms[platform] = {
            "channel": channel,
            "channel_detail": channel_detail,
            "account": account_payload,
            "dws": dws_payload,
            "level": level,
            "reasons": reasons,
            "remediation": remediation,
        }

    levels = {entry["level"] for entry in platforms.values()}
    if "error" in levels:
        overall = "error"
    elif "warning" in levels:
        overall = "degraded"
    else:
        overall = "ok"

    return {
        "checked_at": now.isoformat().replace("+00:00", "Z"),
        "overall": overall,
        "platforms": platforms,
    }


def unknown_health(now: datetime | None = None, reason: str = "probe_failed") -> dict[str, Any]:
    """Fallback payload: the health strip must never white-screen the UI.

    Returned when assembling the real payload raised. Every platform key is
    still present so the client's rendering code has no special case, and the
    HTTP status stays 200.
    """
    now = now or datetime.now(UTC)
    platforms = {
        platform: {
            "channel": "unknown",
            "channel_detail": "健康检查失败，状态未知",
            "account": None,
            "dws": None,
            "level": "ok",
            "reasons": [reason],
            "remediation": {
                "message": "健康检查未能完成，请刷新重试或检查后端日志。",
                "command": None,
                "url": None,
            },
        }
        for platform in PLATFORMS
    }
    return {
        "checked_at": now.isoformat().replace("+00:00", "Z"),
        "overall": "unknown",
        "platforms": platforms,
    }


async def collect_dws_state(
    adapters: Any, settings: Any, *, expected_user_id: str | None = None
) -> dict[str, Any] | None:
    """Ask the DingTalk adapter for its cached login verdict.

    ``expected_user_id`` is the current user's DingTalk userId. It is what lets
    the adapter resolve a full profile and run the identity gate; without it
    the adapter reports ``unknown`` rather than probing ``currentProfile``
    (somebody else's state) — and that ``unknown`` is never cached.

    Returns ``None`` when dws is disabled or the adapter cannot report — the
    caller then emits ``dws: null``. Any exception is converted into an
    ``error`` state instead of bubbling up: a broken CLI must degrade the
    strip, not break it.
    """
    if not bool(getattr(settings, "dingtalk_dws_enabled", False)):
        return None
    try:
        adapter = adapters.get("dingtalk")
    except KeyError:
        return None
    probe = getattr(adapter, "dws_auth_state", None)
    if probe is None:
        return {
            "state": "unknown",
            "detail": "当前钉钉适配器不支持登录态检查。",
            "checked_at": None,
            "cached": False,
            "age_seconds": None,
        }
    try:
        return await probe(expected_user_id)
    except PlatformError as exc:
        return {
            "state": "error",
            "detail": exc.message,
            "checked_at": None,
            "cached": False,
            "age_seconds": None,
        }
    except Exception as exc:  # noqa: BLE001 - degrade, never fail the endpoint
        return {
            "state": "unknown",
            "detail": f"登录态检查异常：{exc}"[:200],
            "checked_at": None,
            "cached": False,
            "age_seconds": None,
        }


__all__ = [
    "PLATFORM_NAMES",
    "PLATFORMS",
    "build_health",
    "collect_dws_state",
    "unknown_health",
]
