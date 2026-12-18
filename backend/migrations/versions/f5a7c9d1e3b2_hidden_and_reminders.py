"""conversation hidden flag + task reminder fields

Revision ID: f5a7c9d1e3b2
Revises: e3f4a5b6c7d8
Create Date: 2026-12-08 18:10:00

Two features, one revision:

1. Hide/delete conversations.
   ``conversation_reads`` already carries one row per (owner, platform, chat)
   thanks to ``uq_conversation_read``, so the "hidden" flag lives there instead
   of in a new table. Hiding only sets the flag: messages stay in place and
   stay searchable. (Deleting a conversation physically removes its messages
   but keeps ``files`` / ``unified_tasks``; that is an application-level
   operation and needs no schema change, because ``files.message_id`` is
   already ``ON DELETE SET NULL``.)

2. Task due reminders.
   ``remind_before_minutes`` is the lead the user picked (30 by default).
   ``remind_at`` is the denormalised ``due_at - remind_before_minutes`` so the
   poller can hit an index instead of computing per row; ``reminded_at``
   prevents a duplicate notification and ``remind_dismissed_at`` records the
   user acknowledging / snoozing the banner.
   Existing rows keep NULL in all four columns: those tasks were created
   without a reminder and must not start firing after the upgrade.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import backend.app.db

revision: str = "f5a7c9d1e3b2"
down_revision: Union[str, None] = "e3f4a5b6c7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_reads") as batch_op:
        # server_default so the ALTER rewrites existing rows to "not hidden"
        # atomically and raw INSERTs that omit the column still get false.
        batch_op.add_column(
            sa.Column("hidden", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("hidden_at", backend.app.db.UTCDateTime(), nullable=True))

    with op.batch_alter_table("unified_tasks") as batch_op:
        batch_op.add_column(sa.Column("remind_before_minutes", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("remind_at", backend.app.db.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("reminded_at", backend.app.db.UTCDateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("remind_dismissed_at", backend.app.db.UTCDateTime(), nullable=True)
        )
        batch_op.create_index("ix_task_owner_remind_at", ["owner_id", "remind_at"], unique=False)

    # Keep the denormalised column honest for rows that already carry a lead
    # time. Today this is a no-op on production data (no pre-existing column),
    # but it makes the invariant hold for any database restored from a partial
    # state. SQLite's datetime() understands the naive-UTC strings UTCDateTime
    # writes, and :memory:/file DBs both ship with it compiled in.
    op.execute(
        """
        UPDATE unified_tasks
        SET remind_at = datetime(due_at, '-' || remind_before_minutes || ' minutes')
        WHERE due_at IS NOT NULL
          AND remind_before_minutes IS NOT NULL
          AND remind_at IS NULL
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("unified_tasks") as batch_op:
        batch_op.drop_index("ix_task_owner_remind_at")
        batch_op.drop_column("remind_dismissed_at")
        batch_op.drop_column("reminded_at")
        batch_op.drop_column("remind_at")
        batch_op.drop_column("remind_before_minutes")

    with op.batch_alter_table("conversation_reads") as batch_op:
        batch_op.drop_column("hidden_at")
        batch_op.drop_column("hidden")
