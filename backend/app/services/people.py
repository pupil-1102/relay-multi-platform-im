"""Cross-platform unified person view (read-only aggregation + attribution repair).

A "person" is a row in ``users``; its cross-platform identities are the rows in
``platform_accounts`` that point at it.  All *read* queries only read, and no
new table/column is introduced, so the feature stays inside the
zero-migration constraint.  The only writer here is the idempotent
``backfill_sender_attribution`` helper, which repairs historical inbound rows
whose ``sender_user_id`` was never set because the platform account was bound
*after* the message was ingested.

Two facts drive the shape of this module (both verified against the real
``data/feishu_trial.db``):

* **Not every message belongs to a person.** ``services/ingest.py`` only sets
  ``messages.sender_user_id`` when ``sender_platform_id`` matches an existing
  ``platform_accounts`` row.  A large share of the inbound messages therefore
  carry a human-readable ``sender_name`` but no ``sender_user_id``.  Reporting
  only the linked messages would silently pretend the view is complete, so the
  coverage block is part of the payload rather than a debugging extra.
  The read queries below therefore also count a NULL ``sender_user_id`` whose
  ``(platform, sender_platform_id)`` matches a ``platform_accounts`` row, so a
  lagging backfill can never make an already-attributable message look
  unattributed.
* **``owner_id`` is the inbox owner, not the sender.** Every query below is
  scoped by ``owner_id == current user`` as well, so a multi-owner deployment
  (``MULTI_USER_CHANNELS=true``) can never surface another operator's messages,
  tasks or files.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..models import Direction, FileRecord, Message, PlatformAccount, Task, TaskStatus, User
from .payloads import iso

logger = logging.getLogger(__name__)

PLATFORMS = ("feishu", "dingtalk", "wecom")

# Inbound messages from an application/bot identity: an empty sender handle or
# a Feishu app ``cli_...`` id.  These can never belong to a human person, so
# the human coverage figures exclude them while ``inbound_*``/``ratio`` keep
# their original "all inbound mail" meaning.
_BOT_SENDER = or_(
    Message.sender_platform_id.is_(None),
    Message.sender_platform_id == "",
    Message.sender_platform_id.startswith("cli_", autoescape=True),
)

# Explicit complement of ``_BOT_SENDER``: a NULL handle must not leak into the
# human counts via three-valued logic (``NOT (NULL)`` is NULL, not true).
_HUMAN_SENDER = and_(
    Message.sender_platform_id.is_not(None),
    Message.sender_platform_id != "",
    ~Message.sender_platform_id.startswith("cli_", autoescape=True),
)


def _account_match():
    """EXISTS: this message's sender handle has a bound platform account."""
    return exists().where(
        PlatformAccount.platform == Message.platform,
        PlatformAccount.platform_user_id == Message.sender_platform_id,
    ).correlate(Message)


def _sender_account_owner():
    """Correlated scalar subquery: the account owner for this message's sender."""
    return (
        select(PlatformAccount.user_id)
        .where(
            PlatformAccount.platform == Message.platform,
            PlatformAccount.platform_user_id == Message.sender_platform_id,
        )
        .limit(1)
        .correlate(Message)
        .scalar_subquery()
    )


def _effective_sender():
    """The person a message belongs to, including the not-yet-backfilled rows.

    Inbound rows fall back to the owner of the matching platform account when
    ``sender_user_id`` is still NULL.  Outbound rows are never re-attributed
    here: their ``sender_user_id`` column keeps its historical value.
    """
    fallback_owner = _sender_account_owner()
    return case(
        (
            Message.direction == Direction.INBOUND,
            func.coalesce(Message.sender_user_id, fallback_owner),
        ),
        else_=Message.sender_user_id,
    )


def _sender_matches(person_id: str):
    """Inbound message is attributable to ``person_id`` (stored or fallback)."""
    return or_(
        Message.sender_user_id == person_id,
        and_(
            Message.sender_user_id.is_(None),
            Message.direction == Direction.INBOUND,
            exists().where(
                PlatformAccount.platform == Message.platform,
                PlatformAccount.platform_user_id == Message.sender_platform_id,
                PlatformAccount.user_id == person_id,
            ).correlate(Message),
        ),
    )


def _sender_matches_any(person_ids: list[str]):
    """Same as :func:`_sender_matches`, for a set of person ids."""
    return or_(
        Message.sender_user_id.in_(person_ids),
        and_(
            Message.sender_user_id.is_(None),
            Message.direction == Direction.INBOUND,
            exists().where(
                PlatformAccount.platform == Message.platform,
                PlatformAccount.platform_user_id == Message.sender_platform_id,
                PlatformAccount.user_id.in_(person_ids),
            ).correlate(Message),
        ),
    )


def _last_contact_conditions(owner_id: str, person_id_column: Any = User.id, *, correlate_user: bool = False):
    """Where-clause shared by the last-contact subquery and per-person query.

    ``correlate_user`` must be True when ``person_id_column`` is ``User.id``:
    the EXISTS must then exclude *both* ``messages`` and ``users`` from its
    FROM list. Correlating only ``messages`` left ``users`` in the EXISTS FROM
    (``FROM platform_accounts, users ... platform_accounts.user_id = users.id``),
    which matched any account row and made every person's ``last_contact_at``
    the global maximum (reviewer R1). When the column is a literal string
    (``_last_contact_for``) there is no outer ``users`` to correlate.
    """
    account_exists = exists().where(
        PlatformAccount.platform == Message.platform,
        PlatformAccount.platform_user_id == Message.sender_platform_id,
        PlatformAccount.user_id == person_id_column,
    )
    account_exists = (
        account_exists.correlate(Message, User)
        if correlate_user
        else account_exists.correlate(Message)
    )
    return (
        Message.owner_id == owner_id,
        Message.direction == Direction.INBOUND,
        or_(
            Message.sender_user_id == person_id_column,
            and_(
                Message.sender_user_id.is_(None),
                account_exists,
            ),
        ),
    )


async def _account_owner_map(
    session: AsyncSession, platform: str | None = None
) -> dict[tuple[str, str], str]:
    """``(platform, platform_user_id) -> user_id`` for all bound identities."""
    stmt = select(
        PlatformAccount.platform,
        PlatformAccount.platform_user_id,
        PlatformAccount.user_id,
    )
    if platform:
        stmt = stmt.where(PlatformAccount.platform == platform)
    rows = (await session.execute(stmt)).all()
    return {
        (str(plat), str(handle)): str(user_id)
        for plat, handle, user_id in rows
        if handle
    }


async def _apply_backfill(
    session: AsyncSession,
    mapping: dict[tuple[str, str], str],
    *,
    owner_id: str | None = None,
) -> int:
    """Attribute unlinked inbound rows using ``mapping``.

    Two read queries plus one bulk UPDATE per (target user, chunk of ids): no
    per-message round trip and no UPDATE-with-subquery-on-the-same-table form
    (which MySQL rejects with error 1093).  The UPDATE itself re-checks
    ``sender_user_id IS NULL`` so a concurrent writer's attribution is never
    overwritten, and it only touches ``direction == inbound`` rows.
    """
    if not mapping:
        return 0
    stmt = select(Message.id, Message.platform, Message.sender_platform_id).where(
        Message.direction == Direction.INBOUND,
        Message.sender_user_id.is_(None),
        Message.sender_platform_id.is_not(None),
        Message.sender_platform_id != "",
    )
    if owner_id is not None:
        stmt = stmt.where(Message.owner_id == owner_id)
    candidates = (await session.execute(stmt)).all()
    per_user: dict[str, list[str]] = {}
    for message_id, platform, handle in candidates:
        target = mapping.get((str(platform), str(handle)))
        if target:
            per_user.setdefault(target, []).append(message_id)
    updated = 0
    for target, ids in per_user.items():
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            result = await session.execute(
                update(Message)
                .where(Message.id.in_(chunk), Message.sender_user_id.is_(None))
                .values(sender_user_id=target)
            )
            updated += int(result.rowcount or 0)
    return updated


async def backfill_sender_attribution(
    session: AsyncSession, owner_id: str, platform: str | None = None
) -> int:
    """Idempotently fill ``Message.sender_user_id`` for one operator's inbound rows.

    Only inbound messages whose ``sender_user_id`` is NULL and whose
    ``sender_platform_id`` matches ``PlatformAccount.platform_user_id`` are
    updated; outbound rows and messages already pointing at a user are left
    untouched.  The caller owns the transaction (commit after calling).
    Returns the number of rows actually updated.
    """
    mapping = await _account_owner_map(session, platform)
    return await _apply_backfill(session, mapping, owner_id=owner_id)


async def backfill_all_sender_attribution(session: AsyncSession) -> int:
    """Same repair across every owner (startup self-heal, no platform filter)."""
    mapping = await _account_owner_map(session)
    return await _apply_backfill(session, mapping)


async def backfill_all_sender_attribution_best_effort(
    session: AsyncSession, *, context: str = "bind"
) -> int:
    """Best-effort wrapper for callers that must never fail on the repair.

    Runs the repair inside a SAVEPOINT. The caller has already committed its
    binding on ``session``; a plain ``session.rollback()`` after a repair
    failure would expire every ORM object loaded on that session, so the next
    attribute read (``user.id`` / ``contact.display_name`` in async code)
    raises ``MissingGreenlet`` and turns a successful binding into a 500
    (reviewer T1). ``begin_nested()`` rolls back only the SAVEPOINT on failure,
    leaving outer objects readable.

    After either outcome the (possibly empty) outer transaction is committed,
    so the session is left clean for the caller's remaining ORM reads. A
    commit failure rolls back as the last resort; that path only happens when
    the database itself is failing.
    """
    try:
        async with session.begin_nested():
            updated = await backfill_all_sender_attribution(session)
    except Exception:  # noqa: BLE001 - repair is best-effort
        logger.warning("Sender attribution backfill (%s) failed", context, exc_info=True)
        updated = 0
    try:
        await session.commit()
    except Exception:  # noqa: BLE001 - never fail a committed binding
        logger.warning(
            "Sender attribution backfill (%s) commit failed", context, exc_info=True
        )
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            logger.debug("Rollback after backfill commit failure also failed", exc_info=True)
        return 0
    return updated


def identity_payload(account: PlatformAccount) -> dict[str, Any]:
    """Only these four columns ever leave the server for an identity row.

    The projection is spelled out (rather than dumped from ``__dict__``) so the
    token columns ``access_token_enc`` / ``refresh_token_enc`` can never leak,
    including if a future column is added to the table.
    """
    return {
        "platform": account.platform,
        "platform_user_id": account.platform_user_id,
        "display_name": account.display_name,
        "status": account.status,
    }


async def _coverage(session: AsyncSession, owner_id: str) -> dict[str, Any]:
    """How much of this operator's inbound mail can be attributed to a person.

    ``inbound_total`` / ``inbound_linked`` / ``unlinked_count`` / ``ratio``
    preserve their original meaning ("all inbound mail").  A row counts as
    linked when it has a ``sender_user_id`` *or* its sender handle already
    matches a bound platform account (a backfill that has not run yet).  The
    additional human/bot split answers the product question ("of the messages
    that could belong to a person, how many do?") without redefining the
    original four keys.
    """
    inbound = (
        Message.owner_id == owner_id,
        Message.direction == Direction.INBOUND,
    )
    linked_expr = or_(
        Message.sender_user_id.is_not(None),
        and_(Message.sender_user_id.is_(None), _account_match()),
    )
    human_linked_expr = and_(_HUMAN_SENDER, linked_expr)
    row = (
        await session.execute(
            select(
                func.count().label("total"),
                func.sum(case((_BOT_SENDER, 1), else_=0)).label("bot"),
                func.sum(case((linked_expr, 1), else_=0)).label("linked"),
                func.sum(case((human_linked_expr, 1), else_=0)).label("human_linked"),
            ).where(*inbound)
        )
    ).one()
    inbound_total = int(row.total or 0)
    bot_total = int(row.bot or 0)
    inbound_linked = int(row.linked or 0)
    human_total = inbound_total - bot_total
    human_linked = int(row.human_linked or 0)
    return {
        "inbound_total": inbound_total,
        "inbound_linked": inbound_linked,
        "unlinked_count": inbound_total - inbound_linked,
        # Guarded division: an empty database must return 0.0, not blow up.
        "ratio": round(inbound_linked / inbound_total, 4) if inbound_total else 0.0,
        # Additive keys (2026-12-15 UX walkthrough): bot/app identities can
        # never be attributed to a person and must not drag the human ratio down.
        "bot_total": bot_total,
        "human_total": human_total,
        "human_linked": human_linked,
        "human_ratio": round(human_linked / human_total, 4) if human_total else 0.0,
    }


async def _stats_for(
    session: AsyncSession, owner_id: str, person_ids: list[str]
) -> dict[str, dict[str, int]]:
    """Per-person counters.

    Grouped queries instead of four queries per person: the list endpoint can
    return up to 200 people and an N+1 here would be 800 round trips.

    ``received_inbound`` counts messages in *the person's own inbox*.  It is
    only ever computed for the signed-in operator's own row: answering it for
    somebody else would mean reading another owner's mailbox, which the
    contract's G1 scope rule forbids.  For every other person the value is 0,
    which is also the normal case in a single-operator deployment.
    """
    stats: dict[str, dict[str, int]] = {
        person_id: {
            "sent_inbound": 0,
            "received_inbound": 0,
            "open_tasks_assigned": 0,
            "files_sent": 0,
        }
        for person_id in person_ids
    }
    if not person_ids:
        return stats

    sent_rows = (
        await session.execute(
            select(_effective_sender(), func.count())
            .where(
                Message.owner_id == owner_id,
                Message.direction == Direction.INBOUND,
                _sender_matches_any(person_ids),
            )
            .group_by(_effective_sender())
        )
    ).all()
    for person_id, count in sent_rows:
        if person_id in stats:
            stats[person_id]["sent_inbound"] = int(count)

    if owner_id in stats:
        stats[owner_id]["received_inbound"] = int(
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(
                    Message.owner_id == owner_id,
                    Message.direction == Direction.INBOUND,
                )
            )
            or 0
        )

    task_rows = (
        await session.execute(
            select(Task.assignee_id, func.count())
            .where(
                Task.owner_id == owner_id,
                Task.status.in_([TaskStatus.OPEN, TaskStatus.IN_PROGRESS]),
                Task.assignee_id.in_(person_ids),
            )
            .group_by(Task.assignee_id)
        )
    ).all()
    for person_id, count in task_rows:
        if person_id in stats:
            stats[person_id]["open_tasks_assigned"] = int(count)

    file_rows = (
        await session.execute(
            select(_effective_sender(), func.count())
            .select_from(FileRecord)
            .join(Message, FileRecord.message_id == Message.id)
            .where(
                FileRecord.owner_id == owner_id,
                _sender_matches_any(person_ids),
            )
            .group_by(_effective_sender())
        )
    ).all()
    for person_id, count in file_rows:
        if person_id in stats:
            stats[person_id]["files_sent"] = int(count)

    return stats


def _last_contact_subquery(owner_id: str):
    """Scalar subquery: most recent inbound message this person sent to us."""
    return (
        select(func.max(Message.created_at))
        .where(*_last_contact_conditions(owner_id, User.id, correlate_user=True))
        .correlate(User)
        .scalar_subquery()
    )


async def _last_contact_for(
    session: AsyncSession, owner_id: str, person_id: str
) -> datetime | None:
    return await session.scalar(
        select(func.max(Message.created_at)).where(
            *_last_contact_conditions(owner_id, person_id)
        )
    )


def _person_payload(
    user: User,
    stats: dict[str, int],
    last_contact_at: datetime | None,
) -> dict[str, Any]:
    # Archived identities (old Feishu app leftovers) stay in the DB for
    # historical message attribution but must not show up as live identities.
    identities = [
        identity_payload(account)
        for account in sorted(user.accounts, key=lambda item: item.platform)
        if account.status != "archived"
    ]
    return {
        "id": user.id,
        # An empty display_name is returned verbatim: the backend must not
        # invent a name for a person the platforms never named, and the
        # payload shape must stay exactly what the contract froze.
        "display_name": user.display_name,
        "email": user.email,
        "avatar_url": user.avatar_url,
        "identities": identities,
        "platform_count": len(identities),
        "stats": stats,
        "last_contact_at": iso(last_contact_at),
    }


async def list_people(
    session: AsyncSession,
    owner_id: str,
    *,
    q: str | None = None,
    platform: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    last_contact = _last_contact_subquery(owner_id)

    # Archived identities (old Feishu app leftovers) are invisible to pickers:
    # a person with no identities at all stays listed (registered operator),
    # a person whose identities are ALL archived disappears.
    live_identity = exists().where(
        PlatformAccount.user_id == User.id,
        PlatformAccount.status != "archived",
    )
    any_identity = exists().where(PlatformAccount.user_id == User.id)
    filters = [or_(~any_identity, live_identity)]
    if q:
        like = f"%{q}%"
        filters.append(
            (User.display_name.ilike(like))
            | (User.email.ilike(like))
            | exists().where(
                PlatformAccount.user_id == User.id,
                PlatformAccount.status != "archived",
                PlatformAccount.platform_user_id.ilike(like),
            )
        )
    if platform:
        filters.append(
            exists().where(
                PlatformAccount.user_id == User.id,
                PlatformAccount.platform == platform,
                PlatformAccount.status != "archived",
            )
        )

    total = int(
        await session.scalar(select(func.count()).select_from(User).where(*filters)) or 0
    )

    stmt = (
        select(User, last_contact.label("last_contact_at"))
        .where(*filters)
        .options(selectinload(User.accounts))
        # SQLite has no "NULLS LAST", so the sort key spells it out.  ``id`` is
        # the final tiebreaker that keeps offset pagination stable.
        .order_by(
            case((last_contact.is_(None), 1), else_=0),
            last_contact.desc(),
            User.display_name.asc(),
            User.id.asc(),
        )
        .offset(offset)
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()

    person_ids = [user.id for user, _ in rows]
    stats = await _stats_for(session, owner_id, person_ids)
    items = [_person_payload(user, stats[user.id], last_seen) for user, last_seen in rows]
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "coverage": await _coverage(session, owner_id),
    }


async def get_person(session: AsyncSession, person_id: str) -> User | None:
    return await session.scalar(
        select(User).where(User.id == person_id).options(selectinload(User.accounts))
    )


def _message_scope(owner_id: str, person_id: str):
    """Messages attributable to ``person_id`` inside *my* inbox.

    ``sender_user_id`` (or the account-matching fallback when that column is
    still NULL) covers "messages this person sent to me"; the ``owner_id`` arm
    only ever matches when the person *is* the viewer, where the natural answer
    is the whole inbox rather than what you addressed to yourself.
    """
    return Message.owner_id == owner_id, (
        _sender_matches(person_id) | (Message.owner_id == person_id)
    )


async def person_messages(
    session: AsyncSession,
    owner_id: str,
    person_id: str,
    *,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    conditions = _message_scope(owner_id, person_id)
    total = int(
        await session.scalar(
            select(func.count()).select_from(Message).where(*conditions)
        )
        or 0
    )
    rows = (
        await session.scalars(
            select(Message)
            .where(*conditions)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    items = [
        {
            "id": message.id,
            "platform": message.platform,
            "direction": message.direction,
            "text": message.text,
            "content_type": message.content_type,
            "chat_type": message.chat_type,
            "sender_name": message.sender_name,
            "created_at": iso(message.created_at),
            "file_count": len(message.files),
        }
        for message in rows
    ]
    return items, total


def _messages_from_person(owner_id: str, person_id: str):
    return select(Message.id).where(
        Message.owner_id == owner_id, _sender_matches(person_id)
    )


async def person_tasks(
    session: AsyncSession,
    owner_id: str,
    person_id: str,
    *,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    scope = (Task.assignee_id == person_id) | (
        Task.source_message_id.in_(_messages_from_person(owner_id, person_id))
    )
    conditions = (Task.owner_id == owner_id, scope)
    total = int(
        await session.scalar(select(func.count()).select_from(Task).where(*conditions)) or 0
    )
    rows = (
        await session.scalars(
            select(Task)
            .where(*conditions)
            .order_by(Task.created_at.desc(), Task.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    items = [
        {
            "id": task.id,
            "title": task.title,
            "status": task.status,
            "origin": task.origin,
            "priority": task.priority,
            "due_at": iso(task.due_at),
            "source_platform": task.source_platform,
            "source_message_id": task.source_message_id,
            "created_at": iso(task.created_at),
        }
        for task in rows
    ]
    return items, total


async def person_files(
    session: AsyncSession,
    owner_id: str,
    person_id: str,
    *,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    conditions = (
        FileRecord.owner_id == owner_id,
        FileRecord.message_id.in_(_messages_from_person(owner_id, person_id)),
    )
    total = int(
        await session.scalar(
            select(func.count()).select_from(FileRecord).where(*conditions)
        )
        or 0
    )
    rows = (
        await session.scalars(
            select(FileRecord)
            .where(*conditions)
            .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    items = [
        {
            "id": record.id,
            "filename": record.filename,
            "mime_type": record.mime_type,
            "size_bytes": record.size_bytes,
            "platform": record.platform,
            "message_id": record.message_id,
            "created_at": iso(record.created_at),
        }
        for record in rows
    ]
    return items, total


async def build_person_detail(
    session: AsyncSession,
    owner_id: str,
    person: User,
    *,
    message_limit: int,
    message_offset: int,
    task_limit: int,
    task_offset: int,
    file_limit: int,
    file_offset: int,
) -> dict[str, Any]:
    stats = (await _stats_for(session, owner_id, [person.id]))[person.id]
    last_seen = await _last_contact_for(session, owner_id, person.id)
    message_items, message_total = await person_messages(
        session, owner_id, person.id, limit=message_limit, offset=message_offset
    )
    task_items, task_total = await person_tasks(
        session, owner_id, person.id, limit=task_limit, offset=task_offset
    )
    file_items, file_total = await person_files(
        session, owner_id, person.id, limit=file_limit, offset=file_offset
    )
    return {
        "person": _person_payload(person, stats, last_seen),
        "messages": {
            "items": message_items,
            "limit": message_limit,
            "offset": message_offset,
            "total": message_total,
        },
        "tasks": {"items": task_items, "total": task_total},
        "files": {"items": file_items, "total": file_total},
        "coverage": await _coverage(session, owner_id),
    }


__all__ = [
    "PLATFORMS",
    "backfill_all_sender_attribution",
    "backfill_all_sender_attribution_best_effort",
    "backfill_sender_attribution",
    "build_person_detail",
    "get_person",
    "identity_payload",
    "list_people",
    "person_files",
    "person_messages",
    "person_tasks",
]
