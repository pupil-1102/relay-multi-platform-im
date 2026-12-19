"""conversation account isolation columns

Revision ID: a7b8c9d0e1f2
Revises: f5a7c9d1e3b2
Create Date: 2026-12-19 14:10:00

After switching Feishu apps, ``messages`` still holds every conversation the
operator ever had under the old app. Those chats cannot be fetched or sent
with the current app's credentials, so the sidebar must not offer them:
visible rows keep showing only chats the *current* app can still see.

The isolation state lives on ``conversation_reads`` (one row per owner/chat)
as a separate flag from ``hidden``:

* ``hidden`` is the operator's explicit "don't show this", reversible via the
  hide/unhide buttons and cleared automatically when new inbound mail arrives.
* ``account_isolated`` is derived automatically by the mirror from the current
  app's visible chat list. It hides the conversation from the list, the unread
  badge and search (an old-app chat cannot be replied to, so surfacing it as
  unread or search hit is noise), while keeping every message row, file and
  task. ``account_isolation_reason`` records why (e.g. the app id) so the
  state is explainable.

Existing rows default to not isolated: an upgrade alone must not hide
anything until the mirror has actually observed the current app's chat list.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import backend.app.db

revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, None] = "f5a7c9d1e3b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_reads") as batch_op:
        batch_op.add_column(
            sa.Column(
                "account_isolated",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(
            sa.Column(
                "account_isolated_at", backend.app.db.UTCDateTime(), nullable=True
            )
        )
        batch_op.add_column(
            sa.Column("account_isolation_reason", sa.String(200), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("conversation_reads") as batch_op:
        batch_op.drop_column("account_isolation_reason")
        batch_op.drop_column("account_isolated_at")
        batch_op.drop_column("account_isolated")
