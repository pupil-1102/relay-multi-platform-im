from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import PlatformAccount, User
from ..platform.base import PlatformError
from ..platform.dws_cli import communicate_or_kill, dws_env
from .accounts import context_for_user
from .payloads import contact_payload

#: Directory-synced identities that are no longer part of the current app's
#: directory (or were left over from a previous Feishu app) are archived
#: instead of deleted: their historical messages stay readable, but the
#: identity disappears from contacts / people pickers. This is the account
#: isolation rule: every directory sync reconciles against the directory the
#: *current* credentials can actually see.
ARCHIVED_STATUS = "archived"


async def list_contacts(
    session: AsyncSession,
    *,
    q: str | None = None,
    platform: str | None = None,
) -> list[dict[str, Any]]:
    stmt = select(User).where(User.is_placeholder.is_(False))
    if q:
        like = f"%{q}%"
        stmt = stmt.where((User.display_name.ilike(like)) | (User.email.ilike(like)))
    users = (await session.scalars(stmt.order_by(User.display_name.asc()))).all()
    result: list[dict[str, Any]] = []
    for user in users:
        accounts = [account for account in user.accounts if account.status != ARCHIVED_STATUS]
        if user.accounts and not accounts:
            # A person whose only identities are archived (e.g. old Feishu
            # app leftovers) must not linger in the contact picker.
            continue
        if platform and not any(account.platform == platform for account in accounts):
            continue
        result.append(contact_payload(user, accounts))
    return result


async def list_platform_accounts(session: AsyncSession, user_id: str) -> list[PlatformAccount]:
    return list(
        (
            await session.scalars(
                select(PlatformAccount).where(PlatformAccount.user_id == user_id)
            )
        ).all()
    )


async def find_by_platform_handle(session: AsyncSession, platform: str, handle: str) -> User | None:
    account = await session.scalar(
        select(PlatformAccount).where(
            PlatformAccount.platform == platform,
            PlatformAccount.platform_user_id == handle,
        )
    )
    if account is None:
        return None
    return await session.get(User, account.user_id)


async def _backfill_attribution(
    session: AsyncSession, owner_id: str, platform: str
) -> None:
    """Attribute the operator's historical inbound mail after a directory sync.

    Directory sync is the main way PlatformAccount rows appear for colleagues;
    messages ingested before the sync kept ``sender_user_id = NULL``. Best
    effort: a repair failure must not fail the sync the operator asked for,
    and must not expire ORM objects the caller still reads (reviewer T1).
    Delegates to the shared savepoint-based helper in ``services.people``.
    """
    from .people import backfill_all_sender_attribution_best_effort

    await backfill_all_sender_attribution_best_effort(
        session, context=f"{platform} contacts sync"
    )


async def sync_feishu_contacts(
    session: AsyncSession, *, settings, adapters, owner_id: str
) -> dict[str, int]:
    adapter = adapters.get("feishu")
    if not hasattr(adapter, "list_directory_users"):
        raise PlatformError("飞书适配器不支持通讯录同步", code="feishu_directory_unsupported")
    context = await context_for_user(session, owner_id, "feishu", settings)
    directory = await adapter.list_directory_users(context)
    synced = 0
    skipped = 0
    seen: set[str] = set()
    for item in directory:
        open_id = str(item.get("open_id") or "").strip()
        if not open_id:
            skipped += 1
            continue
        seen.add(open_id)
        name = str(item.get("name") or item.get("en_name") or "飞书联系人").strip()
        union_id = item.get("union_id") or None
        email = (item.get("email") or "").strip() or None
        # The manifest below refreshed `open_id`-based rows only; a stale row
        # from an older Feishu app carries an old open_id and must be retired
        # (see the archive pass after the loop).
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "feishu",
                PlatformAccount.platform_user_id == open_id,
            )
        )
        if account is None:
            user = None
            if email:
                user = await session.scalar(select(User).where(User.email == email))
            if user is None:
                user = User(email=email, display_name=name, is_placeholder=False)
                session.add(user)
                await session.flush()
            session.add(
                PlatformAccount(
                    user_id=user.id,
                    platform="feishu",
                    platform_user_id=open_id,
                    union_id=union_id,
                    display_name=name,
                    email=email,
                    status="connected",
                )
            )
        else:
            if name:
                account.display_name = name
            if union_id:
                account.union_id = union_id
            if email:
                account.email = email
            # A re-synced directory entry is live again (covers old-app rows
            # whose open_id somehow reappears in the new app).
            account.status = "connected"
        synced += 1
    # Reconcile: every directory-synced Feishu identity the current app can no
    # longer see is archived (and hidden from pickers / people). This is how
    # old-app leftovers (e.g. an expired account whose open_id belongs to the
    # previous Feishu app) disappear without losing historical messages.
    archived = 0
    rows = (
        await session.scalars(
            select(PlatformAccount).where(PlatformAccount.platform == "feishu")
        )
    ).all()
    for account in rows:
        if account.platform_user_id in seen:
            continue
        # Never archive the operator's own account by accident: the directory
        # call lists the operator too when their scope allows it; if it does
        # not, keeping the operator visible beats hiding the mailbox owner.
        if account.user_id == owner_id and account.access_token_enc:
            continue
        if account.status != ARCHIVED_STATUS:
            account.status = ARCHIVED_STATUS
            archived += 1
    await session.commit()
    await _backfill_attribution(session, owner_id, "feishu")
    return {
        "synced": synced,
        "skipped": skipped,
        "total": len(directory),
        "archived": archived,
    }


async def _run_dws_json(settings, args: list[str], *, profile: str) -> dict[str, Any]:
    """Run a read-only dws query under one specific profile.

    The caller must pass the requesting user's own profile: these calls read
    *that user's* conversation list / directory, and dws without ``--profile``
    answers as ``currentProfile``.
    """
    command = settings.dingtalk_dws_command
    env = dws_env(settings)
    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            "--profile",
            profile,
            "--format",
            "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await communicate_or_kill(proc, timeout=45)
    except FileNotFoundError as exc:
        raise PlatformError(
            f"找不到 dws 命令：{command}", code="dingtalk_dws_missing"
        ) from exc
    except asyncio.TimeoutError as exc:
        raise PlatformError("DWS 通讯录查询超时", code="dingtalk_dws_timeout") from exc
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", "ignore").strip() or stdout.decode("utf-8", "ignore").strip()
        raise PlatformError(f"DWS 通讯录查询失败: {detail[:400]}", code="dingtalk_dws_contacts")
    try:
        return json.loads(stdout.decode("utf-8", "ignore").strip() or "{}")
    except ValueError as exc:
        raise PlatformError("DWS 通讯录返回非 JSON", code="dingtalk_dws_bad_json") from exc


async def resolve_dingtalk_conversation(settings, name: str, *, profile: str) -> str:
    """Resolve the personal DWS conversation id for a DingTalk contact name.

    ``--types group,p2p`` is required: without it ``+conversation-list``
    returns GROUP chats only, so starting a 1:1 chat could never find its cid
    and the caller failed with "未能解析钉钉单聊会话 ID". dws still only knows
    conversations that already exist on the operator's account — a person never
    messaged has no cid to resolve.
    """
    wanted = name.strip()
    if not wanted:
        return ""
    payload = await _run_dws_json(
        settings,
        ["chat", "+conversation-list", "--page-all", "--types", "group,p2p"],
        profile=profile,
    )
    for item in payload.get("conversations") or []:
        if str(item.get("conversationName") or "").strip() == wanted:
            return str(item.get("openConversationId") or "")
    return ""


async def sync_wecom_contacts(
    session: AsyncSession, *, settings, owner_id: str, adapters
) -> dict[str, int]:
    try:
        context = await context_for_user(session, owner_id, "wecom", settings)
        directory = await adapters.get("wecom").list_directory_users(context)
    except PlatformError:
        raise
    synced = 0
    skipped = 0
    for item in directory:
        user_id = str(item.get("open_id") or "").strip()
        if not user_id:
            skipped += 1
            continue
        name = str(item.get("name") or "企微联系人").strip()
        email = (item.get("email") or "").strip() or None
        union_id = item.get("union_id") or None
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "wecom",
                PlatformAccount.platform_user_id == user_id,
            )
        )
        if account is None:
            user = None
            if email:
                user = await session.scalar(select(User).where(User.email == email))
            if user is None:
                user = User(email=email, display_name=name, is_placeholder=False)
                session.add(user)
                await session.flush()
            session.add(
                PlatformAccount(
                    user_id=user.id,
                    platform="wecom",
                    platform_user_id=user_id,
                    union_id=union_id,
                    display_name=name,
                    email=email,
                    status="connected",
                )
            )
        else:
            account.display_name = name
            if email:
                account.email = email
            if union_id:
                account.union_id = union_id
            user = await session.get(User, account.user_id)
            if user and not user.display_name:
                user.display_name = name
        synced += 1
    await session.commit()
    await _backfill_attribution(session, owner_id, "wecom")
    return {"synced": synced, "skipped": skipped, "total": len(directory), "mode": "api"}


async def sync_dingtalk_contacts(
    session: AsyncSession, *, settings, owner_id: str, adapters=None
) -> dict[str, int]:
    """Sync DingTalk directory, preferring the full app API when authorized."""
    directory: list[dict[str, Any]] = []
    if adapters is not None:
        try:
            context = await context_for_user(session, owner_id, "dingtalk", settings)
            directory = await adapters.get("dingtalk").list_directory_users(context)
        except PlatformError:
            directory = []
    if directory:
        synced = 0
        skipped = 0
        # ``synced`` used to count every row processed, inserts AND updates, so
        # clicking sync twice on unchanged data kept reporting "已同步 N 位联系人"
        # while the contact list never changed. Split the two so the UI can tell
        # the operator what actually happened. ``synced`` is kept for API
        # compatibility and still means "rows processed".
        created = 0
        updated = 0
        for item in directory:
            user_id = str(item.get("open_id") or item.get("user_id") or "").strip()
            if not user_id:
                skipped += 1
                continue
            name = str(item.get("name") or "钉钉联系人").strip()
            email = (item.get("email") or "").strip() or None
            union_id = item.get("union_id") or None
            account = await session.scalar(
                select(PlatformAccount).where(
                    PlatformAccount.platform == "dingtalk",
                    PlatformAccount.platform_user_id == user_id,
                )
            )
            if account is None:
                user = None
                if email:
                    user = await session.scalar(select(User).where(User.email == email))
                if user is None:
                    user = User(email=email, display_name=name, is_placeholder=False)
                    session.add(user)
                    await session.flush()
                session.add(
                    PlatformAccount(
                        user_id=user.id,
                        platform="dingtalk",
                        platform_user_id=user_id,
                        union_id=union_id,
                        display_name=name,
                        email=email,
                        status="connected",
                    )
                )
                created += 1
            else:
                account.display_name = name
                if email:
                    account.email = email
                if union_id:
                    account.union_id = union_id
                user = await session.get(User, account.user_id)
                if user and not user.display_name:
                    user.display_name = name
                updated += 1
            synced += 1
        await session.commit()
        await _backfill_attribution(session, owner_id, "dingtalk")
        return {
            "synced": synced,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "total": len(directory),
            "mode": "api",
        }

    # The dws fallback reads the directory as the *requesting* user, so it must
    # carry that user's own profile. Resolve it from the bound account.
    from ..platform.dingtalk import resolve_dws_profile

    account = await session.scalar(
        select(PlatformAccount).where(
            PlatformAccount.user_id == owner_id,
            PlatformAccount.platform == "dingtalk",
        )
    )
    if account is None:
        raise PlatformError("当前用户没有绑定钉钉账号", code="account_missing")
    profile = await resolve_dws_profile(settings, str(account.platform_user_id or ""))
    payload = await _run_dws_json(
        settings,
        ["contact", "dept", "list-members", "--ids", "1"],
        profile=profile,
    )
    users = payload.get("deptUserList") or []
    synced = 0
    skipped = 0
    for item in users:
        info = item.get("userInfo") or item
        user_id = str(info.get("userid") or info.get("userId") or "").strip()
        if not user_id:
            skipped += 1
            continue
        name = str(info.get("name") or "钉钉联系人").strip()
        account = await session.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == "dingtalk",
                PlatformAccount.platform_user_id == user_id,
            )
        )
        if account is None:
            user = User(display_name=name, is_placeholder=False)
            session.add(user)
            await session.flush()
            session.add(
                PlatformAccount(
                    user_id=user.id,
                    platform="dingtalk",
                    platform_user_id=user_id,
                    display_name=name,
                    status="connected",
                )
            )
        else:
            account.display_name = name
            user = await session.get(User, account.user_id)
            if user and not user.display_name:
                user.display_name = name
        synced += 1
    await session.commit()
    await _backfill_attribution(session, owner_id, "dingtalk")
    return {"synced": synced, "skipped": skipped, "total": len(users), "mode": "dws"}
