"""The extraction review queue (docs/28).

Revision ID: 0027_extraction_reviews
Revises: 0026_notifications

One new table and one new enum type. Nothing existing is altered, and no
existing workspace changes behaviour: `auto_write` stays the default, and a
workspace only grows rows here once an admin switches the mode to `review`.
The mode itself needs no column — it lives in `workspaces.settings`, the open
JSONB bag the voice outcome stages and the calling-window gate already use.

The table stores **both** values, extracted and original. Recomputing
"original" at read time would show whatever the field holds now, so an edit
made while a row sat in the queue would silently redefine what the reviewer is
agreeing to. Freezing it is also what lets accept detect a lead that moved
underneath a pending decision.

Three indexes, all leading with `workspace_id`:

- `..._pending_idx` is partial on `status = 'PENDING'`, because the queue
  screen and its badge only ever read pending rows, and decided rows
  accumulate forever. The ordering column is `created_at` ascending: a review
  queue is worked oldest-first, unlike a notification bell.
- `..._ws_lead_idx` and `..._ws_call_idx` serve the two parents that both ask
  "what is outstanding for this one record" — the lead panel and the call page.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0027_extraction_reviews"
down_revision = "0026_notifications"
branch_labels = None
depends_on = None

_STATUSES = ("PENDING", "ACCEPTED", "REJECTED")


def upgrade() -> None:
    review_status = postgresql.ENUM(*_STATUSES, name="extraction_review_status")
    review_status.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "voice_extraction_reviews",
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
        # CASCADE on both parents: a queued value with no call is unreviewable,
        # because the transcript is the only way to judge whether the agent
        # heard right, and a queued value with no lead has nowhere to be
        # written. Neither row is ever hard-deleted in practice (rule 13), so
        # this fires only when a workspace is torn down.
        sa.Column(
            "call_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("voice_call_executions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "lead_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("leads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # The customer's vocabulary, verbatim: which of the agent's questions
        # produced this answer.
        sa.Column("disposition_name", sa.String(length=120), nullable=False),
        # A `LeadField.key`, not a foreign key — keys are immutable and fields
        # are hidden rather than deleted, so a rename cannot orphan a row. It
        # is also what lets a read of this table be filtered to the fields the
        # reader may View.
        sa.Column("target_field_key", sa.String(length=64), nullable=False),
        # JSONB because a lead field value is any of the 13 field types'
        # representations, and this table must not re-specify them.
        sa.Column("extracted_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("original_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        # Shown to the reviewer, acted on by nobody: in review mode the
        # mapping's threshold decides nothing, because a human decides
        # everything.
        sa.Column("confidence", sa.Numeric(precision=3, scale=2), nullable=True),
        sa.Column(
            "status",
            postgresql.ENUM(*_STATUSES, name="extraction_review_status", create_type=False),
            nullable=False,
            server_default=sa.text("'PENDING'"),
        ),
        # What was actually written, which may differ from `extracted_value`
        # because the reviewer corrected it before accepting.
        sa.Column("accepted_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        # SET NULL: a member who leaves must not take the decision record with
        # them.
        sa.Column(
            "decided_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("memberships.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
        "voice_extraction_reviews_pending_idx",
        "voice_extraction_reviews",
        ["workspace_id", "created_at"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "voice_extraction_reviews_ws_lead_idx",
        "voice_extraction_reviews",
        ["workspace_id", "lead_id"],
    )
    op.create_index(
        "voice_extraction_reviews_ws_call_idx",
        "voice_extraction_reviews",
        ["workspace_id", "call_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "voice_extraction_reviews_ws_call_idx", table_name="voice_extraction_reviews"
    )
    op.drop_index(
        "voice_extraction_reviews_ws_lead_idx", table_name="voice_extraction_reviews"
    )
    op.drop_index("voice_extraction_reviews_pending_idx", table_name="voice_extraction_reviews")
    op.drop_table("voice_extraction_reviews")
    postgresql.ENUM(name="extraction_review_status").drop(op.get_bind(), checkfirst=True)
