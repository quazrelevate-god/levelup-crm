"""The `voice_extraction_reviews` queue — what an AI call heard, pending a human.

A workspace in `review` mode (`app/services/voice_review.py`) does not let a
finished call write to lead fields. Each extraction that *would* have been
written becomes a row here instead, and an operator accepts, edits or rejects
it. That is the brief's "never automatically overwrite original form data",
made optional rather than assumed: `auto_write` remains the default, because a
workspace that trusts its agent should not have to staff a queue.

Three things about this table are load-bearing.

**It stores both values.** `extracted_value` is what the agent heard;
`original_value` is what the lead held *at the moment the call finished*. The
comparison is the entire point of the screen, and recomputing "original" at
read time would show whatever the field holds now — so an edit made while the
row sat in the queue would silently redefine what the reviewer is agreeing to.
Freezing it is also what makes the stale check at accept time possible.

**So the rows hold field values, and reads of them must be projected.** Unlike
a notification (`models/notification.py`), which could not name the fields it
counted, every row here names its `target_field_key` — so a reader without
`View` on that field can be filtered out exactly, and is. Rule 3 applies to
this table like any other lead read; it is simply enforced in the router
rather than by `FieldProjectionService`, because the values here are not on a
lead object.

**A decision is final.** There is no un-reject: `status` goes from `PENDING`
once, and the row keeps who decided and when. Accepting writes through the
normal `LeadService` path, so the field change lands on the timeline in its own
changeset and is undoable there (rule 5a) — the queue is the decision record,
not a second audit trail.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String, text
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.enums import ExtractionReviewStatus
from app.models.mixins import TenantModel

__all__ = ["ExtractionReview", "extraction_review_status_enum"]

extraction_review_status_enum = SAEnum(
    ExtractionReviewStatus, name="extraction_review_status", native_enum=True
)


class ExtractionReview(TenantModel):
    """One extracted value awaiting, or having had, a human decision."""

    __tablename__ = "voice_extraction_reviews"
    __table_args__ = (
        # The queue screen: this workspace's pending rows, oldest first, so the
        # partial index carries the only query that runs on every page load.
        Index(
            "voice_extraction_reviews_pending_idx",
            "workspace_id",
            "created_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
        # The lead panel and the call page both ask "what is outstanding for
        # this one record", which is two different parents.
        Index("voice_extraction_reviews_ws_lead_idx", "workspace_id", "lead_id"),
        Index("voice_extraction_reviews_ws_call_idx", "workspace_id", "call_id"),
    )

    #: The call that produced it. CASCADE rather than SET NULL: a queued value
    #: with no call is unreviewable — the transcript is the only way to judge
    #: whether the agent heard right — and executions are never hard-deleted,
    #: so in practice this fires only when a workspace is torn down.
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("voice_call_executions.id", ondelete="CASCADE"),
        nullable=False,
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
    )

    #: The Bolna disposition this came from, verbatim — the customer's
    #: vocabulary, shown to the reviewer so they can tell which question of the
    #: agent's produced the answer.
    disposition_name: Mapped[str] = mapped_column(String(120), nullable=False)

    #: The workspace's own `LeadField.key`, copied from the mapping. A key
    #: rather than a field id for the same reason the mapping uses one: keys
    #: are immutable and fields are hidden rather than deleted.
    target_field_key: Mapped[str] = mapped_column(String(64), nullable=False)

    #: What the agent heard. JSONB because a lead field value is any of the 13
    #: field types' representations, and this table must not re-specify them.
    extracted_value: Mapped[object | None] = mapped_column(JSONB, nullable=True)

    #: What the field held when the call finished. Frozen deliberately — see
    #: the module docstring.
    original_value: Mapped[object | None] = mapped_column(JSONB, nullable=True)

    #: Bolna's own confidence, when it reported one. Shown to the reviewer and
    #: never acted on here: in review mode the threshold decides nothing,
    #: because a human decides everything.
    confidence: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=3, scale=2), nullable=True
    )

    status: Mapped[ExtractionReviewStatus] = mapped_column(
        extraction_review_status_enum,
        nullable=False,
        default=ExtractionReviewStatus.PENDING,
        server_default=text("'PENDING'"),
    )

    #: What was actually written on accept, which may differ from
    #: `extracted_value` because the reviewer corrected it. Null on a pending
    #: or rejected row.
    accepted_value: Mapped[object | None] = mapped_column(JSONB, nullable=True)

    #: Why it was rejected, if the reviewer said. Free text, optional: a
    #: required reason would be answered with "n" and tell nobody anything.
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    decided_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: The membership that decided. SET NULL, because a member who leaves must
    #: not take the decision record with them.
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memberships.id", ondelete="SET NULL"),
        nullable=True,
    )
