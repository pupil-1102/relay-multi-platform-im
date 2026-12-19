from __future__ import annotations

"""Account isolation for conversations left over from a previous platform app.

When the operator switches Feishu apps (new app id + new OAuth), every old
conversation stays in ``messages`` because we never delete history. The
current app, however, can only address chats it can see, and Feishu open_ids
are app-scoped, so old chats are unreachable: listing them in the sidebar
shows rows the operator cannot send to.

This module keeps the split honest **without deleting anything**:

* A chat is *live* when the current app's discovery returned it, or when its
  messages carry an identity that belongs to the current app (the operator's
  current open_id, a connected contact's open_id, the current bot app id).
  The identity evidence is what keeps a current-app chat from being hidden
  merely because it went quiet for more than the discovery search window.
* Anything else is isolated: a ``conversation_reads`` row gets
  ``account_isolated = True``. Messages, files and tasks stay untouched.
* If a chat becomes visible again, its row is revived automatically.

``conversation_reads.hidden`` (the operator's manual "don't show") is never
touched here: the two flags answer different questions and each must be
reversible on its own.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..models import ConversationRead, Message, PlatformAccount

ARCHIVED_ACCOUNT_STATUS = "archived"


async def _current_identity_ids(session: AsyncSession, app_id: str) -> set[str]:
    """Identities that only the *current* Feishu app can produce.

    Feishu open_ids are scoped to the app that issued them, so a chat whose
    messages carry a current-app open_id / bot app id is definitely reachable
    by the current app even if a short-window search does not list it today.
    Archived identities (previous app leftovers) must not count.
    """
    ids: set[str] = set()
    if app_id:
        ids.add(app_id)
    rows = (
        await session.scalars(
            select(PlatformAccount).where(PlatformAccount.platform == "feishu")
        )
    ).all()
    for row in rows:
        if row.status == ARCHIVED_ACCOUNT_STATUS:
            continue
        value = (row.platform_user_id or "").strip()
        if value:
            ids.add(value)
    return ids


async def reconcile_feishu_conversations(
    session: AsyncSession,
    *,
    owner_id: str,
    visible_chat_ids: set[str],
    app_id: str,
) -> dict[str, Any]:
    """Mark old-app chats isolated and revive chats the current app can see.

    ``visible_chat_ids`` is the current app's discovery result for this round.
    Idempotent: running it repeatedly only changes rows whose state differs.
    """
    rows = (
        await session.execute(
            select(
                Message.platform_chat_id,
                Message.sender_platform_id,
                Message.receiver_platform_id,
            ).where(
                Message.owner_id == owner_id,
                Message.platform == "feishu",
                Message.platform_chat_id.is_not(None),
            )
        )
    ).all()
    identities_by_chat: dict[str, set[str]] = {}
    for chat_id, sender_id, receiver_id in rows:
        key = str(chat_id or "")
        if not key:
            continue
        bucket = identities_by_chat.setdefault(key, set())
        if sender_id:
            bucket.add(str(sender_id))
        if receiver_id:
            bucket.add(str(receiver_id))
    if not identities_by_chat:
        return {"isolated": 0, "revived": 0, "total": 0, "visible": len(visible_chat_ids)}

    current_ids = await _current_identity_ids(session, app_id)

    reads = (
        await session.scalars(
            select(ConversationRead).where(
                ConversationRead.owner_id == owner_id,
                ConversationRead.platform == "feishu",
            )
        )
    ).all()
    by_chat = {row.platform_chat_id: row for row in reads}

    now = utcnow()
    reason = (
        f"旧飞书应用会话：当前应用（{app_id or '未配置'}）看不到该会话"
        if app_id
        else "旧飞书应用会话：当前应用看不到该会话"
    )
    newly_isolated = 0
    revived = 0
    for chat_id, identities in identities_by_chat.items():
        live = chat_id in visible_chat_ids or bool(identities & current_ids)
        row = by_chat.get(chat_id)
        if live:
            if row is not None and row.account_isolated:
                row.account_isolated = False
                row.account_isolated_at = None
                row.account_isolation_reason = None
                revived += 1
            continue
        if row is None:
            session.add(
                ConversationRead(
                    owner_id=owner_id,
                    platform="feishu",
                    platform_chat_id=chat_id,
                    # Mark history read at isolation time: reviving the chat
                    # later must not turn its whole old backlog into unread.
                    last_read_at=now,
                    hidden=False,
                    hidden_at=None,
                    account_isolated=True,
                    account_isolated_at=now,
                    account_isolation_reason=reason,
                )
            )
            newly_isolated += 1
        elif not row.account_isolated:
            row.account_isolated = True
            row.account_isolated_at = now
            row.account_isolation_reason = reason
            newly_isolated += 1
    await session.commit()
    return {
        "isolated": newly_isolated,
        "revived": revived,
        "total": len(identities_by_chat),
        "visible": len(visible_chat_ids),
    }
