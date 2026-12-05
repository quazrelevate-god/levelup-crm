"""In-app notifications, one row per recipient (M11).

Revision ID: 0026_notifications
Revises: 0025_scheduled_calls_and_waits

One new table and one new enum type. Nothing existing is altered.

The fan-out is per recipient rather than per event because the product renders
an unread count per person, and per-person read state cannot live on a shared
row. `read_at` is therefore on the row that belongs to the reader.

No `message` column: the sentence is assembled at read time from fields that
have already passed through the projection service. A stored string would
carry the *writer's* field permissions to every later reader, which is the
leak rule 3 exists to prevent.

Two indexes, both leading with `workspace_id` so they serve scoped reads:

- `..._created_idx` is the bell's list — this member's rows, newest first.
- `..._unread_idx` is partial on `read_at IS NULL`, because the count badge is
  read on every poll and only ever counts unread rows. A partial index here is
  a fraction of the full one's size and stays hot.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0026_notifications"
down_revision = "0025_scheduled_calls_and_waits"
branch_labels = None
depends_on = None

_KINDS = ("NEW_LEAD", "AI_CALL_COMPLETED", "AI_CALL_FAILED", "EXTRACTION_MISMATCH")


def upgrade() -> None:
    notification_kind = postgresql.ENUM(*_KINDS, name="notification_kind")
    notification_kind.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "notifications",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # CASCADE: a removed member's bell goes with them. Nothing else points
        # at these rows, so there is nothing to orphan.
        sa.Column(
            "recipient_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("memberships.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "kind",
            postgresql.ENUM(*_KINDS, name="notification_kind", create_type=False),
            nullable=False,
        ),
        # SET NULL rather than CASCADE: a notification that outlives its
        # subject is still readable, it just stops being a link.
        sa.Column(
            "lead_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("leads.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "call_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("voice_call_executions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        # Facts the sentence needs that are not lead field values — the labels
        # an extraction disagreed on, a provider's failure reason. Never a
        # lead field value: those are projected from the lead at read time.
        sa.Column(
            "context",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_index(
        "notifications_ws_recipient_created_idx",
        "notifications",
        ["workspace_id", "recipient_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "notifications_ws_recipient_unread_idx",
        "notifications",
        ["workspace_id", "recipient_id"],
        postgresql_where=sa.text("read_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("notifications_ws_recipient_unread_idx", table_name="notifications")
    op.drop_index("notifications_ws_recipient_created_idx", table_name="notifications")
    op.drop_table("notifications")
    postgresql.ENUM(name="notification_kind").drop(op.get_bind(), checkfirst=True)
